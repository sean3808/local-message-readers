"""Tests for quotes in line-reader output (issue #65)."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import write_settings
from test_line_messages import TEST_PASSPHRASE, _create_line_messages_db, _open_encrypted_rw

import key_extractor
from readers.line.cli import main as line_main

UNAVAILABLE = {"author": None, "time": None, "text": None, "is_self": None}
REPLY, FORWARD = 3, 0


class LineSource:
    """A changeable fictional LINE database, read through the line-reader command."""

    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        self.db_file = tmp_path / "line_fictional.edb"
        _create_line_messages_db(self.db_file)
        self.settings = write_settings(tmp_path, archive_path=tmp_path / "archive.db", line_db_path=self.db_file)
        self.capsys = capsys

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        conn = _open_encrypted_rw(self.db_file)
        try:
            return list(conn.execute(sql, params))
        finally:
            conn.close()

    def add(
        self,
        message_id: str,
        chat: str,
        sender: str,
        text: str | None,
        *,
        related: str | None = None,
        relation: int | None = None,
        content_type: int = 0,
        metadata: str | None = None,
        created: int = 1761297400000,
    ) -> None:
        self.execute(
            "INSERT INTO _message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, chat, sender, created, text, content_type, metadata, related, relation),
        )

    def run(self, *args: str) -> dict[str, Any]:
        code = line_main(["--settings", str(self.settings), "--refresh", *args])
        payload = json.loads(self.capsys.readouterr().out)
        assert code == 0, payload
        return payload

    def message(self, message_id: str, conversation: str) -> dict[str, Any]:
        payload = self.run("messages", conversation)
        assert payload["refresh"]["status"] == "ok"
        assert payload["failures"] == []
        return _by_id(payload)[message_id]


def _by_id(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {m["id"]: m for m in payload["messages"]}


@pytest.fixture
def line(tmp_path, monkeypatch, capsys) -> LineSource:
    monkeypatch.setattr(key_extractor, "extract_key", lambda *_args, **_kwargs: TEST_PASSPHRASE)
    return LineSource(tmp_path, capsys)


def test_reply_reports_the_original_in_messages_search_and_recent(line):
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Go ahead", related="msg_bob_1", relation=REPLY)

    messages = _by_id(line.run("messages", "u_bob_fictional"))
    quoted = messages["reply"]["quoted"]
    assert quoted == {
        "author": "Fictional Self",
        "time": messages["msg_bob_1"]["time"],
        "text": "From self",
        "is_self": True,
    }
    assert datetime.fromisoformat(quoted["time"]).timestamp() == 1761297000
    assert messages["reply"]["text"] == "Go ahead"
    assert messages["msg_bob_1"]["quoted"] is None

    assert _by_id(line.run("search", "Go ahead"))["reply"]["quoted"] == quoted
    assert _by_id(line.run("recent", "--since", "0"))["reply"]["quoted"] == quoted


def test_only_the_reply_relation_is_a_quote(line):
    line.add("forward", "u_bob_fictional", "u_bob_fictional", "Passed on", related="msg_bob_1", relation=FORWARD)
    line.add("plain", "u_bob_fictional", "u_bob_fictional", "Plain", related="", relation=0)
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Answer", related="msg_bob_1", relation=REPLY)

    messages = _by_id(line.run("messages", "u_bob_fictional"))
    assert messages["forward"]["quoted"] is None
    assert messages["plain"]["quoted"] is None
    assert messages["reply"]["quoted"]["text"] == "From self"


@pytest.mark.parametrize(
    ("original", "placeholder"),
    [("msg_bob_2", "[sticker]"), ("msg_bob_3", "[image]"), ("msg_bob_4", "[file: spec.pdf]")],
)
def test_quoted_media_shows_the_placeholder_of_an_ordinary_message(line, original, placeholder):
    line.add("reply", "u_bob_fictional", "u_self_fictional", "Thanks", related=original, relation=REPLY)

    messages = _by_id(line.run("messages", "u_bob_fictional"))
    assert messages[original]["text"] == placeholder
    assert messages["reply"]["quoted"]["text"] == placeholder
    assert messages["reply"]["quoted"]["author"] == "Bob Custom"
    assert messages["reply"]["quoted"]["is_self"] is False


def test_an_available_original_without_text_is_not_reported_as_unavailable(line):
    line.add("empty", "u_bob_fictional", "u_bob_fictional", "", created=1761297300000)
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Answer", related="empty", relation=REPLY)

    quoted = line.message("reply", "u_bob_fictional")["quoted"]
    assert quoted["text"] == ""
    assert quoted["author"] == "Bob Custom"


def test_openchat_thread_quote_has_thread_id_and_recognises_the_member_id(line):
    line.add("own", "t_thread_1", "m_sq_self", "Own words", created=1761297300000)
    line.add("to_me", "t_thread_1", "m_sq_1", "Agreed", related="own", relation=REPLY)
    line.add("to_other", "t_thread_1", "m_sq_1", "Me again", related="msg_open_reply", relation=REPLY)

    messages = _by_id(line.run("messages", "s_open_main"))
    assert messages["to_me"]["thread_id"] == messages["to_other"]["thread_id"] == "t_thread_1"
    assert messages["to_me"]["quoted"]["text"] == "Own words"
    assert messages["to_me"]["quoted"]["is_self"] is True
    assert messages["to_other"]["quoted"]["text"] == "Thread reply text"
    assert messages["to_other"]["quoted"]["is_self"] is False


def test_quoted_is_self_is_null_when_the_member_id_is_unknown(line):
    line.execute("UPDATE _square SET _myMemberId = NULL")
    line.add("reply", "s_open_main", "m_sq_1", "Answer", related="msg_open_root", relation=REPLY)

    quoted = line.message("reply", "s_open_main")["quoted"]
    assert quoted["text"] == "Root post"
    assert quoted["is_self"] is None


def test_original_in_neither_snapshot_nor_archive_is_still_a_quote(line):
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Answer", related="never_seen", relation=REPLY)

    assert line.message("reply", "u_bob_fictional")["quoted"] == UNAVAILABLE


def test_known_quote_survives_when_line_drops_the_original(line):
    line.add("reply", "s_open_main", "m_sq_1", "Answer", related="own", relation=REPLY)
    line.add("own", "s_open_main", "m_sq_self", "Own words", created=1761297300000)
    before = line.message("reply", "s_open_main")["quoted"]
    assert before["text"] == "Own words"
    assert before["is_self"] is True

    line.execute("DELETE FROM _message WHERE _id = 'own'")
    # A reply that arrives after the original was dropped finds it in the Archive
    line.add("late", "s_open_main", "m_sq_1", "Late answer", related="own", relation=REPLY)
    assert line.execute("SELECT count(*) AS n FROM _message WHERE _id = 'own'")[0][0] == 0
    assert line.message("reply", "s_open_main")["quoted"] == before
    assert line.message("late", "s_open_main")["quoted"] == before


def test_archived_messages_gain_quoted_on_the_next_refresh(line):
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Answer", related="msg_bob_1", relation=None)
    assert line.message("reply", "u_bob_fictional")["quoted"] is None

    line.execute("UPDATE _message SET _messageRelationType = 3 WHERE _id = 'reply'")
    assert line.message("reply", "u_bob_fictional")["quoted"]["text"] == "From self"


def test_an_original_that_cannot_be_read_is_reported_not_silently_unavailable(line):
    line.add("broken", "u_bob_fictional", "u_bob_fictional", None, content_type=14, metadata="{broken")
    line.add("reply", "u_bob_fictional", "u_bob_fictional", "Answer", related="broken", relation=REPLY)

    payload = line.run("messages", "u_bob_fictional")
    assert _by_id(payload)["reply"]["quoted"] == UNAVAILABLE
    assert payload["refresh"]["status"] == "partial"
    assert any("reply" in f and "quotes message broken" in f and "could not be read" in f for f in payload["failures"])


def test_an_original_that_can_no_longer_be_read_comes_from_the_archive(line):
    line.add("reply", "u_bob_fictional", "u_self_fictional", "Thanks", related="msg_bob_4", relation=REPLY)
    before = line.message("reply", "u_bob_fictional")["quoted"]
    assert before["text"] == "[file: spec.pdf]"

    line.execute("UPDATE _message SET _contentMetadata = '{broken' WHERE _id = 'msg_bob_4'")
    payload = line.run("messages", "u_bob_fictional")
    assert payload["refresh"]["status"] == "partial"
    assert _by_id(payload)["reply"]["quoted"] == before
    assert not any("quotes message" in f for f in payload["failures"])


def test_search_marks_a_keyword_found_only_in_the_quote(line):
    line.add("ask", "u_bob_fictional", "u_self_fictional", "Ship the crane today", created=1761297300000)
    line.add("ok", "u_bob_fictional", "u_bob_fictional", "Go ahead", related="ask", relation=REPLY)
    line.add("echo", "u_bob_fictional", "u_bob_fictional", "The crane is gone", related="ask", relation=REPLY)

    hits = _by_id(line.run("search", "crane"))
    assert {i: m["hit_in_quote"] for i, m in hits.items()} == {"ask": False, "ok": True, "echo": False}
    assert hits["echo"]["quoted"]["text"] == "Ship the crane today"
    # One keyword found only in the quote is enough, whatever the others match
    assert _by_id(line.run("search", "crane", "ahead"))["ok"]["hit_in_quote"] is True
    assert _by_id(line.run("search", "ahead"))["ok"]["hit_in_quote"] is False


def _own_openchat_facts(message: dict[str, Any]) -> tuple[bool, bool | None, bool | None]:
    return message["is_self"], message["mentions_me"], message["quoted"] and message["quoted"]["is_self"]


@pytest.mark.parametrize("identity_lost", ["member id", "community row", "conversation row"])
def test_openchat_facts_survive_the_loss_of_the_member_id(line, identity_lost):
    # Real ids: an OpenChat conversation is "m" + 32 hex digits, a community "s" + 32, an account "u" + 32
    chat = "m" + "0" * 31 + "1"
    line.execute("INSERT INTO _squareChat VALUES (?, 'sq_fictional', 'Fictional Second Room')", (chat,))
    line.execute("INSERT INTO _chat VALUES (?, 1761297300000, 0)", (chat,))
    mention = json.dumps({"MENTION": json.dumps({"MENTIONEES": [{"S": "0", "E": "5", "M": "m_sq_self"}]})})
    line.add("own", chat, "m_sq_self", "Own words", created=1761297300000)
    line.add("reply", chat, "m_sq_1", "@Self agreed", related="own", relation=REPLY, metadata=mention)
    before = _by_id(line.run("messages", chat))
    assert _own_openchat_facts(before["own"]) == (True, False, None)
    assert _own_openchat_facts(before["reply"]) == (False, True, True)

    line.execute({
        "member id": "UPDATE _square SET _myMemberId = NULL",
        "community row": "DELETE FROM _square",
        "conversation row": f"DELETE FROM _squareChat WHERE _squareChatMid = '{chat}'",
    }[identity_lost])
    line.add("late_own", chat, "m_sq_self", "More own words", created=1761297500000)
    line.add("late", chat, "m_sq_1", "@Self again", related="own", relation=REPLY, metadata=mention)
    payload = line.run("messages", chat)
    after = _by_id(payload)

    assert payload["refresh"]["status"] == "ok" and payload["failures"] == []
    assert _own_openchat_facts(after["own"]) == (True, False, None)
    assert _own_openchat_facts(after["reply"]) == (False, True, True)
    # Read for the first time now: is_self stays false, and the other facts are unknown rather than false
    assert _own_openchat_facts(after["late_own"]) == (False, False, None)
    assert _own_openchat_facts(after["late"]) == (False, None, None)
