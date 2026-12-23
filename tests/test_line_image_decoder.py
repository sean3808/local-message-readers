"""line-reader download: cached images handed to the decoder the user configured (issue #97).

The cached files here are made up, and so is the decoder: it records how it was called and writes what a test asks for.
"""

from __future__ import annotations

import _winapi
import errno
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import write_settings
from test_line_download import CHAT, DownloadSource, _forbid_file_calls

from readers import wechat_decoder
from readers.line import download as line_download
from readers.line.cli import main as line_main

CONTENT = b"fictional file content"
JPEG = b"\xff\xd8\xff\xe0\x00\x04ab\xff\xda\x00\x04cd\x11\x22\xff\x00\x33\xff\xd9"
CACHED = b"made-up cached bytes"

# Called as: fake_decoder.py <record folder> <mode> <source folder> <output folder>
FAKE_DECODER = """
import json, os, sys, time

record, mode, source, output = sys.argv[1:5]


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def files_below(folder):
    found = {}
    for root, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                found[os.path.relpath(path, folder).replace(os.sep, "/")] = f.read().decode("latin-1")
    return found


# A decoder that does not read its input is what "deaf" stands for
deaf = mode.startswith("deaf-")
mode = mode.removeprefix("deaf-")
call = {
    "argv": sys.argv, "cwd": os.getcwd(), "source": source, "output": output,
    "output_before": os.listdir(output), "files": files_below(os.getcwd()), "source_files": files_below(source),
    "env": dict(os.environ), "stdin": None if deaf else sys.stdin.read(),
}
with open(os.path.join(record, "calls.jsonl"), "a", encoding="utf-8") as log:
    log.write(json.dumps(call) + chr(10))
with open(os.path.join(record, "payload"), "rb") as f:
    payload = f.read()

if mode in ("full", "thumbnail"):
    write(os.path.join(output, mode), payload)
elif mode == "exit":
    write(os.path.join(output, "full"), payload)
    sys.exit(3)
elif mode == "empty":
    write(os.path.join(output, "full"), b"")
elif mode == "other-name":
    write(os.path.join(output, "Full"), payload)
elif mode == "extra-file":
    write(os.path.join(output, "full"), payload)
    write(os.path.join(output, "notes"), payload)
elif mode == "both":
    write(os.path.join(output, "full"), payload)
    write(os.path.join(output, "thumbnail"), payload)
elif mode == "folder":
    os.mkdir(os.path.join(output, "full"))
elif mode in ("link", "linked-output"):
    import _winapi

    target = os.path.join(record, "elsewhere")
    os.makedirs(target, exist_ok=True)
    write(os.path.join(target, "full"), payload)
    if mode == "link":
        _winapi.CreateJunction(target, os.path.join(output, "full"))
    else:
        # The reader lists the temp folder while this runs. CreateJunction makes a folder and reopens it unshared,
        # which fails while a listing has it open and leaves the plain folder behind, so try again
        deadline = time.monotonic() + 10
        while True:
            try:
                if os.path.lexists(output):
                    os.rmdir(output)
                _winapi.CreateJunction(target, output)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
elif mode == "sleep":
    time.sleep(60)
elif mode == "flood":
    with open("scratch", "wb") as f:
        f.write(bytes(2 * 1024 * 1024))
        f.flush()
        time.sleep(60)
"""


