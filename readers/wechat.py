"""WeChat reader: normalizes data read by the upstream tool (wechat-cli) into the GLOSSARY.md vocabulary and prints JSON to stdout.

Takes the raw rows the upstream query returns directly, without parsing its pre-formatted strings (issue #3).
Read-only: exposes no send path (ADR-0002). Decrypted artifacts are written to a temp directory dedicated to this run and deleted at exit, leaving no plaintext on disk.
"""

import argparse
import hashlib
import json
import sqlite3
import string
import sys
from contextlib import closing
from datetime import datetime

from wechat_cli.core.messages import (
    _build_message_filters,
    _format_message_text,
    _is_safe_msg_table_name,
    _load_name2id_maps,
    _parse_message_content,
    _query_messages,
    decompress_content,
    format_msg_type,
    validate_pagination,
)

from readers.settings import SETTINGS_HELP, get_setting
from readers.settings import configure as configure_settings
from readers.snapshot_dir import sweep_leftovers
from readers.timeparse import FORMATS_HELP, parse_time_bound, parse_time_range
from readers.wechat_media import resolve_and_download_media, validate_dest_dir
from readers.wechat_relations import QUOTE_LOCAL_TYPE, parse_mentions, parse_quote
from readers.wechat_store import TEMP_PREFIX, PlaintextCleanupError, WeChatCliStore, WeChatStore

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_LOOKUP_BATCH = 500


# Official accounts (subscription / service accounts) are out of scope: their ids start with gh_, and WeChat folds
# them into placeholder sessions that have no message table of their own
_OFFICIAL_ACCOUNT_PLACEHOLDERS = frozenset({"brandsessionholder", "brandservicesessionholder"})


def is_official_account(username):
    return username.startswith("gh_") or username in _OFFICIAL_ACCOUNT_PLACEHOLDERS


def _iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _conversation(ctx):
    return {"id": ctx["username"], "name": ctx["display_name"], "is_group": ctx["is_group"]}


def _merge_failures(*lists):
    """One list without repeats: the lookup of quoted originals opens the message databases a second time."""
    return list(dict.fromkeys(f for failures in lists for f in failures))


def _for_each_shard(table_contexts, fn):
    """Group table contexts by SQLite shard path, open each shard, and collect per-shard failures."""
    by_db = {}
    for tc in table_contexts:
        by_db.setdefault(tc["db_path"], []).append(tc)
    failures = []
    for db_path, contexts in by_db.items():
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                fn(conn, contexts)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{db_path}: {e}")
    return failures


def _message(row, ctx, names, id_to_username, self_id, store):
    local_id, local_type, ts, real_sender_id, content, ct = row
    content = decompress_content(content, ct)
    if content is None:
        content = "(decompression failed)"
    sender_in_content, text = _format_message_text(
        local_id, local_type, content, ctx["is_group"], ctx["username"], ctx["display_name"],
        names, store.display_name, db_dir=store.db_dir, create_time_ts=ts,
    )
    _, raw = _parse_message_content(content, local_type, ctx["is_group"])
    sender_id = id_to_username.get(real_sender_id, "")
    # In group messages the sender may appear only in the content prefix "<id>:<newline>", consistent with the upstream _resolve_sender_label logic
    if ctx["is_group"] and (not sender_id or sender_id == ctx["username"]):
        sender_id = sender_in_content
    return {
        "id": local_id,
        "conversation_id": ctx["username"],
        "time": _iso(ts),
        "timestamp": ts,
        "sender_id": sender_id,
        "sender": store.display_name(sender_id, names) if sender_id else "",
        "is_self": bool(self_id) and sender_id == self_id,
        "type": format_msg_type(local_type),
        "text": text,
        # text is a human-readable summary (image placeholder, links keep only the title); when the original differs it is also emitted, for item-by-item reconciliation (issue #3)
        **({"raw": raw} if raw != text else {}),
    }


