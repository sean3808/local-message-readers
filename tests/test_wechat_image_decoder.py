"""wechat-reader download tests for the message row's own image reference and the configured image decoder.

The "sealed" files here are made up: a marker line that tells the fake decoder what to do, then a payload.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import pytest
from conftest import settings_args
from test_wechat_download import (
    _STORES_BY_PATH,
    MSG_TABLE,
    _make_hardlink_db,
    _make_msg_db,
    _setup_wechat_env,
    _shard_db_path,
)
from wechat_fakes import insert_message

from readers import wechat, wechat_decoder, wechat_media

TS = 1794285100
NAME = "0123456789abcdef" * 2
JPEG = b"\xff\xd8\xff\xe0\x00\x04ab\xff\xda\x00\x04cd\x11\x22\xff\x00\x33\xff\xd9"
SUFFIXES = {"full": "_h", "medium": "", "thumbnail": "_t"}


def _blob(*names: str) -> bytes:
    return b"".join(b"\x00\x20" + name.encode() + b"\x10\x01" for name in names)


class Env:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.tmp_path = tmp_path
        self.capsys = capsys
        self.msg_db = _shard_db_path(tmp_path)
        self.hardlink_db = tmp_path / "hardlink.db"
        _, self.msg_root = _setup_wechat_env(
            monkeypatch, tmp_path, hardlink_db=self.hardlink_db, msg_dbs=[(self.msg_db, MSG_TABLE)]
        )
        month = datetime.fromtimestamp(TS).strftime("%Y-%m")
        self.conversation_dir = hashlib.md5(b"wxid_alice").hexdigest()
        self.month = month
        self.img_dir = self.msg_root / "attach" / self.conversation_dir / month / "Img"
        self.img_dir.mkdir(parents=True)
        self.dest = tmp_path / "out"
        self.dest.mkdir()
        hl = _make_hardlink_db(self.hardlink_db)
        hl.execute("INSERT INTO dir2id (rowid, username) VALUES (1, ?), (2, ?)", (self.conversation_dir, month))
        hl.commit()
        hl.close()

    def file(self, size: str, payload: bytes) -> Path:
        path = self.img_dir / f"{NAME}{SUFFIXES[size]}.dat"
        path.write_bytes(payload)
        return path

    def hardlink(self, md5: str, file_name: str) -> None:
        import sqlite3

        hl = sqlite3.connect(self.hardlink_db)
        hl.execute(
            "INSERT INTO image_hardlink_info_v4 (md5, type, file_name, dir1, dir2) VALUES (?, 2, ?, 1, 2)",
            (md5, file_name),
        )
        hl.commit()
        hl.close()

    def message(self, content: str = f'<msg><img md5="{"ab" * 16}" /></msg>', packed: bytes | None = None) -> None:
        conn = _make_msg_db(self.msg_db)
        insert_message(conn, MSG_TABLE, 1, 3, TS, 1, content, packed_info=_blob(NAME) if packed is None else packed)
        conn.commit()
        conn.close()

    def download(self, **settings) -> tuple[int, dict]:
        argv = [
            *settings_args(self.tmp_path, **settings),
            "download", "1", "--conversation", "wxid_alice", "--to", str(self.dest),
        ]
        code = wechat.main(argv, store_factory=_STORES_BY_PATH[self.tmp_path].factory)
        return code, json.loads(self.capsys.readouterr().out)

    def written(self) -> list[str]:
        return sorted(path.name for path in self.dest.iterdir())


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Env:
    return Env(monkeypatch, tmp_path, capsys)


def _resolved(env: Env, kind: str, image_size: str, name: str, data: bytes = JPEG) -> dict:
    return {
        "kind": kind,
        "status": "resolved",
        "reason": "resolved",
        "name": name,
        "path": str(env.dest / name),
        "size": len(data),
        "image_size": image_size,
    }


@pytest.mark.parametrize(
    ("present", "kind", "image_size", "name"),
    [
        (("full", "medium", "thumbnail"), "image", "full", f"{NAME}_h.jpg"),
        (("medium", "thumbnail"), "image", "medium", f"{NAME}.jpg"),
        (("thumbnail",), "thumbnail", "thumbnail", f"{NAME}_t.jpg"),
    ],
)
def test_row_reference_picks_the_largest_plain_file(env: Env, present, kind, image_size, name) -> None:
    for size in present:
        env.file(size, JPEG)
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["items"] == [_resolved(env, kind, image_size, name)]
    assert (env.dest / name).read_bytes() == JPEG


@pytest.mark.parametrize("content", ["<msg><broken", "<msg><img /></msg>"])
def test_row_reference_needs_neither_xml_nor_md5(env: Env, content: str) -> None:
    env.file("medium", JPEG)
    env.message(content)
    code, out = env.download()
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "medium", f"{NAME}.jpg")]


@pytest.mark.parametrize(
    "packed",
    [b"", b"no name here", _blob(NAME, "f" * 32), _blob(NAME.upper())],
)
def test_without_one_reference_name_the_old_result_is_returned(env: Env, packed: bytes) -> None:
    env.file("medium", JPEG)
    env.message(packed=packed)
    code, out = env.download()
    assert code == 1
    assert out["items"] == [{"kind": "image", "status": "not_found", "reason": wechat_media.REASON_NO_HARDLINK_ROW}]
    assert env.written() == []


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<msg><broken", {"kind": None, "status": "unsupported", "reason": "malformed_message_xml"}),
        ("<msg><img /></msg>", {"kind": "image", "status": "not_found", "reason": "no_md5_in_message"}),
    ],
)
def test_reference_without_a_file_keeps_the_old_result(env: Env, content: str, expected: dict) -> None:
    env.message(content)
    code, out = env.download()
    assert code == 1
    assert out["items"] == [expected]


def test_without_a_decoder_an_encrypted_image_reports_the_largest_size_found(env: Env) -> None:
    env.file("medium", b"sealed medium")
    env.file("thumbnail", b"sealed thumbnail")
    env.message()
    code, out = env.download()
    assert code == 1
    assert out["items"] == [{
        "kind": "image",
        "status": "encrypted_unsupported",
        "reason": wechat_media.REASON_ENCRYPTED_IMAGE,
        "image_size": "medium",
    }]
    assert env.written() == []


def test_without_a_decoder_a_smaller_plain_file_is_used_and_labelled(env: Env) -> None:
    env.file("full", b"sealed full")
    env.file("thumbnail", JPEG)
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["items"] == [_resolved(env, "thumbnail", "thumbnail", f"{NAME}_t.jpg")]


# A decoder written for these tests. The first line of the source file, "SEALED <mode>", tells it what to do.
# Called as: fake_decoder.py <record folder> <source> <output>
FAKE_DECODER = """
import hashlib, json, os, subprocess, sys, time

