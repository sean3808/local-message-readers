"""Copy the files that LINE Desktop has saved on this computer for one message.

The paths in a message row are untrusted input. They are checked by string and drive type before any
file system call, so that a path can never cause network access.

An image or video that LINE Desktop only cached can be handed to a decoder the user configured
(docs/line-image-decoder.md). The one exception to not reading inside LINE's folder is the media folder
of the requested message, which is copied for that decoder.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import functools
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from readers.line.db import TEMP_PREFIX, get_default_line_db_dir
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
from readers.wechat_decoder import DecodeFailure, attempt_folder, decode_folder
from readers.wechat_store import PlaintextCleanupError

REASON_NEVER_DOWNLOADED = "never_downloaded"
REASON_SIZE_DIFFERS = "size_differs_from_original"
REASON_SIZE_UNKNOWN = "original_size_unknown"
REASON_UNSAFE_PATH = "unsafe_path_rejected"
REASON_PATH_INSIDE_LINE_DATA = "path_inside_line_data"
REASON_MALFORMED_CONTENT_INFO = "malformed_content_info"
REASON_ENCRYPTED_IMAGE = "encrypted_or_unrecognized_image"
REASON_MEDIA_TOO_LARGE = "media_folder_too_large"

MEDIA_FOLDER_LIMIT_BYTES = 1024**3
_CHUNK_SIZE = 1024 * 1024
# The shortest path Windows can refuse for its length (the limit for creating a folder)
_LONG_PATH = 248
# The media folder of a cached image: this many folders below LINE's folder
_MEDIA_DEPTH = 3
_BAD_METADATA = "_contentMetadata is not a JSON object, so its size and other data are unreadable"
# Keys of _contentInfo / _contentMetadata that hold local paths
_PATH_KEYS = frozenset(["thumbPath", "downloadedPath", "originalPath", "path"])
# A drive-letter or backslash-rooted path, also as a file URL
_LOCAL_PATH = re.compile(r"\s*(?:[A-Za-z]:[\\/]|\\|file:)", re.IGNORECASE)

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
    data_dir = str(get_default_line_db_dir().parent)
    database_dirs = _database_dirs(db_path)
    # The data folder holds the default database folder, so as a root it covers it
    return [data_dir, *database_dirs[1:]], [data_dir, *database_dirs]


def _database_dirs(db_path: str | None) -> list[str]:
    """LINE's default database folder, then the folder of a database configured elsewhere."""
    folders = [str(get_default_line_db_dir())]
    configured = db_path if db_path is not None else get_path_setting("line_db_path")
    if configured is not None:
        folders.append(str(Path(configured).parent))
    return folders


def _line_folder() -> str:
    """LINE Desktop's folder: cached media is below it."""
    return str(get_default_line_db_dir().parent.parent)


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
        report(_BAD_METADATA)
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


class _MediaTooLarge(Exception):
    """The media folder holds more than MEDIA_FOLDER_LIMIT_BYTES."""


def _locate_thumbnail(raw: str, db_path: str | None) -> tuple[str, str, bool, str | None]:
    """The media folder of a thumbnail path, the thumbnail's path inside it, and whether that file is there.

    The last value is the reason the folder must not or cannot be read; the other three are then meaningless.
    """
    def refused(reason: str) -> tuple[str, str, bool, str]:
        return "", "", False, reason

    parts = _parse_local_path(raw)
    base = _parse_local_path(_line_folder())
    if parts is None or base is None:
        return refused(REASON_UNSAFE_PATH)
    depth = len(base) + _MEDIA_DEPTH
    below_base = [os.path.normcase(part) for part in parts[: len(base)]] == [os.path.normcase(part) for part in base]
    if not below_base or len(parts) <= depth:
        return refused(REASON_UNSAFE_PATH)
    drive_type = _drive_type(parts[0])
    if drive_type == _DRIVE_NO_ROOT:
        return refused(REASON_FILE_MISSING)
    if drive_type not in (_DRIVE_REMOVABLE, _DRIVE_FIXED):
        return refused(REASON_UNSAFE_PATH)

    current = parts[0]
    exists = True
    for index, part in enumerate(parts[1:], start=1):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            if index < depth:
                return refused(REASON_FILE_MISSING)
            exists = False
            break
        if is_reparse_or_symlink(info):
            return refused(REASON_SYMLINK_REJECTED)
        if index < depth and not stat.S_ISDIR(info.st_mode):
            return refused(REASON_FILE_MISSING)
        if index == len(parts) - 1:
            exists = stat.S_ISREG(info.st_mode)

    media = os.path.join(*parts[:depth])
    database_dirs = _database_dirs(db_path)
    for folder in with_link_targets(database_dirs, database_dirs):
        if is_at_or_inside(media, folder) or is_at_or_inside(folder, media):
            return refused(REASON_PATH_INSIDE_LINE_DATA)
    return media, "/".join(parts[depth:]), exists, None


