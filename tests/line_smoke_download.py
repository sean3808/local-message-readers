"""The `download` check of the LINE smoke test (issue #96).

Kept apart from test_line_smoke.py, which reads the real settings file at import.
Everything reported here is a count, a boolean or a status or reason code.
"""

import contextlib
import glob
import os
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path

import pytest
from smoke_checks import check

from readers.line.db import TEMP_PREFIX
from readers.line.download import _SAVED_PATH_KEYS, _check_source, _json_dict, _original_size
from readers.line.extract import read_message_row
from readers.safe_copy import hash_file

KINDS = ("file", "image")
# Saved files are looked for among this many of the newest messages
RECENT_MESSAGES = 5000
# Per kind: how many saved files are tried, and how many verified copies are enough
SAMPLE_SIZE = 20
WANTED = 3


@contextlib.contextmanager
def private_folder():
    """A temp folder of this test, deleted on exit; the archive, snapshot and copies stay inside it."""
    folder = tempfile.mkdtemp(prefix="line-smoke-")
    try:
        yield Path(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.exists(folder):
            pytest.fail("a temp folder of the smoke test could not be deleted", pytrace=False)


def _saved_path(row):
    """The saved copy that the reader would accept as a source for this message row, or None.

    A copy without the original's size is refused by the reader, which may then use the original of a sent
    file: that download would not be a copy of the saved file.
    """
    try:
        info = _json_dict(row["_contentInfo"])
    except (TypeError, ValueError):
        return None
    size = _original_size(row["_contentMetadata"], info, lambda problem: None)
    for key in _SAVED_PATH_KEYS:
        raw = info.get(key)
        if isinstance(raw, str) and raw:
            path, _ = _check_source(raw, None)
            with contextlib.suppress(OSError):
                if path is not None and os.stat(path).st_size == size:
                    return path
    return None


def saved_candidates(conn, messages):
    """{kind: [(message, saved path)]} of the newest messages with a saved copy on this computer."""
    candidates = {kind: [] for kind in KINDS}
    for message in reversed(messages[-RECENT_MESSAGES:]):
        kind = message["type"]
        if kind not in candidates or len(candidates[kind]) >= SAMPLE_SIZE:
            continue
        row = read_message_row(conn, message["conversation_id"], message["id"])
        path = _saved_path(row) if row is not None else None
        if path is not None:
            candidates[kind].append((message, path))
    return candidates


def _try_download(temp, download, message, saved):
    """Download one candidate and compare the copy with the saved file by hash.

    Returns (verified, differs, violates_contract, outcome labels: status and reason codes, then identical or different).
    """
    dest = Path(tempfile.mkdtemp(dir=temp))
    try:
        code, out = download(message, dest)
        items = out.get("items")
        resolved = [item for item in items or [] if item["status"] == "resolved"]
        written = sorted(path.name for path in dest.iterdir())
        # Bytes are written for resolved items only, and the exit code says whether there is one
        violates = written != sorted(item["name"] for item in resolved) or (code == 0) != bool(resolved)
        labels = ["error"] if items is None else [f"{item['status']}/{item['reason']}" for item in items]
        if violates or not resolved:
            return False, False, violates, labels
        expected, _ = hash_file(saved)
        identical = all(hash_file(str(dest / item["name"]))[0] == expected for item in resolved)
        return identical, not identical, violates, [*labels, "identical" if identical else "different"]
    finally:
        shutil.rmtree(dest, ignore_errors=True)


def verify_downloads(temp, candidates, download):
    """Download saved files with download(message, dest) -> (exit code, output) and compare the copies.

    Fails when a copy differs from the saved file, when a kind has saved files but none could be verified,
    on a broken output contract or on a snapshot left in temp; skips when there is no saved file at all.
    """
    started = time.monotonic()
    tried, verified = dict.fromkeys(candidates, 0), dict.fromkeys(candidates, 0)
    outcomes = {kind: Counter() for kind in candidates}
    violations, differs = 0, False
    for kind, found in candidates.items():
        for message, saved in found:
            if verified[kind] >= WANTED:
                break
            matched, mismatched, violates, labels = _try_download(temp, download, message, saved)
            tried[kind] += 1
            verified[kind] += matched
            differs = differs or mismatched
            violations += violates
            outcomes[kind].update(labels)
    leftovers = len(glob.glob(os.path.join(glob.escape(str(temp)), TEMP_PREFIX + "*")))

    summary = "; ".join(
        f"{kind}: {len(found)} with a saved file, tried {tried[kind]}, verified {verified[kind]}, {dict(outcomes[kind])}"
        for kind, found in candidates.items()
    )
    summary += f"; contract violations {violations}; leftovers {leftovers}; {time.monotonic() - started:.1f} s"
    print(f"\ndownload check: {summary}")
    unverified = any(found and not verified[kind] for kind, found in candidates.items())
    check(not (differs or unverified or violations or leftovers), f"download check: {summary}")
    if not any(candidates.values()):
        pytest.skip(f"download not verified, no recent message has a saved file on this computer: {summary}")
