"""Per-run snapshot directories: deletion at the end of a run and the sweep of leftovers from interrupted runs.

A run that is terminated (a caller's time limit, for example) executes no cleanup code, so its copy of
chat data stays in the temp folder until a later run sweeps it.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from readers.safe_copy import is_reparse_or_symlink

LEFTOVER_MIN_AGE_SECONDS = 3600
"""Well above the longest normal run (a few minutes), so a concurrent run's directory is not a candidate."""

_CLAIMED_SUFFIX = ".leftover"


@dataclass
class LeftoverReport:
    """What a sweep did; paths only, never file contents."""

    removed: int = 0
    not_removed: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any] | None:
        """The value for the output's `leftover_snapshots`, or None when there was nothing to sweep."""
        if not self.removed and not self.not_removed:
            return None
        return {"removed": self.removed, "not_removed": self.not_removed}


def entries_below(folder: str) -> Iterator[tuple[str, os.stat_result]]:
    """Everything below folder, without following links or junctions."""
    try:
        with os.scandir(folder) as found:
            paths = [entry.path for entry in found]
    except OSError:
        return
    for path in paths:
        try:
            # Not DirEntry.stat(): on Windows its size lags behind for a file that is still being written
            st = os.lstat(path)
        except OSError:
            continue
        yield path, st
        if stat.S_ISDIR(st.st_mode) and not is_reparse_or_symlink(st):
            yield from entries_below(path)


def _clear_read_only(root: str, root_st: os.stat_result) -> None:
    """Clear the read-only attribute in the folder: on a link itself, never on its target.

    Hard links share one attribute, so a file that also has a name outside the folder is left as it is.
    """
    found = [(root, root_st), *entries_below(root)]
    names_inside = Counter((st.st_dev, st.st_ino) for _, st in found)
    for path, st in found:
        if st.st_mode & stat.S_IWRITE:
            continue
        if not stat.S_ISDIR(st.st_mode) and names_inside[st.st_dev, st.st_ino] < st.st_nlink:
            continue
        with contextlib.suppress(OSError):
            os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IWRITE, follow_symlinks=False)


def remove_tree(path: str | Path) -> None:
    """Delete a folder that may hold read-only files or folders; what cannot be deleted stays, without an error."""
    root = os.fspath(path)
    try:
        st = os.lstat(root)
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode) and not is_reparse_or_symlink(st):
        _clear_read_only(root, st)
    shutil.rmtree(root, ignore_errors=True)


def remove_snapshot_dir(path: str | Path, failures: list[str]) -> None:
    """Delete this run's own snapshot directory; one that cannot be deleted is reported, not raised."""
    remove_tree(path)
    if os.path.lexists(path):
        failures.append(f"Temporary snapshot could not be deleted: {path}")


def sweep_leftovers(prefix: str) -> LeftoverReport:
    """Delete snapshot directories that earlier runs with this prefix left in the temp folder.

    Only real directories older than LEFTOVER_MIN_AGE_SECONDS are candidates. Each is renamed before it is
    deleted: Windows refuses to rename a directory while a file in it is open, so a directory that is still
    in use stays whole instead of losing part of its files. One that already has the new name was given up by
    its run, and a partial deletion renews its mtime, so it is a candidate at any age.
    """
    report = LeftoverReport()
    try:
        candidates = [p for p in Path(tempfile.gettempdir()).iterdir() if p.name.startswith(prefix)]
    except OSError:
        return report
    for path in candidates:
        try:
            if path.is_symlink() or path.is_junction() or not path.is_dir():
                continue
            claimed = path
            if not path.name.endswith(_CLAIMED_SUFFIX):
                if time.time() - path.stat().st_mtime < LEFTOVER_MIN_AGE_SECONDS:
                    continue
                claimed = path.rename(path.with_name(path.name + _CLAIMED_SUFFIX))
        except FileNotFoundError:
            continue  # another run swept it first
        except OSError:
            report.not_removed.append(str(path))
            continue
        remove_tree(claimed)
        if claimed.exists():
            report.not_removed.append(str(claimed))
        else:
            report.removed += 1
    return report
