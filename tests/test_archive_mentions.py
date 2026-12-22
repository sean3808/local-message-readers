"""Archive storage of the mention facts: filling, keeping, conflicts and the upgrade of an older Archive (issue #66)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from archive_layout import drop_fact_columns
from conftest import settings_args

from readers.archive import _FACT_COLS, Archive, _known_fact, _known_fact_sql
from readers.backup import make_consistent_copy
from readers.teams.cli import main as teams_main


def _message(mentions_me: bool | None, mentions_all: bool | None, **extra: object) -> dict:
    return {
        "id": "m1",
        "conversation_id": "c1",
        "time": "2026-11-01T00:00:00+00:00",
        "timestamp": 1000.0,
        "version": 1000.0,
        "text": "Fictional text",
        "mentions_me": mentions_me,
        "mentions_all": mentions_all,
        **extra,
    }


def _stored(archive: Archive, conversation_id: str = "c1") -> dict:
    messages, _ = archive.query_messages("teams", conversation_id)
    assert len(messages) == 1
    return messages[0]


def _facts(message: dict) -> tuple[bool | None, bool | None]:
    return message["mentions_me"], message["mentions_all"]


@pytest.mark.parametrize("sources", [["cache", "cache"], ["cache", "export"], ["export", "cache"], ["cache", "export", "cache"]])
def test_reread_fills_unknown_and_never_forgets_known(tmp_path: Path, sources: list[str]) -> None:
    archive = Archive(tmp_path / "archive.db")
    for source in sources[:-1]:
        archive.ingest_messages("teams", [_message(None, True)], source=source)
    failures: list[str] = []
    stats: dict[str, int] = {}
    archive.ingest_messages("teams", [_message(False, None)], source=sources[-1], failures=failures, stats=stats)

    stored = _stored(archive)
    assert set(stored["sources"]) == set(sources)
    assert _facts(stored) == (False, True)
    assert failures == []
    assert "unorderable_conflicts" not in stats


def test_different_known_facts_are_not_a_conflict(tmp_path: Path) -> None:
    archive = Archive(tmp_path / "archive.db")
    failures: list[str] = []
    archive.ingest_messages("teams", [_message(False, False)], source="export", failures=failures)
    archive.ingest_messages("teams", [_message(True, True)], source="cache", failures=failures)
    # Another source does not replace what is known
    assert _facts(_stored(archive)) == (False, False)
    # The same holds for one message twice in one batch
    archive.ingest_messages(
        "teams",
        [_message(None, False, id="twice"), _message(True, True, id="twice")],
        source="cache",
        failures=failures,
    )
    assert _facts(archive.find_messages_by_id("teams", "twice")[0]) == (True, False)
    assert failures == []


def test_same_source_reread_corrects_a_known_fact(tmp_path: Path) -> None:
    archive = Archive(tmp_path / "archive.db")
    archive.ingest_messages("teams", [_message(False, False)], source="cache")
    archive.ingest_messages("teams", [_message(True, False)], source="cache")
    assert _facts(_stored(archive)) == (True, False)


def test_newer_version_brings_its_own_facts_and_older_one_changes_nothing(tmp_path: Path) -> None:
    archive = Archive(tmp_path / "archive.db")
    archive.ingest_messages("teams", [_message(False, False)], source="cache")
    archive.ingest_messages("teams", [_message(None, None, version=2000.0, text="Edited", edited=True)], source="export")
    edited = _stored(archive)
    assert (edited["text"], edited["edited"]) == ("Edited", True)
    # "No mention" was known for the old text only
    assert _facts(edited) == (None, None)

    archive.ingest_messages("teams", [_message(True, True)], source="cache")
    assert _facts(_stored(archive)) == (None, None)


@pytest.mark.parametrize("source_of_old", ["cache", "export"])
def test_merging_conversations_fills_unknown_facts_without_a_conflict(tmp_path: Path, source_of_old: str) -> None:
    archive = Archive(tmp_path / "archive.db")
    archive.ingest_messages("teams", [_message(True, None, conversation_id="old")], source=source_of_old)
    archive.ingest_messages("teams", [_message(None, False, conversation_id="new")], source="cache")
    failures: list[str] = []
    archive.merge_conversation_into("teams", "old", "new", failures=failures)
    assert _facts(_stored(archive, "new")) == (True, False)
    assert failures == []


def test_old_archive_is_refused_read_only_until_a_normal_command_upgrades_it(tmp_path: Path, capsys) -> None:
    path = tmp_path / "archive.db"
    Archive(path).ingest_messages("teams", [_message(True, True)], source="cache")
    drop_fact_columns(path)

    def run(*args: str) -> tuple[int, dict]:
        code = teams_main([*settings_args(tmp_path, archive_path=path), *args])
        return code, json.loads(capsys.readouterr().out)

    read_only_commands = [
        ["--no-refresh", "download", "m1", "--to", str(tmp_path)],
        ["reconcile", str(tmp_path / "missing-export.json")],
        ["repair-fffd"],
        ["migrate-system-text"],
        ["clean-placeholder-messages"],
    ]
    for command in read_only_commands:
        code, out = run(*command)
        assert code == 1
        assert "user_version=2" in out["error"], command
    with pytest.raises(RuntimeError, match="user_version=2"):
        Archive.open_existing_for_write(path)

    # A backup taken before the upgrade copies the old layout as it is
    copy = tmp_path / "copy" / "archive.db"
    make_consistent_copy(path, copy)

    code, out = run("--no-refresh", "messages", "c1")
    assert code == 0
    assert (out["messages"][0]["text"], *_facts(out["messages"][0])) == ("Fictional text", None, None)
    code, out = run("migrate-system-text")
    assert code == 0, out
    assert _stored(Archive.open_read_only(path))["text"] == "Fictional text"
    # The backup copy is restored by opening it
    assert _stored(Archive(copy))["text"] == "Fictional text"


QUOTE = json.dumps({"author": "Alice Example", "time": "2026-11-01T00:00:00+00:00", "text": "Fictional words"})
SAME_QUOTE = json.dumps({"author": "Alice Example", "time": "2026-11-01T00:00:00+00:00", "text": "Fictional  words"})
OTHER_AUTHOR = json.dumps({"author": "Bob Example", "time": "2026-11-01T00:00:00+00:00", "text": "Fictional words"})
OTHER_TIME = json.dumps({"author": "Alice Example", "time": "2026-11-02T00:00:00+00:00", "text": "Fictional words"})


@pytest.mark.parametrize(
    ("column", "row", "other", "expected"),
    [
        *(
            case
            for column in ("mentions_me", "mentions_all")
            for case in (
                (column, (None, None), (1, None), 1),
                (column, (None, QUOTE), (0, OTHER_AUTHOR), 0),
                (column, (0, None), (1, None), 0),
                (column, (1, None), (None, None), 1),
                (column, (None, None), (None, None), None),
            )
        ),
        ("quoted_is_self", (None, QUOTE), (1, QUOTE), 1),
        ("quoted_is_self", (None, QUOTE), (0, SAME_QUOTE), 0),
        ("quoted_is_self", (None, QUOTE), (1, OTHER_AUTHOR), None),
        ("quoted_is_self", (None, QUOTE), (1, OTHER_TIME), None),
        ("quoted_is_self", (None, None), (1, QUOTE), None),
        ("quoted_is_self", (None, QUOTE), (None, None), None),
        ("quoted_is_self", (0, QUOTE), (1, QUOTE), 0),
        ("quoted_is_self", (1, QUOTE), (0, OTHER_AUTHOR), 1),
    ],
)
def test_the_merge_rule_for_facts_is_the_same_in_sql_and_in_python(column, row, other, expected) -> None:
    """Ingest applies it in SQL, merging two conversations in Python."""
    assert column in _FACT_COLS
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        for table, values in (("a", row), ("b", other)):
            conn.execute(f"CREATE TABLE {table} ({column} INTEGER, quoted TEXT)")
            conn.execute(f"INSERT INTO {table} VALUES (?, ?)", values)
        in_sql = conn.execute(f"SELECT {_known_fact_sql(column, 'a', 'b')} FROM a, b").fetchone()[0]
        a, b = (conn.execute(f"SELECT * FROM {table}").fetchone() for table in ("a", "b"))
        assert (in_sql, _known_fact(column, a, b)) == (expected, expected)