def _keyword_matches(conn, table_name, is_group, keywords, start_ts, end_ts, limit):
    """Keyword search, not the upstream SQL LIKE: it treats % and _ as wildcards and cannot match content stored zstd-compressed.

    Matching rule: literal OR match across keywords, case-insensitive for ASCII letters only (same as SQLite lower(), so the SQL pre-filter and the Python match agree).
    Uncompressed rows are pre-filtered literally with instr; compressed rows (mostly links, files, long text) are decompressed and then matched.
    Compressed rows are inspected only for text, links/files and system messages; the compressed content of images, stickers and videos is media metadata (URLs, md5), and matching it only adds noise.
    """
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f"Invalid message table name: {table_name}")
    needles = [(kw, kw.translate(_ASCII_LOWER)) for kw in keywords]
    clauses, params = _build_message_filters(start_ts, end_ts)
    instr_clauses = " OR ".join("instr(lower(message_content), ?) > 0" for _ in needles)
    clauses.append(f"""(
        (IFNULL(WCDB_CT_message_content, 0) != 4 AND ({instr_clauses}))
        OR (WCDB_CT_message_content = 4 AND (local_type & 0xFFFFFFFF) IN (1, 49, 10000))
    )""")
    params.extend(needle for _, needle in needles)
    matches = []
    for row in conn.execute(f"""
        SELECT local_id, local_type, create_time, real_sender_id, message_content, WCDB_CT_message_content
        FROM [{table_name}] WHERE {" AND ".join(clauses)} ORDER BY create_time DESC
    """, params):
        # Group message content is prefixed with the sender id; strip it before matching, otherwise the id itself would match
        _, body = _parse_message_content(decompress_content(row[4], row[5]), row[1], is_group)
        if body:
            body_lower = body.translate(_ASCII_LOWER)
            matched = [kw for kw, needle in needles if needle in body_lower]
            if matched:
                matches.append((row, matched))
                if len(matches) >= limit:
                    break
    return matches


def _select_in(conn, table_name, columns, key_column, keys):
    """Yield the rows whose key_column is one of keys, in batches that stay below SQLite's parameter limit."""
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f"Invalid message table name: {table_name}")
    keys = list(keys)
    for i in range(0, len(keys), _LOOKUP_BATCH):
        batch = keys[i:i + _LOOKUP_BATCH]
        marks = ",".join("?" * len(batch))
        yield from conn.execute(f"SELECT {columns} FROM [{table_name}] WHERE {key_column} IN ({marks})", batch)


def _load_msgsource(page):
    """Load WeChat's `source` metadata (a <msgsource> document) for the messages of the page.

    Returns ({(db_path, table_name, local_id): (source, source_ct)}, failures).
    """
    ids, contexts = {}, {}
    for row, tc, *_ in page:
        key = (tc["db_path"], tc["table_name"])
        ids.setdefault(key, []).append(row[0])
        contexts[key] = tc
    sources = {}

    def _query_shard(conn, shard_contexts):
        for tc in shard_contexts:
            key = (tc["db_path"], tc["table_name"])
            for local_id, source, ct in _select_in(conn, tc["table_name"], "local_id, source, WCDB_CT_source", "local_id", ids[key]):
                sources[(*key, local_id)] = (source, ct)

    return sources, _for_each_shard(contexts.values(), _query_shard)


def _search_originals(wanted, conversations):
    """Look the messages up by server id. wanted is {(db_path, conversation id): server ids}, conversations {id: table context}.

    Returns ({(conversation id, server_id): (sender_id, timestamp)}, failures).
    """
    found = {}

    def _query_shard(conn, contexts):
        id_to_username = _load_name2id_maps(conn)
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for tc in contexts:
            if tc["table_name"] not in tables:
                continue
            server_ids = wanted[(tc["db_path"], tc["username"])]
            for server_id, ts, real_sender_id in _select_in(conn, tc["table_name"], "server_id, create_time, real_sender_id", "server_id", server_ids):
                sender_id = id_to_username.get(real_sender_id, "")
                if tc["is_group"] and sender_id == tc["username"]:
                    sender_id = ""  # the group itself is not an author
                found[(tc["username"], server_id)] = (sender_id, ts)

    return found, _for_each_shard([{**conversations[u], "db_path": db} for db, u in wanted], _query_shard)


