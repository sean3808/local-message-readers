"""Deterministic resolution and safe export of locally cached WeChat 4.x media."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path

from wechat_cli.core.messages import _parse_message_content, _parse_xml_root, _split_msg_type

from readers.safe_copy import (
    REASON_FILE_MISSING,
    REASON_RESOLVED,  # noqa: F401 - part of this module's reason codes
    REASON_SOURCE_CHANGED,  # noqa: F401 - part of this module's reason codes
    REASON_SYMLINK_REJECTED,
    REASON_UNSUPPORTED_MESSAGE_TYPE,
    check_dest_dir,
    norm_compare_path,  # noqa: F401 - imported from here by callers
)
from readers.safe_copy import copy_verified as _copy_verified
from readers.safe_copy import hash_file as _hash_file
from readers.safe_copy import is_inside_root as _is_inside_root
from readers.safe_copy import is_reparse_or_symlink as _is_reparse_or_symlink
from readers.safe_copy import is_safe_component as _is_safe_component
from readers.safe_copy import item as _item
from readers.wechat_decoder import DecodeFailure, attempt_folder, decode
from readers.wechat_decoder import detect_image_suffix as _detect_image_suffix
from readers.wechat_store import PlaintextCleanupError

REASON_HARDLINK_DB_UNAVAILABLE = "hardlink_db_unavailable"
REASON_NO_MD5_IN_MESSAGE = "no_md5_in_message"
REASON_NO_HARDLINK_ROW = "no_hardlink_row"
REASON_PATH_OUTSIDE_MSG_ROOT = "path_outside_msg_root"
REASON_DIR2ID_UNRESOLVED = "dir2id_unresolved"
REASON_MULTIPLE_DISTINCT_FILES = "multiple_distinct_files"
REASON_ENCRYPTED_IMAGE = "encrypted_or_unrecognized_image"
REASON_MALFORMED_XML = "malformed_message_xml"

_XML_LEAD_JUNK = "\ufeff \t\r\n"

# No lookahead: the byte after the name belongs to the next field of the blob and may itself be a hex digit
_REFERENCE_NAME = re.compile(rb"(?<![0-9a-f])[0-9a-f]{32}")
# Image files of one message, largest first: (image_size, file name suffix)
_IMAGE_SIZES = (("full", "_h"), ("medium", ""), ("thumbnail", "_t"))


def _image_size(file_name: str) -> str:
    stem = Path(file_name).stem
    return "full" if stem.endswith("_h") else "thumbnail" if stem.endswith("_t") else "medium"


def validate_dest_dir(db_dir: str, dest_dir: str) -> str:
    """Validate dest_dir is an existing directory outside the WeChat account folder, returning msg_root."""
    db_dir_norm = os.path.normpath(db_dir)
    account_root = os.path.dirname(db_dir_norm)
    msg_root = os.path.join(account_root, "msg")
    check_dest_dir(dest_dir, [account_root, db_dir_norm, msg_root], [account_root, msg_root], "WeChat account folder")
    return msg_root


def _validate_candidate_path(msg_root: str, parts: list[str]) -> tuple[str | None, str | None]:
    for part in parts:
        if not _is_safe_component(part):
            return None, REASON_PATH_OUTSIDE_MSG_ROOT
    candidate = os.path.join(msg_root, *parts)

    cur = msg_root
    last_st: os.stat_result | None = None
    for part in parts:
        cur = os.path.join(cur, part)
        try:
            st = os.lstat(cur)
        except OSError:
            return None, REASON_FILE_MISSING
        if _is_reparse_or_symlink(st):
            return None, REASON_SYMLINK_REJECTED
        last_st = st

    if not _is_inside_root(candidate, msg_root):
        return None, REASON_PATH_OUTSIDE_MSG_ROOT
    if last_st is None or not stat.S_ISREG(last_st.st_mode):
        return None, REASON_FILE_MISSING
    return candidate, None


def _resolve_group(
    kind: str,
    candidate_specs: list[tuple[list[str] | None, str]],
    msg_root: str,
    dest_dir: str,
    *,
    is_image: bool = False,
) -> dict[str, object]:
    if not candidate_specs:
        return _item(kind, "not_found", REASON_NO_HARDLINK_ROW)

    security_errors: list[str] = []
    valid_files: list[tuple[str, str]] = []
    had_dir2id_miss = False
    had_file_missing = False
    for rel_parts, raw_name in candidate_specs:
        if rel_parts is None:
            had_dir2id_miss = True
            continue
        path, err = _validate_candidate_path(msg_root, rel_parts)
        if path is not None:
            valid_files.append((path, raw_name))
        elif err in (REASON_SYMLINK_REJECTED, REASON_PATH_OUTSIDE_MSG_ROOT):
            security_errors.append(err)
        else:
            had_file_missing = True

    if not valid_files:
        if security_errors:
            return _item(kind, "not_found", security_errors[0])
        if had_dir2id_miss and not had_file_missing:
            return _item(kind, "not_found", REASON_DIR2ID_UNRESOLVED)
        return _item(kind, "not_found", REASON_FILE_MISSING)

    hashed: list[tuple[str, str, str, bytes]] = []
    for path, raw_name in valid_files:
        try:
            digest, header = _hash_file(path)
        except OSError:
            return _item(kind, "not_found", REASON_FILE_MISSING)
        hashed.append((path, raw_name, digest, header))

    distinct_digests = {d for _, _, d, _ in hashed}
    if len(distinct_digests) > 1:
        return _item(kind, "ambiguous", REASON_MULTIPLE_DISTINCT_FILES)

    chosen_path, chosen_raw_name, chosen_digest, chosen_header = hashed[0]
    if not is_image:
        return _copy_verified(kind, chosen_path, dest_dir, chosen_raw_name, chosen_digest)
    size = {"image_size": _image_size(chosen_raw_name)}
    detected_ext = _detect_image_suffix(chosen_header)
    if detected_ext is None:
        return _item(kind, "encrypted_unsupported", REASON_ENCRYPTED_IMAGE, **size)
    chosen_name = f"{Path(chosen_raw_name).stem}{detected_ext}"
    return {**_copy_verified(kind, chosen_path, dest_dir, chosen_name, chosen_digest), **size}


def _open_hardlink_db(hardlink_db_path: str | None) -> sqlite3.Connection | None:
    if not hardlink_db_path or not os.path.isfile(hardlink_db_path):
        return None
    try:
        uri = Path(hardlink_db_path).resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None


def _load_dir2id(conn: sqlite3.Connection) -> dict[int, str]:
    return {rowid: name for rowid, name in conn.execute("SELECT rowid, username FROM dir2id")}


def _query_hardlink_rows(conn: sqlite3.Connection, table: str, md5_list: list[str]) -> list[tuple[int, str, int, int]]:
    candidates = list(dict.fromkeys(form for k in md5_list for form in (k.lower(), k.upper())))
    placeholders = ",".join("?" for _ in candidates)
    sql = f"SELECT type, file_name, dir1, dir2 FROM {table} WHERE md5 IN ({placeholders})"
    seen: set[tuple[int, str, int, int]] = set()
    rows: list[tuple[int, str, int, int]] = []
    for row in conn.execute(sql, candidates):
        if row not in seen:
            seen.add(row)
            rows.append(row)
    return rows


def _parse_message_xml(content: str | bytes | None, local_type: int, is_group: bool):
    if not isinstance(content, str):
        return None, REASON_UNSUPPORTED_MESSAGE_TYPE
    if content.lstrip(_XML_LEAD_JUNK).startswith("<"):
        body = content.lstrip(_XML_LEAD_JUNK)
    else:
        _, body = _parse_message_content(content, local_type, is_group)
    root = _parse_xml_root(body.strip())
    if root is None:
        return None, REASON_MALFORMED_XML
    return root, None


def _find_tag(root, tag: str):
    return root if root.tag == tag else root.find(tag)


def _missing_key_item(kind: str, hardlink_db_path: str | None) -> list[dict[str, object]]:
    reason = REASON_NO_MD5_IN_MESSAGE if hardlink_db_path and os.path.isfile(hardlink_db_path) else REASON_HARDLINK_DB_UNAVAILABLE
    return [_item(kind, "not_found", reason)]


def _lookup_hardlink(
    hardlink_db_path: str | None,
    table: str,
    key_groups: list[list[str]],
) -> tuple[dict[int, str], list[tuple[int, str, int, int]]] | str:
    """Open hardlink.db read-only and query the first key group that yields rows, or return a failure reason."""
    conn = _open_hardlink_db(hardlink_db_path)
    if conn is None:
        return REASON_HARDLINK_DB_UNAVAILABLE
    try:
        with closing(conn):
            dir_map = _load_dir2id(conn)
            for keys in key_groups:
                if not keys:
                    continue
                rows = _query_hardlink_rows(conn, table, keys)
                if rows:
                    return dir_map, rows
            return dir_map, []
    except sqlite3.Error:
        return REASON_HARDLINK_DB_UNAVAILABLE


def _reference_name(packed_info: object) -> str | None:
    """The one file name a message row carries in packed_info_data, or None."""
    if not isinstance(packed_info, bytes):
        return None
    names = set(_REFERENCE_NAME.findall(packed_info))
    return names.pop().decode("ascii") if len(names) == 1 else None


def _message_image_md5s(content: str | bytes | None, local_type: int, is_group: bool) -> list[str]:
    root, _ = _parse_message_xml(content, local_type, is_group)
    img = None if root is None else _find_tag(root, "img")
    if img is None:
        return []
    md5s = ((img.attrib.get(name) or "").strip().lower() for name in ("md5", "originsourcemd5"))
    return [md5 for md5 in md5s if md5]


def _known_md5s(hardlink_db_path: str | None, message_md5s: list[str], file_name: str) -> set[str]:
    """The md5 the decoded file_name must have: one of the message's, when hardlink.db ties it to that file."""
    conn = _open_hardlink_db(hardlink_db_path) if message_md5s else None
    if conn is None:
        return set()
    forms = [form for md5 in message_md5s for form in (md5, md5.upper())]
    placeholders = ",".join("?" for _ in forms)
    sql = f"SELECT md5 FROM image_hardlink_info_v4 WHERE md5 IN ({placeholders}) AND file_name = ?"
    try:
        with closing(conn):
            return {md5.lower() for (md5,) in conn.execute(sql, [*forms, file_name])}
    except sqlite3.Error:
        return set()


