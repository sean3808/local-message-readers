"""WeChat reader smoke: runs the real dependencies (local WeChat data + keys), asserting structure only, never content (issue #4).

Run this first after a WeChat upgrade. When the keys are missing it skips explicitly and explains how to fix that, never passing silently.

It also covers the two features that read WeChat's internal file layout: the backup snapshot and `download` (issue #21).
Every test here reports counts, booleans, exit codes, reason codes and timings only: a failed `assert` or an unexpected
exception would print names, ids, paths or message content, so failures go through `pytest.fail(..., pytrace=False)`.
"""

import contextlib
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import pytest
from conftest import real_smoke_settings, settings_args
from smoke_checks import check, counts_only, parse_output, silence_private_output
from wechat_cli.core.config import load_config
from wechat_cli.core.crypto import PAGE_SZ, decrypt_page, decrypt_wal, full_decrypt
from wechat_cli.core.key_utils import get_key_info, strip_key_metadata

from readers.wechat_store import TEMP_PREFIX
from readers.wechat_wal import read_file_shared, read_snapshot

KEYS = os.path.expanduser("~/.wechat-cli/all_keys.json")

pytestmark = pytest.mark.skipif(
    real_smoke_settings().get("wechat") is not True or not os.path.exists(KEYS),
    reason="Set wechat = true under [smoke] in settings.toml and confirm the WeChat keys file exists: with WeChat open, first run `uv run wechat-cli init --db-dir <xwechat_files\\<wxid>\\db_storage>`",
)

MESSAGE_KEYS = {"id", "conversation_id", "time", "timestamp", "sender_id", "sender", "is_self", "type", "text",
                "quoted", "mentions_me", "mentions_all"}

# How many times a database that changes while being compared is tried again
SNAPSHOT_ATTEMPTS = 5
# The download check samples the newest candidates among this many messages, stopping at the first success of each kind.
# An image counts as found when any size of it is on this computer, also encrypted; the image sample stays larger
# because an image may never have been downloaded here.
RECENT_LIMIT = 5000
SAMPLE_SIZE = {"file": 20, "image": 60}
# No decoder is configured here, so decoder_failed is not expected
FOUND_STATUSES = {"file": {"resolved"}, "image": {"resolved", "encrypted_unsupported"}}
FOUND_KINDS = {"file": {"file"}, "image": {"image", "thumbnail"}}
STATUS_CODES = {"resolved", "not_found", "ambiguous", "encrypted_unsupported", "decoder_failed", "unsupported"}
REASON_CODES = {
    "resolved", "hardlink_db_unavailable", "no_md5_in_message", "no_hardlink_row", "file_missing",
    "source_changed_during_copy", "symlink_rejected", "path_outside_msg_root", "dir2id_unresolved",
    "multiple_distinct_files", "encrypted_or_unrecognized_image", "unsupported_message_type", "malformed_message_xml",
    "decoder_not_started", "decoder_exit_nonzero", "decoder_timeout", "decoder_output_too_large", "decoder_no_output",
    "decoder_output_not_image", "decoder_output_truncated", "decoder_md5_mismatch",
}


@contextlib.contextmanager
def private_folder():
    """A temp folder of this test, deleted on exit; everything decrypted or downloaded stays inside one."""
    folder = tempfile.mkdtemp(prefix="wechat-smoke-")
    try:
        yield Path(folder)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.exists(folder):
            pytest.fail("a temp folder of the smoke test could not be deleted", pytrace=False)


def run(temp, *args):
    # The reader's decrypted files go to the temp folder of this test, so other runs on this computer do not show up there
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    # Always pass --settings pointing at a temporary empty settings file; never read the real settings.toml
    with tempfile.TemporaryDirectory(prefix="wechat-smoke-settings-") as folder:
        settings = settings_args(folder, archive_path=None, profile_dir=None, backup_dest=None)
        p = subprocess.run([sys.executable, "-m", "readers.wechat", *settings, *args],
                           capture_output=True, encoding="utf-8", env=env, check=False)
    return p.returncode, parse_output(args[0], p.returncode, p.stdout)


def leftover_count(temp):
    return len(glob.glob(os.path.join(glob.escape(str(temp)), TEMP_PREFIX + "*")))