def _find_originals(store, quotes):
    """Look up quoted messages by server id: first in the quoting message's database, where nearly all are, then in every other one.

    quotes is [(table context, server_id)]. Returns ({(conversation id, server_id): (sender_id, timestamp)}, failures);
    a database that could not be searched is in failures, so its originals do not look as if they never existed.
    """
    conversations = {tc["username"]: tc for tc, _ in quotes}
    own_database = {}
    for tc, server_id in quotes:
        own_database.setdefault((tc["db_path"], tc["username"]), set()).add(server_id)
    found, failures = _search_originals(own_database, conversations)

    missing = {(tc["username"], server_id) for tc, server_id in quotes} - found.keys()
    if missing:
        shards, shard_failures = store.open_message_shards()
        other_databases = {}
        for _, db_path in shards:
            for username, server_id in missing:
                if server_id not in own_database.get((db_path, username), ()):
                    other_databases.setdefault((db_path, username), set()).add(server_id)
        found_elsewhere, search_failures = _search_originals(other_databases, conversations)
        found.update(found_elsewhere)
        failures += shard_failures + search_failures
    return found, failures


def _quoted(quote, original, ctx, names, self_id, store):
    """Build `quoted` from the quote data and the original's (sender_id, timestamp), if it was found."""
    author_id, ts = original or ("", None)
    # The author ids inside the quote data are often wrong in 1:1 chats (#63)
    if not author_id and ctx["is_group"]:
        author_id = quote.author_id
    ts = ts or quote.timestamp
    return {
        "author": store.display_name(author_id, names) if author_id else None,
        "time": _iso(ts) if ts else None,
        "text": quote.text,
        "is_self": author_id == self_id if author_id and self_id else None,
    }


def _add_relations(store, page, messages, names, self_id):
    """Set quoted, mentions_me and mentions_all on messages, which is parallel to page (None = not formatted). Returns failures."""
    sources, failures = _load_msgsource(page)
    quotes = {}
    for i, ((row, tc, *_), msg) in enumerate(zip(page, messages, strict=True)):
        if msg is None:
            continue
        label = f"{tc['username']} id={row[0]}"
        msg.update(quoted=None, mentions_me=None, mentions_all=None)
        source = sources.get((tc["db_path"], tc["table_name"], row[0]))
        if source is not None:
            try:
                msg["mentions_me"], msg["mentions_all"] = parse_mentions(*source, self_id)
            except Exception as e:  # noqa: BLE001
                failures.append(f"{label}: mention data could not be read: {e}")
        if row[1] == QUOTE_LOCAL_TYPE:
            msg["quoted"] = dict.fromkeys(("author", "time", "text", "is_self"))
            try:
                quotes[i] = parse_quote(row[4], row[5], tc["username"])
                failures.extend(f"{label}: {problem}" for problem in quotes[i].problems)
            except Exception as e:  # noqa: BLE001
                failures.append(f"{label}: quote data could not be read: {e}")
    originals, lookup_failures = _find_originals(store, [(page[i][1], quote.server_id) for i, quote in quotes.items() if quote.server_id])
    for i, quote in quotes.items():
        tc = page[i][1]
        messages[i]["quoted"] = _quoted(quote, originals.get((tc["username"], quote.server_id)), tc, names, self_id, store)
    return failures + lookup_failures


def _collect(store: WeChatStore, table_contexts, limit, offset, start_ts=None, end_ts=None, keywords=None):
    """Take limit+offset+1 raw rows from each table, sort globally by time, detect truncation, slice the page, then format only the page that remains."""
    kw_list = list(keywords) if keywords else []
    fetch_limit = limit + offset + 1
    candidates = []

    def _query_shard(conn, contexts):
        id_to_username = _load_name2id_maps(conn)
        for tc in contexts:
            if kw_list:
                rows = _keyword_matches(conn, tc["table_name"], tc["is_group"], kw_list, start_ts, end_ts, fetch_limit)
                candidates.extend((row, tc, id_to_username, matched) for row, matched in rows)
            else:
                rows = _query_messages(conn, tc["table_name"], start_ts=start_ts, end_ts=end_ts, limit=fetch_limit)
                candidates.extend((row, tc, id_to_username, None) for row in rows)

    failures = _for_each_shard(table_contexts, _query_shard)
    candidates.sort(key=lambda c: c[0][2], reverse=True)
    if kw_list:
        seen = set()
        deduped = []
        for item in candidates:
            # local_id is unique only inside one message database: the same conversation can have a table in several of them
            key = (item[1]["db_path"], item[1]["username"], item[0][0])
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        candidates = deduped
    truncated = len(candidates) > offset + limit
    page = candidates[offset:offset + limit]
    page.reverse()  # oldest to newest, matching reading order

    names = store.contact_names()
    self_id = store.self_username()
    messages = []
    for row, tc, id_to_username, matched in page:
        try:
            msg = _message(row, tc, names, id_to_username, self_id, store)
            if matched is not None:
                msg["conversation_name"] = tc["display_name"]
                msg["is_group"] = tc["is_group"]
                msg["matched_keywords"] = matched
            messages.append(msg)
        except Exception as e:  # noqa: BLE001
            messages.append(None)
            failures.append(f"{tc['username']} id={row[0]}: {e}")
    failures.extend(_add_relations(store, page, messages, names, self_id))
    return [m for m in messages if m is not None], truncated, failures


