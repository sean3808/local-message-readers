"""A refresh that could not read some conversations completely names them and still answers from the Archive (issue #20).

Every test runs the reader command against a fictional source and reads its JSON output.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import apsw
import key_extractor
import pytest
from conftest import write_settings

from readers.archive import Archive
from readers.line.cli import main as line_main
from readers.teams.cli import main as teams_main
from tests.test_line_folders import TEST_KEY, _create_line_db
from tests.test_teams_refresh import _msg, _profile

T1 = "2026-12-01T09:00:00+08:00"
T2 = "2026-12-01T10:00:00+08:00"
T3 = "2026-12-01T11:00:00+08:00"
T4 = "2026-12-01T12:00:00+08:00"


def _set_clock(monkeypatch: pytest.MonkeyPatch, iso: str) -> None:
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(iso).astimezone(tz)

    monkeypatch.setattr("readers.archive.datetime", FixedClock)


class Source:
    """A fictional chat application with one healthy conversation (`good`) and one that can be damaged (`hurt`)."""

    channel: str
    good: str
    hurt: str
    hurt_name: str

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
        self.archive_path = tmp_path / "archive.db"
        self.capsys = capsys

    def at(self, monkeypatch: pytest.MonkeyPatch, iso: str, *argv: str) -> dict:
        _set_clock(monkeypatch, iso)
        return self.run("--refresh", *argv)

    def run(self, *argv: str) -> dict:
        code = type(self).main(["--settings", str(self.settings), *argv])
        out = json.loads(self.capsys.readouterr().out)
        assert code == 0, out
        return out

    def token(self) -> object:
        return Archive(self.archive_path).get_clean_refresh(self.channel)


def _iso_local(iso: str) -> str:
    """The same instant the way the Archive writes it: this machine's offset, to the second."""
    return datetime.fromisoformat(iso).astimezone().isoformat(timespec="seconds")


class _FakeStore:
    """Reports undecodable records the way ccl_chromium_reader does: through the handler, not in the iteration."""

    def __init__(self, records: list[SimpleNamespace], undecodable_keys: list[object], raw_keys: list[object] = ()):
        self.records = records
        self.undecodable_keys = [*(SimpleNamespace(value=key) for key in undecodable_keys), *raw_keys]

    def iterate_records(self, bad_deserializer_data_handler):
        for key in self.undecodable_keys:
            bad_deserializer_data_handler(key, b"")
        yield from self.records


class _FakeDb(dict):
    def get_object_store_by_name(self, name: str) -> _FakeStore:
        return self[name]


class TeamsSource(Source):
    channel = "teams"
    good = "19:good@thread.v2"
    hurt = "19:hurt@thread.v2"
    hurt_name = "Hurt Group"
    main = staticmethod(teams_main)

    def __init__(self, tmp_path, monkeypatch, capsys):
        super().__init__(tmp_path, monkeypatch, capsys)
        self.settings = write_settings(tmp_path, archive_path=self.archive_path, profile_dir=_profile(tmp_path))
        self.names = {self.good: "Good Group", self.hurt: self.hurt_name}
        self.messages: dict[str, object] = {
            self.good: {"g1": _msg("g1", "<p>good invoice</p>")},
            self.hurt: {"h1": _msg("h1", "<p>hurt invoice</p>")},
        }
        self.bad_chain_keys: list[object] = []
        self.bad_conversation_keys: list[object] = []
        self.unreadable_conversation_keys: list[object] = []
        monkeypatch.setattr("readers.teams.snapshot.WrappedIndexDB", lambda *_: self)

    # The WrappedIndexDB interface that the snapshot reader uses
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    @property
    def database_ids(self):
        return [SimpleNamespace(name=f"https_teams.live.com_0:{m}:") for m in ("conversation-manager", "replychain-manager")]

    def __getitem__(self, db_id):
        def record(key, value):
            return SimpleNamespace(key=SimpleNamespace(value=key), ldb_seq_no=10, value=value, is_live=True)

        if "conversation-manager" in db_id.name:
            rows = [
                record(cid, {"id": cid, "threadProperties": {"topic": name}, "lastMessageTimeUtc": 1794268800000})
                for cid, name in self.names.items() if cid not in self.bad_conversation_keys
            ]
            return _FakeDb(conversations=_FakeStore(rows, self.bad_conversation_keys, self.unreadable_conversation_keys))
        rows = [
            record((cid, "chain"), {"conversationId": cid, "messageMap": message_map})
            for cid, message_map in self.messages.items()
        ]
        return _FakeDb(replychains=_FakeStore(rows, self.bad_chain_keys))

    def damage(self) -> None:
        self.messages[self.good]["g2"] = _msg("g2", "<p>new good invoice</p>")
        self.bad_chain_keys = [(self.hurt, "chain")]

    def repair(self) -> None:
        self.bad_chain_keys = []


