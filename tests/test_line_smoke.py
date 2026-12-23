"""LINE reader smoke: runs against the real local LINE Desktop database and running process.

Asserts structure only, never private content (issue #34).
Skipped unless `[smoke] line = true` is set in %LOCALAPPDATA%\\local-message-readers\\settings.toml.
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
from smoke_checks import check, counts_only, parse_output

from readers.line.db import TEMP_PREFIX

SMOKE_SETTINGS = real_smoke_settings()
pytestmark = pytest.mark.skipif(
    SMOKE_SETTINGS.get("line") is not True,
    reason="Set line = true under [smoke] in settings.toml and ensure LINE Desktop is logged in",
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
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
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

    reference = SMOKE_SETTINGS.get("line_conversation_id")
    check(reference, 'reference')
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

    leftovers = glob.glob(os.path.join(tempfile.gettempdir(), TEMP_PREFIX + "*"))
    check(not leftovers, 'not leftovers')


@counts_only
def test_unknown_conversation_is_an_error(tmp_path: Path) -> None:
    archive_path = tmp_path / "line-smoke-archive.db"

    code, out = _run_cli(archive_path, "messages", "nonexistent-conversation-zzz")
    check(code == 1 and "error" in out, f"exit {code}, error reported {'error' in out}")