record, source, output = sys.argv[1:4]
with open(source, "rb") as f:
    header, payload = f.read().split(b"\\n", 1)
mode = header.split()[1].decode()
with open(os.path.join(record, "calls.jsonl"), "a", encoding="utf-8") as log:
    log.write(json.dumps({"source": source, "output": output, "cwd": os.getcwd(), "stdin": sys.stdin.read()}) + chr(10))


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def start_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    write(os.path.join(record, "child.pid"), str(child.pid).encode())


if mode == "ok":
    write(output, payload)
elif mode == "exit":
    write(output, payload)
    sys.exit(3)
elif mode == "empty":
    write(output, b"")
elif mode == "directory":
    os.mkdir(output)
elif mode == "sleep":
    time.sleep(60)
elif mode == "spawn":
    start_child()
    time.sleep(60)
elif mode == "orphan":
    start_child()
    write(output, payload)
elif mode == "tamper":
    write(source, b"changed")
    with open(source, "rb") as f:
        write(os.path.join(record, "tampered"), f.read())
    write(output, payload)
elif mode == "big":
    write(output, bytes(2 * 1024 * 1024))
elif mode in ("flood", "flood-elsewhere"):
    with open(output if mode == "flood" else "scratch", "wb") as f:
        f.write(bytes(2 * 1024 * 1024))
        f.flush()
        time.sleep(60)
