"""Copy the files that LINE Desktop has saved on this computer for one message.

The paths in a message row are untrusted input. They are checked by string and drive type before any
file system call, so that a path can never cause network access.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from readers.line.db import get_default_line_db_dir
from readers.line.extract import content_type_name, format_line_time, read_message_row, read_own_id
from readers.safe_copy import (
    REASON_FILE_MISSING,
    REASON_SYMLINK_REJECTED,
    REASON_UNSUPPORTED_MESSAGE_TYPE,
    check_dest_dir,
    copy_verified,
    hash_file,
    is_at_or_inside,
    is_reparse_or_symlink,
    item,
    with_link_targets,
)
from readers.settings import get_path_setting

REASON_NEVER_DOWNLOADED = "never_downloaded"
REASON_SIZE_DIFFERS = "size_differs_from_original"
REASON_SIZE_UNKNOWN = "original_size_unknown"
REASON_UNSAFE_PATH = "unsafe_path_rejected"
REASON_PATH_INSIDE_LINE_DATA = "path_inside_line_data"
REASON_MALFORMED_CONTENT_INFO = "malformed_content_info"

_NEVER_DOWNLOADED_HINT = (
    "LINE Desktop has no saved copy of this file on this computer; "
    "ask the user to save it in LINE Desktop, then try again."
)
# The user's saved copy first, then the originals of a file sent from this computer.
_FILE_PATH_KEYS = ("downloadedPath", "originalPath", "path")
# Only the user's saved copy: for an image, and for a message known to be from someone else.
_SAVED_PATH_KEYS = ("downloadedPath",)

# GetDriveTypeW values: no such root, and the local drives. A mapped network drive is DRIVE_REMOTE.
_DRIVE_NO_ROOT = 1
_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3

_DRIVE_PATH = re.compile(r"[A-Za-z]:\\")
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + [f"{device}{digit}" for device in ("COM", "LPT") for digit in "0123456789¹²³"]
)


def check_line_dest_dir(dest_dir: str, db_path: str | None) -> None:
    """Require an existing destination directory outside the LINE data folders."""
    check_dest_dir(dest_dir, *_protected_folders(db_path), "LINE data folder")


def _protected_folders(db_path: str | None) -> tuple[list[str], list[str]]:
    """The folders nothing is read from or written to, and the folders whose direct-child links are protected too.

    LINE's data folder, and the folder of a database configured elsewhere.
    """
    default_db_dir = get_default_line_db_dir()
    roots = [default_db_dir.parent]
    parents = [default_db_dir.parent, default_db_dir]
    configured = db_path if db_path is not None else get_path_setting("line_db_path")
    if configured is not None:
        roots.append(Path(configured).parent)
        parents.append(Path(configured).parent)
    return [str(p) for p in roots], [str(p) for p in parents]


def _drive_type(root: str) -> int:
    """The Windows drive type of a root such as `C:\\`; answered locally, without contacting a network share."""
    return ctypes.windll.kernel32.GetDriveTypeW(root)


def _parse_local_path(raw: str) -> list[str] | None:
    """Split an absolute drive-letter path into its root and components, by string inspection only.

    None for every other shape (network and device paths start with two backslashes) and for a path
    with a component that Windows would read as a device, a stream or a different name.
    """
    path = raw.replace("/", "\\")
    if "\x00" in path or not _DRIVE_PATH.match(path):
        return None
    parts = [part for part in path[3:].split("\\") if part]
    for part in parts:
        if ":" in part or part.endswith((".", " ")):
            return None
        if part.split(".")[0].rstrip(" ").upper() in _RESERVED_NAMES:
            return None
    return [path[:3], *parts] if parts else None


def _check_source(raw: str, db_path: str | None) -> tuple[str | None, str | None]:
    """The path of a readable regular file on a local drive, or the reason it must not be read."""
    parts = _parse_local_path(raw)
    if parts is None:
        return None, REASON_UNSAFE_PATH
    drive_type = _drive_type(parts[0])
    if drive_type == _DRIVE_NO_ROOT:
        return None, REASON_FILE_MISSING
    if drive_type not in (_DRIVE_REMOVABLE, _DRIVE_FIXED):
        return None, REASON_UNSAFE_PATH
    current = parts[0]
    info: os.stat_result | None = None
    for part in parts[1:]:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            return None, REASON_FILE_MISSING
        # lstat does not follow a link, and no component below one is ever looked at
        if is_reparse_or_symlink(info):
            return None, REASON_SYMLINK_REJECTED
    if any(is_at_or_inside(current, root) for root in with_link_targets(*_protected_folders(db_path))):
        return None, REASON_PATH_INSIDE_LINE_DATA
    if info is None or not stat.S_ISREG(info.st_mode):
        return None, REASON_FILE_MISSING
    return current, None


def _original_size(raw_metadata: str | None, info: dict[str, Any], report: Callable[[str], None]) -> int | None:
    """The size of the original: FILE_SIZE, else what LINE recorded when it saved the copy; None when unknown.

    A size that is there but cannot be read is reported, without its value.
    """
    try:
        metadata = _json_dict(raw_metadata)
    except (TypeError, ValueError):
        report("_contentMetadata is not a JSON object, so its size is unreadable")
        metadata = {}
    for name, value in (("FILE_SIZE", metadata.get("FILE_SIZE")), ("downloadedFileSize", info.get("downloadedFileSize"))):
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            report(f"unreadable size in {name}")
    return None


def _json_dict(raw: str | None) -> dict[str, Any]:
    value = json.loads(raw) if raw else {}
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _copy_message_file(
    row: Any, from_other: bool, dest_dir: str, db_path: str | None, report: Callable[[str], None]
) -> dict[str, object]:
    content_type = int(row["_contentType"] or 0)
    kind = content_type_name(content_type)
    if kind not in ("file", "image"):
        return item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)
    try:
        info = _json_dict(row["_contentInfo"])
    except (TypeError, ValueError):
        report("_contentInfo is not a JSON object")
        return item(kind, "unsupported", REASON_MALFORMED_CONTENT_INFO)
    keys = _SAVED_PATH_KEYS if kind == "image" or from_other else _FILE_PATH_KEYS
    paths = list(dict.fromkeys(p for key in keys if isinstance(p := info.get(key), str) and p))
    if not paths:
        if kind == "image":
            return item(kind, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)
        return item(kind, "not_found", REASON_NEVER_DOWNLOADED, hint=_NEVER_DOWNLOADED_HINT)

    expected_size = _original_size(row["_contentMetadata"], info, report)

    reasons: list[str] = []
    for raw_path in paths:
        path, reason = _check_source(raw_path, db_path)
        if path is None:
            reasons.append(reason)
            continue
        if expected_size is None:
            reasons.append(REASON_SIZE_UNKNOWN)
            continue
        try:
            digest, _ = hash_file(path)
            # Sized after hashing: a change from here on makes the copy's digest differ
            size = os.stat(path).st_size
        except OSError:
            reasons.append(REASON_FILE_MISSING)
            continue
        if size != expected_size:
            reasons.append(REASON_SIZE_DIFFERS)
            continue
        return copy_verified(kind, path, dest_dir, os.path.basename(path), digest)

    # A file that is there but cannot be accepted says the most, then a rejected path, then a missing file
    reason = min(reasons, key=lambda r: (r not in (REASON_SIZE_DIFFERS, REASON_SIZE_UNKNOWN), r == REASON_FILE_MISSING))
    return item(kind, "not_found", reason)


def download_message(
    conn: Any,
    conversation: dict[str, Any],
    message_id: str,
    dest_dir: str,
    *,
    db_path: str | None,
    failures: list[str],
) -> dict[str, Any]:
    """Look up one message of a conversation in a LINE snapshot and copy its saved file to dest_dir."""
    row = read_message_row(conn, conversation["id"], message_id)
    if row is None:
        raise ValueError(f"Message not found in the LINE database: {message_id}")
    content_type = int(row["_contentType"] or 0)
    timestamp = row["_createdTime"] / 1000
    own_id = read_own_id(conn, conversation["id"])
    sender_id = str(row["_from"]) if row["_from"] else ""
    from_other = bool(sender_id) and own_id is not None and sender_id != own_id

    def report(problem: str) -> None:
        failures.append(f"LINE message {message_id} in conversation {conversation['id']}: {problem}")

    return {
        "conversation": {key: conversation[key] for key in ("id", "name", "is_group")},
        "message_id": message_id,
        "time": format_line_time(timestamp),
        "timestamp": int(timestamp) if timestamp == int(timestamp) else timestamp,
        "message_type": content_type_name(content_type),
        "items": [_copy_message_file(row, from_other, dest_dir, db_path, report)],
    }