def _decode_candidate(
    command: list[str],
    path: str,
    digest: str,
    dest_dir: str,
    known_md5s: set[str],
) -> dict[str, object]:
    """Export one encrypted image through the decoder; raises DecodeFailure when the decoder does not deliver.

    A failure leaves nothing in dest_dir, also when it is the temp folder that cannot be deleted afterwards.
    """
    exported: dict[str, object] | None = None
    try:
        with attempt_folder() as folder:
            copied = _copy_verified("image", path, folder, os.path.basename(path), digest)
            if copied["status"] != "resolved":
                return copied
            output, ext, output_digest = decode(command, str(copied["path"]), folder, known_md5s)
            exported = _copy_verified("image", output, dest_dir, Path(path).stem + ext, output_digest)
    except PlaintextCleanupError:
        if exported is not None and exported["status"] == "resolved":
            with contextlib.suppress(OSError):
                os.unlink(str(exported["path"]))
        raise
    return exported


def _resolve_row_reference(
    msg_root: str,
    dest_dir: str,
    conversation_id: str,
    create_ts: int,
    packed_info: object,
    *,
    decoder_command: list[str] | None,
    hardlink_db_path: str | None,
    message_md5s: list[str],
    failures: list[str],
) -> dict[str, object] | None:
    """Export the image the message row refers to itself, or return None when no file of it is on this computer.

    A file that is there but cannot be used is listed in failures, unless a larger one was exported.
    """
    name = _reference_name(packed_info)
    if name is None:
        return None
    # WeChat names a conversation's attachment folder with the MD5 of its id: this locates files and protects nothing
    conversation_dir = hashlib.md5(conversation_id.encode("utf-8"), usedforsecurity=False).hexdigest()
    month = datetime.fromtimestamp(create_ts).strftime("%Y-%m")

    found: list[tuple[str, str, str, bytes]] = []
    skipped: list[tuple[str, str]] = []
    for image_size, suffix in _IMAGE_SIZES:
        path, problem = _validate_candidate_path(
            msg_root, ["attach", conversation_dir, month, "Img", f"{name}{suffix}.dat"]
        )
        if path is None:
            if problem != REASON_FILE_MISSING:
                skipped.append((image_size, problem))
            continue
        try:
            digest, header = _hash_file(path)
        except OSError:
            skipped.append((image_size, REASON_FILE_MISSING))
            continue
        found.append((image_size, path, digest, header))

    entry = _export_largest(
        found, dest_dir,
        decoder_command=decoder_command, hardlink_db_path=hardlink_db_path, message_md5s=message_md5s,
    ) if found else None
    order = [image_size for image_size, _ in _IMAGE_SIZES]
    used = order.index(entry["image_size"]) if entry and entry["status"] == "resolved" else len(order)
    failures.extend(
        f"{image_size} image file skipped: {reason}"
        for image_size, reason in skipped if order.index(image_size) < used
    )
    return entry


