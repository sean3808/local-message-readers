"""Single-pass LINE 26.6 schema extraction and normalization."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

_CONTENT_TYPE_NAMES: dict[int, str] = {
    0: "text",
    1: "image",
    2: "video",
    3: "audio",
    6: "call",
    7: "sticker",
    13: "contact",
    14: "file",
    15: "location",
    16: "link",
    18: "system",
}


# First letter of an OpenChat room or sub-talk id, and of a thread id; a user is "u" and a group "c".
_OPENCHAT_ID_PREFIXES = ("m", "t")

# Value of _messageRelationType for a reply; the other values (such as a forward) do not make a quote.
_REPLY_RELATION = 3


@dataclass(frozen=True)
class MissingOriginal:
    """A message in the snapshot that quotes an original the snapshot could not supply."""

    message: dict[str, Any]
    original_id: str
    own_id: str | None
    read_failed: bool


@dataclass
class LineSnapshotData:
    """Normalized conversations, messages, and per-item failures extracted from one LINE snapshot."""

    conversations: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    failures: list[str]
    stale_conversations: set[str]
    missing_originals: list[MissingOriginal]
    folders: dict[str, list[str]] = field(default_factory=dict)
    folder_error: str | None = None


def format_line_time(timestamp: float) -> str:
    """Format an epoch-seconds timestamp as local ISO 8601 with millisecond precision."""
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="milliseconds")


def content_type_name(content_type: int) -> str:
    return _CONTENT_TYPE_NAMES.get(content_type, f"type_{content_type}")


def ts_ms_to_iso_and_sec(ts_ms: int | float | None) -> tuple[str, float]:
    """Convert millisecond epoch time to (local ISO 8601 string, seconds float)."""
    if ts_ms is None or ts_ms <= 0:
        return "", 0.0
    ts_sec = float(ts_ms) / 1000.0
    return format_line_time(ts_sec), ts_sec


def _existing_tables(conn: Any) -> set[str]:
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _table_columns(conn: Any, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


@dataclass(frozen=True)
class OwnIds:
    """The user's ids: one account id, plus a separate member id in each OpenChat community."""

    account_id: str | None
    openchat_member_ids: dict[str, str | None]

    def in_conversation(self, conversation_id: str) -> str | None:
        """The user's id in a conversation (for a thread, its parent room), or None when unknown.

        An OpenChat community without a known member id is None, never the account id,
        which does not identify anyone there. That includes a conversation whose _squareChat row is gone:
        its id still says that it belongs to OpenChat.
        """
        if conversation_id in self.openchat_member_ids:
            return self.openchat_member_ids[conversation_id]
        return None if conversation_id.startswith(_OPENCHAT_ID_PREFIXES) else self.account_id


def _read_own_ids(conn: Any, tables: set[str]) -> OwnIds:
    account_id = None
    if "_profile" in tables:
        row = next(iter(conn.execute("SELECT _mid FROM _profile LIMIT 1")), None)
        account_id = str(row["_mid"]) if row and row["_mid"] else None
    member_ids: dict[str, str | None] = {}
    if "_squareChat" in tables:
        for r in conn.execute(
            "SELECT c._squareChatMid, s._myMemberId "
            "FROM _squareChat c LEFT JOIN _square s ON s._mid = c._squareMid"
        ):
            member_ids[str(r["_squareChatMid"])] = str(r["_myMemberId"]) if r["_myMemberId"] else None
    return OwnIds(account_id, member_ids)


_CONTACT_NAME_COLUMNS = ("_friendDetail", "_displayNameOverridden", "_targetProfileDetail", "_displayName")


def _json_object(raw: Any) -> dict[str, Any]:
    """A contact JSON column as a dict; empty or malformed data counts as no data.

    Unlike message records (CODING_STANDARDS A1), a bad contact blob is not a `failures`
    entry: it only costs a display name, and the conversation then shows its raw id,
    so the gap stays visible without marking the whole refresh as partial.
    """
    try:
        return _parse_metadata(raw)
    except ValueError:
        return {}


