"""A refresh decodes only the conversations whose records changed, and leaves what a full one would (#107)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from teams_leveldb import TeamsCache

from readers.archive import Archive
from readers.teams import snapshot, unchanged
from readers.teams.snapshot import ingest_cache

A, B = "19:a@thread.v2", "19:b@thread.v2"
T0 = 1794268800000
CLOCK_COLUMNS = {"version", "last_seen", "last_seen_in_cache", "last_complete_read", "first_seen"}


def _msg(mid: str, minute: int, text: str, **extra: object) -> dict:
    ms = T0 + minute * 60_000
    return {"id": mid, "originalArrivalTime": ms, "creator": "8:alice", "imDisplayName": "Alice",
            "messageType": "RichText/Html", "content": f"<p>{text}</p>", "version": ms, **extra}


@pytest.fixture
def cache(tmp_path: Path) -> TeamsCache:
    cache = TeamsCache(tmp_path / "profile")
    # Teams lists a later time than that of the last message it still holds
    cache.conversation(A, "Group A", T0 + 600_000)
    cache.conversation(B, "Group B", T0 + 600_000)
    cache.chain(A, "1", {"a1": _msg("a1", 1, "first")})
    cache.chain(A, "2", {"a2": _msg("a2", 2, "second")})
    cache.chain(B, "1", {"b1": _msg("b1", 1, "hello", creator="8:me", isSentByCurrentUser=True)})
    return cache


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    return Archive(tmp_path / "archive.db")


@pytest.fixture
def decoded(monkeypatch) -> set[str]:
    """The conversations whose messages were decoded; clear it between two refreshes."""
    seen: set[str] = set()
    real = snapshot.normalize_teams_message

    def spy(message, conversation_id, *args, **kwargs):
        seen.add(conversation_id)
        return real(message, conversation_id, *args, **kwargs)

    monkeypatch.setattr(snapshot, "normalize_teams_message", spy)
    return seen


def _refresh(archive: Archive, cache: TeamsCache, decoded: set[str]) -> set[str]:
    decoded.clear()
    outcome = ingest_cache(archive, cache.profile)
    assert outcome.success and outcome.failures == [], outcome
    return set(decoded)


def _tables(archive: Archive) -> dict[str, list]:
    result = {}
    with closing(sqlite3.connect(archive.db_path)) as conn:
        for table in ("conversations", "messages", "cache_messages"):
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            kept = [c for c in columns if table != "conversations" and c == "version" or c not in CLOCK_COLUMNS]
            result[table] = sorted(conn.execute(f"SELECT {', '.join(kept)} FROM {table}"), key=repr)
    return result


def _message(archive: Archive, cid: str, mid: str) -> dict:
    return next(m for m in archive.query_messages("teams", cid)[0] if m["id"] == mid)


def test_second_refresh_decodes_nothing_and_changes_nothing(archive, cache, decoded) -> None:
    assert _refresh(archive, cache, decoded) == {A, B}
    before = _tables(archive)
    assert len(before["messages"]) == 3
    assert _refresh(archive, cache, decoded) == set()
    assert _tables(archive) == before


def test_skipped_conversations_count_as_read(archive, cache, decoded, monkeypatch) -> None:
    _refresh(archive, cache, decoded)
    monkeypatch.setattr(snapshot, "sync_time_now", lambda: "2026-12-01T09:00:00+08:00")
    _refresh(archive, cache, decoded)
    assert archive.get_data_current_up_to("teams") == "2026-12-01T09:00:00+08:00"
    assert {c["last_synced_at"] for c in archive.describe_stale_conversations("teams", {A, B})} == {
        "2026-12-01T09:00:00+08:00"}


def test_new_edited_and_deleted_messages_are_picked_up_like_in_a_full_refresh(
    archive, cache, decoded, tmp_path
) -> None:
    _refresh(archive, cache, decoded)
    edited, deleted = str(T0 + 300_000), str(T0 + 360_000)
    cache.chain(A, "1", {"a1": _msg("a1", 5, "first, edited", properties={"edittime": edited})})
    cache.chain(A, "2", {"a2": _msg("a2", 6, "", properties={"deletetime": deleted})})
    cache.chain(A, "3", {"a3": _msg("a3", 7, "third")})
    assert _refresh(archive, cache, decoded) == {A}

    assert _message(archive, A, "a1")["edited"] is True and "edited" in _message(archive, A, "a1")["text"]
    assert _message(archive, A, "a2")["deleted"] is True
    assert _message(archive, A, "a3")["text"] == "third"
    full = Archive(tmp_path / "full.db")
    _refresh(full, cache, decoded)
    assert _tables(archive) == _tables(full)


def test_chain_deleted_from_the_cache_keeps_its_messages(archive, cache, decoded) -> None:
    _refresh(archive, cache, decoded)
    cache.delete_chain(A, "1")
    assert _refresh(archive, cache, decoded) == {A}
    assert _message(archive, A, "a1")["text"] == "first"


def test_identity_found_in_a_skipped_conversation_still_applies(archive, cache, decoded) -> None:
    _refresh(archive, cache, decoded)
    cache.chain(A, "3", {"a3": _msg("a3", 7, "mine", creator="8:me")})
    assert _refresh(archive, cache, decoded) == {A}
    assert _message(archive, A, "a3")["is_self"] is True


def test_another_identity_decodes_everything_again(archive, cache, decoded) -> None:
    _refresh(archive, cache, decoded)
    cache.chain(A, "1", {"a1": _msg("a1", 1, "first", creator="8:other", isSentByCurrentUser=True)})
    assert _refresh(archive, cache, decoded) == {A, B}
    assert _refresh(archive, cache, decoded) == set()


def test_stored_identity_is_the_one_the_messages_were_judged_by(archive, cache, decoded) -> None:
    """With two identities in the cache, a full read uses the first one it meets, here that of B."""
    cache.chain(A, "1", {"a1": _msg("a1", 1, "first")})
    _refresh(archive, cache, decoded)
    cache.chain(A, "4", {"a4": _msg("a4", 4, "other account", creator="8:other", isSentByCurrentUser=True)})
    _refresh(archive, cache, decoded)
    assert _message(archive, B, "b1")["is_self"] is True
    cache.chain("19:c@thread.v2", "1", {"c1": _msg("c1", 8, "mine", creator="8:me")})
    _refresh(archive, cache, decoded)
    assert _message(archive, "19:c@thread.v2", "c1")["is_self"] is True


def test_problem_is_reported_again_by_every_refresh(archive, cache) -> None:
    cache.undecodable_chain(A, "9")
    outcomes = [ingest_cache(archive, cache.profile) for _ in range(2)]
    assert [(o.success, len(o.failures), o.stale_conversations) for o in outcomes] == [(True, 1, {A})] * 2


def test_problem_in_one_conversation_leaves_the_others_skipped(archive, cache, decoded) -> None:
    _refresh(archive, cache, decoded)
    cache.undecodable_chain(A, "9")
    decoded.clear()
    outcome = ingest_cache(archive, cache.profile)
    assert outcome.stale_conversations == {A}
    assert decoded == {A}


@pytest.mark.parametrize("change", [
    lambda a: a.ingest_messages("teams", [{"conversation_id": A, "id": "x", "text": "imported"}], source="export"),
    lambda a: a.merge_conversation_into("teams", B, A),
], ids=["import", "merge"])
def test_import_or_merge_decodes_everything_again(archive, cache, decoded, change) -> None:
    _refresh(archive, cache, decoded)
    change(archive)
    assert _refresh(archive, cache, decoded) == {A, B}


def test_import_during_a_refresh_decodes_everything_again(archive, cache, decoded, monkeypatch) -> None:
    _refresh(archive, cache, decoded)
    real = Archive.recompute_last_messages

    def import_then_go_on(self, *args):
        self.ingest_messages("teams", [{"conversation_id": A, "id": "x", "text": "imported"}], source="export")
        real(self, *args)

    with monkeypatch.context() as m:
        m.setattr(Archive, "recompute_last_messages", import_then_go_on)
        _refresh(archive, cache, decoded)
    assert _refresh(archive, cache, decoded) == {A, B}


def test_another_reader_version_or_setting_decodes_everything_again(archive, cache, decoded, monkeypatch) -> None:
    _refresh(archive, cache, decoded)
    monkeypatch.setattr(unchanged, "_reading_context", lambda: b"another")
    assert _refresh(archive, cache, decoded) == {A, B}


def test_reading_context_follows_the_identity_setting_and_the_time_zone(use_settings, monkeypatch) -> None:
    contexts = [unchanged._reading_context()]
    use_settings(teams_self_id="8:someone")
    contexts.append(unchanged._reading_context())
    monkeypatch.setattr(unchanged.time, "timezone", 12345)
    contexts.append(unchanged._reading_context())
    assert len(set(contexts)) == 3


def test_conversation_with_a_value_in_a_separate_file_has_no_digest(cache) -> None:
    cache.external_chain(A, "9")
    leveldb = cache.profile / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb"
    with snapshot.WrappedIndexDB(leveldb) as db:
        store = snapshot._open_store(db, "replychain-manager", "replychains")
        assert set(unchanged.ReplychainRecords(store).digests()) == {B}
