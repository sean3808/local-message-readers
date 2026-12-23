"""line-reader download: copying files that LINE Desktop saved on this computer (issue #26)."""

from __future__ import annotations

import _winapi
import builtins
import json
import os
from pathlib import Path
from typing import Any

import pytest
from line_fakes import LineSource
from test_line_messages import TEST_PASSPHRASE

import key_extractor
from readers.line import download as line_download
from readers.line.cli import main as line_main

CHAT = "u_bob_fictional"
SELF = "u_self_fictional"
CONTENT = b"fictional file content"


class DownloadSource:
    def __init__(self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(key_extractor, "extract_key", lambda *_a, **_k: TEST_PASSPHRASE)
        self.data_dir = tmp_path / "localappdata" / "LINE" / "Data"
        self.data_dir.mkdir(parents=True)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        # The database's folder is protected, so it gets one of its own
        self.db_dir = tmp_path / "line-db"
        self.db_dir.mkdir()
        self.line = LineSource(self.db_dir, capsys)
        self.line.execute("ALTER TABLE _message ADD COLUMN _contentInfo TEXT")
        self.saved = tmp_path / "saved"
        self.saved.mkdir()
        self.dest = tmp_path / "out"
        self.dest.mkdir()
        self.capsys = capsys

    def file(self, name: str = "report.pdf", content: bytes = CONTENT) -> Path:
        path = self.saved / name
        path.write_bytes(content)
        return path

    def add(
        self,
        message_id: str,
        info: dict[str, Any] | str | None,
        *,
        content_type: int = 14,
        size: int | None = len(CONTENT),
        chat: str = CHAT,
        sender: str = CHAT,
        metadata: str | None = None,
    ) -> None:
        if metadata is None and size is not None:
            metadata = json.dumps({"FILE_SIZE": str(size)})
        self.line.execute(
            "INSERT INTO _message (_id, _chatId, _from, _createdTime, _contentType, _contentMetadata, _contentInfo) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                chat,
                sender,
                1761297400000,
                content_type,
                metadata,
                json.dumps(info) if isinstance(info, dict) else info,
            ),
        )

    def download(
        self, message_id: str, conversation: str = CHAT, to: Path | None = None, *flags: str
    ) -> tuple[int, dict[str, Any]]:
        code = line_main(
            [
                "--settings",
                str(self.line.settings),
                *flags,
                "download",
                message_id,
                "--conversation",
                conversation,
                "--to",
                str(to or self.dest),
            ]
        )
        return code, json.loads(self.capsys.readouterr().out)

    def refused(self, message_id: str, info: dict[str, Any] | str | None, **kwargs: Any) -> dict[str, Any]:
        """Add a message and download it, asserting nothing was copied; returns the only item."""
        self.add(message_id, info, **kwargs)
        code, out = self.download(message_id)
        assert code == 1, out
        assert list(self.dest.iterdir()) == []
        [item] = out["items"]
        return item


