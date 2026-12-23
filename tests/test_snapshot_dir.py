"""Snapshot directory cleanup and the sweep of leftovers from interrupted runs (#61). All data is fictional."""

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from conftest import settings_args
from wechat_fakes import FakeWeChatStore

from readers import wechat
from readers.archive import Archive
from readers.line.db import TEMP_PREFIX as LINE_PREFIX
from readers.refresh import RefreshOutcome, run_refresh
from readers.snapshot_dir import LEFTOVER_MIN_AGE_SECONDS, remove_snapshot_dir, sweep_leftovers
from readers.teams.cli import main as teams_main
from readers.teams.snapshot import SnapshotError, ingest_cache, read_cache_messages
from readers.wechat_decoder import attempt_folder
from readers.wechat_store import TEMP_PREFIX as WECHAT_PREFIX
from readers.wechat_store import PlaintextCleanupError, WeChatCliStore

PREFIX = "teams-reader-"


def _snapshot(name: str, *, age: float) -> Path:
    path = Path(tempfile.gettempdir()) / name
    (path / "leveldb").mkdir(parents=True)
    (path / "leveldb" / "000001.ldb").write_text("fictional", encoding="utf-8")
    stamp = path.stat().st_mtime - age
    os.utime(path, (stamp, stamp))
    return path


OLD = LEFTOVER_MIN_AGE_SECONDS + 60
RECENT = LEFTOVER_MIN_AGE_SECONDS - 60


