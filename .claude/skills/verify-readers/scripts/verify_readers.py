"""Drive the readers on real local data and check them against the raw databases.

  uv run python .claude/skills/verify-readers/scripts/verify_readers.py doctor
  uv run python .claude/skills/verify-readers/scripts/verify_readers.py check   [--channel C]... [--days N] [--tree DIR]
  uv run python .claude/skills/verify-readers/scripts/verify_readers.py compare --base REF [--channel C]... [--days N] [--tree DIR]

`check` compares what the commands print with an answer computed from the raw rows, without the readers'
own normalization. `compare` runs the commands of two versions on the same frozen copy and compares the JSON.

Reports hold check names, counts and booleans only. Copies of private data live in one temp folder, which
is deleted at the end. The real archive, settings file and chat data are never written.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))

CHANNELS = ("teams", "line", "wechat")
WORK_PREFIX = "verify-readers-"
NO_LIMIT = "1000000"
# Differ between two runs on the same data
VOLATILE = {"refresh", "backup", "last_seen", "leftover_snapshots"}


class Report:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def add(self, channel: str, name: str, ok: bool, **counts) -> None:
        self.rows.append({"channel": channel, "check": name, "ok": bool(ok), **counts})
        numbers = " ".join(f"{k}={v}" for k, v in counts.items())
        print(f"{'PASS' if ok else 'FAIL'} {channel}: {name} {numbers}", flush=True)

    def error(self, channel: str, exc: BaseException) -> None:
        """An exception text can quote private data: report the class and the line only."""
        tb, line = exc.__traceback__, 0
        while tb:
            if tb.tb_frame.f_code.co_filename == __file__:
                line = tb.tb_lineno
            tb = tb.tb_next
        self.add(channel, f"finished without {type(exc).__name__} at line {line}", False)


class Reader:
    """Runs one channel's commands from a source tree, on inputs inside the work folder."""

    def __init__(self, channel: str, tree: Path, work: Path, inputs: list[str], label: str) -> None:
        self.channel, self.tree = channel, tree
        folder = work / f"{channel}-{label}"
        folder.mkdir()
        settings = folder / "settings.toml"
        settings.write_text(f"archive_path = {json.dumps(str(folder / 'archive.db'))}\n", encoding="utf-8")
        key = Path(os.environ["LOCALAPPDATA"]) / "local-message-readers" / "line-key-cache.bin"
        if channel == "line" and key.exists():
            shutil.copy2(key, folder)
        self.common = ["--settings", str(settings), *inputs]
        self.fresh = channel == "wechat"

    def run(self, *args: str) -> dict:
        refresh = [] if self.channel == "wechat" else ["--no-refresh" if self.fresh else "--refresh"]
        command = [sys.executable, "-X", "utf8", "-m", f"readers.{self.channel}", *self.common, *args, *refresh]
        done = subprocess.run(command, cwd=self.tree, capture_output=True, encoding="utf-8", check=False)
        self.fresh = True
        try:
            return {**json.loads(done.stdout), "exit": done.returncode}
        except ValueError:
            return {"exit": done.returncode, "error": "stdout is not JSON"}


# Raw answers: {(conversation id, message id, milliseconds): (sender id or None, plain text or None)}


def raw_teams(profile: Path, since_ms: float) -> dict:
    from ccl_chromium_reader.ccl_chromium_indexeddb import WrappedIndexDB

    base = profile / "IndexedDB"
    blob = base / "https_teams.live.com_0.indexeddb.blob"
    newest: dict = {}
    quiet = io.StringIO()
    with (
        contextlib.redirect_stdout(quiet),
        contextlib.redirect_stderr(quiet),
        WrappedIndexDB(base / "https_teams.live.com_0.indexeddb.leveldb", blob if blob.exists() else None) as db,
    ):
        database = next(i for i in db.database_ids if ":replychain-manager:" in i.name)
        for record in db[database].get_object_store_by_name("replychains").iterate_records():
            key = tuple(getattr(part, "value", part) for part in record.key.value)
            if key not in newest or record.ldb_seq_no > newest[key][0]:
                newest[key] = (record.ldb_seq_no, record.value)
    rows = {}
    for key, (_, chain) in newest.items():
        for message in ((chain or {}).get("messageMap") or {}).values():
            ms = float(message.get("originalArrivalTime") or 0)
            if message.get("id") in (None, "-1") or ms < since_ms:
                continue
            content = message.get("content")
            plain = (
                isinstance(content, str)
                and content.strip()
                and not set(content) & set("<>&\r\n\t\xa0")
                and "  " not in content
                and message.get("messageType") == "Text"
                and not message.get("deletionInfo")
                and not (message.get("properties") or {}).get("deletetime")
            )
            rows[key[0], str(message["id"]), int(ms)] = (message.get("creator"), content.strip() if plain else None)
    return rows


