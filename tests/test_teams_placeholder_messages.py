from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from readers.teams.snapshot import load_latest_replychain_records


def _make_record(key: tuple[str, object], value: object, seq: int | None) -> SimpleNamespace:
    # ccl_chromium_reader yields a None value only for a LevelDB deletion, which is never live.
    return SimpleNamespace(key=SimpleNamespace(value=key), value=value, ldb_seq_no=seq, is_live=value is not None)


def _load_records(records: list[SimpleNamespace], failures: list[str] | None = None) -> dict[object, object]:
    store = MagicMock()
    store.iterate_records.return_value = records
    target = MagicMock()
    target.__contains__.side_effect = lambda name: name == "replychains"
    target.get_object_store_by_name.return_value = store
    db = MagicMock()
    db.database_ids = [SimpleNamespace(name="https_teams.live.com_0:replychain-manager:")]
    db.__getitem__.return_value = target
    return load_latest_replychain_records(db, failures)


def test_loader_older_dict_then_newer_placeholder_evicts_key() -> None:
    failures: list[str] = []
    records = _load_records(
        [
            _make_record(("conv1", -1), {"messageMap": {"1": {"id": "1"}}}, seq=10),
            _make_record(("conv1", -1), None, seq=20),
        ],
        failures,
    )
    assert ("conv1", -1) not in records
    assert failures == []


def test_loader_newer_placeholder_then_older_dict_evicts_key() -> None:
    failures: list[str] = []
    records = _load_records(
        [
            _make_record(("conv1", -1), None, seq=20),
            _make_record(("conv1", -1), {"messageMap": {"1": {"id": "1"}}}, seq=10),
        ],
        failures,
    )
    assert ("conv1", -1) not in records
    assert failures == []


def test_loader_older_placeholder_then_newer_dict_keeps_dict() -> None:
    failures: list[str] = []
    newer_dict = {"messageMap": {"1": {"id": "1"}}}
    records = _load_records(
        [
            _make_record(("conv1", -1), None, seq=10),
            _make_record(("conv1", -1), newer_dict, seq=20),
        ],
        failures,
    )
    assert ("conv1", -1) in records
    assert records[("conv1", -1)].value == newer_dict
    assert failures == []


def test_loader_none_seq_does_not_crash_and_yields_to_sequenced_records() -> None:
    """When ldb_seq_no is None: does not crash, never overwrites a seen key, and is superseded by a sequenced record."""
    failures: list[str] = []
    dict_none = {"messageMap": {"1": {"id": "1"}}}
    dict_seq = {"messageMap": {"2": {"id": "2"}}}
    records = _load_records(
        [
            # None seq dict followed by sequenced placeholder -> placeholder wins
            _make_record(("conv_a", -1), dict_none, seq=None),
            _make_record(("conv_a", -1), None, seq=5),
            # Sequenced dict followed by None seq placeholder -> sequenced dict stays
            _make_record(("conv_b", -1), dict_seq, seq=5),
            _make_record(("conv_b", -1), None, seq=None),
            # None seq dict alone -> kept
            _make_record(("conv_c", "1"), dict_none, seq=None),
            # None seq placeholder followed by sequenced dict -> sequenced dict wins
            _make_record(("conv_d", -1), None, seq=None),
            _make_record(("conv_d", -1), dict_seq, seq=5),
        ],
        failures,
    )
    assert ("conv_a", -1) not in records
    assert records[("conv_b", -1)].value == dict_seq
    assert records[("conv_c", "1")].value == dict_none
    assert records[("conv_d", -1)].value == dict_seq
    assert failures == []


def test_normalize_replychains_skips_placeholder_id_minus_one_only() -> None:
    from readers.teams.snapshot import _normalize_replychains

    msg_map = {
        "k_int": {"id": -1, "content": "pending int", "originalArrivalTime": 1795500733000},
        "k_str": {"id": "-1", "content": "pending str", "originalArrivalTime": 1795500733100},
        "k_ws": {"id": " -1 ", "content": "pending ws", "originalArrivalTime": 1795500733200},
        "k_confirmed": {
            "id": "1795500734838",
            "content": "confirmed edited",
            "originalArrivalTime": 1795500734838,
            "skypeeditedid": "1795500734838",
        },
        "-1": {"id": "1795500735000", "content": "key is -1 but id is real", "originalArrivalTime": 1795500735000},
        "k_neg2": {"id": "-2", "content": "other negative id", "originalArrivalTime": 1795500736000},
        "k_abc": {"id": "abc", "content": "non-numeric id", "originalArrivalTime": 1795500737000},
    }
    records = {("19:conv@thread.v2", "root"): _make_record(("19:conv@thread.v2", "root"), {"messageMap": msg_map}, seq=100)}
    failures: list[str] = []
    messages = _normalize_replychains(records, failures)
    assert failures == []
    assert [m["id"] for m in messages] == ["1795500734838", "1795500735000", "-2", "abc"]