@pytest.fixture
def source(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> DownloadSource:
    return DownloadSource(tmp_path, capsys, monkeypatch)


def test_saved_file_is_copied(source):
    saved = source.file()
    source.add("m1", {"downloadedPath": str(saved), "downloadedFileSize": len(CONTENT)})

    code, out = source.download("m1", "Bob Custom")

    assert code == 0, out
    copy = source.dest / "report.pdf"
    assert copy.read_bytes() == CONTENT
    assert out["conversation"] == {"id": CHAT, "name": "Bob Custom", "is_group": False}
    assert out["message_id"] == "m1"
    assert out["message_type"] == "file"
    assert out["timestamp"] == 1761297400
    assert out["time"].startswith("2025-10-")
    assert out["failures"] == []
    assert out["items"] == [
        {
            "kind": "file",
            "status": "resolved",
            "reason": "resolved",
            "name": "report.pdf",
            "path": str(copy),
            "size": len(CONTENT),
        }
    ]


def test_download_is_listed_in_help(capsys):
    with pytest.raises(SystemExit):
        line_main(["--help"])
    assert "download" in capsys.readouterr().out


@pytest.mark.parametrize("info", [None, {}, {"downloadedPath": ""}])
def test_a_file_never_downloaded_here_says_what_the_user_can_do(source, info):
    item = source.refused("m1", info)
    assert (item["kind"], item["status"], item["reason"]) == ("file", "not_found", "never_downloaded")
    assert "save it in LINE Desktop" in item["hint"]


def test_a_saved_copy_that_is_gone(source):
    item = source.refused("m1", {"downloadedPath": str(source.saved / "gone.pdf")})
    assert item == {"kind": "file", "status": "not_found", "reason": "file_missing"}


def test_a_saved_copy_of_another_size_is_refused(source):
    edited = source.file(content=CONTENT + b" edited by the user")
    item = source.refused("m1", {"downloadedPath": str(edited)})
    assert item == {"kind": "file", "status": "not_found", "reason": "size_differs_from_original"}


def test_without_a_file_size_the_size_recorded_at_saving_is_compared(source):
    edited = source.file(content=CONTENT + b" edited by the user")
    info = {"downloadedPath": str(edited), "downloadedFileSize": len(CONTENT)}
    item = source.refused("m1", info, size=None)
    assert item["reason"] == "size_differs_from_original"


@pytest.mark.parametrize("key", ["originalPath", "path"])
def test_a_file_sent_from_this_computer_is_copied_from_its_original(source, key):
    original = source.file("sent.pdf")
    edited = source.file("saved.pdf", CONTENT + b" edited")
    source.add("m1", {"downloadedPath": str(edited), key: str(original)}, sender=SELF)

    code, out = source.download("m1")

    assert code == 0, out
    assert out["items"][0]["name"] == "sent.pdf"
    assert (source.dest / "sent.pdf").read_bytes() == CONTENT


def test_an_image_the_user_saved_is_copied(source):
    saved = source.file("photo.jpg")
    source.add("m1", {"downloadedPath": str(saved), "downloadedFileSize": len(CONTENT)}, content_type=1, size=None)

    code, out = source.download("m1")

    assert code == 0, out
    assert (out["message_type"], out["items"][0]["kind"]) == ("image", "image")
    assert "image_size" not in out["items"][0]
    assert (source.dest / "photo.jpg").read_bytes() == CONTENT


@pytest.mark.parametrize("content_type", [0, 1, 2, 3])
def test_other_messages_are_unsupported(source, content_type):
    original = source.file("sent.jpg")
    info = {"path": str(original), "originalPath": str(original)}
    # An image or video with a thumbPath is cached media: test_line_image_decoder.py
    if content_type in (0, 3):
        info["thumbPath"] = str(original)
    item = source.refused("m1", info, content_type=content_type)
    assert (item["status"], item["reason"]) == ("unsupported", "unsupported_message_type")


@pytest.mark.parametrize("info", ["not json", "[1]"])
def test_unreadable_content_info(source, info):
    item = source.refused("m1", info)
    assert (item["status"], item["reason"]) == ("unsupported", "malformed_content_info")


def _forbid_file_calls(monkeypatch: pytest.MonkeyPatch, marker: str) -> list[str]:
    """Make every file system call on a path containing marker fail, and record it."""
    calls: list[str] = []

    def guard(module: Any, name: str) -> None:
        real = getattr(module, name)

        def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
            if marker in str(path):
                calls.append(f"{name}({path})")
                raise AssertionError(f"file system call on a forbidden path: {name}")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)

    for name in ("stat", "lstat", "open", "scandir"):
        guard(os, name)
    for name in ("realpath", "exists", "lexists", "isfile", "isdir"):
        guard(os.path, name)
    guard(builtins, "open")
    return calls


@pytest.mark.parametrize(
    "path",
    [
        r"\\example.invalid\share\report.pdf",
        "//example.invalid/share/report.pdf",
        r"\\?\UNC\example.invalid\share\report.pdf",
        r"\/example.invalid/share/report.pdf",
    ],
)
def test_a_network_path_causes_no_file_system_call(source, monkeypatch, path):
    calls = _forbid_file_calls(monkeypatch, "example.invalid")
    item = source.refused("m1", {"downloadedPath": path})
    assert item["reason"] == "unsafe_path_rejected"
    assert calls == []


@pytest.mark.parametrize(
    "path",
    [
        r"\\.\fictional-device",
        r"\\?\C:\fictional-device\report.pdf",
        r"C:\fictional-device\NUL",
        r"C:\fictional-device\con.txt",
        r"C:\fictional-device\COM1 .log",
        r"C:\fictional-device\report.pdf:stream",
        r"C:\fictional-device\..\report.pdf",
        r"C:fictional-device",
        r"\fictional-device\report.pdf",
    ],
)
def test_a_device_or_irregular_path_is_rejected_unread(source, monkeypatch, path):
    calls = _forbid_file_calls(monkeypatch, "fictional-device")
    item = source.refused("m1", {"downloadedPath": path})
    assert item["reason"] == "unsafe_path_rejected"
    assert calls == []