class LineSource(Source):
    channel = "line"
    good = "u_work"
    hurt = "u_personal"
    hurt_name = "Sam Friend"
    main = staticmethod(line_main)

    def __init__(self, tmp_path, monkeypatch, capsys):
        super().__init__(tmp_path, monkeypatch, capsys)
        self.db = _create_line_db(tmp_path / "line.edb", folder_setting_value=json.dumps({"value": json.dumps({
            "01": json.dumps({"id": 101, "name": "Mixed", "chatIdArr": [self.good, self.hurt, "u_not_synced"]}),
        })}))
        self.settings = write_settings(tmp_path, archive_path=self.archive_path, line_db_path=self.db)
        monkeypatch.setattr(key_extractor, "extract_key", lambda *_a, **_kw: TEST_KEY)
        self.sql(
            "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('g1', 'u_work', 'u_work', 1761297245000, 'good invoice', 0, NULL)",
            "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('h1', 'u_personal', 'u_personal', 1761297246000, 'hurt invoice', 0, NULL)",
        )

    def sql(self, *statements: str) -> None:
        conn = apsw.Connection(str(self.db))
        try:
            conn.execute("PRAGMA cipher='aes128cbc';")
            conn.execute(f"PRAGMA key='{TEST_KEY}';")
            for statement in statements:
                conn.execute(statement)
        finally:
            conn.close()

    def damage(self) -> None:
        self.sql(
            "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('g2', 'u_work', 'u_work', 1761297250000, 'new good invoice', 0, NULL)",
            "INSERT INTO _message (_id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata) VALUES ('h_bad', 'u_personal', 'u_personal', NULL, 'no time', 0, NULL)",
        )

    def repair(self) -> None:
        self.sql("DELETE FROM _message WHERE _id = 'h_bad'")


SOURCES = {"teams": TeamsSource, "line": LineSource}


@pytest.fixture(params=sorted(SOURCES))
def source(request, tmp_path, monkeypatch, capsys) -> Source:
    return SOURCES[request.param](tmp_path, monkeypatch, capsys)


def _ids(out: dict) -> set[str]:
    return {m["id"] for m in out["messages"]}


def test_damaged_conversation_is_named_and_its_archived_messages_are_returned(source, monkeypatch):
    first = source.at(monkeypatch, T1, "conversations")
    assert first["refresh"]["status"] == "ok"
    assert "stale_conversations" not in first["refresh"]

    source.damage()
    partial = source.at(monkeypatch, T2, "recent", "--since", "0")

    assert partial["failures"], "the fixture did not reach the damaged state"
    assert partial["refresh"]["status"] == "partial"
    assert partial["refresh"]["current_up_to"] == first["refresh"]["current_up_to"] == _iso_local(T1)
    assert partial["refresh"]["stale_conversations"] == [
        {"id": source.hurt, "name": source.hurt_name, "last_synced_at": _iso_local(T1)}
    ]
    assert {"g1", "g2", "h1"} <= _ids(partial)

    # Every query command, by refreshing and by name
    assert "h1" in _ids(source.run("messages", source.hurt_name))
    assert {"g1", "g2", "h1"} <= _ids(source.run("search", "invoice"))
    listed = source.run("conversations")
    assert listed["refresh"]["status"] == "partial"
    assert {source.good, source.hurt} <= {c["id"] for c in listed["conversations"]}