def test_temp_folder_is_isolated(tmp_path_factory):
    root = tmp_path_factory.getbasetemp()
    assert Path(tempfile.gettempdir()).is_relative_to(root)
    child = subprocess.run(
        [sys.executable, "-c", "import tempfile; print(tempfile.gettempdir())"],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    assert Path(child.stdout.strip()).is_relative_to(root)


def test_sweep_removes_only_old_directories_with_its_prefix():
    old = _snapshot(PREFIX + "old", age=OLD)
    recent = _snapshot(PREFIX + "recent", age=RECENT)
    other = _snapshot("line-reader-old", age=OLD)
    old_file = Path(tempfile.gettempdir()) / (PREFIX + "file")
    old_file.write_text("fictional", encoding="utf-8")
    os.utime(old_file, (0, 0))

    assert sweep_leftovers(PREFIX).as_json() == {"removed": 1, "not_removed": []}
    assert not old.exists()
    assert recent.exists() and other.exists() and old_file.exists()
    assert sweep_leftovers(PREFIX).as_json() is None


def test_sweep_leaves_a_directory_in_use_whole():
    in_use = _snapshot(PREFIX + "in-use", age=OLD)
    untouched = in_use / "another.ldb"
    untouched.write_text("fictional", encoding="utf-8")
    os.utime(in_use, (0, 0))
    with open(in_use / "leveldb" / "000001.ldb", encoding="utf-8"):
        assert sweep_leftovers(PREFIX).as_json() == {"removed": 0, "not_removed": [str(in_use)]}
        assert untouched.exists()
    assert sweep_leftovers(PREFIX).removed == 1


def test_sweep_finishes_a_leftover_that_was_only_partly_deleted():
    # Deleting part of a directory renews its mtime, so its age says nothing
    _snapshot(PREFIX + "partial.leftover", age=0)
    assert sweep_leftovers(PREFIX).removed == 1
    assert not list(Path(tempfile.gettempdir()).glob(PREFIX + "*"))


def test_sweep_does_not_follow_a_junction(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("fictional", encoding="utf-8")
    link = Path(tempfile.gettempdir()) / (PREFIX + "junction")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    os.utime(target, (0, 0))

    assert sweep_leftovers(PREFIX).as_json() is None
    assert (target / "keep.txt").exists()


def test_killed_run_leaves_a_copy_that_the_next_sweep_removes():
    code = (
        "import tempfile, time; from pathlib import Path\n"
        f"d = Path(tempfile.mkdtemp(prefix={PREFIX!r})); (d / 'x').write_text('fictional')\n"
        "print(d, flush=True)\n"
        "try: time.sleep(60)\n"
        "finally: __import__('shutil').rmtree(d)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, encoding="utf-8")
    left = Path(child.stdout.readline().strip())
    child.kill()
    child.communicate()
    assert left.exists()

    os.utime(left, (0, 0))
    assert sweep_leftovers(PREFIX).removed == 1
    assert not left.exists()


def test_remove_snapshot_dir_reports_a_locked_file():
    path = _snapshot(PREFIX + "own", age=0)
    failures: list[str] = []
    with open(path / "leveldb" / "000001.ldb", encoding="utf-8"):
        remove_snapshot_dir(path, failures)
    assert failures == [f"Temporary snapshot could not be deleted: {path}"]


def _profile(tmp_path: Path) -> Path:
    leveldb = tmp_path / "profile" / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb"
    leveldb.mkdir(parents=True)
    (leveldb / "000001.ldb").write_text("fictional", encoding="utf-8")
    return tmp_path / "profile"


@pytest.fixture
def held_files():
    """Files opened by a fake loader and kept open past the reader's cleanup."""
    files = []
    yield files
    for f in files:
        f.close()


@pytest.fixture
def path_as_database(monkeypatch) -> None:
    """Opening the copy yields its path, so a fake loader can hold a file inside it."""
    monkeypatch.setattr("readers.teams.snapshot.WrappedIndexDB", lambda leveldb, _blob: nullcontext(leveldb))


def _hold(files, result=None, error: Exception | None = None):
    def load(leveldb, *_args, **_kwargs):
        files.append(open(Path(leveldb) / "000001.ldb", encoding="utf-8"))  # noqa: SIM115
        if error:
            raise error
        return result

    return load


@pytest.mark.usefixtures("path_as_database")
def test_read_cache_messages_with_a_locked_file_returns_and_reports(tmp_path, held_files):
    failures: list[str] = []
    with patch("readers.teams.snapshot.load_latest_replychain_records", _hold(held_files, {})):
        assert read_cache_messages(_profile(tmp_path), failures) == []
    assert len(failures) == 1 and "could not be deleted" in failures[0]


@pytest.mark.usefixtures("path_as_database")
def test_read_cache_messages_keeps_the_original_error_when_a_file_is_locked(tmp_path, held_files):
    failures: list[str] = []
    loader = _hold(held_files, error=SnapshotError("replychains store not found"))
    with (
        patch("readers.teams.snapshot.load_latest_replychain_records", loader),
        pytest.raises(SnapshotError, match="replychains store not found"),
    ):
        read_cache_messages(_profile(tmp_path), failures)
    assert len(failures) == 1


def test_ingest_cache_reports_a_locked_copy_when_copying_failed(tmp_path, held_files):
    def copy(_profile_dir, cache_dir):
        (Path(cache_dir) / "000001.ldb").write_text("fictional", encoding="utf-8")
        _hold(held_files)(cache_dir)
        raise SnapshotError("Failed to copy the Teams snapshot")

    with patch("readers.teams.snapshot._copy_cache_snapshot", copy):
        outcome = ingest_cache(Archive(db_path=tmp_path / "a.db"), tmp_path)
    assert not outcome.success
    assert outcome.error == "Failed to copy the Teams snapshot"
    assert len(outcome.failures) == 2 and "could not be deleted" in outcome.failures[1]


@pytest.mark.usefixtures("path_as_database")
def test_ingest_cache_reports_a_locked_copy_when_conversations_cannot_be_read(tmp_path, held_files):
    loader = _hold(held_files, error=ValueError("fictional parse error"))
    with patch("readers.teams.snapshot.load_latest_conversation_records", loader):
        outcome = ingest_cache(Archive(db_path=tmp_path / "a.db"), _profile(tmp_path))
    assert held_files and not outcome.success
    assert "fictional parse error" in outcome.error
    assert len(outcome.failures) == 2 and "could not be deleted" in outcome.failures[1]


@pytest.mark.usefixtures("path_as_database")
@pytest.mark.parametrize(("command", "loader"), [
    ("conversations", "load_latest_conversation_records"),
    ("repair-fffd", "load_latest_replychain_records"),
])
def test_command_error_names_a_locked_copy(tmp_path, held_files, capsys, command, loader):
    archive_path = tmp_path / "a.db"
    Archive(db_path=archive_path)
    with patch(f"readers.teams.snapshot.{loader}", _hold(held_files, error=SnapshotError("fictional read error"))):
        code = teams_main([
            *settings_args(tmp_path), "--archive-path", str(archive_path),
            "--profile-dir", str(_profile(tmp_path)), command,
        ])
    error = json.loads(capsys.readouterr().out)["error"]
    assert code == 1 and held_files
    assert "fictional read error" in error and error.count("could not be deleted") == 1


def _refresh(archive, **kwargs):
    return run_refresh(
        channel="teams", profile_key="p", archive=archive, snapshot_prefix=PREFIX,
        refresh_fn=lambda: RefreshOutcome(success=True), **kwargs,
    )


def test_refresh_sweeps_before_it_runs_and_reports_it(tmp_path):
    archive = Archive(db_path=tmp_path / "a.db")
    old = _snapshot(PREFIX + "old", age=OLD)

    skipped, _ = _refresh(archive, no_refresh=True)
    assert skipped["status"] == "skipped" and "leftover_snapshots" not in skipped
    assert old.exists()

    status, failures = _refresh(archive, force_refresh=True)
    assert status["status"] == "ok" and failures == []
    assert status["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not old.exists()

    again, _ = _refresh(archive, force_refresh=True)
    assert "leftover_snapshots" not in again


def test_leftover_in_use_does_not_make_the_refresh_unclean(tmp_path):
    archive = Archive(db_path=tmp_path / "a.db")
    in_use = _snapshot(PREFIX + "in-use", age=OLD)
    with open(in_use / "leveldb" / "000001.ldb", encoding="utf-8"):
        status, failures = _refresh(archive, force_refresh=True)
    assert status["leftover_snapshots"]["not_removed"] == [str(in_use)]
    assert failures == []
    assert archive.get_clean_refresh("teams") is not None


@pytest.mark.parametrize(("module", "prefix"), [("readers.teams", PREFIX), ("readers.line", "line-reader-")])
def test_reader_command_sweeps_its_own_prefix(tmp_path, module, prefix):
    old = _snapshot(prefix + "old", age=OLD)
    recent = _snapshot(prefix + "recent", age=RECENT)
    proc = subprocess.run(
        [sys.executable, "-m", module, *settings_args(tmp_path, line_db_path=tmp_path / "missing.edb"),
         "conversations"],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    # The source is missing, so the command itself reports an error; the sweep has already run
    assert proc.returncode == 1 and "error" in json.loads(proc.stdout)
    assert not old.exists()
    assert recent.exists()


def _empty_store(folder: Path) -> FakeWeChatStore:
    """A store with no conversations; enough for `wechat-reader conversations`."""
    session_db = folder / "session.db"
    with closing(sqlite3.connect(session_db)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS SessionTable (username TEXT, unread_count INTEGER, summary TEXT,"
            " last_timestamp INTEGER, last_msg_type INTEGER, last_msg_sender TEXT)"
        )
    return FakeWeChatStore(db_dir=folder, names={}, contexts=[], session_db=session_db)


def _wechat(capsys, store_factory, *argv) -> tuple[int, dict]:
    code = wechat.main(list(argv or ["conversations"]), store_factory=store_factory)
    return code, json.loads(capsys.readouterr().out)


def test_wechat_command_removes_the_folder_of_a_killed_run(tmp_path, capsys):
    code = (
        "import time\n"
        "from types import SimpleNamespace\n"
        "from readers.wechat_store import WeChatCliStore\n"
        "class Cache: pass\n"
        "with WeChatCliStore.open(app_factory=lambda: SimpleNamespace(db_dir='fictional'), db_cache_cls=Cache):\n"
        "    open(Cache.CACHE_DIR + '/message_0.db', 'w').write('fictional')\n"
        "    print(Cache.CACHE_DIR, flush=True)\n"
        "    time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, encoding="utf-8")
    left = Path(child.stdout.readline().strip())
    child.kill()
    child.communicate()
    assert (left / "message_0.db").exists() and left.name.startswith(WECHAT_PREFIX)

    os.utime(left, (0, 0))
    code, out = _wechat(capsys, _empty_store(tmp_path).factory)
    assert code == 0 and out["conversations"] == []
    assert out["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not left.exists()

    _, again = _wechat(capsys, _empty_store(tmp_path).factory)
    assert "leftover_snapshots" not in again


def test_wechat_sweep_covers_decoder_folders_and_leaves_the_rest_whole(tmp_path, capsys):
    with attempt_folder() as folder:
        decoder_name = Path(folder).name  # the name production gives a decoder folder
    decoder = _snapshot(decoder_name, age=OLD)
    recent = _snapshot(WECHAT_PREFIX + "recent", age=RECENT)
    other = _snapshot(PREFIX + "old", age=OLD)
    in_use = _snapshot(WECHAT_PREFIX + "in-use", age=OLD)
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("fictional", encoding="utf-8")
    link = Path(tempfile.gettempdir()) / (WECHAT_PREFIX + "junction")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    os.utime(target, (0, 0))

    with open(in_use / "leveldb" / "000001.ldb", encoding="utf-8"):
        code, out = _wechat(capsys, _empty_store(tmp_path).factory)

    assert code == 0
    assert out["leftover_snapshots"] == {"removed": 1, "not_removed": [str(in_use)]}
    assert not decoder.exists()
    assert recent.exists() and other.exists() and (in_use / "leveldb" / "000001.ldb").exists()
    assert link.is_junction() and (target / "keep.txt").exists()


@contextmanager
def _store_that_raises(error: Exception):
    raise error
    yield  # pragma: no cover


@pytest.mark.parametrize(("error", "exit_code"), [
    (RuntimeError("fictional: cannot open the store"), 1),
    (PlaintextCleanupError("fictional-folder"), 3),
])
def test_wechat_failed_command_still_reports_the_sweep(capsys, error, exit_code):
    old = _snapshot(WECHAT_PREFIX + "old", age=OLD)

    code, out = _wechat(capsys, lambda: _store_that_raises(error))
    assert code == exit_code and "error" in out
    assert out["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not old.exists()

    code, again = _wechat(capsys, lambda: _store_that_raises(error))
    assert code == exit_code and "leftover_snapshots" not in again


def test_wechat_error_result_reports_the_sweep(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wechat, "download_media", lambda *a, **k: {"error": "fictional lookup error"})
    _snapshot(WECHAT_PREFIX + "old", age=OLD)

    code, out = _wechat(
        capsys, lambda: nullcontext(None), "download", "1", "--conversation", "wxid_demo", "--to", str(tmp_path)
    )
    assert code == 1 and out["error"] == "fictional lookup error"
    assert out["leftover_snapshots"] == {"removed": 1, "not_removed": []}


def test_wechat_invalid_arguments_do_not_sweep(capsys):
    old = _snapshot(WECHAT_PREFIX + "old", age=OLD)
    code, out = _wechat(capsys, lambda: nullcontext(None), "conversations", "--limit", "0")
    assert code == 1 and "leftover_snapshots" not in out
    assert old.exists()


def test_the_line_sweep_covers_decoder_folders():
    with attempt_folder("line-reader-decode-") as folder:
        name = Path(folder).name
    old = _snapshot(name, age=OLD)

    assert sweep_leftovers(LINE_PREFIX).removed == 1
    assert not old.exists()


@pytest.fixture
def read_only(tmp_path):
    """Set the read-only attribute; every file is writable again after the test, whatever its outcome."""

    def apply(*paths: Path) -> None:
        for path in paths:
            os.chmod(path, stat.S_IREAD, follow_symlinks=False)  # a junction itself, not its target
            assert not os.lstat(path).st_mode & stat.S_IWRITE

    yield apply
    for root in (Path(tempfile.gettempdir()), tmp_path):
        for path in root.rglob("*"):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if path.is_dir() else 0))


def _is_read_only(path: Path) -> bool:
    return not path.stat().st_mode & stat.S_IWRITE


def test_sweep_removes_a_leftover_with_a_read_only_file(read_only):
    old = _snapshot(WECHAT_PREFIX + "decode-old", age=OLD)
    read_only(old / "leveldb" / "000001.ldb")

    assert sweep_leftovers(WECHAT_PREFIX).as_json() == {"removed": 1, "not_removed": []}
    assert not list(Path(tempfile.gettempdir()).glob(WECHAT_PREFIX + "*"))


def test_sweep_removes_a_leftover_with_read_only_folders(read_only):
    old = _snapshot(PREFIX + "old", age=OLD)
    read_only(old / "leveldb" / "000001.ldb", old / "leveldb", old)

    assert sweep_leftovers(PREFIX).as_json() == {"removed": 1, "not_removed": []}
    assert not list(Path(tempfile.gettempdir()).glob(PREFIX + "*"))


@pytest.mark.parametrize("target", ["leveldb/000001.ldb", "leveldb", "."], ids=["file", "subfolder", "folder"])
def test_remove_snapshot_dir_removes_what_is_read_only(read_only, target):
    path = _snapshot(PREFIX + "own", age=0)
    read_only(path / target)
    failures: list[str] = []

    remove_snapshot_dir(path, failures)

    assert failures == []
    assert not path.exists()


def test_wechat_store_removes_its_folder_with_a_read_only_file(read_only):
    class Cache:
        pass

    with WeChatCliStore.open(app_factory=lambda: SimpleNamespace(db_dir="fictional"), db_cache_cls=Cache):
        plaintext = Path(Cache.CACHE_DIR) / "message_0.db"
        plaintext.write_text("fictional", encoding="utf-8")
        read_only(plaintext)

    assert not Path(Cache.CACHE_DIR).exists()


def test_sweep_leaves_a_read_only_leftover_in_use_whole(read_only):
    in_use = _snapshot(PREFIX + "in-use", age=OLD)
    kept = in_use / "kept.ldb"
    kept.write_text("fictional", encoding="utf-8")
    read_only(kept)
    os.utime(in_use, (0, 0))

    with open(in_use / "leveldb" / "000001.ldb", encoding="utf-8"):
        assert sweep_leftovers(PREFIX).as_json() == {"removed": 0, "not_removed": [str(in_use)]}

    assert kept.read_text(encoding="utf-8") == "fictional"
    assert (in_use / "leveldb" / "000001.ldb").read_text(encoding="utf-8") == "fictional"


def test_removal_does_not_change_what_a_junction_points_to(tmp_path, read_only):
    target = tmp_path / "target"
    target.mkdir()
    keep = target / "keep.txt"
    keep.write_text("fictional", encoding="utf-8")
    path = _snapshot(PREFIX + "own", age=0)
    link = path / "leveldb" / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    try:
        read_only(keep, target)
        failures: list[str] = []

        remove_snapshot_dir(path, failures)

        assert failures == [] and not path.exists()
        assert keep.read_text(encoding="utf-8") == "fictional"
        assert _is_read_only(keep) and _is_read_only(target)
    finally:
        if os.path.lexists(link):
            os.rmdir(link)


def test_removal_does_not_change_a_file_hard_linked_from_outside(tmp_path, read_only):
    outside = tmp_path / "outside.txt"
    outside.write_text("fictional", encoding="utf-8")
    path = _snapshot(PREFIX + "own", age=0)
    os.link(outside, path / "leveldb" / "linked.txt")
    read_only(outside)
    failures: list[str] = []

    remove_snapshot_dir(path, failures)

    assert outside.read_text(encoding="utf-8") == "fictional"
    assert _is_read_only(outside)
    assert failures == [f"Temporary snapshot could not be deleted: {path}"]


def test_remove_snapshot_dir_removes_a_read_only_file_hard_linked_only_inside(read_only):
    path = _snapshot(PREFIX + "own", age=0)
    os.link(path / "leveldb" / "000001.ldb", path / "second.ldb")
    read_only(path / "second.ldb")
    failures: list[str] = []

    remove_snapshot_dir(path, failures)

    assert failures == []
    assert not path.exists()


def test_removal_removes_a_read_only_junction_and_leaves_its_target(tmp_path, read_only):
    target = tmp_path / "target"
    target.mkdir()
    keep = target / "keep.txt"
    keep.write_text("fictional", encoding="utf-8")
    path = _snapshot(PREFIX + "own", age=0)
    link = path / "leveldb" / "link"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    try:
        read_only(keep, target, link)
        failures: list[str] = []

        remove_snapshot_dir(path, failures)

        assert failures == [] and not path.exists()
        assert keep.read_text(encoding="utf-8") == "fictional"
        assert _is_read_only(keep) and _is_read_only(target)
    finally:
        if os.path.lexists(link):
            os.chmod(link, stat.S_IWRITE, follow_symlinks=False)
            os.rmdir(link)