def test_a_mapped_network_drive_is_rejected_before_any_call_on_the_path(source, monkeypatch):
    monkeypatch.setattr(line_download, "_drive_type", lambda _root: 4)
    calls = _forbid_file_calls(monkeypatch, "fictional-mapped")
    item = source.refused("m1", {"downloadedPath": r"Q:\fictional-mapped\report.pdf"})
    assert item["reason"] == "unsafe_path_rejected"
    assert calls == []


def test_a_link_in_the_path_is_rejected(source, tmp_path):
    source.file()
    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(source.saved), str(junction))
    item = source.refused("m1", {"downloadedPath": str(junction / "report.pdf")})
    assert item["reason"] == "symlink_rejected"


def test_a_folder_is_not_a_file(source):
    item = source.refused("m1", {"downloadedPath": str(source.saved)})
    assert item["reason"] == "file_missing"


def test_a_path_inside_the_line_data_folder_is_rejected(source):
    inside = source.data_dir / "cached.pdf"
    inside.write_bytes(CONTENT)
    item = source.refused("m1", {"downloadedPath": str(inside)})
    assert item["reason"] == "path_inside_line_data"


def test_an_existing_destination_file_is_not_overwritten(source):
    saved = source.file()
    (source.dest / "report.pdf").write_bytes(b"already here")
    source.add("m1", {"downloadedPath": str(saved)})

    code, out = source.download("m1")

    assert code == 0, out
    assert out["items"][0]["name"] == "report (1).pdf"
    assert (source.dest / "report.pdf").read_bytes() == b"already here"
    assert (source.dest / "report (1).pdf").read_bytes() == CONTENT


def test_a_file_that_changes_during_the_copy_is_not_kept(source, monkeypatch):
    saved = source.file()
    real_hash = line_download.hash_file

    def hash_then_change(path: str) -> tuple[str, bytes]:
        result = real_hash(path)
        saved.write_bytes(CONTENT.upper())
        return result

    monkeypatch.setattr(line_download, "hash_file", hash_then_change)
    item = source.refused("m1", {"downloadedPath": str(saved)})
    assert item == {"kind": "file", "status": "not_found", "reason": "source_changed_during_copy"}


def test_a_thread_reply_is_downloaded_through_its_parent_room(source):
    source.add("m1", {"downloadedPath": str(source.file())}, chat="t_thread_1")

    code, out = source.download("m1", "s_open_main")

    assert code == 0, out
    assert out["conversation"] == {"id": "s_open_main", "name": "Fictional OpenChat", "is_group": True}


def test_a_message_of_another_conversation_is_not_found(source):
    source.add("m1", {"downloadedPath": str(source.file())})

    code, out = source.download("m1", "u_alice_1")

    assert code == 1
    assert "Message not found" in out["error"]


def test_an_ambiguous_conversation_name_lists_the_candidates(source):
    code, out = source.download("m1", "Alice Fictional")

    assert code == 1
    assert [c["id"] for c in out["alternatives"]] == ["u_alice_1", "u_alice_2"]


@pytest.mark.parametrize("where", ["missing", "inside_line_data"])
def test_the_destination_must_be_an_existing_folder_outside_line_data(source, where):
    source.add("m1", {"downloadedPath": str(source.file())})
    to = source.dest / "missing" if where == "missing" else source.data_dir

    code, out = source.download("m1", to=to)

    assert code == 1
    assert "Destination" in out["error"]
    assert list(source.data_dir.iterdir()) == []


def test_a_copy_whose_original_size_is_unknown_is_refused(source):
    item = source.refused("m1", {"downloadedPath": str(source.file())}, size=None)
    assert item == {"kind": "file", "status": "not_found", "reason": "original_size_unknown"}


@pytest.mark.parametrize(
    ("metadata", "info_size"),
    [
        ("not json secret-value", None),
        ('{"FILE_SIZE": "secret-value"}', None),
        (None, "secret-value"),
        (None, "1e999"),
    ],
)
def test_an_unreadable_size_is_listed_in_failures(source, metadata, info_size):
    info = json.dumps({"downloadedPath": str(source.file())})
    if info_size is not None:
        raw = info_size if info_size == "1e999" else json.dumps(info_size)
        info = f'{info[:-1]}, "downloadedFileSize": {raw}}}'
    source.add("m1", info, size=None, metadata=metadata)

    code, out = source.download("m1")

    assert code == 1, out
    assert out["items"] == [{"kind": "file", "status": "not_found", "reason": "original_size_unknown"}]
    [failure] = [f for f in out["failures"] if "size" in f]
    assert "m1" in failure
    assert "secret-value" not in failure and "report.pdf" not in failure


