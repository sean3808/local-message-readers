"""Turn an Archive into the layout before #63, for tests of the upgrade."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from readers.archive import _FACT_COLS

MESSAGE_TABLES = ("messages", "cache_messages")


def drop_fact_columns(archive: Path, tables: tuple[str, ...] = MESSAGE_TABLES) -> None:
    """Drop every fact column. With only some tables, the result is an Archive whose upgrade was interrupted."""
    with closing(sqlite3.connect(archive)) as conn, conn:
        for table in tables:
            for column in _FACT_COLS:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 2")
    with closing(sqlite3.connect(archive)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        for table in tables:
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            assert columns and not columns & {"mentions_me", "mentions_all", "quoted_is_self"}