elif mode.startswith("original-"):
    # A converting decoder: the output, and next to it the image as it was before the conversion
    write(output, payload)
    original, before = output + ".original", b"before conversion " + payload
    if mode == "original-ok":
        write(original, before)
    elif mode == "original-other":
        write(original, b"another image")
    elif mode == "original-empty":
        write(original, b"")
    elif mode == "original-folder":
        os.mkdir(original)
    elif mode == "original-big":
        write(original, bytes(2 * 1024 * 1024))
    elif mode == "original-link":
        target = os.path.join(record, "elsewhere")
        write(target, before)
        try:
            os.symlink(target, original)
        except OSError:  # no right to create symlinks: a junction is a reparse point any account can create
            import _winapi

            _winapi.CreateJunction(target, original)

if mode == "ok" or mode.startswith("original-"):
    # What is at <output path>.original now, so the test can see that the case it names was really set up
    path, md5 = output + ".original", None
    if os.path.islink(path):
        kind = "symlink"
    elif os.path.isjunction(path):
        kind = "junction"
    elif os.path.isdir(path):
        kind = "folder"
    elif os.path.isfile(path):
        kind = "file"
        with open(path, "rb") as f:
            md5 = hashlib.md5(f.read()).hexdigest()
    else:
        kind = "missing"
    write(os.path.join(record, "original.json"), json.dumps([kind, md5]).encode())
"""


def _sealed(mode: str, payload: bytes = JPEG) -> bytes:
    return f"SEALED {mode}\n".encode() + payload


def _before_conversion(payload: bytes = JPEG) -> bytes:
    """What the fake decoder's original- modes put in the .original file: not an image of an accepted format."""
    return b"before conversion " + payload


def _assert_original(env: Env, mode: str) -> None:
    """The fake decoder left at <output path>.original what its mode says it does."""
    kind, md5 = json.loads((env.tmp_path / "record" / "original.json").read_text(encoding="utf-8"))
    files = {"original-ok": _before_conversion(), "original-other": b"another image", "original-empty": b""}
    if mode in files:
        assert (kind, md5) == ("file", hashlib.md5(files[mode]).hexdigest())
    elif mode == "original-link":
        # Only a symlink can be read through, so only it shows that the reader does not follow links:
        # GitHub's runners can create one; an account without that right gets a junction
        assert kind in (("symlink",) if os.environ.get("GITHUB_ACTIONS") else ("symlink", "junction"))
        assert (env.tmp_path / "record" / "elsewhere").read_bytes() == _before_conversion()
    else:
        assert kind == {"ok": "missing", "original-folder": "folder"}[mode]


def _decoder(env: Env) -> list[str]:
    script = env.tmp_path / "fake_decoder.py"
    script.write_text(FAKE_DECODER, encoding="utf-8")
    record = env.tmp_path / "record"
    record.mkdir(exist_ok=True)
    return [sys.executable, str(script), str(record)]


def _calls(env: Env) -> list[dict]:
    log = env.tmp_path / "record" / "calls.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def _temp_leftovers() -> list[str]:
    return [path.name for path in Path(tempfile.gettempdir()).glob("wechat-reader-*")]


def _failed(image_size: str, reason: str, *more: tuple[str, str]) -> dict:
    return {
        "kind": "image",
        "status": "decoder_failed",
        "reason": reason,
        "image_size": image_size,
        "decoder_failures": [{"image_size": s, "reason": r} for s, r in [(image_size, reason), *more]],
    }


def _assert_failed_cleanly(env: Env, reason: str, **settings) -> None:
    code, out = env.download(**settings)
    assert code == 1
    assert out["items"] == [_failed("medium", reason)]
    assert env.written() == []
    assert _temp_leftovers() == []


def _process_is_running(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) != 0
    finally:
        kernel32.CloseHandle(handle)


def test_decoder_success(env: Env) -> None:
    source = env.file("full", _sealed("ok"))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "full", f"{NAME}_h.jpg")]
    assert (env.dest / f"{NAME}_h.jpg").read_bytes() == JPEG
    assert source.read_bytes() == _sealed("ok")
    assert _temp_leftovers() == []

    [call] = _calls(env)
    given = Path(call["source"])
    assert given.name == source.name
    assert not given.is_relative_to(env.msg_root)
    assert Path(call["cwd"]) == Path(call["output"]).parent
    assert call["stdin"] == ""