def check_messages(command, messages):
    check(messages, f"{command}: no messages")
    missing, bad = set(), Counter()
    for m in messages:
        if not MESSAGE_KEYS <= m.keys():
            missing |= MESSAGE_KEYS - m.keys()
            continue
        bad["empty conversation_id"] += not m["conversation_id"]
        bad["mention flag"] += any(m[k] not in (True, False, None) for k in ("mentions_me", "mentions_all"))
        quoted = m["quoted"]
        if quoted is None:
            continue
        if quoted.keys() != {"author", "time", "text", "is_self"}:
            bad["quoted keys"] += 1
            continue
        bad["quoted value type"] += not all(isinstance(quoted[k], str | None) for k in ("author", "time", "text"))
        bad["quoted is_self"] += quoted["is_self"] not in (True, False, None)
    check(not missing, f"{command}: keys missing from messages: {sorted(missing)}")
    check(not +bad, f"{command}: of {len(messages)} messages, {dict(+bad)}")
    stamps = [m["timestamp"] for m in messages]
    check(stamps == sorted(stamps), f"{command}: messages are not ordered by timestamp")


@counts_only
def test_conversations_messages_search():
    with private_folder() as temp:
        code, out = run(temp, "conversations", "--limit", "10")
        check(code == 0, f"conversations: exit {code}")
        convs = out["conversations"]
        without_id = sum(not c["id"] for c in convs)
        check(convs and not without_id, f"conversations: {len(convs)} listed, {without_id} without an id")

        code, out = run(temp, "messages", convs[0]["id"], "--limit", "20")
        check(code == 0, f"messages: exit {code}")
        check(out["conversation"]["id"] == convs[0]["id"], "messages: another conversation was returned")
        check(out["failures"] == [], f"messages: {len(out['failures'])} failures")
        check_messages("messages", out["messages"])

        # U+7684, a very common Chinese character, so a search over real data is likely to hit
        code, out = run(temp, "search", "\u7684", "--limit", "5")
        check(code == 0, f"search: exit {code}")
        check(out["failures"] == [], f"search: {len(out['failures'])} failures")
        check_messages("search", out["messages"])

        code, out = run(temp, "recent", "--since", "2000-01-01", "--limit", "5")
        check(code == 0, f"recent: exit {code}")
        check(out["failures"] == [], f"recent: {len(out['failures'])} failures")
        check(out["truncated"] is True, "recent: not reported as truncated")
        check_messages("recent", out["messages"])
        check(len(out["messages"]) == 5, f"recent: {len(out['messages'])} messages for a limit of 5")

        leftovers = leftover_count(temp)
        check(not leftovers, f"the decrypted cache should be deleted after every run: {leftovers} left")


@counts_only
def test_unknown_conversation_is_an_error():
    with private_folder() as temp:
        code, out = run(temp, "messages", "nonexistent-conversation-zzz")
        check(code == 1 and "error" in out, f"unknown conversation: exit {code}, error reported {'error' in out}")


def _source_digest(db):
    """Digest of a database and its WAL as stored. Sizes and mtimes can stay equal across a write on Windows."""
    digests = []
    for path in (db, Path(f"{db}-wal")):
        digests.append(hashlib.sha256(read_file_shared(path)).digest() if path.exists() else None)
    return digests


def _snapshot_matches_upstream(db, key, folder):
    """Whether the decrypted backup snapshot is byte-identical to the upstream decryption of the same database."""
    snapshot, upstream = folder / "snapshot.db", folder / "upstream.db"
    try:
        pages = read_snapshot(db)
        with open(snapshot, "wb") as f:
            for pgno, start in enumerate(range(0, len(pages), PAGE_SZ), start=1):
                f.write(decrypt_page(key, pages[start:start + PAGE_SZ], pgno))
        full_decrypt(str(db), str(upstream), key)
        decrypt_wal(f"{db}-wal", str(upstream), key)
        return snapshot.read_bytes() == upstream.read_bytes()
    finally:
        snapshot.unlink(missing_ok=True)
        upstream.unlink(missing_ok=True)


def _compare_database(db, key, folder):
    """"identical", "different", an exception class name, or "never_held_still"."""
    unreadable = None
    for _ in range(SNAPSHOT_ATTEMPTS):
        try:
            with silence_private_output():
                before = _source_digest(db)
                try:
                    verdict = "identical" if _snapshot_matches_upstream(db, key, folder) else "different"
                except Exception as e:  # noqa: BLE001
                    verdict = type(e).__name__
                if _source_digest(db) == before:
                    return verdict
            unreadable = None
        except OSError as e:  # may be being replaced right now: retry, and report it if it lasts
            unreadable = type(e).__name__
        time.sleep(1)
    return unreadable or "never_held_still"