def raw_line(db_path: Path, cache: Path, since_ms: float) -> dict:
    from readers.line.db import open_line_snapshot

    with open_line_snapshot(db_path, cache, failures=[]) as conn:
        parents = {r["_threadMid"]: r["_chatMid"] for r in conn.execute("SELECT _threadMid, _chatMid FROM _squareThread")}
        official = {r["_mid"] for r in conn.execute("SELECT _mid FROM _contact WHERE _userType = 2")}
        rows = conn.execute(
            f"SELECT _id, _chatId, _from, _createdTime, _text, _contentType FROM _message WHERE _createdTime >= {int(since_ms)}"
        )
        return {
            (parents.get(r["_chatId"], r["_chatId"]), str(r["_id"]), int(r["_createdTime"])): (
                r["_from"], r["_text"] if r["_contentType"] == 0 else None
            )
            for r in rows
            if r["_chatId"] not in official
        }


def raw_wechat(since_ms: float, end_ms: float) -> dict:
    from readers.wechat_store import WeChatCliStore

    result = {}
    with contextlib.redirect_stdout(io.StringIO()), WeChatCliStore.open() as store:
        shards, failures = store.open_message_shards()
        if failures:
            raise RuntimeError("a message shard could not be opened")
        for _, path in shards:
            with contextlib.closing(sqlite3.connect(path)) as conn:
                users = {f"Msg_{hashlib.md5(u.encode()).hexdigest()}": u for (u,) in conn.execute("SELECT user_name FROM Name2Id") if u}
                senders = dict(conn.execute("SELECT rowid, user_name FROM Name2Id"))
                for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'Msg\\_%' ESCAPE '\\' AND type = 'table'").fetchall():
                    user = users.get(table)
                    if not user or user.startswith("gh_") or user in ("brandsessionholder", "brandservicesessionholder"):
                        continue
                    for local_id, kind, seconds, sender, content, packed in conn.execute(
                        f"SELECT local_id, local_type, create_time, real_sender_id, message_content, WCDB_CT_message_content "
                        f"FROM [{table}] WHERE create_time >= ? AND create_time <= ?", (since_ms / 1000, end_ms / 1000)
                    ):
                        group = "@chatroom" in user
                        plain = kind == 1 and not group and not packed and isinstance(content, str)
                        result[user, str(local_id), seconds * 1000] = (None if group else senders.get(sender), content if plain else None)
    return result


def keys_of(messages: list[dict]) -> dict:
    return {(m["conversation_id"], str(m["id"]), round(m["timestamp"] * 1000)): m for m in messages}