def test_decoder_writing_into_its_source_leaves_the_wechat_file_alone(env: Env) -> None:
    source = env.file("medium", _sealed("tamper"))
    env.message()
    code, _ = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert (env.tmp_path / "record" / "tampered").read_bytes() == b"changed"
    assert source.read_bytes() == _sealed("tamper")


def test_decoder_is_not_needed_for_a_plain_file(env: Env) -> None:
    env.file("medium", JPEG)
    env.message()
    code, _ = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert _calls(env) == []


def test_hardlink_file_without_a_reference_file_keeps_its_result(env: Env) -> None:
    (env.img_dir / "other.dat").write_bytes(_sealed("ok"))
    env.hardlink("ab" * 16, "other.dat")
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 1
    assert out["items"] == [{
        "kind": "image",
        "status": "encrypted_unsupported",
        "reason": wechat_media.REASON_ENCRYPTED_IMAGE,
        "image_size": "medium",
    }]
    assert _calls(env) == []


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_sealed("exit"), "decoder_exit_nonzero"),
        (_sealed("nothing"), "decoder_no_output"),
        (_sealed("empty"), "decoder_no_output"),
        (_sealed("directory"), "decoder_no_output"),
        (_sealed("ok", b"not an image at all"), "decoder_output_not_image"),
    ],
)
def test_decoder_failure(env: Env, payload: bytes, reason: str) -> None:
    env.file("medium", payload)
    env.message()
    _assert_failed_cleanly(env, reason, wechat_image_decoder=_decoder(env))


def _png_chunk(name: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + name + data + b"\x00\x00\x00\x00"


PNG = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", bytes(13)) + _png_chunk(b"IEND", b"")
GIF = b"GIF89a" + bytes(8) + b";"
WEBP = b"RIFF" + (12).to_bytes(4, "little") + b"WEBP" + bytes(8)
# An EXIF segment holding a thumbnail with its own end-of-image marker
_EXIF = b"\xff\xe1\x00\x0aExif\x00\x00\xff\xd9"
JPEG_WITH_EXIF = JPEG[:2] + _EXIF + JPEG[2:]
JPEG_TWO_SCANS = JPEG[:-2] + b"\xff\xc4\x00\x03x\xff\xda\x00\x04cd\x44\xff\xd0\x55\xff\xff\xd9"


@pytest.mark.parametrize(
    "payload",
    [
        JPEG[:-2],
        JPEG_WITH_EXIF[:-2],
        JPEG[:5],
        b"\xff\xd8\xff\xe0\x00\x04ab\xff\xd9",
        PNG[:-12],
        PNG[:-1],
        GIF[:-1],
        WEBP[:-1],
    ],
    ids=["jpeg-no-eoi", "jpeg-only-exif-eoi", "jpeg-short-segment", "jpeg-no-scan", "png-no-iend",
         "png-cut-iend", "gif-no-trailer", "webp-short"],
)
def test_decoder_writing_a_truncated_image_fails(env: Env, payload: bytes) -> None:
    env.file("medium", _sealed("ok", payload))
    env.message()
    _assert_failed_cleanly(env, "decoder_output_truncated", wechat_image_decoder=_decoder(env))


@pytest.mark.parametrize(
    ("payload", "ext"),
    [
        (JPEG + b"trailing bytes", ".jpg"),
        (JPEG_WITH_EXIF, ".jpg"),
        (JPEG_TWO_SCANS, ".jpg"),
        (PNG, ".png"),
        (GIF, ".gif"),
        (WEBP, ".webp"),
    ],
    ids=["jpeg-trailing", "jpeg-exif", "jpeg-two-scans", "png", "gif", "webp"],
)
def test_decoder_writing_a_complete_image_succeeds(env: Env, payload: bytes, ext: str) -> None:
    env.file("medium", _sealed("ok", payload))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "medium", NAME + ext, payload)]
    assert (env.dest / (NAME + ext)).read_bytes() == payload


