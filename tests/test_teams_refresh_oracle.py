"""Golden master of one Teams cache refresh: every table of the Archive after `ingest_cache` (#11).

The expected values were recorded by running the code from before the shared IndexedDB open, so a change
that only rearranges how the snapshot is read must leave them as they are. All data is fictional; a fake
replaces WrappedIndexDB and only a temporary Archive and profile directory are used.

Only observation times are left out, because they are the clock at the moment of the run. A value in one
of `OBSERVATION_COLUMNS` is replaced by `<now>` when it falls within the run; an older value is compared as is.

- conversations.version: a cache refresh uses its own observation time (ms) as the version of a conversation.
- conversations.last_seen, last_seen_in_cache, last_complete_read: when the refresh saw or read the conversation.
- messages.first_seen, messages.last_seen, cache_messages.last_seen: when the refresh saw the message.
- sync_state.last_sync_time: when the refresh started (not moved here, since one conversation stays stale).

Message times are written with this machine's offset, so they are compared as the same instant in UTC.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from readers.archive import Archive
from readers.teams.snapshot import ingest_cache

GROUP = "19:group@thread.v2"
PAIR = "19:pair@unq.gbl.spaces"
TAINTED = "19:tainted@thread.v2"
TRIMMED = "19:trimmed@thread.v2"
GONE = "19:gone@thread.v2"

T0 = 1794268800000  # message times, in ms
SEEDED = "2026-01-01T00:00:00+00:00"

OBSERVATION_COLUMNS = {
    "conversations": {"version", "last_seen", "last_seen_in_cache", "last_complete_read"},
    "messages": {"first_seen", "last_seen"},
    "cache_messages": {"last_seen"},
    "sync_state": {"last_sync_time"},
}


def _msg(mid: object, minute: int, content: str, **extra: object) -> dict:
    return {
        "id": mid,
        "originalArrivalTime": T0 + minute * 60_000,
        "creator": "8:alice",
        "imDisplayName": "Alice",
        "messageType": "RichText/Html",
        "content": content,
        "version": T0 + minute * 60_000,
        **extra,
    }


def _record(key: object, seq: int, value: object, *, is_live: bool = True) -> SimpleNamespace:
    return SimpleNamespace(key=SimpleNamespace(value=key), ldb_seq_no=seq, value=value, is_live=is_live)


def _chain(cid: str, seq: int, message_map: dict, name: str = "chain") -> SimpleNamespace:
    return _record((cid, name), seq, {"conversationId": cid, "messageMap": message_map})


def _conversation(cid: str, seq: int, minute: int, **extra: object) -> SimpleNamespace:
    return _record(cid, seq, {"id": cid, "lastMessageTimeUtc": T0 + minute * 60_000, **extra})


CONVERSATIONS = [
    _conversation(GROUP, 1, 4, threadProperties={"topic": "Old Topic"}),
    _conversation(GROUP, 2, 6, threadProperties={"topic": "Project Group"}),
    _conversation(PAIR, 3, 7, members=[{"mri": "8:alice"}, {"mri": "8:me"}]),
    _conversation(TAINTED, 4, 8, threadProperties={"topic": "Tainted Group"}),
    _conversation(TRIMMED, 5, 9, threadProperties={"topic": "Trimmed Group"}),
]

CHAINS = [
    _chain(GROUP, 10, {"old": _msg("g-old-read", 0, "<p>superseded reading of the chain</p>")}),
    _chain(GROUP, 11, {
        "simple": _msg("g-simple", 1, "<p>simple text</p>"),
        "edited": _msg("g-edited", 2, "<p>edited text</p>", properties={"edittime": str(T0 + 150_000)}),
        "deleted": _msg("g-deleted", 3, "", properties={"deletetime": str(T0 + 210_000)}),
        "degraded": _msg("g-degraded", 4, "<p>degraded files</p>", properties={"files": "{bad"}),
        "pending": _msg("-1", 5, "<p>pending copy</p>"),
        "mine": _msg("g-mine", 6, "<p>my own words</p>", creator="8:me", imDisplayName="Me",
                     isSentByCurrentUser=True),
    }),
    _chain(PAIR, 12, {"hello": _msg("p-hello", 7, "<p>hello <a href=\"https://example.com/x\">link</a></p>")}),
    _chain(TAINTED, 13, {"new": _msg("t-new", 8, "<p>readable chain of a damaged conversation</p>")}),
    _chain(TRIMMED, 14, {"gone": _msg("x-gone", 9, "<p>deleted from the cache</p>")}, name="trimmed"),
    _chain(TRIMMED, 15, {"kept": _msg("x-kept", 9, "<p>kept chain</p>")}),
    _record((TRIMMED, "trimmed"), 20, None, is_live=False),
]


class _Store:
    def __init__(self, db: _FakeIndexDb, records: list, undecodable_keys: list):
        self.db, self.records, self.undecodable_keys = db, records, undecodable_keys

    def iterate_records(self, bad_deserializer_data_handler):
        assert not self.db.closed, "a store was read after its database was closed"
        for key in self.undecodable_keys:
            bad_deserializer_data_handler(SimpleNamespace(value=key), b"")
        yield from self.records


class _Database(dict):
    def get_object_store_by_name(self, name: str) -> _Store:
        return self[name]


class _FakeIndexDb:
    def __init__(self, *_args: object):
        self.closed = False
        self.databases = {
            "conversation-manager": _Database(conversations=_Store(self, CONVERSATIONS, [])),
            "replychain-manager": _Database(replychains=_Store(self, CHAINS, [(TAINTED, "broken")])),
        }
        self.database_ids = [SimpleNamespace(name=f"https_teams.live.com_0:{m}:") for m in self.databases]

    def __getitem__(self, db_id: SimpleNamespace) -> _Database:
        return self.databases[db_id.name.split(":")[1]]

    def __enter__(self) -> _FakeIndexDb:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True


def _seed(archive: Archive) -> None:
    def row(cid: str, mid: str, minute: int, text: str) -> dict:
        ms = T0 + minute * 60_000
        return {
            "conversation_id": cid, "id": mid, "time": f"seeded-{minute}", "timestamp": ms / 1000,
            "sender_id": "8:alice", "sender": "Alice", "type": "text", "text": text, "version": ms - 1,
        }

    archive.ingest_conversations("teams", [
        {"id": GROUP, "name": "Seeded Group", "is_group": True, "unread": True, "version": 1},
        {"id": GONE, "name": "Rolled Out Group", "is_group": True, "unread": True, "version": 1},
        {"id": TAINTED, "name": "Seeded Tainted", "is_group": True, "unread": True, "version": 1},
    ], source="cache")
    archive.ingest_messages("teams", [
        row(GROUP, "g-simple", 1, "older text"),
        row(GROUP, "g-deleted", 3, "text before the deletion"),
        row(GONE, "n-only", 2, "only in the archive"),
        row(TAINTED, "t-old", 1, "archived before the damage"),
        row(TRIMMED, "x-gone", 9, "archived before the cache trimmed it"),
    ], source="cache")
    archive.ingest_messages("teams", [row(GROUP, "g-edited", 2, "exported text")], source="export")
    with closing(sqlite3.connect(archive.db_path)) as conn:
        for table, columns in OBSERVATION_COLUMNS.items():
            for column in columns - {"version"}:
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} IS NOT NULL", (SEEDED,))
        conn.commit()


def _is_from_run(value: object, started: float, ended: float) -> bool:
    if isinstance(value, float):
        return started * 1000 <= value <= ended * 1000
    if not isinstance(value, str):
        return False
    return int(started) <= datetime.fromisoformat(value).timestamp() <= ended


def _in_utc(column: str, value: object) -> object:
    """A time written with this machine's offset, as the same instant in UTC. Seeded text is left as is."""
    if column not in ("time", "last_message_time") or str(value).startswith("seeded-"):
        return value
    moment = datetime.fromisoformat(str(value))
    assert value == moment.astimezone().isoformat(timespec="seconds"), "not written in local time"
    return moment.astimezone(UTC).isoformat()


