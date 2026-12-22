"""Safe export of a local source file into a destination folder, shared by the readers that download media."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

REASON_RESOLVED = "resolved"
REASON_FILE_MISSING = "file_missing"
REASON_SOURCE_CHANGED = "source_changed_during_copy"
REASON_SYMLINK_REJECTED = "symlink_rejected"
REASON_UNSUPPORTED_MESSAGE_TYPE = "unsupported_message_type"

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_CHUNK_SIZE = 1024 * 1024


def item(kind: str | None, status: str, reason: str, **extra: object) -> dict[str, object]:
    return {"kind": kind, "status": status, "reason": reason, **extra}


def is_safe_component(part: str | None) -> bool:
    if not part or not isinstance(part, str):
        return False
    if part in (".", ".."):
        return False
    if "/" in part or "\\" in part or ":" in part or "\x00" in part:
        return False
    return os.path.splitdrive(part)[0] == ""


def norm_compare_path(path: str) -> str:
    """Normalize a path for safe prefix/containment comparison on Windows (stripping \\\\?\\ prefixes)."""
    real = os.path.realpath(path)
    if real.upper().startswith("\\\\?\\UNC\\"):
        real = "\\\\" + real[8:]
    elif real.startswith("\\\\?\\"):
        real = real[4:]
    return os.path.normcase(real)


def is_inside_root(candidate: str, root: str) -> bool:
    norm_root = norm_compare_path(root)
    norm_cand = norm_compare_path(candidate)
    try:
        common = os.path.commonpath([norm_root, norm_cand])
    except ValueError:
        return False
    return common == norm_root and norm_cand != norm_root


def is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def is_at_or_inside(candidate: str, root: str) -> bool:
    return norm_compare_path(candidate) == norm_compare_path(root) or is_inside_root(candidate, root)


def with_link_targets(protected_roots: list[str], scan_parents: list[str]) -> list[str]:
    """The protected folders, plus the targets of links that are direct children of a folder in `scan_parents`."""
    roots = list(protected_roots)
    for parent in scan_parents:
        if os.path.isdir(parent):
            try:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        try:
                            st = os.lstat(entry.path)
                        except OSError:
                            continue
                        if is_reparse_or_symlink(st):
                            roots.append(os.path.realpath(entry.path))
            except OSError:
                pass
    return roots


def check_dest_dir(dest_dir: str, protected_roots: list[str], scan_parents: list[str], protected_label: str) -> None:
    """Require dest_dir to be an existing directory outside the protected folders.

    The targets of links that are direct children of a folder in `scan_parents` are protected too.
    """
    if not os.path.isdir(dest_dir):
        raise ValueError(f"Destination is not an existing directory: {dest_dir}")
    if any(is_at_or_inside(dest_dir, root) for root in with_link_targets(protected_roots, scan_parents)):
        raise ValueError(f"Destination must not be inside the {protected_label}")


def hash_file(path: str) -> tuple[str, bytes]:
    """The SHA-256 of a file and its first 12 bytes."""
    hasher = hashlib.sha256()
    header = b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_CHUNK_SIZE)
            if not chunk:
                break
            if len(header) < 12:
                header += chunk[: 12 - len(header)]
            hasher.update(chunk)
    return hasher.hexdigest(), header


def open_unique_dest(dest_dir: str, dest_name: str):
    """Exclusively create dest_name in dest_dir, adding ` (1)`, ` (2)`... so nothing is overwritten."""
    if not is_safe_component(dest_name):
        raise ValueError(f"Unsafe destination filename: {dest_name}")
    original = Path(dest_name)
    number = 0
    while True:
        candidate_name = original.name if number == 0 else f"{original.stem} ({number}){original.suffix}"
        dest_path = os.path.join(dest_dir, candidate_name)
        if not is_inside_root(dest_path, dest_dir):
            raise ValueError(f"Destination escapes --to directory: {candidate_name}")
        try:
            return candidate_name, dest_path, open(dest_path, "xb")
        except FileExistsError:
            number += 1


def copy_verified(kind: str, src_path: str, dest_dir: str, dest_name: str, expected_digest: str) -> dict[str, object]:
    """Copy src_path into dest_dir and keep the copy only if the source stayed stable and matches expected_digest."""
    dest_path: str | None = None
    committed = False
    try:
        stat_before = os.stat(src_path)
        actual_name, dest_path, dst_f = open_unique_dest(dest_dir, dest_name)
        copy_hasher = hashlib.sha256()
        total_bytes = 0
        with dst_f, open(src_path, "rb") as src_f:
            fstat_before = os.fstat(src_f.fileno())
            while True:
                chunk = src_f.read(_CHUNK_SIZE)
                if not chunk:
                    break
                dst_f.write(chunk)
                copy_hasher.update(chunk)
                total_bytes += len(chunk)
            fstat_after = os.fstat(src_f.fileno())
        stat_after = os.stat(src_path)

        stat_ok = (stat_before.st_size, stat_before.st_mtime_ns) == (stat_after.st_size, stat_after.st_mtime_ns)
        fstat_ok = (fstat_before.st_size, fstat_before.st_mtime_ns) == (fstat_after.st_size, fstat_after.st_mtime_ns)
        digest_ok = copy_hasher.hexdigest() == expected_digest
        if stat_ok and fstat_ok and digest_ok:
            committed = True
            return item(
                kind,
                "resolved",
                REASON_RESOLVED,
                name=actual_name,
                path=dest_path,
                size=total_bytes,
            )
    except Exception:  # noqa: BLE001
        pass
    finally:
        if not committed and dest_path and os.path.exists(dest_path):
            os.unlink(dest_path)
    return item(kind, "not_found", REASON_SOURCE_CHANGED)