def _regular_files(folder: str) -> tuple[list[tuple[str, int]], int]:
    """(path, size) of every regular file below folder, and how many entries were left out.

    Links and other non-regular entries are left out and never followed.
    """
    files: list[tuple[str, int]] = []
    skipped = 0
    pending = [folder]
    while pending:
        try:
            with os.scandir(pending.pop()) as found:
                paths = [entry.path for entry in found]
        except OSError:
            skipped += 1
            continue
        for path in paths:
            try:
                st = os.lstat(path)
            except OSError:
                skipped += 1
                continue
            if is_reparse_or_symlink(st):
                skipped += 1
            elif stat.S_ISDIR(st.st_mode):
                pending.append(path)
            elif stat.S_ISREG(st.st_mode):
                files.append((path, st.st_size))
            else:
                skipped += 1
    return files, skipped


def _too_long(exc: OSError, path: str) -> bool:
    """Whether path could not be created because of its length, which Windows reports as not found."""
    return exc.errno == errno.ENAMETOOLONG or (isinstance(exc, FileNotFoundError) and len(path) >= _LONG_PATH)


def _copy_file(source: str, target: str, limit: int) -> int | None:
    """Copy one file of at most limit bytes; None when it is left out.

    Left out: a source that cannot be read or changes during the copy, and a target path that is too long.
    Any other failure to write the copy is raised: the decoder must not run on a partial media folder.
    """
    try:
        src = open(source, "rb")  # noqa: SIM115
    except OSError:
        return None
    size = 0
    complete = False
    with src:
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            dst = open(target, "xb")  # noqa: SIM115
        except OSError as exc:
            if _too_long(exc, target):
                return None
            raise
        with dst:
            try:
                before = os.fstat(src.fileno())
            except OSError:
                before = None
            while before is not None:
                try:
                    chunk = src.read(_CHUNK_SIZE)
                    after = None if chunk else os.fstat(src.fileno())
                except OSError:
                    break
                if after is not None:
                    unchanged = (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
                    complete = unchanged and size == after.st_size
                    break
                size += len(chunk)
                if size > limit:
                    raise _MediaTooLarge
                dst.write(chunk)
    if complete:
        return size
    with contextlib.suppress(OSError):
        os.unlink(target)
    return None


def _copy_media(media: str, target: str, report: Callable[[str], None]) -> dict[str, int]:
    """Copy the media folder into target, keeping relative names; returns the copies as path: size."""
    files, skipped = _regular_files(media)
    if sum(size for _, size in files) > MEDIA_FOLDER_LIMIT_BYTES:
        raise _MediaTooLarge
    os.mkdir(target)
    copied: dict[str, int] = {}
    total = 0
    for source, _ in files:
        destination = os.path.join(target, os.path.relpath(source, media))
        size = _copy_file(source, destination, MEDIA_FOLDER_LIMIT_BYTES - total)
        if size is None:
            skipped += 1
            continue
        copied[destination] = size
        total += size
    # Files added while copying
    if sum(size for _, size in _regular_files(media)[0]) > MEDIA_FOLDER_LIMIT_BYTES:
        raise _MediaTooLarge
    if skipped:
        report(f"{skipped} entries of the media folder were not copied for the decoder")
    return copied


def _without_paths(value: Any) -> Any:
    """value without local paths, at any depth and also inside JSON held in a string."""
    if isinstance(value, dict):
        return {
            key: _without_paths(entry)
            for key, entry in value.items()
            if key not in _PATH_KEYS and not _LOCAL_PATH.match(key) and not _is_path(entry)
        }
    if isinstance(value, list):
        return [_without_paths(entry) for entry in value if not _is_path(entry)]
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            inner = json.loads(value)
        except ValueError:
            return value
        cleaned = _without_paths(inner)
        return value if cleaned == inner else json.dumps(cleaned)
    return value


def _is_path(value: Any) -> bool:
    return isinstance(value, str) and _LOCAL_PATH.match(value) is not None


def _decoder_input(
    info: dict[str, Any], raw_metadata: str | None, thumbnail: str, report: Callable[[str], None]
) -> bytes:
    """The one JSON object the decoder reads from standard input. It can hold secrets: it goes nowhere else."""
    try:
        metadata = json.dumps(_without_paths(_json_dict(raw_metadata))) if raw_metadata else None
    except (TypeError, ValueError):
        report(_BAD_METADATA)
        metadata = None
    payload = {
        "content_info": json.dumps(_without_paths(info)),
        "content_metadata": metadata,
        "thumbnail_file": thumbnail,
    }
    return json.dumps(payload).encode("ascii")


def _decode_media(
    command: list[str],
    cached_kind: str,
    media: str,
    stdin_data: bytes,
    message_id: str,
    dest_dir: str,
    expected_size: Callable[[], int | None],
    report: Callable[[str], None],
) -> dict[str, object]:
    """Hand a copy of the media folder to the decoder and export what it writes, if it passes the checks.

    A failure leaves nothing in dest_dir, also when it is the temp folder that cannot be deleted afterwards.
    """
    # cached_kind is "thumbnail" for a video, which is only offered as that
    names = ("thumbnail",) if cached_kind == "thumbnail" else ("full", "thumbnail")
    exported: dict[str, object] | None = None
    try:
        with attempt_folder(f"{TEMP_PREFIX}decode-") as folder:
            source = os.path.join(folder, "source")
            copied = _copy_media(media, source, report)
            image_size, output, data, ext = decode_folder(command, source, folder, copied, stdin_data, names)
            if image_size == "full":
                size = expected_size()
                if size is None:
                    return item("image", "not_found", REASON_SIZE_UNKNOWN)
                if len(data) != size:
                    return item("image", "not_found", REASON_SIZE_DIFFERS)
            name = f"line_{re.sub(r'[^A-Za-z0-9_-]', '_', message_id)[:100]}_{image_size}{ext}"
            exported = copy_verified(
                "image" if image_size == "full" else "thumbnail",
                output, dest_dir, name, hashlib.sha256(data).hexdigest(),
            )
    except _MediaTooLarge:
        return item(cached_kind, "unsupported", REASON_MEDIA_TOO_LARGE)
    except DecodeFailure as failure:
        return item(cached_kind, "decoder_failed", failure.reason)
    except PlaintextCleanupError:
        if exported is not None and exported["status"] == "resolved":
            with contextlib.suppress(OSError):
                os.unlink(str(exported["path"]))
        raise
    if exported["status"] != "resolved":
        return {**exported, "kind": cached_kind}
    return {**exported, "image_size": image_size}


def _copy_saved_file(
    kind: str,
    paths: list[str],
    expected_size: Callable[[], int | None],
    dest_dir: str,
    db_path: str | None,
) -> dict[str, object]:
    """Export the first saved copy that can be accepted, else report the reason that says the most."""
    size_wanted = expected_size()
    reasons: list[str] = []
    for raw_path in paths:
        path, reason = _check_source(raw_path, db_path)
        if path is None:
            reasons.append(reason)
            continue
        if size_wanted is None:
            reasons.append(REASON_SIZE_UNKNOWN)
            continue
        try:
            digest, _ = hash_file(path)
            # Sized after hashing: a change from here on makes the copy's digest differ
            size = os.stat(path).st_size
        except OSError:
            reasons.append(REASON_FILE_MISSING)
            continue
        if size != size_wanted:
            reasons.append(REASON_SIZE_DIFFERS)
            continue
        return copy_verified(kind, path, dest_dir, os.path.basename(path), digest)

    # A file that is there but cannot be accepted says the most, then a rejected path, then a missing file
    reason = min(reasons, key=lambda r: (r not in (REASON_SIZE_DIFFERS, REASON_SIZE_UNKNOWN), r == REASON_FILE_MISSING))
    return item(kind, "not_found", reason)


def _copy_message_file(
    row: Any,
    message_id: str,
    from_other: bool,
    dest_dir: str,
    db_path: str | None,
    decoder_command: list[str] | None,
    report: Callable[[str], None],
) -> dict[str, object]:
    content_type = int(row["_contentType"] or 0)
    kind = content_type_name(content_type)
    if kind not in ("file", "image", "video"):
        return item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)
    try:
        info = _json_dict(row["_contentInfo"])
    except (TypeError, ValueError):
        report("_contentInfo is not a JSON object")
        if kind == "video":
            return item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)
        return item(kind, "unsupported", REASON_MALFORMED_CONTENT_INFO)
    thumb = info.get("thumbPath") if kind != "file" else None
    if not isinstance(thumb, str) or not thumb:
        thumb = None
    if kind == "video" and thumb is None:
        return item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)

    expected_size = functools.cache(lambda: _original_size(row["_contentMetadata"], info, report))
    keys = _SAVED_PATH_KEYS if kind == "image" or from_other else _FILE_PATH_KEYS
    # A video has no saved copy that is accepted
    paths = [] if kind == "video" else list(
        dict.fromkeys(p for key in keys if isinstance(p := info.get(key), str) and p)
    )
    saved = _copy_saved_file(kind, paths, expected_size, dest_dir, db_path) if paths else None
    if saved is not None and saved["status"] == "resolved":
        return {**saved, "image_size": "full"} if decoder_command and kind == "image" else saved
    if thumb is None or (saved is not None and not decoder_command):
        if saved is not None:
            return saved
        if kind == "image":
            return item(kind, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)
        return item(kind, "not_found", REASON_NEVER_DOWNLOADED, hint=_NEVER_DOWNLOADED_HINT)

    if saved is not None:
        report(f"the saved copy was not used: {saved['reason']}")
    media, thumbnail, exists, reason = _locate_thumbnail(thumb, db_path)
    cached_kind = "thumbnail" if kind == "video" else "image"
    if reason is None and not decoder_command and not exists:
        reason = REASON_FILE_MISSING
    if reason is not None:
        return item(cached_kind, "not_found", reason)
    if not decoder_command:
        return item(cached_kind, "encrypted_unsupported", REASON_ENCRYPTED_IMAGE)
    if is_at_or_inside(dest_dir, _line_folder()):
        raise ValueError("Destination must not be inside the LINE folder")
    stdin_data = _decoder_input(info, row["_contentMetadata"], thumbnail, report)
    return _decode_media(decoder_command, cached_kind, media, stdin_data, message_id, dest_dir, expected_size, report)


