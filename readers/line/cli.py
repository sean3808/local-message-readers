"""LINE reader CLI."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from readers.archive import Archive
from readers.archive_cli import (
    add_archive_common_flags,
    add_archive_query_subcommands,
    execute_archive_query,
    validate_query_args,
)
from readers.line.db import open_line_snapshot, resolve_line_db_path
from readers.line.download import check_line_dest_dir, download_message
from readers.line.extract import format_line_time
from readers.line.keycache import get_line_key_cache_path
from readers.line.sync import LineRefreshError, refresh_line
from readers.refresh import validate_refresh_flags
from readers.settings import get_setting
from readers.settings import configure as configure_settings
from readers.wechat_store import PlaintextCleanupError


class AmbiguousConversation(ValueError):
    def __init__(self, name: str, candidates: list[dict[str, Any]]):
        ids = ", ".join(c["id"] for c in candidates)
        super().__init__(f"Conversation name '{name}' matches multiple conversations; specify one by id: {ids}")
        self.alternatives = [{"id": c["id"], "last_time": c["last_time"] or None} for c in candidates]


class DecoderCleanupError(Exception):
    """A temp folder of the decoder could not be deleted; report holds what the run had found out until then."""

    def __init__(self, error: PlaintextCleanupError, report: dict[str, Any]):
        super().__init__(str(error))
        self.report = report


def _resolve_conversation(archive: Archive, conversation_arg: str) -> dict[str, Any]:
    """Resolve a LINE conversation by id or by an unambiguous display name."""
    conv = archive.get_conversation("line", conversation_arg)
    if conv is None:
        convs = archive.find_conversations_by_name("line", conversation_arg)
        if not convs:
            raise ValueError(f"Conversation not found: '{conversation_arg}'")
        if len(convs) > 1:
            raise AmbiguousConversation(conversation_arg, convs)
        conv = convs[0]
    return conv


def _parser() -> argparse.ArgumentParser:
    sub_common = argparse.ArgumentParser(add_help=False)
    add_archive_common_flags(sub_common, suppress_defaults=True)
    sub_common.add_argument("--db-path", default=argparse.SUPPRESS, help="LINE .edb database path (takes precedence over settings)")

    p = argparse.ArgumentParser(
        prog="line-reader",
        description="Read the local LINE Desktop database read-only; JSON output goes to stdout",
    )
    add_archive_common_flags(p, suppress_defaults=False)
    p.add_argument("--db-path", default=None, help="LINE .edb database path (takes precedence over settings)")

    sub = p.add_subparsers(dest="cmd", required=True)
    add_archive_query_subcommands(sub, parents=[sub_common], incremental_recent=True, include_folder_flag=True)

    d = sub.add_parser(
        "download",
        parents=[sub_common],
        help="Copy the file that LINE Desktop saved for a message, or decode its cached image with your decoder",
    )
    d.add_argument("message_id", metavar="message-id", help="Message id as reported by messages")
    d.add_argument("--conversation", required=True, help="Conversation name or id")
    d.add_argument("--to", required=True, dest="to_dir", help="Existing destination directory")
    return p


def _open_and_refresh(args: argparse.Namespace) -> tuple[Archive, dict[str, Any], list[str]]:
    archive = Archive(args.archive_path)
    refresh_outcome, refresh_failures = refresh_line(
        archive,
        db_path=args.db_path,
        force_refresh=getattr(args, "refresh", False),
        no_refresh=getattr(args, "no_refresh", False),
    )
    if refresh_outcome["status"] == "failed" and not archive.query_conversations("line"):
        raise LineRefreshError(refresh_outcome, refresh_failures)
    return archive, refresh_outcome, refresh_failures


def _run(args: argparse.Namespace) -> dict[str, Any]:
    validate_query_args(args)
    if args.cmd == "download":
        check_line_dest_dir(args.to_dir, args.db_path)
    archive, refresh, failures = _open_and_refresh(args)
    try:
        result = _download(args, archive, failures) if args.cmd == "download" else _query(args, archive)
    except AmbiguousConversation as exc:
        result = {"error": str(exc), "alternatives": exc.alternatives}
    except ValueError as exc:
        result = {"error": str(exc)}
    except PlaintextCleanupError as exc:
        raise DecoderCleanupError(exc, {"refresh": refresh, "failures": failures}) from None
    return {**result, "refresh": refresh, "failures": failures}


def _download(args: argparse.Namespace, archive: Archive, failures: list[str]) -> dict[str, Any]:
    """Look the message up in a fresh snapshot: the Archive does not store where its file was saved."""
    conversation = _resolve_conversation(archive, args.conversation)
    cache_path = get_line_key_cache_path(archive.db_path)
    with open_line_snapshot(resolve_line_db_path(args.db_path), cache_path=cache_path, failures=failures) as conn:
        return download_message(
            conn,
            conversation,
            args.message_id,
            args.to_dir,
            db_path=args.db_path,
            decoder_command=get_setting("line_image_decoder"),
            failures=failures,
        )


def _query(args: argparse.Namespace, archive: Archive) -> dict[str, Any]:
    include_official = get_setting("line_include_official_conversations") or ()
    excluded = get_setting("line_exclude_conversations") or ()
    folder_name: str | None = getattr(args, "folder", None)
    include_conversation_ids: list[str] | None = None
    exclude_official = True
    if folder_name is not None:
        folders, folder_error = archive.get_channel_folders("line")
        if folder_error is not None:
            raise ValueError(folder_error)
        if folder_name not in folders:
            available = ", ".join(sorted(folders)) if folders else "none"
            raise ValueError(f"LINE folder not found: '{folder_name}'. Available folders: {available}")
        include_conversation_ids = folders[folder_name]
        # Folder membership overrides the official-account exclusion rule.
        exclude_official = False

    out = execute_archive_query(
        args,
        archive,
        channel="line",
        resolve_conversation=lambda arg: (_resolve_conversation(archive, arg), []),
        exclude_conversations=excluded,
        exclude_official=exclude_official,
        include_official_ids=include_official,
        include_conversation_ids=include_conversation_ids,
        incremental_recent=True,
        format_time=format_line_time,
        include_thread_id=True,
        include_hit_in_quote=True,
    )
    if folder_name is not None and include_conversation_ids is not None:
        # LINE Desktop can list folder members it never synced locally; in_archive says how many can actually be read.
        archived_members = archive.query_conversations("line", include_conversation_ids=include_conversation_ids)
        out["folder"] = {
            "name": folder_name,
            "conversations": len(include_conversation_ids),
            "in_archive": len(archived_members),
        }
    return out


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = _parser()
    args = parser.parse_args(argv)
    validate_refresh_flags(parser, args)
    try:
        configure_settings(args.settings)
        result = _run(args)
        if "items" in result:
            code = int(not any(i["status"] == "resolved" for i in result["items"]))
        else:
            code = int("error" in result)
    except LineRefreshError as e:
        result = {"error": str(e), "refresh": e.refresh, "failures": e.failures}
        code = 1
    except DecoderCleanupError as e:
        result, code = {"error": str(e), **e.report}, 3
    except Exception as e:  # noqa: BLE001
        result = {"error": str(e)}
        code = 1

    print(json.dumps(result, ensure_ascii=False, indent=None if code else 2))
    return code


if __name__ == "__main__":
    sys.exit(main())