def list_conversations(store: WeChatStore, limit):
    path = store.session_db_path()
    if not path:
        raise ValueError("Cannot decrypt session.db")
    names = store.contact_names()
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("""
            SELECT username, unread_count, summary, last_timestamp, last_msg_type, last_msg_sender
            FROM SessionTable WHERE last_timestamp > 0
            ORDER BY last_timestamp DESC
        """).fetchall()
    rows = [r for r in rows if not is_official_account(r[0])][:limit]
    result = []
    for username, unread, summary, ts, msg_type, sender in rows:
        if isinstance(summary, bytes):
            summary = decompress_content(summary, 4) or ""
        if isinstance(summary, str) and ":\n" in summary:
            summary = summary.split(":\n", 1)[1]
        result.append({
            "id": username,
            "name": names.get(username, username),
            "is_group": "@chatroom" in username,
            "unread": unread or 0,
            "last_time": _iso(ts),
            "last_timestamp": ts,
            "last_type": format_msg_type(msg_type),
            "last_sender_id": sender or "",
            "last_message": str(summary or ""),
        })
    return {"conversations": result}


def get_messages(store: WeChatStore, conversation, limit, offset, start, end):
    start_ts, end_ts = parse_time_range(start, end)
    ctx, contexts, failures = store.resolve_table_contexts(conversation)
    messages, truncated, collect_failures = _collect(store, contexts, limit, offset, start_ts, end_ts)
    return {
        "conversation": _conversation(ctx),
        "truncated": truncated,
        "messages": messages,
        "failures": _merge_failures(failures, collect_failures),
    }


def _count_messages(table_contexts, start_ts=None, end_ts=None):
    clauses, params = _build_message_filters(start_ts, end_ts)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    total = 0

    def _count_shard(conn, contexts):
        nonlocal total
        for tc in contexts:
            table_name = tc["table_name"]
            if not _is_safe_msg_table_name(table_name):
                raise ValueError(f"Invalid message table name: {table_name}")
            total += conn.execute(f"SELECT COUNT(*) FROM [{table_name}] {where_sql}", params).fetchone()[0]

    failures = _for_each_shard(table_contexts, _count_shard)
    return total, failures


def search(store: WeChatStore, keyword, conversation, limit, start, end):
    start_ts, end_ts = parse_time_range(start, end)
    kw_list = [keyword] if isinstance(keyword, str) else list(keyword)
    kw_list = list(dict.fromkeys(kw for kw in kw_list if kw))
    if conversation:
        _, contexts, failures = store.resolve_table_contexts(conversation)
    else:
        contexts, failures = store.all_table_contexts(exclude_official=is_official_account)
    messages, truncated, collect_failures = _collect(store, contexts, limit, 0, start_ts, end_ts, keywords=kw_list)
    out = {"keywords": kw_list, "truncated": truncated, "messages": messages, "failures": _merge_failures(failures, collect_failures)}
    if len(kw_list) == 1:
        out["keyword"] = kw_list[0]
    return out