def _clean_name(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _contact_display_name(row: Any, columns: tuple[str, ...]) -> str | None:
    """The owner's nickname for the contact, else the contact's own profile name.

    Current LINE Desktop leaves the legacy _displayName columns empty and keeps names in
    _friendDetail.user.overriddenName and _targetProfileDetail.profileName; older schemas
    have only the legacy columns. Each nickname source is tried before any profile name.
    A contact with no usable name, or with malformed JSON, falls back to its id.
    """
    def col(name: str) -> Any:
        return row[name] if name in columns else None

    user = _json_object(col("_friendDetail")).get("user")
    candidates = (
        user.get("overriddenName") if isinstance(user, dict) else None,
        col("_displayNameOverridden"),
        _json_object(col("_targetProfileDetail")).get("profileName"),
        col("_displayName"),
    )
    return next((name for name in map(_clean_name, candidates) if name), None)


def _load_contacts_and_senders(
    conn: Any,
    tables: set[str],
) -> tuple[dict[str, tuple[str | None, bool]], dict[str, str]]:
    """Query _contact once for both conversation classification and sender-name resolution."""
    contacts: dict[str, tuple[str | None, bool]] = {}
    sender_names: dict[str, str] = {}
    if "_contact" in tables:
        contact_cols = _table_columns(conn, "_contact")
        user_type_expr = "_userType" if "_userType" in contact_cols else "0 AS _userType"
        name_cols = tuple(c for c in _CONTACT_NAME_COLUMNS if c in contact_cols)
        name_select = "".join(f", {c}" for c in name_cols)
        for r in conn.execute(
            f"SELECT _mid{name_select}, {user_type_expr} FROM _contact",
        ):
            mid = r["_mid"]
            display = _contact_display_name(r, name_cols)
            is_official = r["_userType"] == 2
            contacts[mid] = (display, is_official)
            if mid and display:
                sender_names[str(mid)] = str(display)
    if "_squareMember" in tables:
        for r in conn.execute("SELECT _squareMemberMid, _displayName FROM _squareMember"):
            mid = r["_squareMemberMid"]
            display = r["_displayName"]
            if mid and display:
                sender_names.setdefault(str(mid), str(display))
    if "_profile" in tables:
        for r in conn.execute("SELECT _mid, _displayName FROM _profile"):
            mid = r["_mid"]
            display = r["_displayName"]
            if mid and display:
                sender_names.setdefault(str(mid), str(display))
    return contacts, sender_names


def _read_thread_parents(conn: Any, tables: set[str]) -> dict[str, str]:
    if "_squareThread" not in tables:
        return {}
    parents: dict[str, str] = {}
    for row in conn.execute("SELECT _threadMid, _chatMid FROM _squareThread"):
        thread_id, parent_id = row["_threadMid"], row["_chatMid"]
        if not thread_id or not parent_id:
            raise ValueError("LINE thread row is missing its thread or parent conversation id")
        parents[str(thread_id)] = str(parent_id)
    return parents


def _parse_metadata(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"invalid JSON metadata ({exc})") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object metadata, got {type(parsed).__name__}")
    return parsed


def _normalize_content(
    content_type: int,
    raw_text: str | None,
    raw_metadata: str | None,
) -> tuple[str, str, list[str]]:
    msg_type = content_type_name(content_type)
    raw = raw_text or ""
    if msg_type == "text":
        return "text", raw, []
    if msg_type == "file":
        meta = _parse_metadata(raw_metadata)
        filename = meta.get("FILE_NAME") or meta.get("fileName")
        text = f"[file: {filename}]" if filename else "[file]"
        files = [str(filename)] if filename else []
        return "file", text, files
    if msg_type == "link" and not raw:
        meta = _parse_metadata(raw_metadata)
        text = str(meta.get("title") or meta.get("url") or meta.get("linkUrl") or "[link]")
        return "link", text, []
    return msg_type, raw or f"[{msg_type}]", []


def build_quote(original: dict[str, Any] | None, own_id: str | None) -> dict[str, Any]:
    """The `quoted` value for a reply; every field is null when the original is unavailable (None)."""
    if original is None:
        return {"author": None, "time": None, "text": None, "is_self": None}
    sender_id = original["sender_id"]
    return {
        "author": original["sender"] or None,
        "time": format_line_time(original["timestamp"]) if original["timestamp"] > 0 else None,
        "text": original["text"],
        "is_self": sender_id == own_id if sender_id and own_id is not None else None,
    }


def _read_mentions(raw_metadata: str | None, own_id: str | None) -> tuple[bool | None, bool | None]:
    """Whether a message mentions the user, and everyone, from its MENTION metadata (JSON inside the JSON metadata).

    An entry for everyone has `A` = "1" and no member id; an entry for a person has the member id in `M`.
    Raises ValueError when the data does not have that shape.
    """
    metadata = _parse_metadata(raw_metadata)
    if "MENTION" not in metadata:
        return False, False
    entries = _parse_metadata(metadata["MENTION"]).get("MENTIONEES")
    if not isinstance(entries, list):
        raise ValueError("MENTIONEES is not a list")
    everyone = False
    member_ids: set[str] = set()
    for entry in entries:
        if isinstance(entry, dict) and entry.get("A") == "1":
            everyone = True
        elif isinstance(entry, dict) and isinstance(entry.get("M"), str) and entry["M"]:
            member_ids.add(entry["M"])
        else:
            raise ValueError("a mention names neither a member nor everyone")
    if member_ids and own_id is None:
        return None, everyone
    return own_id in member_ids, everyone


def _extract_messages(
    conn: Any,
    tables: set[str],
    own_ids: OwnIds,
    sender_names: dict[str, str],
    thread_parents: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str], set[str], list[MissingOriginal]]:
    if "_message" not in tables:
        raise ValueError("LINE database is missing the _message table")

    messages: list[dict[str, Any]] = []
    failures: list[str] = []
    stale_conversations: set[str] = set()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    unreadable: set[tuple[str, str]] = set()
    replies: list[tuple[dict[str, Any], str]] = []
    for r in conn.execute(
        "SELECT _id, _chatId, _from, _createdTime, _text, _contentType, _contentMetadata, "
        "_relatedMessageId, _messageRelationType "
        "FROM _message ORDER BY _createdTime ASC, _id ASC"
    ):
        mid = r["_id"]
        chat_id = r["_chatId"]
        if not chat_id:
            raise ValueError(f"LINE message {mid!r} is missing a conversation id")

        chat_id_str = str(chat_id)
        thread_id = chat_id_str if chat_id_str in thread_parents else None
        conversation_id = thread_parents[chat_id_str] if thread_id is not None else chat_id_str
        if not mid:
            failures.append(f"LINE conversation {conversation_id} contains a message without an id")
            stale_conversations.add(conversation_id)
            continue

        sender_id = str(r["_from"]) if r["_from"] else ""
        sender = sender_names.get(sender_id) or sender_id
        own_id = own_ids.in_conversation(conversation_id)
        # None when unknown: the Archive then keeps what it knew
        is_self = sender_id == own_id if own_id is not None else None

        ct_raw = r["_contentType"]
        try:
            ct = int(ct_raw) if ct_raw is not None else 0
            msg_type, text, files = _normalize_content(ct, r["_text"], r["_contentMetadata"])
            created_ms = r["_createdTime"]
            if not isinstance(created_ms, (int, float)) or created_ms <= 0 or int(created_ms) != created_ms:
                raise ValueError("expected a positive whole number of creation milliseconds")
            time_iso, ts_sec = ts_ms_to_iso_and_sec(created_ms)
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            failures.append(f"LINE message {mid} in conversation {conversation_id}: {exc}")
            stale_conversations.add(conversation_id)
            unreadable.add((conversation_id, str(mid)))
            continue

        mentions_me: bool | None = None
        mentions_all: bool | None = None
        try:
            mentions_me, mentions_all = _read_mentions(r["_contentMetadata"], own_id)
        except ValueError as exc:
            # The message itself is kept, so its conversation is not stale
            failures.append(f"LINE message {mid} in conversation {conversation_id}: mentions unknown: {exc}")

        msg: dict[str, Any] = {
            "id": str(mid),
            "conversation_id": conversation_id,
            "time": time_iso,
            "timestamp": ts_sec,
            "sender_id": sender_id,
            "sender": sender,
            "is_self": is_self,
            "mentions_me": mentions_me,
            "mentions_all": mentions_all,
            "type": msg_type,
            "text": text,
            "version": ts_sec,
            "edited": False,
            "deleted": False,
            "files": files,
            "attachments": [],
            "quoted": None,
        }
        if thread_id is not None:
            msg["thread_id"] = thread_id
        messages.append(msg)
        by_key[conversation_id, msg["id"]] = msg
        if r["_messageRelationType"] == _REPLY_RELATION:
            replies.append((msg, str(r["_relatedMessageId"] or "")))

    missing_originals: list[MissingOriginal] = []
    for msg, original_id in replies:
        key = (msg["conversation_id"], original_id)
        own_id = own_ids.in_conversation(msg["conversation_id"])
        original = by_key.get(key)
        msg["quoted"] = build_quote(original, own_id)
        if original is None:
            missing_originals.append(MissingOriginal(msg, original_id, own_id, key in unreadable))
    return messages, failures, stale_conversations, missing_originals


