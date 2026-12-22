"""LINE mentions of the user and of everyone, from the message metadata through the Archive to the JSON (issue #66)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import pytest
from archive_layout import MESSAGE_TABLES, drop_fact_columns
from line_fakes import LineSource
from test_line_messages import TEST_PASSPHRASE

import key_extractor

GROUP = "c_group_dup_1"
OPENCHAT = "s_open_main"


def _member(member_id: str) -> dict[str, str]:
    return {"S": "0", "E": "5", "M": member_id}


EVERYONE = {"S": "0", "E": "4", "A": "1"}


def _metadata(*mentionees: dict[str, str]) -> str:
    """LINE stores the mention data as a JSON string inside the JSON metadata, with every value a string."""
    return json.dumps({"MENTION": json.dumps({"MENTIONEES": list(mentionees)})})


def _add(line: LineSource, message_id: str, chat_id: str, metadata: str | None, text: str = "mention probe") -> None:
    line.add(message_id, chat_id, "u_bob_fictional", text, metadata=metadata)


def _facts(payload: dict) -> dict[str, tuple[bool | None, bool | None]]:
    return {m["id"]: (m["mentions_me"], m["mentions_all"]) for m in payload["messages"]}


@pytest.fixture(autouse=True)
def fictional_key(monkeypatch):
    monkeypatch.setattr(key_extractor, "extract_key", lambda *_args, **_kwargs: TEST_PASSPHRASE)


def test_mentions_of_the_user_and_of_everyone_in_every_query_command(tmp_path, capsys):
    line = LineSource(tmp_path, capsys)
    _add(line, "m_me", GROUP, _metadata(_member("u_alice_1"), _member("u_self_fictional")))
    _add(line, "m_all", GROUP, _metadata(EVERYONE))
    _add(line, "m_both", GROUP, _metadata(EVERYONE, _member("u_self_fictional")))
    _add(line, "m_other", GROUP, _metadata(_member("u_alice_1")))
    _add(line, "m_no_mention", GROUP, '{"UNRELATED": "1"}')
    _add(line, "m_no_metadata", GROUP, None)
    expected = {
        "m_me": (True, False),
        "m_all": (False, True),
        "m_both": (True, True),
        "m_other": (False, False),
        "m_no_mention": (False, False),
        "m_no_metadata": (False, False),
    }

    messages = line.run("messages", GROUP)
    assert messages["refresh"]["status"] == "ok"
    assert messages["failures"] == []
    assert _facts(messages) == expected
    assert _facts(line.run("search", "mention probe")) == expected
    recent = _facts(line.run("recent", "--since", "2020-01-01"))
    assert {mid: recent[mid] for mid in expected} == expected


def test_without_the_users_identity_only_a_mention_of_a_person_is_unknown(tmp_path, capsys):
    line = LineSource(tmp_path, capsys, include_profile=False)
    _add(line, "m_person", GROUP, _metadata(_member("u_alice_1")))
    _add(line, "m_all", GROUP, _metadata(EVERYONE))
    _add(line, "m_none", GROUP, None)

    payload = line.run("messages", GROUP)
    assert payload["failures"] == []
    assert _facts(payload) == {"m_person": (None, False), "m_all": (False, True), "m_none": (False, False)}


def test_openchat_mentions_use_the_member_id_of_the_community(tmp_path, capsys):
    line = LineSource(tmp_path, capsys)
    _add(line, "m_room", OPENCHAT, _metadata(_member("m_sq_self")))
    _add(line, "m_thread", "t_thread_1", _metadata(_member("m_sq_self")))
    _add(line, "m_other_member", OPENCHAT, _metadata(_member("m_sq_1")))
    _add(line, "m_sub", "s_open_subtalk", _metadata(_member("m_sq_self")))
    _add(line, "m_outside", GROUP, _metadata(_member("m_sq_self")))

    room = line.run("messages", OPENCHAT)
    # The fixture reaches a thread reply: it is in the parent room and carries its thread id
    assert {m["id"] for m in room["messages"] if m.get("thread_id")} == {"msg_open_reply", "m_thread"}
    facts = _facts(room)
    assert facts["m_room"] == (True, False)
    assert facts["m_thread"] == (True, False)
    assert facts["m_other_member"] == (False, False)
    assert _facts(line.run("messages", "s_open_subtalk"))["m_sub"] == (True, False)
    assert _facts(line.run("messages", GROUP))["m_outside"] == (False, False)

    line.execute("UPDATE _square SET _myMemberId = NULL")
    _add(line, "m_unknown_member_id", OPENCHAT, _metadata(_member("m_sq_self")))
    after = _facts(line.run("messages", OPENCHAT))
    assert after["m_unknown_member_id"] == (None, False)
    # What was known before is not lost
    assert after["m_room"] == (True, False)


@pytest.mark.parametrize(
    "metadata",
    [
        "{broken",
        json.dumps({"MENTION": "{broken"}),
        json.dumps({"MENTION": ""}),
        json.dumps({"MENTION": json.dumps({"OTHER": []})}),
        json.dumps({"MENTION": json.dumps({"MENTIONEES": ["text"]})}),
        _metadata({"S": "0", "E": "4"}),
    ],
)
def test_malformed_mention_data_keeps_the_message_and_is_a_failure(tmp_path, capsys, metadata):
    line = LineSource(tmp_path, capsys)
    _add(line, "m_malformed", GROUP, metadata, text="still readable")

    payload = line.run("messages", GROUP)
    assert _facts(payload) == {"m_malformed": (None, None)}
    assert payload["messages"][0]["text"] == "still readable"
    assert len(payload["failures"]) == 1
    assert "m_malformed" in payload["failures"][0]
    # No message was lost, so the refresh is not partial
    assert payload["refresh"]["status"] == "ok"


@pytest.mark.parametrize("tables", [MESSAGE_TABLES, ("cache_messages",)])
def test_old_archive_starts_as_unknown_and_is_filled_by_the_next_refresh(tmp_path, capsys, tables):
    line = LineSource(tmp_path, capsys)
    _add(line, "m_me", GROUP, _metadata(_member("u_self_fictional")))
    _add(line, "m_dropped", GROUP, None)
    before = line.run("messages", GROUP)
    line.execute("DELETE FROM _message WHERE _id = 'm_dropped'")
    drop_fact_columns(line.archive, tables)

    opened = line.run("--no-refresh", "messages", GROUP)
    unknown = {"mentions_me": None, "mentions_all": None}
    if "messages" in tables:
        assert opened["messages"] == [{**m, **unknown} for m in before["messages"]]
    else:
        assert opened["messages"] == before["messages"]

    filled = _facts(line.run("messages", GROUP))
    assert filled["m_me"] == (True, False)
    # LINE no longer holds this message, so nothing can fill it
    assert filled["m_dropped"] == ((None, None) if "messages" in tables else (False, False))


def test_a_row_with_several_read_sources_is_filled(tmp_path, capsys):
    line = LineSource(tmp_path, capsys)
    _add(line, "m_me", GROUP, _metadata(_member("u_self_fictional")))
    line.run("messages", GROUP)
    with closing(sqlite3.connect(line.archive)) as conn, conn:
        conn.execute("""UPDATE messages SET sources = '["export", "local"]' WHERE id = 'm_me'""")
    drop_fact_columns(line.archive)

    before = line.run("--no-refresh", "messages", GROUP)
    assert before["messages"][0]["sources"] == ["export", "local"]
    assert _facts(before) == {"m_me": (None, None)}
    assert _facts(line.run("messages", GROUP)) == {"m_me": (True, False)}