def test_an_unreadable_file_size_falls_back_to_the_recorded_size_and_is_listed(source):
    info = {"downloadedPath": str(source.file()), "downloadedFileSize": len(CONTENT)}
    source.add("m1", info, metadata='{"FILE_SIZE": "secret-value"}')

    code, out = source.download("m1")

    assert code == 0, out
    assert any("m1" in f and "FILE_SIZE" in f for f in out["failures"])


def test_unreadable_content_info_is_listed_in_failures(source):
    source.add("m1", "not json secret-value")

    code, out = source.download("m1")

    assert code == 1
    assert out["items"][0]["reason"] == "malformed_content_info"
    [failure] = [f for f in out["failures"] if "_contentInfo" in f]
    assert "m1" in failure and "secret-value" not in failure


@pytest.mark.parametrize("key", ["originalPath", "path"])
def test_a_message_from_someone_else_uses_only_the_saved_copy(source, key):
    item = source.refused("m1", {key: str(source.file())})
    assert item["reason"] == "never_downloaded"


@pytest.mark.parametrize("sender", ["", SELF])
def test_originals_are_kept_unless_the_sender_is_known_to_be_someone_else(source, sender):
    source.add("m1", {"originalPath": str(source.file())}, sender=sender)

    code, out = source.download("m1")

    assert code == 0, out


def test_originals_are_kept_when_the_own_id_is_unknown(source):
    source.line.execute("DELETE FROM _profile")
    source.add("m1", {"originalPath": str(source.file())})

    code, out = source.download("m1")

    assert code == 0, out


def test_a_drive_letter_that_does_not_exist_is_a_missing_file(source, monkeypatch):
    monkeypatch.setattr(line_download, "_drive_type", lambda _root: 1)
    calls = _forbid_file_calls(monkeypatch, "fictional-unplugged")
    item = source.refused("m1", {"downloadedPath": r"Q:\fictional-unplugged\report.pdf"})
    assert item["reason"] == "file_missing"
    assert calls == []


def test_an_unknown_drive_type_is_rejected(source, monkeypatch):
    monkeypatch.setattr(line_download, "_drive_type", lambda _root: 0)
    item = source.refused("m1", {"downloadedPath": r"Q:\fictional\report.pdf"})
    assert item["reason"] == "unsafe_path_rejected"


@pytest.fixture(params=["setting", "flag"])
def database_elsewhere(source, request) -> tuple[DownloadSource, list[str]]:
    """The database is outside LINE's default folder, named by the settings file or by --db-path."""
    if request.param == "setting":
        return source, []
    other = source.db_dir.parent / "flag-db"
    other.mkdir()
    moved = other / source.line.db_file.name
    moved.write_bytes(source.line.db_file.read_bytes())
    source.db_dir, source.line.db_file = other, moved
    return source, ["--db-path", str(moved)]


def test_the_folder_of_the_configured_database_is_protected(database_elsewhere):
    source, flags = database_elsewhere
    source.add("m1", {"downloadedPath": str(source.file())})
    source.add("m2", {"downloadedPath": str(source.line.db_file)})
    before = sorted(p.name for p in source.db_dir.iterdir())

    code, out = source.download("m1", CHAT, source.db_dir, *flags)
    assert code == 1
    assert "Destination" in out["error"]
    assert sorted(p.name for p in source.db_dir.iterdir()) == before

    code, out = source.download("m2", CHAT, None, *flags)
    assert code == 1
    assert out["items"][0]["reason"] == "path_inside_line_data"
    assert list(source.dest.iterdir()) == []


def test_link_targets_inside_the_database_folder_are_protected(source, tmp_path):
    target = tmp_path / "linked"
    target.mkdir()
    (target / "cached.pdf").write_bytes(CONTENT)
    _winapi.CreateJunction(str(target), str(source.db_dir / "junction"))
    source.add("m1", {"downloadedPath": str(source.file())})
    source.add("m2", {"downloadedPath": str(target / "cached.pdf")})

    code, out = source.download("m1", to=target)
    assert code == 1
    assert "Destination" in out["error"]

    code, out = source.download("m2")
    assert code == 1
    assert out["items"][0]["reason"] == "path_inside_line_data"