def check_channel(report: Report, reader: Reader, raw, since: str, end_ms: float) -> None:
    channel = reader.channel
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(raw)
        recent = reader.run("recent", "--since", since, "--limit", NO_LIMIT)
        truth = waiting.result()
    if channel == "wechat":  # read live, so drop what arrived during the run
        recent["messages"] = [m for m in recent.get("messages", []) if m["timestamp"] * 1000 <= end_ms]
    got = keys_of(recent.get("messages", []))
    report.add(channel, "recent succeeds with no failures", recent["exit"] == 0 and not recent.get("failures") and not recent.get("truncated"),
               exit=recent["exit"], failures=len(recent.get("failures") or []))
    report.add(channel, "recent returns exactly the raw messages", bool(truth) and got.keys() == truth.keys(),
               raw=len(truth), missing=len(truth.keys() - got.keys()), extra=len(got.keys() - truth.keys()))
    both = got.keys() & truth.keys()
    senders = [k for k in both if truth[k][0]]
    report.add(channel, "senders equal the raw senders", bool(senders) and all(got[k]["sender_id"] == truth[k][0] for k in senders),
               compared=len(senders), wrong=sum(got[k]["sender_id"] != truth[k][0] for k in senders))
    # A quoted original is put in front of the message's own text
    texts = [k for k in both if truth[k][1] and not got[k].get("quoted")]
    report.add(channel, "plain texts equal the raw texts", bool(texts) and all(got[k]["text"] == truth[k][1] for k in texts),
               compared=len(texts), wrong=sum(got[k]["text"] != truth[k][1] for k in texts))
    if not truth:
        return

    busiest = Counter(k[0] for k in truth).most_common(1)[0][0]
    one = reader.run("messages", busiest, "--start", since, "--limit", NO_LIMIT)
    want = {k for k in truth if k[0] == busiest}
    have = {k for k in keys_of(one.get("messages", [])) if k[2] <= end_ms}
    report.add(channel, "messages returns the whole busiest conversation", one["exit"] == 0 and have == want,
               raw=len(want), missing=len(want - have), extra=len(have - want))

    listed = {c["id"] for c in reader.run("conversations", "--limit", NO_LIMIT).get("conversations", [])}
    active = {k[0] for k in truth}
    report.add(channel, "conversations lists every active conversation", active <= listed, raw=len(active), missing=len(active - listed))

    words = {}
    for key in sorted(texts, key=lambda k: k[2], reverse=True):
        if 4 <= len(truth[key][1]) <= 40 and "\n" not in truth[key][1] and not truth[key][1].startswith("-"):
            words.setdefault(truth[key][1], key)
        if len(words) == 3:
            break
    found = 0
    for word, key in words.items():
        found += key in keys_of(reader.run("search", word, "--start", since, "--limit", NO_LIMIT).get("messages", []))
    report.add(channel, "search finds messages picked from the raw data", bool(words) and found == len(words), searched=len(words), found=found)


def stripped(value):
    if isinstance(value, dict):
        return {k: stripped(v) for k, v in value.items() if k not in VOLATILE}
    return [stripped(v) for v in value] if isinstance(value, list) else value


def compare_channel(report: Report, old: Reader, new: Reader, since: str, until: str) -> None:
    channel = new.channel
    commands = [("recent", "--since", since, "--limit", NO_LIMIT), ("conversations", "--limit", NO_LIMIT),
                ("search", "http", "--start", since, "--end", until, "--limit", NO_LIMIT)]
    if channel == "wechat":  # recent and conversations have no end time, and the source is live
        commands = commands[2:]
        ids = [c["id"] for c in new.run("conversations", "--limit", "10").get("conversations", [])]
        commands += [("messages", i, "--start", since, "--end", until, "--limit", NO_LIMIT) for i in ids]
    for command in commands:
        a, b = old.run(*command), new.run(*command)
        rows_a, rows_b = (stripped(x.get("messages", x.get("conversations", []))) for x in (a, b))
        same = stripped(a) == stripped(b) and a["exit"] == 0
        report.add(channel, f"{command[0]} prints the same as the base", same, exit=b["exit"], base_rows=len(rows_a), rows=len(rows_b),
                   different=sum(x != y for x, y in zip(rows_a, rows_b)))