def test_consecutive_partial_refreshes_keep_the_time_and_a_repaired_source_moves_on(source, monkeypatch):
    source.at(monkeypatch, T1, "conversations")
    assert source.token() is not None

    source.damage()
    for when in (T2, T3):
        partial = source.at(monkeypatch, when, "conversations")
        assert partial["refresh"]["status"] == "partial"
        assert partial["refresh"]["current_up_to"] == _iso_local(T1)
        assert [c["last_synced_at"] for c in partial["refresh"]["stale_conversations"]] == [_iso_local(T1)]
        # Coding standard A2
        assert source.token() is None

    source.repair()
    clean = source.at(monkeypatch, T4, "conversations")
    assert clean["refresh"]["status"] == "ok" and clean["failures"] == []
    assert "stale_conversations" not in clean["refresh"]
    assert clean["refresh"]["current_up_to"] == _iso_local(T4)


def test_conversation_never_read_completely_has_no_time(source, monkeypatch):
    source.damage()
    partial = source.at(monkeypatch, T1, "conversations")
    assert partial["refresh"]["status"] == "partial"
    assert partial["refresh"]["current_up_to"] is None
    assert partial["refresh"]["stale_conversations"] == [
        {"id": source.hurt, "name": source.hurt_name, "last_synced_at": None}
    ]

    # The healthy conversation was read completely by that partial refresh, and that is remembered
    if source.channel == "teams":
        source.bad_chain_keys.append((source.good, "chain"))
        both = source.at(monkeypatch, T2, "conversations")
        times = {c["id"]: c["last_synced_at"] for c in both["refresh"]["stale_conversations"]}
        assert times == {source.good: _iso_local(T1), source.hurt: None}


@pytest.fixture
def teams(tmp_path, monkeypatch, capsys) -> TeamsSource:
    return TeamsSource(tmp_path, monkeypatch, capsys)


@pytest.fixture
def line(tmp_path, monkeypatch, capsys) -> LineSource:
    return LineSource(tmp_path, monkeypatch, capsys)


@pytest.mark.parametrize("broken", [
    {"h1": _msg("h1", "<p>hurt invoice</p>"), "bad": "not-a-dict"},
    "not-a-message-map",
], ids=["one message", "whole chain"])
def test_teams_message_that_cannot_be_read_makes_its_conversation_stale(teams, monkeypatch, broken):
    teams.at(monkeypatch, T1, "conversations")
    teams.messages[teams.hurt] = broken
    out = teams.at(monkeypatch, T2, "messages", teams.hurt)
    assert out["refresh"]["status"] == "partial"
    assert [(c["id"], c["last_synced_at"]) for c in out["refresh"]["stale_conversations"]] == [
        (teams.hurt, _iso_local(T1))
    ]
    assert _ids(out) == {"h1"}


def test_teams_damaged_conversation_the_archive_does_not_hold_is_named_by_its_id(teams, monkeypatch):
    teams.bad_chain_keys = [("19:unseen@thread.v2", "chain")]
    out = teams.at(monkeypatch, T1, "conversations")
    assert out["refresh"]["stale_conversations"] == [
        {"id": "19:unseen@thread.v2", "name": "19:unseen@thread.v2", "last_synced_at": None}
    ]


def test_teams_conversation_record_that_cannot_be_read_makes_it_stale_unless_its_messages_were_read(teams, monkeypatch):
    teams.at(monkeypatch, T1, "conversations")
    teams.bad_conversation_keys = [teams.hurt]
    kept = teams.at(monkeypatch, T2, "messages", teams.hurt_name)
    assert len(kept["failures"]) == 1 and "store='conversations'" in kept["failures"][0]
    assert kept["refresh"]["status"] == "ok"
    assert _ids(kept) == {"h1"}

    del teams.messages[teams.hurt]
    skipped = teams.at(monkeypatch, T3, "messages", teams.hurt_name)
    assert skipped["refresh"]["status"] == "partial"
    assert skipped["refresh"]["stale_conversations"] == [
        {"id": teams.hurt, "name": teams.hurt_name, "last_synced_at": _iso_local(T2)}
    ]
    assert _ids(skipped) == {"h1"}


def test_teams_conversation_record_with_an_unreadable_key_fails_the_whole_refresh(teams, monkeypatch):
    teams.at(monkeypatch, T1, "conversations")

    teams.unreadable_conversation_keys = [None]
    out = teams.at(monkeypatch, T2, "conversations")
    assert out["refresh"]["status"] == "failed"
    assert "unidentifiable origin" in out["refresh"]["error"]
    assert out["refresh"]["current_up_to"] == _iso_local(T1)


