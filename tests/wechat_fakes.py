"""Shared fake WeChatStore adapter for in-process WeChat tests."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def create_msg_table(conn: sqlite3.Connection, table: str) -> None:
    """Create a message table with the columns of a real one that the reader uses."""
    conn.execute(f"""
        CREATE TABLE {table} (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            real_sender_id INTEGER,
            create_time INTEGER,
            source TEXT,
            message_content BLOB,
            WCDB_CT_message_content INTEGER,
            WCDB_CT_source INTEGER,
            packed_info_data BLOB
        )
    """)
    conn.execute(f"CREATE INDEX {table}_SERVERID ON {table} (server_id)")


def insert_message(
    conn: sqlite3.Connection,
    table: str,
    local_id: int,
    local_type: int,
    ts: int,
    real_sender_id: int,
    content: str | bytes,
    ct: int = 0,
    *,
    server_id: int | None = None,
    source: str | bytes = "",
    source_ct: int = 0,
    packed_info: bytes | None = None,
) -> None:
    """Insert one message; without a server_id it gets one no quote refers to."""
    conn.execute(
        f"INSERT INTO {table} (local_id, server_id, local_type, real_sender_id, create_time, source, "
        "message_content, WCDB_CT_message_content, WCDB_CT_source, packed_info_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (local_id, 1000 + local_id if server_id is None else server_id, local_type, real_sender_id, ts,
         source, content, ct, source_ct, packed_info),
    )


class FakeWeChatStore:
    """In-memory / tmp_path-backed WeChatStore test adapter without global monkeypatching."""

    def __init__(
        self,
        *,
        db_dir: str | Path,
        names: dict[str, str],
        contexts: list[dict[str, Any]],
        session_db: str | Path | None = None,
        hardlink_db: str | Path | None = None,
        self_id: str = "wxid_self",
        msg_db_keys: list[str] | None = None,
        key_to_path: dict[str, str | None] | None = None,
        stat_fn: Callable[[str], os.stat_result] = os.stat,
        hardlink_error: Exception | None = None,
    ) -> None:
        self._db_dir = str(db_dir)
        self._names = dict(names)
        self._contexts = list(contexts)
        self._session_db = str(session_db) if session_db is not None else None
        self._hardlink_db = str(hardlink_db) if hardlink_db is not None else None
        self._self_id = self_id
        self._msg_db_keys = list(msg_db_keys) if msg_db_keys is not None else []
        self._key_to_path = dict(key_to_path) if key_to_path is not None else {}
        self._stat_fn = stat_fn
        self._hardlink_error = hardlink_error

    @property
    def db_dir(self) -> str:
        return self._db_dir

    def session_db_path(self) -> str | None:
        return self._session_db

    def hardlink_db_path(self) -> str | None:
        if self._hardlink_error is not None:
            return None
        return self._hardlink_db

    def contact_names(self) -> dict[str, str]:
        return dict(self._names)

    def self_username(self) -> str:
        return self._self_id

    def display_name(self, user_id: str, names: dict[str, str]) -> str:
        return names.get(user_id, user_id)

    def resolve_table_contexts(self, conversation: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
        matches = [
            c
            for c in self._contexts
            if c["username"] == conversation or c["display_name"] == conversation
        ]
        if not matches:
            raise ValueError(f"conversation not found: {conversation}")
        return matches[0], matches, []

    def all_table_contexts(self, *, exclude_official: Callable[[str], bool]) -> tuple[list[dict[str, Any]], list[str]]:
        return [c for c in self._contexts if c["username"] and not exclude_official(c["username"])], []

    def open_message_shards(self) -> tuple[list[tuple[str, str]], list[str]]:
        shards: list[tuple[str, str]] = []
        failures: list[str] = []
        for rel_key in self._msg_db_keys:
            shard_disk_path = os.path.join(self._db_dir, rel_key)
            try:
                self._stat_fn(shard_disk_path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as e:
                failures.append(f"{rel_key}: {e}")
                continue
            db_path = self._key_to_path.get(rel_key)
            if not db_path:
                failures.append(f"{rel_key}: could not be opened")
                continue
            shards.append((rel_key, db_path))
        return shards, failures

    @contextmanager
    def factory(self) -> Iterator[FakeWeChatStore]:
        yield self
