"""teams-reader reports whether a message mentions the user or everyone, and whether a quote is the user's own words (issue #67).

Every test runs the reader command against a fictional source and reads its JSON output.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from conftest import write_settings

from tests.test_partial_refresh import TeamsSource
from tests.test_teams_refresh import _msg

ME = "8:Fictional_Self"
CONV = TeamsSource.good
SPAN = '<span itemscope itemtype="http://schema.skype.com/Mention" itemid="0">Someone</span>'


def _person(mri: str = ME) -> dict:
    return {"@type": "http://schema.skype.com/Mention", "itemid": 0, "mri": mri, "mentionType": "person", "displayName": "Someone"}


EVERYONE = {**_person(CONV), "mentionType": "everyone", "displayName": "Everyone"}


def _mentioning(mid: str, *entries: dict, **extra: object) -> dict:
    return _msg(mid, f"<p>Hello {SPAN}</p>", properties={"mentions": json.dumps(entries)}, **extra)


def _quote(author_id: str | None, text: str = "Please check") -> str:
    strong = f'<strong itemprop="mri" itemid="{author_id}">Quoted Person</strong>' if author_id else ""
    return (
        f'<blockquote itemscope itemtype="http://schema.skype.com/Reply" itemid="1780000000000">{strong}'
        f'<span itemprop="time" itemid="1780000000000"></span><p itemprop="preview">{text}</p></blockquote><p>Sure</p>'
    )


def _own(mid: str = "own") -> dict:
    return _msg(mid, "<p>I wrote this</p>", creator=ME, isSentByCurrentUser=True)


class Teams(TeamsSource):
    """The fictional Teams cache; `facts` runs a command and returns {id: (mentions_me, mentions_all)}."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        super().__init__(tmp_path, monkeypatch, capsys)
        self.folder = tmp_path
        self.messages = {CONV: {}}
        self.names = {CONV: "Good Group"}

    def add(self, *messages: dict) -> None:
        self.messages[CONV].update({m["id"]: m for m in messages})

    def refresh(self) -> dict:
        return self.run("--refresh", "messages", CONV)

    def import_export(self, *messages: dict, user_id: str | None = ME) -> dict:
        data = {
            "userId": user_id,
            "conversations": [{"id": CONV, "displayName": "Good Group", "properties": {}, "MessageList": list(messages)}],
        }
        path = self.folder / "messages.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return self.run("import-export", str(path))

    def sql(self, *statements: str) -> None:
        with closing(sqlite3.connect(self.archive_path)) as conn, conn:
            for statement in statements:
                conn.execute(statement)


@pytest.fixture
def teams(tmp_path: Path, monkeypatch, capsys) -> Teams:
    return Teams(tmp_path, monkeypatch, capsys)


def _facts(payload: dict) -> dict:
    return {m["id"]: (m["mentions_me"], m["mentions_all"]) for m in payload["messages"]}


def _by_id(payload: dict) -> dict:
    return {m["id"]: m for m in payload["messages"]}


def _exported(cached: dict, sender: str | None = None) -> dict:
    """The same message the way an official export holds it: no mention data, and `from` only on the user's own."""
    return {
        "id": cached["id"],
        "displayName": cached["imDisplayName"],
        "originalarrivaltime": "2026-11-10T00:00:00.000Z",
        "messagetype": cached["messageType"],
        "version": cached["version"],
        "content": cached["content"],
        "conversationid": CONV,
        "from": sender,
        "properties": {},
    }


@pytest.mark.parametrize("command", [["messages", CONV], ["search", "Hello"], ["recent", "--since", "2026-01-01"]])
def test_every_command_reports_who_is_mentioned(teams, command):
    # The user's own message is read last, and its id differs in case from the one in the mentions
    teams.add(
        _mentioning("me", _person(ME.lower())),
        _mentioning("other", _person("8:bob")),
        _mentioning("all", EVERYONE),
        _mentioning("both", EVERYONE, _person("8:bob"), _person()),
        _msg("none", "<p>Hello plain</p>"),
        {**_own(), "content": "<p>Hello from me</p>"},
    )
    out = teams.run("--refresh", *command)
    assert _by_id(out)["own"]["is_self"] is True
    assert _facts(out) == {
        "me": (True, False),
        "other": (False, False),
        "all": (False, True),
        "both": (True, True),
        "none": (False, False),
        "own": (False, False),
    }
    assert out["failures"] == []