class Env(DownloadSource):
    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
        super().__init__(tmp_path, capsys, monkeypatch)
        self.tmp_path = tmp_path
        self.base = self.data_dir.parent
        self.media = self.data_dir / "alpha" / "beta"
        self.thumb = self.media / "small" / "item-1"
        self.thumb.parent.mkdir(parents=True)
        self.thumb.write_bytes(CACHED)
        (self.media / "item-2").write_bytes(CACHED * 2)
        self.record = tmp_path / "record"
        self.record.mkdir()

    def decoder(self, mode: str, payload: bytes = JPEG) -> list[str]:
        script = self.tmp_path / "fake_decoder.py"
        script.write_text(FAKE_DECODER, encoding="utf-8")
        (self.record / "payload").write_bytes(payload)
        return [sys.executable, str(script), str(self.record), mode]

    def use(self, **settings: Any) -> None:
        self.line.settings = write_settings(
            self.tmp_path, archive_path=self.line.archive, line_db_path=self.line.db_file, **settings
        )

    def image(self, message_id: str = "m1", *, content_type: int = 1, info: dict | None = None, **kwargs: Any) -> None:
        self.add(message_id, {"thumbPath": str(self.thumb), **(info or {})}, content_type=content_type, **kwargs)

    def line_main_raw(self, message_id: str) -> int:
        """Run download and leave the captured output to the caller."""
        return line_main([
            "--settings", str(self.line.settings), "download", message_id,
            "--conversation", CHAT, "--to", str(self.dest),
        ])

    def calls(self) -> list[dict]:
        log = self.record / "calls.jsonl"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    def written(self) -> list[str]:
        return sorted(path.name for path in self.dest.iterdir())

    def originals(self) -> dict[str, tuple[bytes, int]]:
        return {
            str(path): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(self.media.rglob("*"))
            if path.is_file()
        }

    def resolved(self, kind: str, image_size: str, data: bytes = JPEG, ext: str = ".jpg") -> dict:
        name = f"line_m1_{image_size}{ext}"
        return {
            "kind": kind,
            "status": "resolved",
            "reason": "resolved",
            "name": name,
            "path": str(self.dest / name),
            "size": len(data),
            "image_size": image_size,
        }