def recent(store: WeChatStore, since, limit, exclude_conversations=None):
    # The reader does not keep a read position: the Local Agent remembers the last time it read up to and passes it back with --since next time (issue #2).
    # --since includes the boundary second, so messages in the same second are not missed but the previous last message reappears: the caller dedupes by (conversation_id, id)

    # Fetch one extra message to detect truncation; when truncated, keep the latest `limit` messages and the caller should raise --limit to read the rest
    start_ts, end_ts = parse_time_range(since, "")
    excluded_ids = {cid for cid in (exclude_conversations or ()) if cid}
    contexts, failures = store.all_table_contexts(exclude_official=is_official_account)
    included = [c for c in contexts if c["username"] not in excluded_ids]
    excluded_contexts = [c for c in contexts if c["username"] in excluded_ids]
    messages, truncated, collect_failures = _collect(store, included, limit, 0, start_ts, end_ts)
    excluded_messages, count_failures = _count_messages(excluded_contexts, start_ts, end_ts)
    return {
        "since": since,
        "truncated": truncated,
        "excluded_messages": excluded_messages,
        "messages": messages,
        "failures": _merge_failures(failures, collect_failures, count_failures),
    }


def _find_message(store, ctx, message_id, target_ts):
    table_name = "Msg_" + hashlib.md5(ctx["username"].encode("utf-8")).hexdigest()
    if not _is_safe_msg_table_name(table_name):
        raise ValueError(f"Invalid message table name: {table_name}")
    matches = []
    shards, failures = store.open_message_shards()
    for rel_key, db_path in shards:
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                if not has_table:
                    continue
                rows = conn.execute(
                    f"""
                    SELECT local_id, local_type, create_time, real_sender_id, message_content, WCDB_CT_message_content,
                        packed_info_data
                    FROM [{table_name}] WHERE local_id = ?
                    """,
                    (message_id,),
                ).fetchall()
                matches.extend(rows)
        except Exception as e:  # noqa: BLE001
            failures.append(f"{rel_key}: {e}")

    if failures and target_ts is None:
        return None, failures, {
            "error": f"message id {message_id} could not be checked in every message database; retry with --time or fix the failures",
            "failures": failures,
        }

    if target_ts is not None:
        matches = [row for row in matches if int(row[2]) == target_ts]

    seen_messages = set()
    deduped = []
    for row in matches:
        key = (int(row[2]), row[1], row[5], row[4])
        if key not in seen_messages:
            seen_messages.add(key)
            deduped.append(row)

    if not deduped:
        if failures:
            return None, failures, {
                "error": f"Message not found: {message_id}; not every message database could be read, see failures",
                "failures": failures,
            }
        raise ValueError(f"Message not found: {message_id}")
    if len(deduped) > 1:
        deduped.sort(key=lambda row: int(row[2]))
        alternatives = [
            {
                "time": _iso(row[2]),
                "timestamp": row[2],
                "type": format_msg_type(row[1]),
            }
            for row in deduped
        ]
        if target_ts is not None:
            err = f"message id {message_id} is ambiguous: {len(deduped)} distinct messages share it at the same time; cannot disambiguate with --time"
        else:
            err = f"message id {message_id} is ambiguous: {len(deduped)} messages share it; retry with --time"
        return None, failures, {"error": err, "alternatives": alternatives}

    return deduped[0], failures, None


def download_media(store: WeChatStore, message_id, conversation, dest_dir, time_str=""):
    msg_root = validate_dest_dir(store.db_dir, dest_dir)
    parsed_time = parse_time_bound(time_str) if time_str else None
    target_ts = int(parsed_time) if parsed_time is not None else None
    ctx, _, _ = store.resolve_table_contexts(conversation)

    row, failures, err_result = _find_message(store, ctx, message_id, target_ts)
    if err_result is not None:
        return err_result

    _, local_type, create_ts, _, raw_content, ct, packed_info = row
    content = decompress_content(raw_content, ct)

    hardlink_db_path = store.hardlink_db_path()
    items = resolve_and_download_media(
        hardlink_db_path,
        msg_root,
        local_type,
        content,
        dest_dir,
        is_group=ctx["is_group"],
        conversation_id=ctx["username"],
        create_ts=create_ts,
        packed_info=packed_info,
        decoder_command=get_setting("wechat_image_decoder"),
        failures=failures,
    )
    return {
        "conversation": _conversation(ctx),
        "message_id": message_id,
        "time": _iso(create_ts),
        "timestamp": create_ts,
        "message_type": format_msg_type(local_type),
        "items": items,
        "failures": failures,
    }