@pytest.mark.parametrize("program", ["no-such-decoder-program", "decoder.bat", "decoder.CMD", "decoder.cmd. "])
def test_decoder_that_cannot_be_started(env: Env, program: str) -> None:
    env.file("medium", _sealed("ok"))
    env.message()
    marker = env.tmp_path / "batch-ran"
    for name in ("decoder.bat", "decoder.cmd"):
        (env.tmp_path / name).write_text(f'@echo off\ntype nul > "{marker}"\n', encoding="utf-8")
    command = [str(env.tmp_path / program).rstrip() if program.startswith("decoder") else program]
    _assert_failed_cleanly(env, "decoder_not_started", wechat_image_decoder=command)
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are a Windows feature")
@pytest.mark.parametrize("mode", ["sleep", "spawn"])
def test_decoder_time_limit_kills_the_decoder_and_its_children(
    env: Env, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_TIMEOUT_SECONDS", 3)
    env.file("medium", _sealed(mode))
    env.message()
    started = time.monotonic()
    _assert_failed_cleanly(env, "decoder_timeout", wechat_image_decoder=_decoder(env))
    assert time.monotonic() - started < 30
    if mode == "spawn":
        assert not _process_is_running(int((env.tmp_path / "record" / "child.pid").read_text()))


@pytest.mark.skipif(sys.platform != "win32", reason="Job Objects are a Windows feature")
def test_no_child_outlives_a_successful_decoder(env: Env) -> None:
    env.file("medium", _sealed("orphan"))
    env.message()
    code, _ = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert not _process_is_running(int((env.tmp_path / "record" / "child.pid").read_text()))


@pytest.mark.parametrize("mode", ["flood", "flood-elsewhere", "big"])
def test_decoder_output_size_limit(env: Env, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_OUTPUT_LIMIT_BYTES", 1024 * 1024)
    env.file("medium", _sealed(mode))
    env.message()
    started = time.monotonic()
    _assert_failed_cleanly(env, "decoder_output_too_large", wechat_image_decoder=_decoder(env))
    # The flooding decoders sleep for 60 s afterwards: they were stopped while still running
    assert time.monotonic() - started < 30


def test_the_source_copy_does_not_count_towards_the_size_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_OUTPUT_LIMIT_BYTES", 1000)
    env.file("medium", _sealed("ok", JPEG + bytes(900)))
    env.message()
    code, _ = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0


@pytest.mark.parametrize("md5_attribute", ["md5", "originsourcemd5"])
@pytest.mark.parametrize("matches", [True, False])
def test_decoded_image_is_checked_against_a_known_md5(env: Env, md5_attribute: str, matches: bool) -> None:
    md5 = hashlib.md5(JPEG if matches else b"another image").hexdigest()
    env.file("full", _sealed("ok"))
    env.hardlink(md5, f"{NAME}_h.dat")
    env.message(f'<msg><img {md5_attribute}="{md5}" /></msg>')
    if matches:
        code, out = env.download(wechat_image_decoder=_decoder(env))
        assert code == 0
        assert out["items"] == [_resolved(env, "image", "full", f"{NAME}_h.jpg")]
    else:
        code, out = env.download(wechat_image_decoder=_decoder(env))
        assert code == 1
        assert out["items"] == [_failed("full", "decoder_md5_mismatch")]
        assert env.written() == []
        assert _temp_leftovers() == []


def _medium_with_known_md5(env: Env, mode: str, known_content: bytes) -> None:
    md5 = hashlib.md5(known_content).hexdigest()
    env.file("medium", _sealed(mode))
    env.hardlink(md5, f"{NAME}.dat")
    env.message(f'<msg><img md5="{md5}" /></msg>')


def _assert_medium_exported(env: Env, **settings) -> None:
    code, out = env.download(**settings)
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "medium", f"{NAME}.jpg")]
    assert env.written() == [f"{NAME}.jpg"]
    assert (env.dest / f"{NAME}.jpg").read_bytes() == JPEG
    assert _temp_leftovers() == []