def test_identity_falls_back_to_the_setting_and_is_unknown_without_it(teams):
    messages = [
        _mentioning("person", _person()),
        _mentioning("all", EVERYONE),
        _msg("none", "<p>plain</p>"),
        _msg("reply", _quote(ME)),
    ]
    teams.add(*messages)
    out = teams.refresh()
    assert not any(m["is_self"] for m in out["messages"])
    unknown = {"person": (None, False), "all": (False, True), "none": (False, False), "reply": (False, False)}
    assert _facts(out) == unknown
    assert _by_id(out)["reply"]["quoted"]["is_self"] is None

    base = {"archive_path": teams.archive_path, "profile_dir": teams.folder / "profile"}
    teams.settings = write_settings(teams.folder, **base, teams_self_id=ME.lower())
    out = teams.refresh()
    assert _facts(out) == {**unknown, "person": (True, False)}
    assert _by_id(out)["reply"]["quoted"]["is_self"] is True

    # The cache's own marking comes before the setting
    teams.settings = write_settings(teams.folder, **base, teams_self_id="8:bob")
    teams.add(_own())
    assert _facts(teams.refresh())["person"] == (True, False)

    # A later pass that knows no identity does not forget what was known
    teams.settings = write_settings(teams.folder, **base)
    del teams.messages[CONV]["own"]
    out = teams.refresh()
    assert _facts(out)["person"] == (True, False)
    assert _by_id(out)["reply"]["quoted"]["is_self"] is True


@pytest.mark.parametrize("raw", ["[]", '"null"', b"[]"])
def test_empty_mention_data_is_no_mention(teams, raw):
    teams.add(_own(), _msg("empty", "<p>Hello</p>", properties={"mentions": raw}))
    out = teams.refresh()
    assert _facts(out)["empty"] == (False, False)
    assert out["failures"] == []


def test_mention_data_stored_as_bytes(teams):
    raw = json.dumps([{**_person(), "displayName": "Ren\xe9"}], ensure_ascii=False).encode("latin-1")
    teams.add(_own(), _msg("bytes", "<p>Hello</p>", properties={"mentions": raw}))
    out = teams.refresh()
    assert _facts(out)["bytes"] == (True, False)
    assert out["failures"] == []


def test_mention_visible_only_in_the_body_has_an_unknown_target(teams):
    quoted_mention = _quote("8:bob", text=f"Hi {SPAN}")
    teams.add(_own(), _msg("body", f"<p>Hello {SPAN}</p>"), _msg("in_quote", quoted_mention))
    out = teams.refresh()
    assert "Someone" in _by_id(out)["in_quote"]["quoted"]["text"]
    # A mention inside the quoted words is not a mention by this message
    assert _facts(out) == {"own": (False, False), "body": (None, None), "in_quote": (False, False)}
    assert out["failures"] == []


@pytest.mark.parametrize(
    "raw",
    [
        "{broken",
        json.dumps({"mri": ME}),
        json.dumps(["text"]),
        json.dumps([{"mentionType": "person", "displayName": "No id"}]),
        json.dumps([{**_person(), "mentionType": "unheard of"}]),
    ],
)
def test_malformed_mention_data_keeps_the_message_and_is_a_failure(teams, raw):
    teams.add(_own(), _msg("bad", "<p>still readable</p>", properties={"mentions": raw}))
    out = teams.refresh()
    assert _facts(out)["bad"] == (None, None)
    assert _by_id(out)["bad"]["text"] == "still readable"
    assert len(out["failures"]) == 1
    assert "id='bad'" in out["failures"][0] and "field mentions" in out["failures"][0]
    assert out["refresh"]["status"] == "ok"


def test_quote_says_whether_the_words_are_the_users_own(teams):
    teams.add(
        _msg("to_me", _quote(ME.lower())),
        _msg("to_bob", _quote("8:bob")),
        _msg("no_author", _quote(None)),
        _msg("no_quote", "<p>plain</p>"),
        _own(),
    )
    out = _by_id(teams.refresh())
    to_me = out["to_me"]["quoted"]
    assert (to_me["author"], to_me["text"], to_me["is_self"]) == ("Quoted Person", "Please check", True)
    assert to_me["time"]
    assert out["to_bob"]["quoted"] == {**to_me, "is_self": False}
    assert out["no_author"]["quoted"] == {**to_me, "author": "", "is_self": None}
    assert out["no_quote"]["quoted"] is None


def test_export_knows_quotes_but_not_mentions(teams):
    source = [
        _msg("1794268800001", _quote(ME.lower()), version=1),
        _msg("1794268800002", _quote("8:bob"), version=1),
        _msg("1794268800003", f"<p>Hello {SPAN}</p>", version=1),
        _msg("1794268800004", "<p>plain</p>", version=1),
    ]
    assert teams.import_export(*map(_exported, source))["failures"] == []
    out = teams.run("--no-refresh", "messages", CONV)
    assert all(m["sources"] == ["export"] for m in out["messages"])
    assert set(_facts(out).values()) == {(None, None)}
    assert [m["quoted"] and m["quoted"]["is_self"] for m in out["messages"]] == [True, False, None, None]


