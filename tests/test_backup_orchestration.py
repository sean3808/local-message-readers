"""Direct interface tests for readers.backup log status and in-process execute_backup orchestration."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from readers import backup, wechat_store
from readers.line import db as line_db
from readers.teams import snapshot as teams_snapshot


def _create_archive(path: Path) -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (x INT)")
        conn.execute("INSERT INTO t VALUES (1)")
    return path


def test_read_backup_status_handles_fresh_stale_and_corrupt_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "backup-log.jsonl"
    now = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)

    # Missing log file -> stale=True, no failure
    status_missing, failures_missing = backup.read_backup_status(log_path, now=lambda: now)
    assert status_missing == {"last_success": None, "stale": True}
    assert failures_missing == []

    # Corrupt bytes + bad JSON + offset-less timestamp + valid fresh entry
    fresh_ts = (now - timedelta(days=2)).isoformat()
    log_path.write_bytes(
        b"\xff\xfeinvalid-utf8\n"
        b"{bad json\n"
        + json.dumps({"backup": {"ok": True}, "finished": "2026-11-19T00:00:00"}).encode("utf-8")
        + b"\n"
        + json.dumps({"backup": {"ok": True}, "finished": fresh_ts}).encode("utf-8")
        + b"\n"
    )
    status_fresh, failures_fresh = backup.read_backup_status(log_path, now=lambda: now)
    assert status_fresh == {"last_success": fresh_ts, "stale": False}
    assert failures_fresh == []

    # Beyond 8 days -> stale=True
    later = now + timedelta(days=9)
    status_stale, _ = backup.read_backup_status(log_path, now=lambda: later)
    assert status_stale == {"last_success": fresh_ts, "stale": True}


def test_read_backup_status_records_unreadable_log_failure(tmp_path: Path) -> None:
    # Passing a directory triggers OSError (IsADirectoryError / PermissionError on Windows)
    status, failures = backup.read_backup_status(tmp_path)
    assert status == {"last_success": None, "stale": True}
    assert failures == ["Cannot read the backup log"]


def test_execute_backup_in_process_success_and_partial_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arc_path = _create_archive(tmp_path / "archive.db")
    dest_dir = tmp_path / "backups"
    dest_dir.mkdir()

    def _fake_7z_step(*, seven_zip, args, password, step_name, cwd=None):
        if step_name == "encryption":
            Path(args[5]).write_bytes(b"fake-7z")

    monkeypatch.setattr(backup, "_run_7z_step", _fake_7z_step)

    def _ok_collect(_root: Path, _key: Path, dst: Path) -> tuple[int, list[str]]:
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "msg_0.db").write_bytes(b"db")
        return 1, ["wxid_demo"]

    adapters_ok = backup.BackupAdapters(
        refresh=lambda _arc: (True, "ok"),
        read_password=lambda: "StrongPass123!",
        find_7z=lambda: Path("7z.exe"),
        collect_wechat=_ok_collect,
    )
    cfg = backup.BackupConfig(archive_path=arc_path, dest_dir=dest_dir, wechat_root=tmp_path / "wx", wechat_key=tmp_path / "keys.json", keep=4)
    report, code = backup.execute_backup(cfg, adapters_ok)

    assert code == 0
    assert report["backup"]["ok"] is True
    assert report["wechat"] == {"ok": True, "error": None, "file_count": 1, "folders": ["wxid_demo"]}
    assert Path(report["backup"]["path"]).is_file()
    # execute_backup produces zero stdout/stderr side effects
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""

    # WeChat failure still produces a verified Teams backup with exit code 2
    dest_partial = tmp_path / "backups_partial"
    dest_partial.mkdir()
    cfg_partial = backup.BackupConfig(archive_path=arc_path, dest_dir=dest_partial, wechat_root=tmp_path / "wx", wechat_key=tmp_path / "keys.json", keep=4)

    def _fail_collect(_root: Path, _key: Path, _dst: Path) -> tuple[int, list[str]]:
        raise RuntimeError("wechat locked")

    adapters_partial = backup.BackupAdapters(
        refresh=lambda _arc: (True, "ok"),
        read_password=lambda: "StrongPass123!",
        find_7z=lambda: Path("7z.exe"),
        collect_wechat=_fail_collect,
    )
    report_partial, code_partial = backup.execute_backup(cfg_partial, adapters_partial)
    assert code_partial == 2
    assert report_partial["backup"]["ok"] is True
    assert report_partial["wechat"]["ok"] is False
    assert "wechat locked" in report_partial["wechat"]["error"]


def _old_folder(name: str) -> Path:
    path = Path(tempfile.gettempdir()) / name
    path.mkdir()
    (path / "archive.db").write_bytes(b"fictional")
    os.utime(path, (0, 0))
    return path


def _backup_inputs(tmp_path: Path) -> tuple[backup.BackupConfig, backup.BackupAdapters]:
    dest_dir = tmp_path / "backups"
    dest_dir.mkdir(exist_ok=True)
    config = backup.BackupConfig(
        archive_path=_create_archive(tmp_path / "archive.db"),
        dest_dir=dest_dir,
        wechat_root=tmp_path / "wx",
        wechat_key=tmp_path / "keys.json",
    )
    adapters = backup.BackupAdapters(
        refresh=lambda _arc: (True, "ok"),
        read_password=lambda: "StrongPass123!",
        find_7z=lambda: Path("7z.exe"),
        collect_wechat=lambda _root, _key, _dst: (0, []),
    )
    return config, adapters


@pytest.fixture
def fake_7z(monkeypatch: pytest.MonkeyPatch) -> None:
    def _step(*, seven_zip, args, password, step_name, cwd=None):
        if step_name == "encryption":
            Path(args[5]).write_bytes(b"fake-7z")

    monkeypatch.setattr(backup, "_run_7z_step", _step)


@pytest.mark.usefixtures("fake_7z")
def test_backup_removes_the_staging_folder_of_a_killed_run(tmp_path: Path) -> None:
    config, adapters = _backup_inputs(tmp_path)
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from readers import backup\n"
        "archive, dest = Path(sys.argv[1]), Path(sys.argv[2])\n"
        "def collect(root, key, destination):\n"
        "    print(destination.parent, flush=True)\n"
        "    time.sleep(60)\n"
        "backup.execute_backup(\n"
        "    backup.BackupConfig(archive_path=archive, dest_dir=dest, wechat_root=dest, wechat_key=dest),\n"
        "    backup.BackupAdapters(refresh=lambda a: (True, 'ok'), read_password=lambda: 'StrongPass123!',\n"
        "                          find_7z=lambda: Path('7z.exe'), collect_wechat=collect))\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(config.archive_path), str(config.dest_dir)],
        stdout=subprocess.PIPE, text=True, encoding="utf-8",
    )
    left = Path(child.stdout.readline().strip())
    child.kill()
    child.communicate()
    assert (left / "archive.db").exists()

    os.utime(left, (0, 0))
    report, exit_code = backup.execute_backup(config, adapters)
    assert exit_code == 0
    assert report["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not left.exists()
    assert not list(Path(tempfile.gettempdir()).glob(backup.STAGING_PREFIX + "*"))

    again, _ = backup.execute_backup(config, adapters)
    assert "leftover_snapshots" not in again


def test_killed_backup_with_a_read_only_source_is_still_removed(tmp_path: Path) -> None:
    config, adapters = _backup_inputs(tmp_path)
    account = config.wechat_root / "wxid_demo"
    (account / "db_storage").mkdir(parents=True)
    (account / "msg").mkdir()
    source = account / "msg" / "fictional.txt"
    source.write_text("fictional", encoding="utf-8")
    config.wechat_key.write_text("fictional", encoding="utf-8")
    os.chmod(source, stat.S_IREAD)
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from readers import backup\n"
        "archive, dest, root, key = map(Path, sys.argv[1:])\n"
        "def collect(wechat_root, wechat_key, destination):\n"
        "    backup.collect_wechat(wechat_root, wechat_key, destination)\n"
        "    print(destination.parent, flush=True)\n"
        "    time.sleep(60)\n"
        "backup.execute_backup(\n"
        "    backup.BackupConfig(archive_path=archive, dest_dir=dest, wechat_root=root, wechat_key=key),\n"
        "    backup.BackupAdapters(refresh=lambda a: (True, 'ok'), read_password=lambda: 'StrongPass123!',\n"
        "                          find_7z=lambda: Path('7z.exe'), collect_wechat=collect))\n"
    )
    paths = [config.archive_path, config.dest_dir, config.wechat_root, config.wechat_key]
    child = subprocess.Popen(
        [sys.executable, "-c", code, *map(str, paths)], stdout=subprocess.PIPE, text=True, encoding="utf-8"
    )
    left = Path(child.stdout.readline().strip())
    child.kill()
    child.communicate()
    assert (left / "wechat" / "wxid_demo" / "msg" / "fictional.txt").exists()

    os.utime(left, (0, 0))
    report, _ = backup.execute_backup(replace(config, dest_dir=None), adapters)

    assert report["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not list(Path(tempfile.gettempdir()).glob(backup.STAGING_PREFIX + "*"))
    assert not source.stat().st_mode & stat.S_IWRITE  # only the staged copy is changed


def test_failed_backup_still_sweeps_and_reports(tmp_path: Path) -> None:
    config, adapters = _backup_inputs(tmp_path)
    old = _old_folder(backup.STAGING_PREFIX + "old")

    report, exit_code = backup.execute_backup(replace(config, dest_dir=None), adapters)

    assert exit_code == 1 and report["backup"]["ok"] is False
    assert report["leftover_snapshots"] == {"removed": 1, "not_removed": []}
    assert not old.exists()


@pytest.mark.usefixtures("fake_7z")
def test_backup_reports_a_leftover_it_cannot_delete_without_failing(tmp_path: Path) -> None:
    config, adapters = _backup_inputs(tmp_path)
    in_use = _old_folder(backup.STAGING_PREFIX + "in-use")

    with open(in_use / "archive.db", "rb"):
        report, exit_code = backup.execute_backup(config, adapters)

    assert exit_code == 0
    assert report["leftover_snapshots"] == {"removed": 0, "not_removed": [str(in_use)]}


@pytest.mark.usefixtures("fake_7z")
def test_backup_and_reader_sweeps_do_not_match_each_other(tmp_path: Path) -> None:
    for prefix in (teams_snapshot.TEMP_PREFIX, line_db.TEMP_PREFIX, wechat_store.TEMP_PREFIX):
        assert not backup.STAGING_PREFIX.startswith(prefix)
        assert not prefix.startswith(backup.STAGING_PREFIX)

    config, adapters = _backup_inputs(tmp_path)
    reader_folder = _old_folder(wechat_store.TEMP_PREFIX + "old")
    report, _ = backup.execute_backup(config, adapters)

    assert reader_folder.exists()
    assert "leftover_snapshots" not in report