def _parser():
    p = argparse.ArgumentParser(prog="wechat-reader", description="Read the local WeChat read-only; JSON output to stdout")
    p.add_argument("--settings", default=None, help=SETTINGS_HELP)
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("conversations", help="List conversations by last message time")
    c.add_argument("--limit", type=int, default=20)

    m = sub.add_parser("messages", help="Get the messages of a single conversation (newest N results, returned oldest to newest)")
    m.add_argument("conversation", help="Display name, remark name or id (such as wxid_xxx, xxx@chatroom)")
    m.add_argument("--limit", type=int, default=50, help="Maximum number of newest results to keep, returned oldest to newest (default 50)")
    m.add_argument("--offset", type=int, default=0, help="How many messages to skip, counting back from the newest")
    m.add_argument("--start", default="", help=FORMATS_HELP)
    m.add_argument("--end", default="", help=FORMATS_HELP)

    s = sub.add_parser("search", help="Search message content by one or more keywords (OR; newest N results, returned oldest to newest)")
    s.add_argument("keywords", nargs="+", metavar="keyword", help="One or more search keywords (OR)")
    s.add_argument("--conversation", default="", help="Search only this conversation")
    s.add_argument("--limit", type=int, default=20, help="Maximum number of newest results to keep, returned oldest to newest (default 20)")
    s.add_argument("--start", default="", help=FORMATS_HELP)
    s.add_argument("--end", default="", help=FORMATS_HELP)

    r = sub.add_parser("recent", help="Messages after a given time across all conversations (oldest to newest)")
    r.add_argument("--since", required=True, help=f"The time last read up to: {FORMATS_HELP}; passing back the last message's `time` is immune to time zone changes. Boundary included, dedupe by (conversation_id, id)")
    r.add_argument("--limit", type=int, default=100)

    d = sub.add_parser("download", help="Resolve and safely copy locally cached media/attachments for a message")
    d.add_argument("message_id", type=int, metavar="message-id", help="Message integer local_id as reported by messages")
    d.add_argument("--conversation", required=True, help="Display name, remark name or id (such as wxid_xxx, xxx@chatroom)")
    d.add_argument("--to", required=True, dest="to_dir", help="Existing destination directory")
    d.add_argument("--time", default="", dest="msg_time", help=f"The message's `time` from messages/search/recent output, passed back unchanged ({FORMATS_HELP})")
    return p


def _validate_args(args) -> None:
    if args.cmd != "download":
        validate_pagination(args.limit, getattr(args, "offset", 0), limit_max=None)
    if args.cmd == "search" and any(not kw.strip() for kw in args.keywords):
        raise ValueError("Search keyword must not be blank")


def _run(args, store: WeChatStore):
    _validate_args(args)
    if args.cmd == "conversations":
        return list_conversations(store, args.limit)
    if args.cmd == "messages":
        return get_messages(store, args.conversation, args.limit, args.offset, args.start, args.end)
    if args.cmd == "recent":
        excluded = get_setting("wechat_exclude_conversations") or []
        return recent(store, args.since, args.limit, exclude_conversations=excluded)
    if args.cmd == "download":
        return download_media(store, args.message_id, args.conversation, args.to_dir, time_str=args.msg_time)
    return search(store, args.keywords, args.conversation, args.limit, args.start, args.end)


def main(argv=None, *, store_factory=None):
    sys.stdout.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    if store_factory is None:
        store_factory = WeChatCliStore.open

    leftovers = None
    try:
        configure_settings(args.settings)
        _validate_args(args)
        # A killed run deletes nothing; its decrypted files are removed by a later run
        leftovers = sweep_leftovers(TEMP_PREFIX).as_json()
        with store_factory() as store:
            result = _run(args, store=store)
        if "error" in result:
            code = 1
        elif "items" in result:
            code = 0 if any(item["status"] == "resolved" for item in result["items"]) else 1
        else:
            code = 0
    except PlaintextCleanupError as e:
        result, code = {"error": str(e)}, 3
    except Exception as e:  # noqa: BLE001 — any failure is reported to the Local Agent as JSON
        result, code = {"error": str(e)}, 1
    if leftovers:
        result["leftover_snapshots"] = leftovers
    print(json.dumps(result, ensure_ascii=False, indent=None if code else 2))
    return code


if __name__ == "__main__":
    sys.exit(main())