def _forget_facts(teams: Teams) -> None:
    """Turn the Archive into the layout before #63."""
    teams.sql(
        *(
            f"ALTER TABLE {table} DROP COLUMN {column}"
            for table in ("messages", "cache_messages")
            for column in ("mentions_me", "mentions_all", "quoted_is_self")
        ),
        "PRAGMA user_version = 2",
    )


@pytest.mark.parametrize("raised", [False, True], ids=["own version", "version raised by the v1 migration"])
def test_message_from_export_and_cache_gains_the_facts_while_still_cached(teams, raised):
    cached = [
        _mentioning("1794268800001", _person(), version=1794268800001),
        _msg("1794268800002", _quote(ME), version=1794268800002),
        _msg("1794268800003", _quote(ME), version=1794268800003),
        _own(),
    ]
    teams.add(*cached)
    teams.refresh()
    _forget_facts(teams)
    if raised:
        teams.sql(
            "UPDATE messages SET version = 1794300000000",
            "UPDATE cache_messages SET version = 1794300000000",
            # Such a row was never re-read, so it can also hold the whitespace of an older normalization
            """UPDATE messages SET text = replace(text, 'Please check', 'Please  check'),
               quoted = replace(quoted, 'Please check', 'Please  check')""",
        )
    assert teams.import_export(*map(_exported, cached[:3]))["failures"] == []
    before = teams.run("--no-refresh", "messages", CONV)
    ids = [m["id"] for m in cached[:3]]
    assert all(set(_by_id(before)[i]["sources"]) == {"cache", "export"} for i in ids)
    assert all(_facts(before)[i] == (None, None) for i in ids)
    if raised:
        assert "Please  check" in _by_id(before)[ids[1]]["text"]

    # The third message left the cache before the next refresh
    del teams.messages[CONV][ids[2]]
    after = teams.refresh()
    assert after["failures"] == []
    assert _facts(after)[ids[0]] == (True, False)
    assert _facts(after)[ids[1]] == (False, False)
    assert _by_id(after)[ids[1]]["quoted"]["is_self"] is True
    assert _facts(after)[ids[2]] == (None, None)
    # Everything else is unchanged
    facts = {"mentions_me", "mentions_all", "quoted"}
    assert [{k: v for k, v in m.items() if k not in facts} for m in after["messages"]] == [
        {k: v for k, v in m.items() if k not in facts} for m in before["messages"]
    ]

    # Neither a re-import nor a refresh without a known identity forgets them
    del teams.messages[CONV]["own"]
    assert teams.import_export(*map(_exported, cached[:3]), user_id=None)["failures"] == [
        "Export is missing userId: cannot determine is_self; 1:1 conversations can only be matched by shared message id"
    ]
    again = teams.refresh()
    assert again["failures"] == []
    assert _facts(again) == _facts(after)
    assert _by_id(again)[ids[1]]["quoted"] == _by_id(after)[ids[1]]["quoted"]


def test_a_newer_export_does_not_take_facts_from_the_older_cached_text(teams):
    teams.add(_own(), _msg("1794268800001", "<p>old words</p>", version=1794268800001))
    teams.refresh()
    edited = _msg("1794268800001", f"<p>new words {SPAN}</p>", version=1794268900001)
    teams.import_export(_exported(edited))
    out = teams.refresh()
    assert "new words" in _by_id(out)["1794268800001"]["text"]
    assert _facts(out)["1794268800001"] == (None, None)


def test_ownership_of_one_quote_is_not_given_to_another(teams):
    message = _msg("1794268800001", _quote(None), version=1794268800001)
    teams.import_export(_exported(message))
    teams.add(_own(), {**message, "content": _quote(ME)})
    out = teams.refresh()
    # Same version, different quote: the first one is kept and the conflict reported
    assert len(out["failures"]) == 1 and "Version conflict" in out["failures"][0]
    quoted = _by_id(out)["1794268800001"]["quoted"]
    assert (quoted["author"], quoted["is_self"]) == ("", None)


def test_keyword_only_in_a_quote_line_that_cannot_be_located_is_a_hit_in_the_quote(teams):
    # Tag stripping takes everything from the preview's "<" to the next ">", so the embedded line is not in `text` in full
    teams.add(_msg("mangled", _quote("8:bob", text="crane qty &lt; 10").replace("<p>Sure</p>", "<p>ok <strong>fine</strong></p>")))
    teams.refresh()
    [hit] = teams.run("--no-refresh", "search", "crane")["messages"]
    assert hit["quoted"]["text"] == "crane qty < 10"
    assert "10" not in hit["text"].split("]: ", 1)[1], "the embedded line was cut"
    assert hit["hit_in_quote"] is True
    [hit] = teams.run("--no-refresh", "search", "fine")["messages"]
    assert hit["hit_in_quote"] is False
    # Found only in the author of the quote
    [hit] = teams.run("--no-refresh", "search", "Quoted Person")["messages"]
    assert hit["hit_in_quote"] is True
