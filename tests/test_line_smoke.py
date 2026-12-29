"""LINE reader smoke: runs against the real local LINE Desktop database and running process.

Asserts structure only, never private content (issue #34).
Skipped unless `[smoke]` in %LOCALAPPDATA%\\local-message-readers\\settings.toml sets `line = true` and
`line_conversation_id`.
"""

from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest
from conftest import real_smoke_settings, settings_args
from line_smoke_download import private_folder, saved_candidates, verify_downloads
from smoke_checks import check, counts_only, parse_output, silence_private_output

from readers.line.db import TEMP_PREFIX, open_line_snapshot, resolve_line_db_path
from readers.line.keycache import get_line_key_cache_path

SMOKE_SETTINGS = real_smoke_settings()
pytestmark = pytest.mark.skipif(
    SMOKE_SETTINGS.get("line") is not True or not SMOKE_SETTINGS.get("line_conversation_id"),
    reason="Set line = true and line_conversation_id under [smoke] in settings.toml and ensure LINE Desktop is logged in",
)

REQUIRED_CONVERSATION_KEYS = {"id", "name", "is_group", "unread", "last_time", "last_timestamp"}
REQUIRED_MESSAGE_KEYS = {
    "id",
    "conversation_id",
    "time",
    "timestamp",
    "sender_id",
    "sender",
    "is_self",
    "mentions_me",
    "mentions_all",
    "type",
    "text",
    "edited",
    "deleted",
    "files",
    "attachments",
    "quoted",
    "sources",
}


def _run_cli(archive_path: Path, *args: str) -> tuple[int, dict[str, Any]]:
    # The reader's snapshots go to a folder of this test, so other runs on this computer do not show up there
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(archive_path.parent))}
    with tempfile.TemporaryDirectory(prefix="line-smoke-settings-") as folder:
        settings = settings_args(folder, archive_path=archive_path, profile_dir=None, backup_dest=None)
        proc = subprocess.run(
            [sys.executable, "-m", "readers.line", *settings, *args],
            capture_output=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
    return proc.returncode, parse_output(args[0], proc.returncode, proc.stdout)


def _assert_quoted(quoted: dict[str, Any] | None) -> None:
    if quoted is None:
        return
    check(quoted.keys() == {"author", "time", "text", "is_self"}, "quoted.keys() == {'author', 'time', 'text', 'is_self'}")
    check(all(quoted[key] is None or isinstance(quoted[key], str) for key in ("author", "time", "text")), "all((quoted[key] is None or isinstance(quoted[key], str) for key in ('author', 'time', 'text')))")
    check(quoted["is_self"] is None or isinstance(quoted["is_self"], bool), "quoted['is_self'] is None or isinstance(quoted['is_self'], bool)")


def _assert_messages(messages: list[dict[str, Any]]) -> None:
    for msg in messages:
        check(REQUIRED_MESSAGE_KEYS <= msg.keys(), 'REQUIRED_MESSAGE_KEYS <= msg.keys()')
        check(msg["conversation_id"], "msg['conversation_id']")
        _assert_quoted(msg["quoted"])
        for fact in ("mentions_me", "mentions_all"):
            check(msg[fact] is None or isinstance(msg[fact], bool), 'msg[fact] is None or isinstance(msg[fact], bool)')
    stamps = [msg["timestamp"] for msg in messages]
    check(stamps == sorted(stamps), 'stamps == sorted(stamps)')


@counts_only
def test_conversations_messages_search_recent(tmp_path: Path) -> None:
    archive_path = tmp_path / "line-smoke-archive.db"

    code, out = _run_cli(archive_path, "conversations", "--limit", "10")
    check(code == 0, f"exit {code}")
    check(out["refresh"]["status"] in {"ok", "skipped"}, "out['refresh']['status'] in {'ok', 'skipped'}")
    convs = out["conversations"]
    check(convs, 'convs')
    for conv in convs:
        check(REQUIRED_CONVERSATION_KEYS <= conv.keys(), 'REQUIRED_CONVERSATION_KEYS <= conv.keys()')
        check(conv["id"], "conv['id']")

    reference = SMOKE_SETTINGS["line_conversation_id"]
    code, out = _run_cli(archive_path, "messages", reference, "--limit", "20")
    check(code == 0, f"exit {code}")
    check(out["conversation"]["id"] == reference, "out['conversation']['id'] == reference")
    check(out["refresh"]["status"] in {"ok", "skipped"}, "out['refresh']['status'] in {'ok', 'skipped'}")
    check(out["messages"], "out['messages']")
    _assert_messages(out["messages"])

    # U+7684, a very common Chinese character, so a search over real data is likely to hit
    code, out = _run_cli(archive_path, "search", "\u7684", "--limit", "5")
    check(code == 0, f"exit {code}")
    check(out["refresh"]["status"] in {"ok", "skipped"}, "out['refresh']['status'] in {'ok', 'skipped'}")
    _assert_messages(out["messages"])
    check(all(isinstance(msg["hit_in_quote"], bool) for msg in out["messages"]), "all((isinstance(msg['hit_in_quote'], bool) for msg in out['messages']))")

    code, out = _run_cli(archive_path, "recent", "--since", "2000-01-01", "--limit", "5")
    check(code == 0, f"exit {code}")
    check("excluded_messages" in out, "'excluded_messages' in out")
    check(out["refresh"]["status"] in {"ok", "skipped"}, "out['refresh']['status'] in {'ok', 'skipped'}")
    _assert_messages(out["messages"])

    leftovers = glob.glob(os.path.join(glob.escape(str(tmp_path)), TEMP_PREFIX + "*"))
    check(not leftovers, 'not leftovers')


@counts_only
def test_unknown_conversation_is_an_error(tmp_path: Path) -> None:
    archive_path = tmp_path / "line-smoke-archive.db"

    code, out = _run_cli(archive_path, "messages", "nonexistent-conversation-zzz")
    check(code == 1 and "error" in out, f"exit {code}, error reported {'error' in out}")


@counts_only
def test_download_copies_saved_files(monkeypatch: pytest.MonkeyPatch) -> None:
    with private_folder() as temp:
        # The archive, the key cache and every LINE snapshot, here and in the commands, stay in this folder
        monkeypatch.setattr(tempfile, "tempdir", str(temp))
        for name in ("TEMP", "TMP", "TMPDIR"):
            monkeypatch.setenv(name, str(temp))
        archive_path = temp / "line-smoke-archive.db"

        # `recent` pages from the oldest message, so the limit takes in everything
        code, out = _run_cli(archive_path, "recent", "--since", "2000-01-01", "--limit", str(10**9))
        check(code == 0, f"recent: exit {code}")
        check(out["refresh"]["status"] in {"ok", "skipped"}, "out['refresh']['status'] in {'ok', 'skipped'}")

        # The output holds no paths, so which messages have a saved file is read from a snapshot
        failures: list[str] = []
        with silence_private_output():
            cache_path = get_line_key_cache_path(archive_path)
            with open_line_snapshot(resolve_line_db_path(), cache_path=cache_path, failures=failures) as conn:
                candidates = saved_candidates(conn, out["messages"])
        check(not failures, f"the snapshot was not cleaned up: {len(failures)} failures")

        # The settings file of these commands names no line_image_decoder
        def download(message: dict[str, Any], dest: Path) -> tuple[int, dict[str, Any]]:
            return _run_cli(archive_path, "download", message["id"],
                            "--conversation", message["conversation_id"], "--to", str(dest), "--no-refresh")

        verify_downloads(temp, candidates, download)
