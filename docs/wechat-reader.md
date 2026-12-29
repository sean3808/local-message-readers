# WeChat reader

## Commands

`uv run wechat-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time> | download <message-id> --conversation <conversation> --to <dir> --time <time>` (`--help` lists the parameters).

## Reading messages

The reader does not remember a read position; the caller keeps the `--since` value for `recent`; pass back the last message's `time` unchanged (time inputs follow ADR-0010). `search` accepts one or more keywords (OR semantics, deduplicated), emits `keywords` (and `keyword` for a single keyword), and attaches `conversation_name`, `is_group`, and `matched_keywords` to each hit. Both `messages` and `search` keep the newest `--limit` rows (returned oldest to newest) and report `truncated`. Official accounts (ids starting with `gh_`, and the folded subscription/service placeholders) are excluded from `conversations`, `search` and `recent`. `wechat_exclude_conversations` in the settings file excludes chosen conversation ids from `recent` before `--limit` is applied, and `recent` always emits `excluded_messages` (the count in the `--since`..now range, `0` when empty or unset; `conversations`, `messages` and `search` are unaffected).

## Smoke test

After a WeChat upgrade, set `wechat = true` under `[smoke]` in the settings file (see `AGENTS.md > Settings file`), then run `uv run pytest tests/test_wechat_smoke.py`, which also checks backup snapshots and `download` against the real data.

## Quotes and mentions

Quotes and mentions: every message in `messages`, `search` and `recent` has `quoted`, `mentions_me` and `mentions_all`. `quoted` is `null` when the message quotes nothing, otherwise `{author, time, text, is_self}` with the full quoted text (a quoted image, file, sticker or link is a placeholder); `text` keeps its own quote line, cut at 160 characters. The author is looked up by the original's server id in every message database. When that gives no sender, a group uses the author id in the quote data; in a 1:1 chat that id is unreliable, so `author` and `is_self` are `null`. A mention of everyone sets only `mentions_all`; `mentions_me` is `null` when someone is mentioned and the user's own id is unknown. Quote or mention data that cannot be read is listed in `failures`: an unreadable field is `null` and the readable ones are kept (a quoted link or file whose content cannot be read shows a bare placeholder). A message database that could not be searched for an original is listed there too.

## Media download

Media download (`download <message-id> --conversation <conversation> --to <dir> --time <time>`): take `id` and `time` from the same message in `messages`/`search`/`recent` output (about two thirds of `local_id` values collide across sharded message databases, so `--time`, parsed per ADR-0010, is the normal way to call). Deterministically resolves locally cached files (`local_type` base `49`, `appmsg/type == 6`), videos/thumbnails (`43`), and images (`3`, `md5` before `originsourcemd5`) via `hardlink/hardlink.db` decrypted into this run's temp directory. An image that this lookup does not resolve is looked up through the file reference in the message row (`packed_info_data`): full size (`_h.dat`), then medium, then thumbnail (`_t.dat`); with no such file the first result is returned. A file that is already a plain image is copied; an encrypted one goes to the command in the `wechat_image_decoder` setting, which works on a copy in a `wechat-reader-decode-*` temp folder that is deleted afterwards (exit `3` if it cannot be), and its output is checked before it reaches `--to` (contract: `docs/wechat-image-decoder.md`; no decoder ships).

### Safety of the copy

Strictly read-only toward the WeChat folder; rejects symlinks/reparse points and path traversal outside `<account>/msg/` or `--to`, and rejects `--to` inside `<account>`, `db_storage`, `<account>/msg`, or direct-child symlinks/junctions of `<account>` or `<account>/msg` (junctions deeper than one level below `<account>` and check-to-open races are not covered); verifies source stability (`stat` and `fstat` checked separately plus SHA-256) and uses exclusive create with ` (1)` suffixes so existing files are never overwritten.

### Encrypted images

WeChat 4.x encrypted `.dat` images (`\x07\x08V1\x08\x07`, `\x07\x08V2\x08\x07`, or unrecognized bytes) report `status: "encrypted_unsupported"` without writing bytes to `--to` when no decoder is configured (or only the hardlink lookup found the file).

### Calling without `--time`

As a safety net when `--time` is omitted: identical duplicate rows across databases are deduplicated, multiple distinct messages with the same `local_id` return `{"error": "...", "alternatives": [{"time", "timestamp", "type"}, ...]}` (sorted by `timestamp`, exit `1`), and any unreadable shard fails closed with `{"error": "...", "failures": [...]}` (exit `1`). With `--time`, a message that is not found while a database could not be read returns the same two fields (exit `1`).

## Download JSON contract

Download JSON contract: `{"conversation": {id, name, is_group}, "message_id": <int>, "time": "<iso>", "timestamp": <int>, "message_type": "...", "items": [{"kind": "file|image|video|thumbnail|null", "status": "resolved|not_found|ambiguous|encrypted_unsupported|decoder_failed|unsupported", "reason": "...", ...}], "failures": []}` (`name`, `path`, `size` are included only when `status == "resolved"`; image items with a file also have `image_size`: `full|medium|thumbnail`, and a thumbnail found through the message row has `kind: "thumbnail"`; `decoder_failures: [{"image_size", "reason"}]` lists the failed decoder attempts, and `decoder_failed` carries the `reason` and `image_size` of the largest one; a larger file that is there but unreadable or a link is listed in `failures`).

Exit code is `0` iff at least one item is `resolved`; otherwise `1` (still printing the JSON above, or `{"error": "..."}` / `{"error": "...", "alternatives": [...]}` on argument/lookup/ambiguous-`local_id` errors).

Reason codes: `resolved`, `hardlink_db_unavailable`, `no_md5_in_message`, `no_hardlink_row`, `file_missing`, `source_changed_during_copy`, `symlink_rejected`, `path_outside_msg_root`, `dir2id_unresolved`, `multiple_distinct_files`, `encrypted_or_unrecognized_image`, `unsupported_message_type`, `malformed_message_xml`, `decoder_not_started`, `decoder_exit_nonzero`, `decoder_timeout`, `decoder_output_too_large`, `decoder_no_output`, `decoder_output_not_image`, `decoder_output_truncated`, `decoder_md5_mismatch`.

## Data freshness

Data freshness: the reader only reads data WeChat has already written on this computer. Messages from periods when the desktop app was off or logged out are not backfilled automatically; first sync chat history between the phone and the desktop app. The reader cannot tell whether the data is complete; for a query that reaches up to now, the agent checks the newest message and reminds the user to open the desktop app when it is too old (`skills/message-reader/SKILL.md` > "Is the channel behind?").

## Install

Install: `uv sync`. The upstream is pinned to the commit of upstream PR #22, see `[tool.uv.sources]` in `pyproject.toml`.

## Key

Key: with WeChat open, run once (PowerShell) `uv run wechat-cli init --db-dir "$env:USERPROFILE\Documents\xwechat_files\<wxid folder>\db_storage"`.

WeChat starts a new message database from time to time, and `init` stores keys only for the databases that exist when it runs. `messages`, `search` and `recent` list every message database that has no key or cannot be opened in `failures` and return the messages of the others. Run `init` again when an entry says that a database has no stored key.