@pytest.fixture
def env(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Env:
    return Env(tmp_path, capsys, monkeypatch)


def _strings(value: Any) -> list[str]:
    """Every key and string in value, also inside JSON held in a string, with "/" separators and lower case."""
    if isinstance(value, dict):
        return [found for pair in value.items() for entry in pair for found in _strings(entry)]
    if isinstance(value, list):
        return [found for entry in value for found in _strings(entry)]
    if not isinstance(value, str):
        return []
    try:
        inner = json.loads(value)
    except ValueError:
        inner = None
    if isinstance(inner, (dict, list)):
        return _strings(inner)
    return [value.replace("\\", "/").lower()]


def _temp_leftovers() -> list[str]:
    return [path.name for path in Path(tempfile.gettempdir()).glob("line-reader-*")]


@pytest.mark.parametrize(("mode", "kind"), [("full", "image"), ("thumbnail", "thumbnail")])
def test_decoded_image_is_copied_and_labelled(env: Env, mode: str, kind: str) -> None:
    env.use(line_image_decoder=env.decoder(mode))
    env.image(size=len(JPEG))
    before = env.originals()

    code, out = env.download("m1")

    assert code == 0, out
    assert out["items"] == [env.resolved(kind, mode)]
    assert (env.dest / f"line_m1_{mode}.jpg").read_bytes() == JPEG
    assert out["failures"] == []
    assert env.originals() == before
    assert _temp_leftovers() == []


def test_the_decoder_gets_a_copy_of_the_media_folder_and_no_original_path(env: Env) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    env.image(
        size=len(JPEG),
        info={
            "downloadedFileSize": len(JPEG),
            "originalPath": str(env.thumb),
            "nested": {"path": "relative/name", "also": [str(env.thumb), str(env.thumb).replace("\\", "/")]},
            "rooted": r"\\example.invalid\share\x",
            "inner": json.dumps({"thumbPath": str(env.thumb), "keep": 1}),
            "key": "fictional-value",
            "slashes": "//fictional+encoded/value==",
        },
    )

    code, out = env.download("m1")

    assert code == 0, out
    [call] = env.calls()
    assert call["source_files"] == {"small/item-1": CACHED.decode(), "item-2": (CACHED * 2).decode()}
    assert call["output_before"] == []
    given = json.loads(call["stdin"])
    assert sorted(given) == ["content_info", "content_metadata", "thumbnail_file"]
    assert given["thumbnail_file"] == "small/item-1"
    for original in (str(env.base), str(env.media)):
        path = original.replace("\\", "/").lower()
        assert not [found for found in _strings(call["argv"]) + _strings(call["stdin"]) if path in found]
    assert json.loads(given["content_info"]) == {
        "downloadedFileSize": len(JPEG),
        "nested": {"also": []},
        "inner": json.dumps({"keep": 1}),
        "key": "fictional-value",
        "slashes": "//fictional+encoded/value==",
    }
    assert json.loads(given["content_metadata"]) == {"FILE_SIZE": str(len(JPEG))}
    assert Path(call["source"]).parent == Path(call["cwd"]) == Path(call["output"]).parent
    assert Path(call["cwd"]).name.startswith("line-reader-decode-")


def test_a_video_gives_its_thumbnail(env: Env) -> None:
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image(content_type=2)

    code, out = env.download("m1")

    assert code == 0, out
    assert out["message_type"] == "video"
    assert out["items"] == [env.resolved("thumbnail", "thumbnail")]


def test_a_full_image_of_a_video_is_not_accepted(env: Env) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    env.image(content_type=2, size=len(JPEG))

    code, out = env.download("m1")

    assert code == 1
    assert out["items"] == [{"kind": "thumbnail", "status": "decoder_failed", "reason": "decoder_no_output"}]
    assert env.written() == []


@pytest.mark.parametrize(("content_type", "kind"), [(1, "image"), (2, "thumbnail")])
def test_without_a_decoder_cached_media_is_reported_as_encrypted(env: Env, content_type: int, kind: str) -> None:
    env.image(content_type=content_type)

    code, out = env.download("m1")

    assert code == 1
    assert out["items"] == [
        {"kind": kind, "status": "encrypted_unsupported", "reason": "encrypted_or_unrecognized_image"}
    ]
    assert env.written() == []


def _png_chunk(name: bytes, data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + name + data + bytes(4)


PNG = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", bytes(13)) + _png_chunk(b"IEND", b"")


def _assert_nothing_exported(env: Env) -> None:
    assert env.written() == []
    assert _temp_leftovers() == []


def _refused(env: Env, expected: dict, message_id: str = "m1") -> dict:
    code, out = env.download(message_id)
    assert code == 1, out
    assert out["items"] == [expected]
    _assert_nothing_exported(env)
    return out


def _failed(reason: str, kind: str = "image") -> dict:
    return {"kind": kind, "status": "decoder_failed", "reason": reason}


@pytest.mark.parametrize(
    ("mode", "payload", "reason"),
    [
        ("exit", JPEG, "decoder_exit_nonzero"),
        ("nothing", JPEG, "decoder_no_output"),
        ("empty", JPEG, "decoder_no_output"),
        ("other-name", JPEG, "decoder_no_output"),
        ("extra-file", JPEG, "decoder_no_output"),
        ("both", JPEG, "decoder_no_output"),
        ("folder", JPEG, "decoder_no_output"),
        ("link", JPEG, "decoder_no_output"),
        ("linked-output", JPEG, "decoder_no_output"),
        ("full", b"not an image at all", "decoder_output_not_image"),
        ("full", JPEG[:-2], "decoder_output_truncated"),
        ("thumbnail", PNG[:-1], "decoder_output_truncated"),
    ],
)
def test_decoder_failure(env: Env, mode: str, payload: bytes, reason: str) -> None:
    env.use(line_image_decoder=env.decoder(mode, payload))
    env.image(size=len(payload))
    before = env.originals()

    _refused(env, _failed(reason))

    assert env.originals() == before


@pytest.mark.parametrize(
    ("mode", "constant", "value", "reason"),
    [
        ("sleep", "DECODER_TIMEOUT_SECONDS", 3, "decoder_timeout"),
        ("flood", "DECODER_OUTPUT_LIMIT_BYTES", 1024 * 1024, "decoder_output_too_large"),
    ],
)
def test_decoder_limits(env: Env, monkeypatch: pytest.MonkeyPatch, mode, constant, value, reason) -> None:
    monkeypatch.setattr(wechat_decoder, constant, value)
    env.use(line_image_decoder=env.decoder(mode))
    env.image()
    started = time.monotonic()

    _refused(env, _failed(reason))

    assert time.monotonic() - started < 30


def test_the_media_copy_does_not_count_towards_the_output_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_OUTPUT_LIMIT_BYTES", 1000)
    for number in range(5):
        (env.media / f"more-{number}").write_bytes(bytes(900))
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image()

    code, out = env.download("m1")

    assert code == 0, out


@pytest.mark.parametrize("program", ["no-such-decoder-program", "decoder.bat"])
def test_decoder_that_cannot_be_started(env: Env, program: str) -> None:
    env.use(line_image_decoder=[program])
    env.image()

    _refused(env, _failed("decoder_not_started"))


@pytest.mark.parametrize(("size", "reason"), [(len(JPEG) + 1, "size_differs_from_original"),
                                              (None, "original_size_unknown")])
def test_a_full_image_must_have_the_original_size(env: Env, size: int | None, reason: str) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    env.image(size=size)

    _refused(env, {"kind": "image", "status": "not_found", "reason": reason})


def test_a_media_folder_above_the_limit_is_not_copied(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(line_download, "MEDIA_FOLDER_LIMIT_BYTES", len(CACHED) * 3 - 1)

    def no_copy(*_args: Any) -> None:
        raise AssertionError("a file was copied")

    monkeypatch.setattr(line_download, "_copy_file", no_copy)
    env.use(line_image_decoder=env.decoder("full"))
    env.image()

    _refused(env, {"kind": "image", "status": "unsupported", "reason": "media_folder_too_large"})
    assert env.calls() == []


@pytest.mark.parametrize("grown", ["a listed file", "a new file"])
def test_a_media_folder_that_grows_past_the_limit_during_the_copy(
    env: Env, monkeypatch: pytest.MonkeyPatch, grown: str
) -> None:
    monkeypatch.setattr(line_download, "MEDIA_FOLDER_LIMIT_BYTES", len(CACHED) * 3)
    copy_file = line_download._copy_file

    def grow_then_copy(source: str, target: str, limit: int) -> int | None:
        if grown == "a new file":
            (env.media / "item-3").write_bytes(CACHED)
        else:
            Path(source).write_bytes(CACHED * 4)
        return copy_file(source, target, limit)

    monkeypatch.setattr(line_download, "_copy_file", grow_then_copy)
    env.use(line_image_decoder=env.decoder("full"))
    env.image()

    _refused(env, {"kind": "image", "status": "unsupported", "reason": "media_folder_too_large"})
    assert env.calls() == []


def test_an_unreadable_media_file_is_skipped_and_counted(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    real_open = open

    def locked(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path) == str(env.media / "item-2"):
            raise PermissionError(13, "locked", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", locked)
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image()

    code, out = env.download("m1")

    assert code == 0, out
    assert list(env.calls()[0]["source_files"]) == ["small/item-1"]
    assert out["failures"] == [
        f"LINE message m1 in conversation {CHAT}: 1 entries of the media folder were not copied for the decoder"
    ]


def test_a_link_inside_the_media_folder_is_not_followed(env: Env) -> None:
    elsewhere = env.tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "private").write_bytes(b"outside the media folder")
    _winapi.CreateJunction(str(elsewhere), str(env.media / "junction"))
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image()

    code, out = env.download("m1")

    assert code == 0, out
    assert sorted(env.calls()[0]["source_files"]) == ["item-2", "small/item-1"]
    [failure] = out["failures"]
    assert "1 entries" in failure and "junction" not in failure


SECRET = "fictional-secret-value"


@pytest.mark.parametrize("mode", ["full", "exit", "nothing", "sleep"])
def test_the_message_data_goes_only_to_standard_input(
    env: Env, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_TIMEOUT_SECONDS", 3)
    env.use(line_image_decoder=env.decoder(mode))
    env.add(
        "m1",
        {"thumbPath": str(env.thumb), "secret": SECRET},
        content_type=1,
        metadata=json.dumps({"FILE_SIZE": str(len(JPEG)), "secret": SECRET}),
    )

    code = env.line_main_raw("m1")
    captured = env.capsys.readouterr()

    assert code == (0 if mode == "full" else 1), captured.out
    [call] = env.calls()
    assert SECRET in call.pop("stdin")
    assert SECRET not in json.dumps(call)  # arguments, environment and every file the decoder could see
    assert SECRET not in captured.out + captured.err
    for path in env.tmp_path.rglob("*"):
        if path.is_file() and path.parent != env.record:
            assert SECRET.encode() not in path.read_bytes(), path


@pytest.mark.parametrize("mode", ["deaf-full", "deaf-sleep"])
def test_a_decoder_that_does_not_read_its_input_still_finishes(
    env: Env, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setattr(wechat_decoder, "DECODER_TIMEOUT_SECONDS", 5)
    env.use(line_image_decoder=env.decoder(mode))
    env.image(size=len(JPEG), info={"large": "x" * (4 * 1024 * 1024)})
    started = time.monotonic()

    code, out = env.download("m1")

    assert time.monotonic() - started < 30
    assert env.calls()[0]["stdin"] is None
    if mode == "deaf-full":
        assert code == 0, out
    else:
        assert out["items"] == [_failed("decoder_timeout")]


def test_a_temp_folder_that_cannot_be_deleted_stops_with_exit_code_3(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("readers.snapshot_dir.shutil.rmtree", lambda *args, **kwargs: None)
    monkeypatch.setattr(wechat_decoder, "CLEANUP_SECONDS", 0)
    _winapi.CreateJunction(str(env.record), str(env.media / "junction"))
    env.use(line_image_decoder=env.decoder("full"))
    env.image(size=len(JPEG))

    code, out = env.download("m1")

    assert code == 3, out
    assert "delete it manually" in out["error"] and "line-reader-decode-" in out["error"]
    assert env.written() == []
    assert out["refresh"]["status"] == "ok"
    assert any("1 entries of the media folder" in failure for failure in out["failures"])
    # The database snapshot could not be deleted either, and the user has to hear of it
    assert any("Temporary snapshot could not be deleted" in failure for failure in out["failures"])


def test_an_existing_destination_file_is_not_overwritten_by_a_decoded_one(env: Env) -> None:
    (env.dest / "line_m1_full.jpg").write_bytes(b"already here")
    env.use(line_image_decoder=env.decoder("full"))
    env.image(size=len(JPEG))

    code, out = env.download("m1")

    assert code == 0, out
    assert out["items"][0]["name"] == "line_m1_full (1).jpg"
    assert (env.dest / "line_m1_full.jpg").read_bytes() == b"already here"


@pytest.mark.parametrize("decoder", [True, False])
def test_a_saved_copy_wins(env: Env, decoder: bool) -> None:
    if decoder:
        env.use(line_image_decoder=env.decoder("thumbnail"))
    saved = env.file("photo.jpg")
    env.image(info={"downloadedPath": str(saved), "downloadedFileSize": len(CONTENT)}, size=None)

    code, out = env.download("m1")

    assert code == 0, out
    [item] = out["items"]
    assert (item["name"], item.get("image_size")) == ("photo.jpg", "full" if decoder else None)
    assert env.calls() == []


@pytest.mark.parametrize("decoder", [True, False])
def test_a_rejected_saved_copy(env: Env, decoder: bool) -> None:
    if decoder:
        env.use(line_image_decoder=env.decoder("thumbnail"))
    saved = env.file("photo.jpg", CONTENT + b" edited")
    env.image(info={"downloadedPath": str(saved)}, size=len(CONTENT))

    code, out = env.download("m1")

    if decoder:
        assert code == 0, out
        assert out["items"] == [env.resolved("thumbnail", "thumbnail")]
        assert out["failures"] == [
            f"LINE message m1 in conversation {CHAT}: the saved copy was not used: size_differs_from_original"
        ]
    else:
        assert code == 1
        assert out["items"] == [{"kind": "image", "status": "not_found", "reason": "size_differs_from_original"}]
        assert out["failures"] == []


@pytest.mark.parametrize("content_type", [1, 2])
def test_a_row_without_a_thumbnail_path_keeps_the_old_result(env: Env, content_type: int) -> None:
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.add("m1", {}, content_type=content_type)

    _refused(env, {
        "kind": "image" if content_type == 1 else None,
        "status": "unsupported",
        "reason": "unsupported_message_type",
    })
    assert env.calls() == []


def test_a_missing_thumbnail_does_not_stop_the_decoder(env: Env) -> None:
    env.thumb.unlink()
    env.use(line_image_decoder=env.decoder("full"))
    env.image(size=len(JPEG))

    code, out = env.download("m1")

    assert code == 0, out
    assert json.loads(env.calls()[0]["stdin"])["thumbnail_file"] == "small/item-1"


@pytest.mark.parametrize("decoder", [True, False])
@pytest.mark.parametrize(
    ("relative", "reason"),
    [
        ("elsewhere/a/b/c/item", "unsafe_path_rejected"),
        ("LINE/Data/item", "unsafe_path_rejected"),
        ("LINE/Data/alpha/beta", "unsafe_path_rejected"),
        ("LINE/Data/alpha/beta/../beta/small/item-1", "unsafe_path_rejected"),
        ("LINE/Data/db/beta/item", "path_inside_line_data"),
        ("LINE/Data/alpha/gone/item", "file_missing"),
    ],
)
def test_a_thumbnail_path_that_is_refused(env: Env, decoder: bool, relative: str, reason: str) -> None:
    if decoder:
        env.use(line_image_decoder=env.decoder("full"))
    target = env.tmp_path / "localappdata" / relative
    if ".." not in relative and reason != "file_missing" and not target.is_dir():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(CACHED)
    env.add("m1", {"thumbPath": str(env.tmp_path / "localappdata") + "\\" + relative.replace("/", "\\")},
            content_type=1)

    _refused(env, {"kind": "image", "status": "not_found", "reason": reason})
    assert env.calls() == []


def test_without_a_decoder_a_missing_thumbnail_is_a_missing_file(env: Env) -> None:
    env.thumb.unlink()
    env.image(content_type=2)

    _refused(env, {"kind": "thumbnail", "status": "not_found", "reason": "file_missing"})


@pytest.mark.parametrize("where", ["configured", "containing", "linked"])
def test_a_media_folder_of_the_configured_database_is_refused(env: Env, where: str) -> None:
    database_dir = env.media / "database" if where == "containing" else env.media
    database_dir.mkdir(exist_ok=True)
    if where == "linked":
        database_dir = env.tmp_path / "database"
        database_dir.mkdir()
    moved = database_dir / env.line.db_file.name
    moved.write_bytes(env.line.db_file.read_bytes())
    env.line.db_file = moved
    env.use(line_image_decoder=env.decoder("full"))
    if where == "linked":
        _winapi.CreateJunction(str(env.media), str(database_dir / "junction"))
    env.image()

    _refused(env, {"kind": "image", "status": "not_found", "reason": "path_inside_line_data"})
    assert env.calls() == []


def test_a_network_thumbnail_path_causes_no_file_system_call(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    calls = _forbid_file_calls(monkeypatch, "example.invalid")
    env.add("m1", {"thumbPath": r"\\example.invalid\share\a\b\c\item"}, content_type=1)

    _refused(env, {"kind": "image", "status": "not_found", "reason": "unsafe_path_rejected"})
    assert calls == []


@pytest.mark.parametrize("linked", ["media", "below"])
def test_a_link_in_the_thumbnail_path_is_refused(env: Env, linked: str) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    if linked == "media":
        _winapi.CreateJunction(str(env.media), str(env.data_dir / "alpha" / "linked"))
        thumb = env.data_dir / "alpha" / "linked" / "small" / "item-1"
    else:
        _winapi.CreateJunction(str(env.thumb.parent), str(env.media / "linked"))
        thumb = env.media / "linked" / "item-1"
    env.add("m1", {"thumbPath": str(thumb)}, content_type=1)

    _refused(env, {"kind": "image", "status": "not_found", "reason": "symlink_rejected"})
    assert env.calls() == []


def test_the_destination_must_be_outside_the_line_folder(env: Env) -> None:
    env.use(line_image_decoder=env.decoder("full"))
    env.image()
    inside = env.base / "cache"
    inside.mkdir()

    code, out = env.download("m1", CHAT, inside)

    assert code == 1
    assert "Destination" in out["error"]
    assert list(inside.iterdir()) == []
    assert env.calls() == []


@pytest.mark.parametrize("mode", ["thumbnail", "full", "exit"])
@pytest.mark.parametrize("content_type", [1, 2])
def test_unreadable_content_metadata_is_listed_once(env: Env, content_type: int, mode: str) -> None:
    env.use(line_image_decoder=env.decoder(mode))
    env.image(content_type=content_type, metadata="not json " + SECRET)

    _, out = env.download("m1")

    assert json.loads(env.calls()[0]["stdin"])["content_metadata"] is None
    [failure] = [f for f in out["failures"] if "_contentMetadata" in f]
    assert "m1" in failure and SECRET not in failure


@pytest.mark.parametrize("decoder", [True, False])
def test_unreadable_content_info_of_a_video_is_listed(env: Env, decoder: bool) -> None:
    if decoder:
        env.use(line_image_decoder=env.decoder("thumbnail"))
    env.add("m1", "not json " + SECRET, content_type=2)

    out = _refused(env, {"kind": None, "status": "unsupported", "reason": "unsupported_message_type"})

    [failure] = out["failures"]
    assert "_contentInfo" in failure and "m1" in failure and SECRET not in failure


def _fail_copy_writes(monkeypatch: pytest.MonkeyPatch, name: str, error: OSError, *, on_open: bool) -> None:
    """Make writing the media copy of the file called name fail."""
    real_open = open

    class Full:
        def __init__(self, stream: Any) -> None:
            self.stream = stream

        def __enter__(self) -> Full:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.stream.close()

        def write(self, _data: bytes) -> int:
            raise error

    def failing(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        target = Path(str(path))
        if mode == "xb" and target.name == name and "source" in target.parts:
            if on_open:
                raise error
            return Full(real_open(path, mode, *args, **kwargs))
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing)


@pytest.mark.parametrize("on_open", [True, False])
def test_a_failed_write_to_the_temp_folder_fails_the_command(
    env: Env, monkeypatch: pytest.MonkeyPatch, on_open: bool
) -> None:
    _fail_copy_writes(monkeypatch, "item-2", OSError(errno.ENOSPC, "No space left on device"), on_open=on_open)
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image()

    code, out = env.download("m1")

    assert code == 1, out
    assert "No space left" in out["error"]
    assert env.calls() == []
    _assert_nothing_exported(env)


@pytest.mark.parametrize(
    "error",
    [OSError(errno.ENAMETOOLONG, "File name too long"), FileNotFoundError(errno.ENOENT, "No such file")],
    ids=["name-too-long", "windows-long-path"],
)
def test_a_copy_whose_path_is_too_long_is_skipped(
    env: Env, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    name = "n" * 80
    (env.media / name).write_bytes(CACHED)
    if isinstance(error, FileNotFoundError):
        # Windows reports a path over its limit as not found; make the temp folder deep enough to be over it
        deep = env.tmp_path / ("d" * 60)
        deep.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(deep))
    _fail_copy_writes(monkeypatch, name, error, on_open=True)
    env.use(line_image_decoder=env.decoder("thumbnail"))
    env.image()

    code, out = env.download("m1")

    assert code == 0, out
    assert sorted(env.calls()[0]["source_files"]) == ["item-2", "small/item-1"]
    assert any("1 entries of the media folder" in failure for failure in out["failures"])


@pytest.mark.parametrize("repeat", range(50))
def test_tmp_linked_output_repeated(env: Env, repeat: int) -> None:
    test_decoder_failure(env, "linked-output", JPEG, "decoder_no_output")


@pytest.mark.parametrize("release", [True, False])
def test_tmp_linked_output_while_held(env: Env, release: bool) -> None:
    command = env.decoder("linked-output")
    source, output = env.tmp_path / "source", env.tmp_path / "output"
    source.mkdir()
    output.mkdir()
    # GENERIC_READ without FILE_SHARE_DELETE: the folder cannot be removed while this is open
    handle = _winapi.CreateFile(str(output), 0x80000000, 3, 0, 3, 0x02000000, 0)
    process = subprocess.Popen(
        [*command, str(source), str(output)], stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    )
    written = env.record / "elsewhere" / "full"
    deadline = time.monotonic() + 30
    while not written.exists():
        assert time.monotonic() < deadline and process.poll() is None
        time.sleep(0.05)
    if release:
        time.sleep(2)
        assert process.poll() is None
        _winapi.CloseHandle(handle)
        assert process.wait(30) == 0, process.stderr.read()
        assert output.is_junction()
    else:
        assert process.wait(30) != 0
        assert "PermissionError" in process.stderr.read()
        assert not output.is_junction()
        _winapi.CloseHandle(handle)