def _export_largest(
    found: list[tuple[str, str, str, bytes]],
    dest_dir: str,
    *,
    decoder_command: list[str] | None,
    hardlink_db_path: str | None,
    message_md5s: list[str],
) -> dict[str, object]:
    """One item for the files found (image_size, path, SHA-256, header), largest first."""
    attempts: list[dict[str, str]] = []
    for image_size, path, digest, header in found:
        ext = _detect_image_suffix(header)
        if ext is not None:
            entry = _copy_verified("image", path, dest_dir, Path(path).stem + ext, digest)
        elif decoder_command:
            known = _known_md5s(hardlink_db_path, message_md5s, os.path.basename(path))
            try:
                entry = _decode_candidate(decoder_command, path, digest, dest_dir, known)
            except DecodeFailure as failure:
                attempts.append({"image_size": image_size, "reason": failure.reason})
                continue
        else:
            continue
        # Only a resolved item is called a thumbnail; an unresolved one keeps kind "image"
        if image_size == "thumbnail" and entry["status"] == "resolved":
            entry = {**entry, "kind": "thumbnail"}
        return {**entry, "image_size": image_size, **({"decoder_failures": attempts} if attempts else {})}

    if attempts:
        first = attempts[0]
        return _item("image", "decoder_failed", first["reason"], image_size=first["image_size"],
                     decoder_failures=attempts)
    return _item("image", "encrypted_unsupported", REASON_ENCRYPTED_IMAGE, image_size=found[0][0])