@counts_only
def test_backup_snapshot_matches_upstream_decryption():
    started = time.monotonic()
    with silence_private_output():
        db_dir = Path(load_config()["db_dir"])
        with open(KEYS, encoding="utf-8") as f:
            keys = strip_key_metadata(json.load(f))
    databases = sorted(db_dir.rglob("*.db"))
    verdicts = Counter()
    with private_folder() as folder:
        for db in databases:
            info = get_key_info(keys, str(db.relative_to(db_dir)))
            verdicts[_compare_database(db, bytes.fromhex(info["enc_key"]), folder) if info else "no_key"] += 1

    summary = f"{len(databases)} databases, {dict(verdicts)}, {time.monotonic() - started:.1f} s"
    print(f"\nsnapshot check: {summary}")
    if not databases or set(verdicts) - {"identical", "never_held_still", "no_key"}:
        pytest.fail(f"backup snapshot check: {summary}", pytrace=False)
    if set(verdicts) != {"identical"}:
        pytest.skip(f"backup snapshot not verified: {summary}")


def _candidate_kind(message):
    if message["type"] == "\u56fe\u7247":  # the upstream label of an image
        return "image"
    if message["type"] == "\u94fe\u63a5/\u6587\u4ef6" and message["text"].startswith("[\u6587\u4ef6]"):
        return "file"
    return None


def _try_download(temp, message, kind):
    """Download one candidate. Returns (found, violates_contract, outcome labels made of status and reason codes)."""
    dest = Path(tempfile.mkdtemp(dir=temp))
    try:
        code, out = run(temp, "download", str(message["id"]), "--conversation", message["conversation_id"],
                        "--to", str(dest), "--time", message["time"])
        if "items" not in out:
            return False, any(dest.iterdir()), ["error"]
        items = out["items"]
        resolved = [item for item in items if item["status"] == "resolved"]
        written = sorted(path.name for path in dest.iterdir())
        # Bytes are written for resolved items only, and the exit code says whether there is one
        violates = written != sorted(item["name"] for item in resolved) or (code == 0) != bool(resolved)
        found = any(item["kind"] in FOUND_KINDS[kind] and item["status"] in FOUND_STATUSES[kind] for item in items)
        labels = [f"{item['status'] if item['status'] in STATUS_CODES else 'unknown'}/"
                  f"{item['reason'] if item['reason'] in REASON_CODES else 'unknown'}" for item in items]
        return found, violates, labels
    finally:
        shutil.rmtree(dest, ignore_errors=True)


@counts_only
def test_download_finds_cached_media():
    started = time.monotonic()
    with private_folder() as temp:
        code, out = run(temp, "recent", "--since", "2000-01-01", "--limit", str(RECENT_LIMIT))
        if code != 0:
            pytest.fail(f"download check: recent exited with {code}", pytrace=False)
        candidates = {kind: [] for kind in SAMPLE_SIZE}
        for message in reversed(out["messages"]):  # newest first
            kind = _candidate_kind(message)
            if kind and len(candidates[kind]) < SAMPLE_SIZE[kind]:
                candidates[kind].append(message)

        tried, outcomes = dict.fromkeys(SAMPLE_SIZE, 0), {kind: Counter() for kind in SAMPLE_SIZE}
        found, violations = dict.fromkeys(SAMPLE_SIZE, False), 0
        for kind, messages in candidates.items():
            for message in messages:
                found[kind], violates, labels = _try_download(temp, message, kind)
                tried[kind] += 1
                outcomes[kind].update(labels)
                violations += violates
                if found[kind]:
                    break
        leftovers = leftover_count(temp)

    summary = "; ".join(
        f"{kind}: tried {tried[kind]} of {len(candidates[kind])} candidates, found {found[kind]}, {dict(outcomes[kind])}"
        for kind in SAMPLE_SIZE
    )
    summary += f"; contract violations {violations}; leftovers {leftovers}; {time.monotonic() - started:.1f} s"
    print(f"\ndownload check: {summary}")
    if violations or leftovers or any(candidates[kind] and not found[kind] for kind in SAMPLE_SIZE):
        pytest.fail(f"download check: {summary}", pytrace=False)
    if not all(found.values()):
        pytest.skip(f"download not verified, no candidate of a kind: {summary}")
