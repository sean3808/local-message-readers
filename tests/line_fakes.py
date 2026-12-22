"""Shared fictional LINE source for tests that run the line-reader command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import write_settings
from test_line_messages import _create_line_messages_db, _open_encrypted_rw

from readers.line.cli import main as line_main


class LineSource:
    """A changeable fictional LINE database, read through the line-reader command."""

    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str], *, include_profile: bool = True):
        self.db_file = tmp_path / "line_fictional.edb"
        self.archive = tmp_path / "archive.db"
        _create_line_messages_db(self.db_file, include_profile=include_profile)
        self.settings = write_settings(tmp_path, archive_path=self.archive, line_db_path=self.db_file)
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
        """Run a command, with a refresh unless --no-refresh is among args."""
        refresh = [] if "--no-refresh" in args else ["--refresh"]
        code = line_main(["--settings", str(self.settings), *refresh, *args])
        payload = json.loads(self.capsys.readouterr().out)
        assert code == 0, payload
        return payload