def _extract_conversations(
    conn: Any,
    tables: set[str],
    contacts: dict[str, tuple[str | None, bool]],
    thread_ids: set[str],
) -> list[dict[str, Any]]:
    groups = (
        {r["_chatMid"]: r["_chatName"] for r in conn.execute("SELECT _chatMid, _chatName FROM _groupChat")}
        if "_groupChat" in tables
        else {}
    )
    squares = (
        {r["_squareChatMid"]: r["_name"] for r in conn.execute("SELECT _squareChatMid, _name FROM _squareChat")}
        if "_squareChat" in tables
        else {}
    )
    rooms = (
        {r["_mid"] for r in conn.execute("SELECT _mid FROM _room")}
        if "_room" in tables
        else set()
    )

    conversations: list[dict[str, Any]] = []
    for r in conn.execute("SELECT _id, _lastUpdatedTime FROM _chat"):
        cid = r["_id"]
        if not cid:
            raise ValueError("LINE chat row is missing its conversation id")
        if cid in thread_ids:
            continue

        if cid in groups:
            name = groups[cid] or cid
            is_group = True
            is_official = False
        elif cid in squares:
            name = squares[cid] or cid
            is_group = True
            is_official = False
        elif cid in rooms:
            name = "Multi-person chat"
            is_group = True
            is_official = False
        elif cid in contacts:
            cname, is_official = contacts[cid]
            name = cname or cid
            is_group = False
        else:
            name = cid
            is_group = True
            is_official = False

        last_time, last_ts = ts_ms_to_iso_and_sec(r["_lastUpdatedTime"])
        conversations.append(
            {
                "id": cid,
                "name": name,
                "is_group": is_group,
                "is_official": is_official,
                "unread": None,
                "last_time": last_time,
                "last_timestamp": last_ts,
            }
        )
    return conversations