def test_converted_output_is_accepted_when_the_original_has_the_known_md5(env: Env) -> None:
    _medium_with_known_md5(env, "original-ok", _before_conversion())
    _assert_medium_exported(env, wechat_image_decoder=_decoder(env))
    _assert_original(env, "original-ok")


@pytest.mark.parametrize(
    "mode",
    ["ok", "original-empty", "original-link", "original-folder", "original-other"],
    ids=["missing", "empty", "link", "folder", "another-md5"],
)
def test_converted_output_without_a_usable_original_is_a_mismatch(env: Env, mode: str) -> None:
    _medium_with_known_md5(env, mode, _before_conversion())
    _assert_failed_cleanly(env, "decoder_md5_mismatch", wechat_image_decoder=_decoder(env))
    _assert_original(env, mode)


@pytest.mark.parametrize(
    "mode", ["ok", "original-ok", "original-empty", "original-link", "original-folder", "original-other"]
)
def test_output_with_the_known_md5_needs_no_original(env: Env, mode: str) -> None:
    _medium_with_known_md5(env, mode, JPEG)
    _assert_medium_exported(env, wechat_image_decoder=_decoder(env))
    _assert_original(env, mode)


@pytest.mark.parametrize("mode", ["original-ok", "original-other", "original-folder"])
def test_original_is_ignored_when_no_md5_is_known(env: Env, mode: str) -> None:
    env.file("medium", _sealed(mode))
    env.message()
    _assert_medium_exported(env, wechat_image_decoder=_decoder(env))
    _assert_original(env, mode)


def test_the_original_counts_towards_the_size_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_OUTPUT_LIMIT_BYTES", 1024 * 1024)
    _medium_with_known_md5(env, "original-big", bytes(2 * 1024 * 1024))
    _assert_failed_cleanly(env, "decoder_output_too_large", wechat_image_decoder=_decoder(env))


def test_md5_of_another_size_is_not_checked(env: Env) -> None:
    env.file("medium", _sealed("ok"))
    env.hardlink("ab" * 16, f"{NAME}_h.dat")
    env.message()
    code, _ = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0


@pytest.mark.parametrize(
    ("full", "medium", "kind", "image_size", "name", "failures"),
    [
        ("exit", "ok", "image", "medium", f"{NAME}.jpg", [("full", "decoder_exit_nonzero")]),
        ("exit", "nothing", "thumbnail", "thumbnail", f"{NAME}_t.jpg",
         [("full", "decoder_exit_nonzero"), ("medium", "decoder_no_output")]),
    ],
)
def test_decoder_failure_falls_back_to_a_smaller_size(
    env: Env, full: str, medium: str, kind: str, image_size: str, name: str, failures: list
) -> None:
    env.file("full", _sealed(full))
    env.file("medium", _sealed(medium))
    env.file("thumbnail", _sealed("ok"))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert out["items"] == [{
        **_resolved(env, kind, image_size, name),
        "decoder_failures": [{"image_size": s, "reason": r} for s, r in failures],
    }]
    assert env.written() == [name]
    assert _temp_leftovers() == []
    # Each attempt has a directory of its own
    assert len({call["cwd"] for call in _calls(env)}) == len(failures) + 1


def test_decoder_failure_falls_back_to_a_smaller_plain_file(env: Env) -> None:
    env.file("full", _sealed("exit"))
    env.file("thumbnail", JPEG)
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 0
    assert out["items"] == [{
        **_resolved(env, "thumbnail", "thumbnail", f"{NAME}_t.jpg"),
        "decoder_failures": [{"image_size": "full", "reason": "decoder_exit_nonzero"}],
    }]


def test_every_size_failing_reports_the_largest_and_lists_all(env: Env) -> None:
    env.file("full", _sealed("exit"))
    env.file("medium", _sealed("nothing"))
    env.file("thumbnail", _sealed("ok", b"no image"))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 1
    assert out["items"] == [_failed(
        "full", "decoder_exit_nonzero",
        ("medium", "decoder_no_output"), ("thumbnail", "decoder_output_not_image"),
    )]
    assert env.written() == []
    assert _temp_leftovers() == []


