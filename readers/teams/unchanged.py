"""Find the conversations whose cache records are the ones that were already read into the archive (#107).

Decoding is most of the cost of a refresh, and few conversations change between two of them. LevelDB gives every
write a new sequence number, so a conversation with the same records and sequence numbers has nothing new to decode.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path
from typing import Any

from ccl_chromium_reader.ccl_chromium_indexeddb import IdbKey, IndexedDb

import readers
from readers.settings import get_setting

_EXTERNAL_VALUE = b"\xff\x11\x01"  # Chromium's marker (kReplaceWithBlob) for a value kept in a separate file


def _reading_context() -> bytes:
    """Everything besides the records that decides what the archive stores for them."""
    digest = hashlib.sha256()
    for source in sorted(Path(readers.__file__).parent.rglob("*.py")):
        digest.update(source.read_bytes())
    digest.update(json.dumps([
        version("local-message-readers"), get_setting("teams_self_id"), time.timezone, time.altzone, time.tzname,
    ]).encode())
    return digest.digest()


class ReplychainRecords:
    """The raw reply-chain records of an opened snapshot, grouped by conversation.

    The library has no public access to them. Without them there is no digest, and every conversation is decoded.
    """

    def __init__(self, store: Any):
        self._by_conversation: dict[str, list[Any]] = defaultdict(list)
        self._raw_db = getattr(store, "_raw_db", None)
        self._all = getattr(self._raw_db, "_fetched_records", None)
        if not isinstance(self._all, list):
            return
        prefix = IndexedDb.make_prefix(store._dbid_no, store.object_store_id, 1)
        for record in self._all:
            if not record.key.startswith(prefix):
                continue
            try:
                conversation_id = IdbKey(record.key[len(prefix):]).value[0].value
            except Exception:  # noqa: BLE001, S112
                continue  # Not grouped, so never hidden: the loader reads it and reports the failure
            self._by_conversation[conversation_id].append(record)

    def digests(self) -> dict[str, str]:
        """{conversation id: digest of its records}; without the conversations that must always be decoded."""
        context = _reading_context()
        result = {}
        for conversation_id, records in self._by_conversation.items():
            if any(_EXTERNAL_VALUE in r.value[:16] for r in records):
                continue  # The digest would not cover the content of the separate file
            digest = hashlib.sha256(context)
            for r in sorted(records, key=lambda r: (r.seq, r.key)):
                digest.update(repr((r.seq, r.state.name, r.key, len(r.value))).encode())
                digest.update(r.value)
            result[conversation_id] = digest.hexdigest()
        return result

    def hide(self, conversation_ids: set[str]) -> None:
        """Make the loaders of this snapshot see every record except those of `conversation_ids`."""
        if not self._by_conversation:
            return
        hidden = {id(r) for cid in conversation_ids for r in self._by_conversation[cid]}
        self._raw_db._fetched_records = [r for r in self._all if id(r) not in hidden]