def frozen_inputs(channel: str, work: Path) -> tuple[list[str], Path | None]:
    """Copy the channel's source once, so every run in this session reads the same data. WeChat is read live."""
    if channel == "teams":
        from readers.teams.snapshot import _copy_cache_snapshot, get_tfl_profile_dir

        profile = work / "teams-profile"
        copy = work / "teams-copy"
        copy.mkdir()
        leveldb, blob = _copy_cache_snapshot(get_tfl_profile_dir(), str(copy))
        target = profile / "IndexedDB"
        target.mkdir(parents=True)
        leveldb.rename(target / "https_teams.live.com_0.indexeddb.leveldb")
        if blob:
            blob.rename(target / "https_teams.live.com_0.indexeddb.blob")
        return ["--profile-dir", str(profile)], profile
    if channel == "line":
        from readers.line.db import resolve_line_db_path

        source = resolve_line_db_path()
        target = work / "line-db"
        target.mkdir()
        for suffix in ("", "-wal", "-shm"):
            if Path(f"{source}{suffix}").exists():
                shutil.copy2(f"{source}{suffix}", target)
        return ["--db-path", str(target / source.name)], target / source.name
    return [], None


def extract_base(ref: str, work: Path) -> Path:
    tree = work / "base"
    tree.mkdir()
    archive = subprocess.run(["git", "archive", ref, "readers"], cwd=REPO, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(tree, filter="data")
    return tree


def available() -> dict[str, bool]:
    from readers.line.db import get_default_line_db_dir
    from readers.teams.snapshot import get_tfl_profile_dir

    return {
        "teams": (get_tfl_profile_dir() / "IndexedDB").is_dir(),
        "line": any(get_default_line_db_dir().glob("*.edb")),
        "wechat": (Path.home() / ".wechat-cli" / "all_keys.json").is_file(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("doctor", "check", "compare"))
    parser.add_argument("--channel", action="append", choices=CHANNELS, help="default: all three")
    parser.add_argument("--days", type=int, default=14, help="how far back to read (default 14)")
    parser.add_argument("--tree", type=Path, default=REPO, help="folder that holds the `readers` package to test")
    parser.add_argument("--base", help="commit to compare with")
    parser.add_argument("--out", type=Path, help="report file (default: a new one under %%TEMP%%/verify-readers-evidence)")
    args = parser.parse_args()
    if args.mode == "compare" and not args.base:
        parser.error("compare needs --base")

    present = available()
    if args.mode == "doctor":
        for channel, ok in present.items():
            print(f"{'ready' if ok else 'NOT READY'} {channel}")
        return 0 if all(present[c] for c in args.channel or CHANNELS) else 1

    now = datetime.now().astimezone()
    since_time = (now - timedelta(days=args.days)).replace(microsecond=0)
    since, until, since_ms, end_ms = since_time.isoformat(), now.isoformat(timespec="seconds"), since_time.timestamp() * 1000, now.timestamp() * 1000
    report, work = Report(), Path(tempfile.mkdtemp(prefix=WORK_PREFIX))
    started = time.monotonic()
    try:
        base = extract_base(args.base, work) if args.mode == "compare" else None
        for channel in args.channel or CHANNELS:
            if not present[channel]:
                report.add(channel, "data is on this computer", False)
                continue
            try:
                inputs, source = frozen_inputs(channel, work)
                reader = Reader(channel, args.tree.resolve(), work, inputs, "new")
                if base:
                    compare_channel(report, Reader(channel, base, work, inputs, "base"), reader, since, until)
                    continue
                raw = {
                    "teams": lambda s=source: raw_teams(s, since_ms),
                    "line": lambda s=source: raw_line(s, work / "line-new" / "line-key-cache.bin", since_ms),
                    "wechat": lambda: raw_wechat(since_ms, end_ms),
                }[channel]
                check_channel(report, reader, raw, since, end_ms)
            except Exception as exc:  # noqa: BLE001
                report.error(channel, exc)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        report.add("all", "private copies deleted", not work.exists())

    failed = sum(not r["ok"] for r in report.rows)
    out = args.out or Path(tempfile.gettempdir()) / "verify-readers-evidence" / f"{now:%Y%m%d-%H%M%S}-{args.mode}-{os.getpid()}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"mode": args.mode, "base": args.base, "days": args.days, "at": until, "checks": report.rows}, indent=1), encoding="utf-8")
    print(f"{'FAILED ' + str(failed) if failed else 'ALL PASSED'} of {len(report.rows)} checks in {time.monotonic() - started:.0f}s; report: {out}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