def resolve_and_download_media(
    hardlink_db_path: str | None,
    msg_root: str,
    local_type: int,
    content: str | bytes | None,
    dest_dir: str,
    *,
    is_group: bool = False,
    conversation_id: str = "",
    create_ts: int = 0,
    packed_info: object = None,
    decoder_command: list[str] | None = None,
    failures: list[str] | None = None,
) -> list[dict[str, object]]:
    """Resolve a WeChat message's cached media and safely copy it to dest_dir.

    hardlink.db is asked first; for an image it does not resolve, the file reference in the message row
    (conversation_id, create_ts, packed_info) is followed, and an encrypted file goes to decoder_command.
    Image files that are there but cannot be used are appended to failures.
    """
    items = _resolve_from_content(hardlink_db_path, msg_root, local_type, content, dest_dir, is_group=is_group)
    base_type, _ = _split_msg_type(local_type)
    if base_type == 3 and not any(entry["status"] == "resolved" for entry in items):
        referenced = _resolve_row_reference(
            msg_root, dest_dir, conversation_id, create_ts, packed_info,
            decoder_command=decoder_command,
            hardlink_db_path=hardlink_db_path,
            message_md5s=_message_image_md5s(content, local_type, is_group),
            failures=[] if failures is None else failures,
        )
        if referenced is not None:
            return [referenced]
    return items