def test_recorded_time_is_when_the_copy_was_taken_not_when_reading_ended(source, monkeypatch):
    """Messages that arrive while a long refresh is reading are not in the copy, so the time must not cover them."""
    module = f"readers.{source.channel}." + ("snapshot._copy_cache_snapshot" if source.channel == "teams" else "sync.open_line_snapshot")
    target, name = module.rsplit(".", 1)
    copy = getattr(sys.modules[target], name)

    def slow_copy(*args, **kwargs):
        _set_clock(monkeypatch, T2)
        return copy(*args, **kwargs)

    monkeypatch.setattr(module, slow_copy)
    out = source.at(monkeypatch, T1, "conversations")
    assert Archive(source.archive_path).get_data_current_up_to(source.channel) == _iso_local(T1)
    assert out["refresh"]["current_up_to"] == _iso_local(T1)


def _degraded_field(teams: TeamsSource, _monkeypatch) -> str:
    teams.messages[teams.hurt] = {"h1": _msg("h1", "<p>hurt invoice</p>", properties={"files": "{bad"})}
    return "field files"


def _version_conflict(teams: TeamsSource, _monkeypatch) -> str:
    teams.messages[teams.hurt] = {
        "a": _msg("h1", "<p>first text</p>", version=5), "b": _msg("h1", "<p>other text</p>", version=5),
    }
    return "Version conflict"


def _undeletable_copy(_teams: TeamsSource, monkeypatch) -> str:
    monkeypatch.setattr("readers.snapshot_dir.shutil.rmtree", lambda *_a, **_kw: None)
    return "could not be deleted"


@pytest.mark.parametrize("problem", [_degraded_field, _version_conflict, _undeletable_copy])
def test_problem_that_loses_no_message_is_reported_but_not_partial(teams, monkeypatch, problem):
    expected = problem(teams, monkeypatch)
    out = teams.at(monkeypatch, T1, "messages", teams.hurt)
    assert len(out["failures"]) == 1 and expected in out["failures"][0]
    assert out["refresh"]["status"] == "ok"
    assert "stale_conversations" not in out["refresh"]
    assert out["refresh"]["current_up_to"] == _iso_local(T1)
    assert _ids(out) == {"h1"}


def test_line_undeletable_copy_is_reported_but_not_partial(line, monkeypatch):
    _undeletable_copy(None, monkeypatch)
    out = line.at(monkeypatch, T1, "conversations")
    assert len(out["failures"]) == 1 and "could not be deleted" in out["failures"][0]
    assert out["refresh"]["status"] == "ok"
    assert out["refresh"]["current_up_to"] == _iso_local(T1)


def test_teams_message_failure_without_a_conversation_fails_the_whole_refresh(teams, monkeypatch):
    teams.at(monkeypatch, T1, "conversations")
    teams.messages[""] = {"bad": "not-a-dict"}
    teams.damage()
    out = teams.at(monkeypatch, T2, "recent", "--since", "0")
    assert out["refresh"]["status"] == "failed"
    assert out["refresh"]["current_up_to"] == _iso_local(T1)
    assert "unidentifiable origin" in out["refresh"]["error"]
    assert "stale_conversations" not in out["refresh"]
    assert "g2" not in _ids(out)


def test_line_folder_counts_and_returns_a_stale_member(line, monkeypatch):
    line.at(monkeypatch, T1, "conversations")
    line.damage()
    out = line.at(monkeypatch, T2, "recent", "--since", "0", "--folder", "Mixed")
    assert out["refresh"]["status"] == "partial"
    assert out["folder"] == {"name": "Mixed", "conversations": 3, "in_archive": 2}
    assert {"g1", "g2", "h1"} <= _ids(out)


def test_weekly_backup_reports_a_partial_refresh_as_not_ok(teams, monkeypatch, tmp_path):
    from readers.backup import run_refresh

    teams.damage()
    partial = teams.at(monkeypatch, T1, "conversations")
    assert partial["refresh"]["status"] == "partial"
    payload = tmp_path / "refresh.json"
    payload.write_text(json.dumps(partial), encoding="utf-8")
    ok, detail = run_refresh(
        tmp_path / "unused.db",
        refresh_command=[sys.executable, "-c", f"print(open({str(payload)!r}, encoding='utf-8').read())"],
    )
    assert ok is False
    assert "failures" in detail