def _dump(path: Path, started: float, ended: float) -> dict[str, list[dict]]:
    tables = {}
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        for name in names:
            observed = OBSERVATION_COLUMNS.get(name, set())
            rows = [
                {
                    k: "<now>" if k in observed and _is_from_run(v, started, ended) else _in_utc(k, v)
                    for k, v in dict(r).items() if v is not None
                }
                for r in conn.execute(f"SELECT * FROM {name}")
            ]
            tables[name] = sorted(rows, key=repr)
    return tables


def test_refresh_leaves_every_table_as_recorded(tmp_path: Path) -> None:
    archive = Archive(db_path=tmp_path / "arc.db")
    _seed(archive)
    profile = tmp_path / "profile"
    (profile / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb").mkdir(parents=True)

    started = time.time()
    with patch("readers.teams.snapshot.WrappedIndexDB", _FakeIndexDb):
        outcome = ingest_cache(archive, profile)
    ended = time.time()

    assert outcome.success, outcome
    assert outcome.failures == EXPECTED_FAILURES
    assert outcome.stale_conversations == {TAINTED}
    tables = _dump(archive.db_path, started, ended)
    # This refresh had failures, so it must not store what a later one may skip (#107)
    assert [row["digests"] for row in tables.pop("cache_read_state")] == ["{}"]
    assert tables == EXPECTED_TABLES


EXPECTED_FAILURES = ["Could not parse record: store='replychains', key='('19:tainted@thread.v2', 'broken')': deserialization "
 'failed',
 "Record field could not be parsed (rest of the content kept): store='replychains', "
 "key='19:group@thread.v2', id='degraded', seq=11: field files"]
EXPECTED_TABLES = {'cache_messages': [{'channel': 'teams',
                     'conversation_id': '19:gone@thread.v2',
                     'id': 'n-only',
                     'time': 'seeded-2',
                     'timestamp': 1794268920.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'only in the archive',
                     'version': 1794268919999.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'last_seen': '2026-01-01T00:00:00+00:00'},
                    {'channel': 'teams',
                     'conversation_id': '19:group@thread.v2',
                     'id': 'g-degraded',
                     'time': '2026-11-10T00:04:00+00:00',
                     'timestamp': 1794269040.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'degraded files',
                     'version': 1794269040000.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:group@thread.v2',
                     'id': 'g-deleted',
                     'time': '2026-11-10T00:03:00+00:00',
                     'timestamp': 1794268980.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': '',
                     'version': 1794268980000.0,
                     'deleted': 1,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:group@thread.v2',
                     'id': 'g-edited',
                     'time': '2026-11-10T00:02:00+00:00',
                     'timestamp': 1794268920.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'edited text',
                     'version': 1794268920000.0,
                     'deleted': 0,
                     'edited': 1,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:group@thread.v2',
                     'id': 'g-mine',
                     'time': '2026-11-10T00:06:00+00:00',
                     'timestamp': 1794269160.0,
                     'sender_id': '8:me',
                     'sender': 'Me',
                     'is_self': 1,
                     'type': 'text',
                     'text': 'my own words',
                     'version': 1794269160000.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:group@thread.v2',
                     'id': 'g-simple',
                     'time': '2026-11-10T00:01:00+00:00',
                     'timestamp': 1794268860.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'simple text',
                     'version': 1794268860000.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:pair@unq.gbl.spaces',
                     'id': 'p-hello',
                     'time': '2026-11-10T00:07:00+00:00',
                     'timestamp': 1794269220.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'hello [link](https://example.com/x)',
                     'version': 1794269220000.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'},
                    {'channel': 'teams',
                     'conversation_id': '19:tainted@thread.v2',
                     'id': 't-old',
                     'time': 'seeded-1',
                     'timestamp': 1794268860.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'archived before the damage',
                     'version': 1794268859999.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'last_seen': '2026-01-01T00:00:00+00:00'},
                    {'channel': 'teams',
                     'conversation_id': '19:trimmed@thread.v2',
                     'id': 'x-gone',
                     'time': 'seeded-9',
                     'timestamp': 1794269340.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'archived before the cache trimmed it',
                     'version': 1794269339999.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'last_seen': '2026-01-01T00:00:00+00:00'},
                    {'channel': 'teams',
                     'conversation_id': '19:trimmed@thread.v2',
                     'id': 'x-kept',
                     'time': '2026-11-10T00:09:00+00:00',
                     'timestamp': 1794269340.0,
                     'sender_id': '8:alice',
                     'sender': 'Alice',
                     'is_self': 0,
                     'type': 'text',
                     'text': 'kept chain',
                     'version': 1794269340000.0,
                     'deleted': 0,
                     'edited': 0,
                     'files': '[]',
                     'attachments': '[]',
                     'mentions_me': 0,
                     'mentions_all': 0,
                     'last_seen': '<now>'}],
 'channel_folder_state': [],
 'channel_folders': [],
 'conversation_aliases': [],
 'conversations': [{'channel': 'teams',
                    'id': '19:gone@thread.v2',
                    'name': 'Rolled Out Group',
                    'is_group': 1,
                    'last_message_time': 'seeded-2',
                    'last_message_timestamp': 1794268920.0,
                    'version': 1.0,
                    'last_seen': '2026-01-01T00:00:00+00:00',
                    'sources': '["cache"]',
                    'is_official': 0,
                    'last_seen_in_cache': '2026-01-01T00:00:00+00:00'},
                   {'channel': 'teams',
                    'id': '19:group@thread.v2',
                    'name': 'Project Group',
                    'is_group': 1,
                    'unread': 1,
                    'last_message_time': '2026-11-10T00:06:00+00:00',
                    'last_message_timestamp': 1794269160.0,
                    'version': '<now>',
                    'last_seen': '<now>',
                    'sources': '["cache"]',
                    'is_official': 0,
                    'last_seen_in_cache': '<now>',
                    'last_complete_read': '<now>'},
                   {'channel': 'teams',
                    'id': '19:pair@unq.gbl.spaces',
                    'name': '19:pair@unq.gbl.spaces',
                    'is_group': 0,
                    'unread': 1,
                    'last_message_time': '2026-11-10T00:07:00+00:00',
                    'last_message_timestamp': 1794269220.0,
                    'version': '<now>',
                    'last_seen': '<now>',
                    'sources': '["cache"]',
                    'is_official': 0,
                    'last_seen_in_cache': '<now>',
                    'last_complete_read': '<now>'},
                   {'channel': 'teams',
                    'id': '19:tainted@thread.v2',
                    'name': 'Tainted Group',
                    'is_group': 1,
                    'unread': 1,
                    'last_message_time': '2026-11-10T00:08:00+00:00',
                    'last_message_timestamp': 1794269280.0,
                    'version': '<now>',
                    'last_seen': '<now>',
                    'sources': '["cache"]',
                    'is_official': 0,
                    'last_seen_in_cache': '<now>'},
                   {'channel': 'teams',
                    'id': '19:trimmed@thread.v2',
                    'name': 'Trimmed Group',
                    'is_group': 1,
                    'unread': 1,
                    'last_message_time': '2026-11-10T00:09:00+00:00',
                    'last_message_timestamp': 1794269340.0,
                    'version': '<now>',
                    'last_seen': '<now>',
                    'sources': '["cache"]',
                    'is_official': 0,
                    'last_seen_in_cache': '<now>',
                    'last_complete_read': '<now>'}],
 'messages': [{'channel': 'teams',
               'conversation_id': '19:gone@thread.v2',
               'id': 'n-only',
               'time': 'seeded-2',
               'timestamp': 1794268920.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'only in the archive',
               'version': 1794268919999.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'sources': '["cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '2026-01-01T00:00:00+00:00'},
              {'channel': 'teams',
               'conversation_id': '19:group@thread.v2',
               'id': 'g-degraded',
               'time': '2026-11-10T00:04:00+00:00',
               'timestamp': 1794269040.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'degraded files',
               'version': 1794269040000.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '<now>',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:group@thread.v2',
               'id': 'g-deleted',
               'time': '2026-11-10T00:03:00+00:00',
               'timestamp': 1794268980.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': '',
               'version': 1794268980000.0,
               'deleted': 1,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:group@thread.v2',
               'id': 'g-edited',
               'time': '2026-11-10T00:02:00+00:00',
               'timestamp': 1794268920.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'edited text',
               'version': 1794268920000.0,
               'deleted': 0,
               'edited': 1,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["export","cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:group@thread.v2',
               'id': 'g-mine',
               'time': '2026-11-10T00:06:00+00:00',
               'timestamp': 1794269160.0,
               'sender_id': '8:me',
               'sender': 'Me',
               'is_self': 1,
               'type': 'text',
               'text': 'my own words',
               'version': 1794269160000.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '<now>',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:group@thread.v2',
               'id': 'g-simple',
               'time': '2026-11-10T00:01:00+00:00',
               'timestamp': 1794268860.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'simple text',
               'version': 1794268860000.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:pair@unq.gbl.spaces',
               'id': 'p-hello',
               'time': '2026-11-10T00:07:00+00:00',
               'timestamp': 1794269220.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'hello [link](https://example.com/x)',
               'version': 1794269220000.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '<now>',
               'last_seen': '<now>'},
              {'channel': 'teams',
               'conversation_id': '19:tainted@thread.v2',
               'id': 't-old',
               'time': 'seeded-1',
               'timestamp': 1794268860.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'archived before the damage',
               'version': 1794268859999.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'sources': '["cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '2026-01-01T00:00:00+00:00'},
              {'channel': 'teams',
               'conversation_id': '19:trimmed@thread.v2',
               'id': 'x-gone',
               'time': 'seeded-9',
               'timestamp': 1794269340.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'archived before the cache trimmed it',
               'version': 1794269339999.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'sources': '["cache"]',
               'first_seen': '2026-01-01T00:00:00+00:00',
               'last_seen': '2026-01-01T00:00:00+00:00'},
              {'channel': 'teams',
               'conversation_id': '19:trimmed@thread.v2',
               'id': 'x-kept',
               'time': '2026-11-10T00:09:00+00:00',
               'timestamp': 1794269340.0,
               'sender_id': '8:alice',
               'sender': 'Alice',
               'is_self': 0,
               'type': 'text',
               'text': 'kept chain',
               'version': 1794269340000.0,
               'deleted': 0,
               'edited': 0,
               'files': '[]',
               'attachments': '[]',
               'mentions_me': 0,
               'mentions_all': 0,
               'sources': '["cache"]',
               'first_seen': '<now>',
               'last_seen': '<now>'}],
 'refresh_token': [],
 'sync_state': []}