def _fake_ingest_snapshot(message_map: dict[str, dict[str, object]]) -> MagicMock:
    conv_id = "19:ingest_conv@thread.v2"
    conv_rec = _make_record(
        conv_id,
        {
            "id": conv_id,
            "threadProperties": {"topic": "Ingest Group"},
            "lastMessageTimeUtc": 1795500734838,
        },
        seq=10,
    )
    chain_rec = _make_record(
        conv_id,
        {"conversationId": conv_id, "messageMap": message_map},
        seq=11,
    )

    def _store_db(store_name: str, recs: list[SimpleNamespace]) -> MagicMock:
        store = MagicMock()
        store.iterate_records.return_value = recs
        db = MagicMock()
        db.get_object_store_by_name.return_value = store
        db.__contains__.side_effect = lambda name: name == store_name
        return db

    dbs = {
        "conversation-manager": _store_db("conversations", [conv_rec]),
        "replychain-manager": _store_db("replychains", [chain_rec]),
    }
    ids = []
    by_id = {}
    for marker, db in dbs.items():
        db_id = MagicMock()
        db_id.name = f"https_teams.live.com_0:{marker}:"
        ids.append(db_id)
        by_id[id(db_id)] = db

    fake = MagicMock()
    fake.database_ids = ids
    fake.__getitem__.side_effect = lambda db_id: by_id[id(db_id)]
    wrapped = MagicMock()
    wrapped.return_value.__enter__.return_value = fake
    return wrapped


def test_ingest_cache_ignores_int_and_str_placeholder_ids_in_both_tables(tmp_path: Path) -> None:
    import sqlite3

    from readers.archive import Archive
    from readers.teams.snapshot import ingest_cache

    conv_id = "19:ingest_conv@thread.v2"
    profile = tmp_path / "profile"
    (profile / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb").mkdir(parents=True)
    arc = Archive(db_path=tmp_path / "arc.db")

    msg_map = {
        "k_int": {
            "id": -1,
            "originalArrivalTime": 1795500733199,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "<p>pending copy</p>",
        },
        "k_str": {
            "id": "-1",
            "originalArrivalTime": 1795500733250,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "<p>pending copy str</p>",
        },
        "k_real": {
            "id": "1795500734838",
            "originalArrivalTime": 1795500734838,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "<p>confirmed copy</p>",
        },
    }
    with patch("readers.teams.snapshot.WrappedIndexDB", _fake_ingest_snapshot(msg_map)):
        outcome = ingest_cache(arc, profile)

    assert outcome.success
    assert outcome.failures == []
    with sqlite3.connect(arc.db_path) as conn:
        for table in ("messages", "cache_messages"):
            ids = [r[0] for r in conn.execute(f"SELECT id FROM {table} WHERE conversation_id = ?", (conv_id,)).fetchall()]
            assert ids == ["1795500734838"]


def test_ingest_cache_edited_deleted_or_quoted_confirmed_copy_never_ingests_minus_one(tmp_path: Path) -> None:
    import sqlite3

    from readers.archive import Archive
    from readers.teams.snapshot import ingest_cache

    conv_id = "19:ingest_conv@thread.v2"
    profile = tmp_path / "profile"
    (profile / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb").mkdir(parents=True)
    arc = Archive(db_path=tmp_path / "arc.db")

    msg_map = {
        "p_edited": {
            "id": -1,
            "originalArrivalTime": 1795500733000,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "<p>original unedited text</p>",
        },
        "c_edited": {
            "id": "1795500734000",
            "originalArrivalTime": 1795500734000,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": '<blockquote itemtype="http://schema.skype.com/Reply">quote</blockquote><p>edited text</p>',
            "properties": {"edittime": "1795500735000"},
        },
        "p_deleted": {
            "id": "-1",
            "originalArrivalTime": 1795500735000,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "<p>before delete</p>",
        },
        "c_deleted": {
            "id": "1795500736000",
            "originalArrivalTime": 1795500736000,
            "creator": "8:alice",
            "imDisplayName": "Alice",
            "messageType": "RichText/Html",
            "content": "",
            "properties": {"deletetime": "1795500737000"},
        },
    }
    with patch("readers.teams.snapshot.WrappedIndexDB", _fake_ingest_snapshot(msg_map)):
        outcome = ingest_cache(arc, profile)

    assert outcome.success
    assert outcome.failures == []
    with sqlite3.connect(arc.db_path) as conn:
        for table in ("messages", "cache_messages"):
            ids = sorted(
                r[0] for r in conn.execute(f"SELECT id FROM {table} WHERE conversation_id = ?", (conv_id,)).fetchall()
            )
            assert ids == ["1795500734000", "1795500736000"]
        flags = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT id, edited, deleted FROM messages WHERE conversation_id = ?", (conv_id,))
        }
    # The fixture must really exercise the edited and deleted states the issue names.
    assert flags["1795500734000"][0] == 1
    assert flags["1795500736000"][1] == 1