_USER_FOLDER_MIN_ID = 101
_FOLDER_METADATA_KEYS = frozenset({"revision", "lastAddedChatTabId"})


def _extract_folders(conn: Any, tables: set[str]) -> tuple[dict[str, list[str]], str | None]:
    """Read custom chat folders from _setting ('#chat.folder'). Returns (folders, error)."""
    if "_setting" not in tables:
        return {}, "LINE database is missing the _setting table"
    cols = _table_columns(conn, "_setting")
    if "_key" in cols and "_value" in cols:
        key_col, val_col = "_key", "_value"
    elif "key" in cols and "value" in cols:
        key_col, val_col = "key", "value"
    else:
        return {}, "LINE _setting table has an unexpected schema"

    row = next(
        iter(conn.execute(f"SELECT {val_col} FROM _setting WHERE {key_col} = ? LIMIT 1", ("#chat.folder",))),
        None,
    )
    if row is None:
        return {}, "LINE _setting is missing the '#chat.folder' entry"

    raw_outer = row[val_col]
    if not isinstance(raw_outer, str):
        return {}, "Malformed LINE '#chat.folder' value: expected JSON string"
    try:
        outer = json.loads(raw_outer)
    except (json.JSONDecodeError, TypeError) as exc:
        return {}, f"Malformed LINE '#chat.folder' outer JSON: {exc}"
    if not isinstance(outer, dict) or not isinstance(outer.get("value"), str):
        return {}, "Malformed LINE '#chat.folder' outer object: missing string 'value'"

    try:
        inner = json.loads(outer["value"])
    except (json.JSONDecodeError, TypeError) as exc:
        return {}, f"Malformed LINE '#chat.folder' inner JSON: {exc}"
    if not isinstance(inner, dict):
        return {}, "Malformed LINE '#chat.folder' inner value: expected JSON object"

    folders: dict[str, list[str]] = {}
    for entry_key, entry_val in inner.items():
        if entry_key in _FOLDER_METADATA_KEYS:
            continue
        if not isinstance(entry_val, str):
            return {}, f"Malformed LINE '#chat.folder' entry '{entry_key}': expected JSON string"
        try:
            entry = json.loads(entry_val)
        except (json.JSONDecodeError, TypeError) as exc:
            return {}, f"Malformed LINE '#chat.folder' entry '{entry_key}': {exc}"
        if not isinstance(entry, dict):
            return {}, f"Malformed LINE '#chat.folder' entry '{entry_key}': expected JSON object"
        folder_id = entry.get("id")
        name = entry.get("name")
        chat_ids = entry.get("chatIdArr")
        if (
            isinstance(folder_id, bool)
            or not isinstance(folder_id, int)
            or not isinstance(name, str)
            or not isinstance(chat_ids, list)
            or not all(isinstance(cid, str) for cid in chat_ids)
        ):
            return {}, f"Malformed LINE '#chat.folder' entry '{entry_key}': invalid folder fields"
        if folder_id < _USER_FOLDER_MIN_ID or not name:
            continue
        folders[name] = list(dict.fromkeys(chat_ids))
    return folders, None


