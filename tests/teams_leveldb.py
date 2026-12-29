"""Write a small Teams cache as a real LevelDB, so that tests go through the real IndexedDB decoder. Fictional data only."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any

from ccl_chromium_reader.ccl_chromium_indexeddb import IndexedDb

_CONVERSATIONS, _REPLYCHAINS = 1, 2  # database numbers; each database has one store, number 1
_LOG_BLOCK = 32768


def _varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    return bytes([*out, n])


def _utf16(text: str) -> bytes:
    return _varint(len(text)) + text.encode("utf-16-be")


def _js(value: Any) -> bytes:
    """Encode like V8's ValueSerializer."""
    if isinstance(value, bool):
        return b"T" if value else b"F"
    if isinstance(value, (int, float)):
        return b"N" + struct.pack("<d", value)
    if isinstance(value, str):
        return b'"' + _varint(len(value)) + value.encode("ascii")
    return b"o" + b"".join(_js(k) + _js(v) for k, v in value.items()) + b"{" + _varint(len(value))


def _key(key: str | tuple[str, ...]) -> bytes:
    if isinstance(key, str):
        return b"\x01" + _utf16(key)
    return b"\x04" + _varint(len(key)) + b"".join(_key(k) for k in key)


class TeamsCache:
    """A Teams profile folder. Every write appends to the log with the next sequence number, as Teams does."""

    def __init__(self, folder: Path):
        self.profile = folder
        leveldb = folder / "IndexedDB" / "https_teams.live.com_0.indexeddb.leveldb"
        leveldb.mkdir(parents=True)
        self._log = leveldb / "000001.log"
        self._seq = 1
        for number, (manager, store) in {
            _CONVERSATIONS: ("conversation-manager", "conversations"),
            _REPLYCHAINS: ("replychain-manager", "replychains"),
        }.items():
            origin, name = "https_teams.live.com_0", f"Teams:{manager}:fictional"
            self._put(b"\0\0\0\0\xc9" + _utf16(origin) + _utf16(name), bytes([number]))
            meta = IndexedDb.make_prefix(number, 0, 0)
            self._put(meta + b"\x03", b"\x01")
            self._put(meta + b"\x32\x01\x00", store.encode("utf-16-be"))

    def _write(self, entry: bytes) -> None:
        batch = struct.pack("<QI", self._seq, 1) + entry
        with self._log.open("ab") as f:
            assert f.tell() + len(batch) + 7 < _LOG_BLOCK, "the writer does not split records over blocks"
            f.write(struct.pack("<IHB", 0, len(batch), 1) + batch)
        self._seq += 1

    def _put(self, key: bytes, value: bytes) -> None:
        self._write(b"\x01" + _varint(len(key)) + key + _varint(len(value)) + value)

    def conversation(self, cid: str, topic: str, last_ms: float) -> None:
        self._record(_CONVERSATIONS, cid, _js(
            {"id": cid, "threadProperties": {"topic": topic}, "lastMessageTimeUtc": last_ms}))

    def chain(self, cid: str, chain: str, messages: dict[str, dict[str, Any]]) -> None:
        self._record(_REPLYCHAINS, (cid, chain), _js({"conversationId": cid, "messageMap": messages}))

    def undecodable_chain(self, cid: str, chain: str) -> None:
        self._record(_REPLYCHAINS, (cid, chain), b"o\xfe")

    def external_chain(self, cid: str, chain: str) -> None:
        self._put(IndexedDb.make_prefix(_REPLYCHAINS, 1, 1) + _key((cid, chain)), b"\x01\xff\x11\x01\x05\x00")

    def delete_chain(self, cid: str, chain: str) -> None:
        key = IndexedDb.make_prefix(_REPLYCHAINS, 1, 1) + _key((cid, chain))
        self._write(b"\x00" + _varint(len(key)) + key)

    def _record(self, database: int, key: str | tuple[str, ...], js: bytes) -> None:
        self._put(IndexedDb.make_prefix(database, 1, 1) + _key(key), b"\x01\xff\x10\xff\x0f" + js)