def _resolve_from_content(
    hardlink_db_path: str | None,
    msg_root: str,
    local_type: int,
    content: str | bytes | None,
    dest_dir: str,
    *,
    is_group: bool,
) -> list[dict[str, object]]:
    """What the message XML and hardlink.db resolve."""
    base_type, _ = _split_msg_type(local_type)
    if base_type not in (3, 43, 49):
        return [_item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)]

    root, xml_err = _parse_message_xml(content, local_type, is_group)
    if root is None:
        return [_item(None, "unsupported", xml_err or REASON_MALFORMED_XML)]

    if base_type == 49:
        appmsg = _find_tag(root, "appmsg")
        if appmsg is None or (appmsg.findtext("type") or "").strip() != "6":
            return [_item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)]
        file_md5 = (appmsg.findtext("md5") or "").strip().lower()
        if not file_md5:
            return _missing_key_item("file", hardlink_db_path)
        res = _lookup_hardlink(hardlink_db_path, "file_hardlink_info_v4", [[file_md5]])
        if isinstance(res, str):
            return [_item("file", "not_found", res)]
        dir_map, rows = res
        specs: list[tuple[list[str] | None, str]] = []
        for row_type, file_name, dir1, dir2 in rows:
            dir_name = dir_map.get(dir1) if row_type == 1 else dir_map.get(dir2) if row_type == 6 else None
            specs.append((["file", dir_name, file_name] if dir_name is not None else None, file_name))
        return [_resolve_group("file", specs, msg_root, dest_dir)]

    if base_type == 43:
        videomsg = _find_tag(root, "videomsg")
        if videomsg is None:
            return [_item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)]
        keys = list(dict.fromkeys(
            k for k in (
                (videomsg.attrib.get("md5") or "").strip().lower(),
                (videomsg.attrib.get("rawmd5") or "").strip().lower(),
            ) if k
        ))
        if not keys:
            return _missing_key_item("video", hardlink_db_path)
        res = _lookup_hardlink(hardlink_db_path, "video_hardlink_info_v4", [keys])
        if isinstance(res, str):
            return [_item("video", "not_found", res)]
        dir_map, rows = res
        if not rows:
            return [_item("video", "not_found", REASON_NO_HARDLINK_ROW)]

        video_specs: list[tuple[list[str] | None, str]] = []
        thumb_specs: list[tuple[list[str] | None, str]] = []
        for _, file_name, dir1, _ in rows:
            dir_name = dir_map.get(dir1)
            rel = ["video", dir_name, file_name] if dir_name is not None else None
            if isinstance(file_name, str) and file_name.lower().endswith(".jpg"):
                thumb_specs.append((rel, file_name))
            else:
                video_specs.append((rel, file_name))

        items: list[dict[str, object]] = []
        if video_specs:
            items.append(_resolve_group("video", video_specs, msg_root, dest_dir))
        if thumb_specs:
            items.append(_resolve_group("thumbnail", thumb_specs, msg_root, dest_dir))
        return items

    # base_type == 3 (image)
    img = _find_tag(root, "img")
    if img is None:
        return [_item(None, "unsupported", REASON_UNSUPPORTED_MESSAGE_TYPE)]
    img_md5 = (img.attrib.get("md5") or "").strip().lower()
    origin_md5 = (img.attrib.get("originsourcemd5") or "").strip().lower()
    if not img_md5 and not origin_md5:
        return _missing_key_item("image", hardlink_db_path)
    key_groups = [g for g in ([img_md5] if img_md5 else [], [origin_md5] if origin_md5 else []) if g]
    res = _lookup_hardlink(hardlink_db_path, "image_hardlink_info_v4", key_groups)
    if isinstance(res, str):
        return [_item("image", "not_found", res)]
    dir_map, rows = res
    specs = []
    for _, file_name, dir1, dir2 in rows:
        d1, d2 = dir_map.get(dir1), dir_map.get(dir2)
        specs.append((["attach", d1, d2, "Img", file_name] if d1 is not None and d2 is not None else None, file_name))
    return [_resolve_group("image", specs, msg_root, dest_dir, is_image=True)]