def download_message(
    conn: Any,
    conversation: dict[str, Any],
    message_id: str,
    dest_dir: str,
    *,
    db_path: str | None,
    decoder_command: list[str] | None,
    failures: list[str],
) -> dict[str, Any]:
    """Look up one message of a conversation in a LINE snapshot and export its file or image to dest_dir."""
    row = read_message_row(conn, conversation["id"], message_id)
    if row is None:
        raise ValueError(f"Message not found in the LINE database: {message_id}")
    content_type = int(row["_contentType"] or 0)
    timestamp = row["_createdTime"] / 1000
    own_id = read_own_id(conn, conversation["id"])
    sender_id = str(row["_from"]) if row["_from"] else ""
    from_other = bool(sender_id) and own_id is not None and sender_id != own_id

    def report(problem: str) -> None:
        line = f"LINE message {message_id} in conversation {conversation['id']}: {problem}"
        if line not in failures:  # two steps can run into the same bad data
            failures.append(line)

    return {
        "conversation": {key: conversation[key] for key in ("id", "name", "is_group")},
        "message_id": message_id,
        "time": format_line_time(timestamp),
        "timestamp": int(timestamp) if timestamp == int(timestamp) else timestamp,
        "message_type": content_type_name(content_type),
        "items": [_copy_message_file(row, message_id, from_other, dest_dir, db_path, decoder_command, report)],
    }
