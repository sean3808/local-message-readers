"""Direct interface tests for single-pass LINE schema extraction (readers.line.extract)."""

from __future__ import annotations

import sqlite3

import pytest

from readers.line.extract import read_line_data


def _memory_line_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE _profile (_mid TEXT, _displayName TEXT);
        CREATE TABLE _contact (
            _mid TEXT,
            _displayName TEXT,
            _displayNameOverridden TEXT,
            _userType INTEGER,
            _targetProfileDetail TEXT,
            _friendDetail TEXT
        );
        CREATE TABLE _groupChat (_chatMid TEXT, _chatName TEXT);
        CREATE TABLE _square (_mid TEXT, _name TEXT, _myMemberId TEXT);
        CREATE TABLE _squareChat (_squareChatMid TEXT, _squareMid TEXT, _name TEXT);
        CREATE TABLE _squareThread (_threadMid TEXT, _chatMid TEXT);
        CREATE TABLE _chat (_id TEXT, _lastUpdatedTime INTEGER);
        CREATE TABLE _message (
            _id TEXT,
            _chatId TEXT,
            _from TEXT,
            _createdTime INTEGER,
            _text TEXT,
            _contentType INTEGER,
            _contentMetadata TEXT,
            _relatedMessageId TEXT,
            _messageRelationType INTEGER
        );
        """
    )
    return conn


def test_read_line_data_single_pass_classification_and_threads() -> None:
    conn = _memory_line_db()
    conn.execute("INSERT INTO _profile VALUES ('u_self', 'Self User')")
    conn.execute(
        "INSERT INTO _contact VALUES ('u_alex', '', '', 0, ?, ?)",
        ('{"profileName": "Alex"}', '{"user": {"overriddenName": "Alex Alias"}}'),
    )
    conn.execute(
        "INSERT INTO _contact VALUES ('u_official', '', '', 2, ?, ?)",
        ('{"profileName": "Brand Account"}', '{"bot": {}}'),
    )
    conn.execute("INSERT INTO _squareChat VALUES ('sq_1', 'community_1', 'OpenChat Room')")
    conn.execute("INSERT INTO _square VALUES ('community_1', 'Community', 'm_self')")
    conn.execute("INSERT INTO _squareThread VALUES ('thr_1', 'sq_1')")
    conn.execute("INSERT INTO _chat VALUES ('u_alex', 1761297245000)")
    conn.execute("INSERT INTO _chat VALUES ('u_official', 1761297246000)")
    conn.execute("INSERT INTO _chat VALUES ('sq_1', 1761297247000)")
    conn.execute("INSERT INTO _chat VALUES ('thr_1', 1761297248000)")
    conn.execute(
        "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('m1', 'u_alex', 'u_alex', 1761297245000, 'Hello', 0, NULL)"
    )
    conn.execute(
        "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('m2', 'thr_1', 'm_self', 1761297248000, 'Thread reply', 0, NULL)"
    )
    conn.execute(
        "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('m_bad', 'u_alex', 'u_alex', -1, 'Bad time', 0, NULL)"
    )

    snapshot = read_line_data(conn)
    by_id = {c["id"]: c for c in snapshot.conversations}
    assert set(by_id) == {"u_alex", "u_official", "sq_1"}  # thr_1 excluded as thread
    assert by_id["u_alex"]["name"] == "Alex Alias"
    assert by_id["u_alex"]["is_official"] is False
    assert by_id["u_official"]["is_official"] is True
    assert by_id["sq_1"]["is_group"] is True

    assert [m["id"] for m in snapshot.messages] == ["m1", "m2"]
    assert snapshot.messages[0]["sender"] == "Alex Alias"
    assert snapshot.messages[1]["conversation_id"] == "sq_1"
    assert snapshot.messages[1]["thread_id"] == "thr_1"
    assert snapshot.messages[1]["is_self"] is True
    assert snapshot.stale_conversations == {"u_alex"}
    assert len(snapshot.failures) == 1


def test_read_line_data_validates_square_thread_parent() -> None:
    conn = _memory_line_db()
    conn.execute("INSERT INTO _squareThread VALUES ('thr_orphan', '')")
    with pytest.raises(ValueError, match="missing its thread or parent"):
        read_line_data(conn)


def test_read_line_data_names_contacts_from_json_profile_columns() -> None:
    """Current LINE Desktop leaves _displayName empty and keeps names in JSON columns."""
    conn = _memory_line_db()
    conn.execute("INSERT INTO _profile VALUES ('u_self', 'Self User')")
    conn.executemany(
        "INSERT INTO _contact VALUES (?, '', '', 0, ?, ?)",
        [
            ("u_override", '{"profileName": "Profile Name"}', '{"user": {"overriddenName": "My Nickname"}}'),
            ("u_profile", '{"profileName": "Casey Profile"}', '{"user": {"createdTime": 1}}'),
            ("u_blank", '{"snapshotTimeMillis": 1}', ""),
        ],
    )
    conn.executemany(
        "INSERT INTO _chat VALUES (?, 1761297245000)", [("u_override",), ("u_profile",), ("u_blank",)]
    )
    conn.execute("INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('m1', 'u_profile', 'u_profile', 1761297245000, 'Hi', 0, NULL)")

    snapshot = read_line_data(conn)
    names = {c["id"]: c["name"] for c in snapshot.conversations}
    assert names == {"u_override": "My Nickname", "u_profile": "Casey Profile", "u_blank": "u_blank"}
    assert snapshot.messages[0]["sender"] == "Casey Profile"


def test_read_line_data_skips_unusable_contact_name_sources() -> None:
    conn = _memory_line_db()
    conn.executemany(
        "INSERT INTO _contact VALUES (?, '', '', 0, ?, ?)",
        [
            ("u_bad", "{not json", "null"),
            ("u_blank_override", '{"profileName": "Real Profile"}', '{"user": {"overriddenName": "  "}}'),
            ("u_non_string", '{"profileName": 42}', '{"user": {"overriddenName": {"x": 1}}}'),
        ],
    )
    conn.executemany(
        "INSERT INTO _chat VALUES (?, 1761297245000)", [("u_bad",), ("u_blank_override",), ("u_non_string",)]
    )

    names = {c["id"]: c["name"] for c in read_line_data(conn).conversations}
    assert names == {"u_bad": "u_bad", "u_blank_override": "Real Profile", "u_non_string": "u_non_string"}


def test_read_line_data_names_contacts_from_legacy_only_schema() -> None:
    """Older LINE schemas have no JSON profile columns, only _displayName/_displayNameOverridden."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE _contact (_mid TEXT, _displayName TEXT, _displayNameOverridden TEXT, _userType INTEGER);
        CREATE TABLE _chat (_id TEXT, _lastUpdatedTime INTEGER);
        CREATE TABLE _message (
            _id TEXT, _chatId TEXT, _from TEXT, _createdTime INTEGER, _text TEXT, _contentType INTEGER, _contentMetadata TEXT,
            _relatedMessageId TEXT, _messageRelationType INTEGER
        );
        INSERT INTO _contact VALUES ('u_plain', 'Plain Name', NULL, 0), ('u_alias', 'Base', 'Alias', 0);
        INSERT INTO _chat VALUES ('u_plain', 1761297245000), ('u_alias', 1761297246000);
        """
    )
    names = {c["id"]: c["name"] for c in read_line_data(conn).conversations}
    assert names == {"u_plain": "Plain Name", "u_alias": "Alias"}