def test_interrupt_during_decoding_removes_the_temp_folder(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(wechat_decoder, "_bytes_in", interrupt)
    env.file("medium", _sealed("sleep"))
    env.message()
    with pytest.raises(KeyboardInterrupt):
        env.download(wechat_image_decoder=_decoder(env))
    assert env.written() == []
    assert _temp_leftovers() == []


def test_temp_folder_that_cannot_be_deleted_is_reported(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("readers.snapshot_dir.shutil.rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(wechat_decoder, "CLEANUP_SECONDS", 0)
    env.file("medium", _sealed("exit"))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 3
    assert "delete it manually" in out["error"]


def test_resolving_hardlink_file_wins_over_the_row_reference(env: Env) -> None:
    (env.img_dir / "other.dat").write_bytes(JPEG)
    env.hardlink("ab" * 16, "other.dat")
    env.file("full", JPEG + b"referenced")
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "medium", "other.jpg")]
    assert env.written() == ["other.jpg"]


def test_missing_larger_file_is_not_listed_in_failures(env: Env) -> None:
    env.file("thumbnail", JPEG)
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["failures"] == []


def test_unreadable_larger_file_is_listed_in_failures(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    hash_file = wechat_media._hash_file

    def locked_full(path: str):
        if path.endswith("_h.dat"):
            raise PermissionError(path)
        return hash_file(path)

    monkeypatch.setattr(wechat_media, "_hash_file", locked_full)
    env.file("full", JPEG)
    env.file("medium", JPEG)
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["items"] == [_resolved(env, "image", "medium", f"{NAME}.jpg")]
    assert out["failures"] == ["full image file skipped: file_missing"]


@pytest.mark.parametrize("smaller_present", [True, False])
def test_rejected_larger_file_is_listed_in_failures(env: Env, smaller_present: bool) -> None:
    winapi = pytest.importorskip("_winapi")
    target = env.tmp_path / "elsewhere"
    target.mkdir()
    winapi.CreateJunction(str(target), str(env.img_dir / f"{NAME}_h.dat"))
    if smaller_present:
        env.file("medium", JPEG)
    env.message()
    code, out = env.download()
    assert code == (0 if smaller_present else 1)
    assert out["failures"] == ["full image file skipped: symlink_rejected"]


def test_unreadable_smaller_file_is_not_listed_in_failures(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    hash_file = wechat_media._hash_file

    def locked_thumbnail(path: str):
        if path.endswith("_t.dat"):
            raise PermissionError(path)
        return hash_file(path)

    monkeypatch.setattr(wechat_media, "_hash_file", locked_thumbnail)
    env.file("full", JPEG)
    env.file("thumbnail", JPEG)
    env.message()
    code, out = env.download()
    assert code == 0
    assert out["failures"] == []


def test_cleanup_failure_after_a_successful_decode_leaves_nothing_in_to(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("readers.snapshot_dir.shutil.rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(wechat_decoder, "CLEANUP_SECONDS", 0)
    env.file("medium", _sealed("ok"))
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 3
    assert "delete it manually" in out["error"]
    assert env.written() == []


@pytest.mark.parametrize("payload", [JPEG, _sealed("ok")], ids=["plain", "decoded"])
def test_thumbnail_that_cannot_be_copied_keeps_the_image_kind(
    env: Env, monkeypatch: pytest.MonkeyPatch, payload: bytes
) -> None:
    copy_verified = wechat_media._copy_verified

    def changing_source(kind, src_path, dest_dir, dest_name, digest):
        if dest_dir == str(env.dest):
            return {"kind": kind, "status": "not_found", "reason": "source_changed_during_copy"}
        return copy_verified(kind, src_path, dest_dir, dest_name, digest)

    monkeypatch.setattr(wechat_media, "_copy_verified", changing_source)
    env.file("thumbnail", payload)
    env.message()
    code, out = env.download(wechat_image_decoder=_decoder(env))
    assert code == 1
    assert out["items"] == [{
        "kind": "image",
        "status": "not_found",
        "reason": "source_changed_during_copy",
        "image_size": "thumbnail",
    }]