def read_message_row(conn: Any, conversation_id: str, message_id: str) -> Any | None:
    """The row of one message of a conversation (thread replies belong to the parent room), or None."""
    thread_parents = _read_thread_parents(conn, _existing_tables(conn))
    rows = conn.execute(
        "SELECT _chatId, _from, _createdTime, _contentType, _contentMetadata, _contentInfo FROM _message WHERE _id = ?",
        (message_id,),
    )
    return next(
        (r for r in rows if thread_parents.get(str(r["_chatId"]), str(r["_chatId"])) == conversation_id),
        None,
    )


def read_own_id(conn: Any, conversation_id: str) -> str | None:
    """The user's id in a conversation, or None when unknown."""
    return _read_own_ids(conn, _existing_tables(conn)).in_conversation(conversation_id)


def read_line_data(conn: Any) -> LineSnapshotData:
    """Read and normalize LINE 26.6 conversations, messages, and chat folders in one consistent pass."""
    tables = _existing_tables(conn)
    thread_parents = _read_thread_parents(conn, tables)
    contacts, sender_names = _load_contacts_and_senders(conn, tables)
    own_ids = _read_own_ids(conn, tables)
    messages, failures, stale, missing_originals = _extract_messages(
        conn, tables, own_ids, sender_names, thread_parents
    )
    conversations = _extract_conversations(conn, tables, contacts, set(thread_parents))
    folders, folder_error = _extract_folders(conn, tables)
    return LineSnapshotData(
        conversations=conversations,
        messages=messages,
        failures=failures,
        stale_conversations=stale,
        missing_originals=missing_originals,
        folders=folders,
        folder_error=folder_error,
    )
