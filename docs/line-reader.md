# LINE reader

## Commands

`uv run line-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time> | download <message-id> --conversation <conversation> --to <dir>` (`--help` lists the parameters).

## Archive

Maintains the same cumulative archive (`channel="line"`, read source `"local"`, ADR-0006 / ADR-0012); LINE does not need to be running once the DPAPI-encrypted database key is cached (`%LOCALAPPDATA%\local-message-readers\line-key-cache.bin`, or next to `--archive-path`).

## Database and key

Database & key: auto-detects the single main `.edb` under `%LOCALAPPDATA%\LINE\Data\db` (excluding `album_`/`keep_`/`chatStats_` and `AutoSuggest`); set `line_db_path` in the settings file or pass `--db-path` when needed. Copies `.edb` + WAL/SHM into a per-run temp directory and deletes it on exit. Tries the DPAPI-cached key first and rescans LINE's running process memory at most once when the cached key fails.

## Conversations and threads

Conversations & threads: 1:1, groups, multi-person rooms, OpenChat rooms and OpenChat sub-talks are conversations (`is_group` is true for everything except 1:1); OpenChat threads (`_squareThread`) are not conversations, and their replies are attached to the parent OpenChat room with `thread_id`.

## Quotes

Quotes: a message that quotes another (`_messageRelationType` 3, LINE's reply; forwards are not quotes) carries `quoted: {author, time, text, is_self}`, and any other message `quoted: null`. A quoted image, sticker or file shows its placeholder in `text`. The original is looked up in the snapshot, then in the Archive; when neither has it, all four fields are `null`. `is_self` alone is `null` when the user's id in that conversation is unknown. A message's own `is_self` then keeps its archived value, or is `false` for a message not archived before. `search` attaches `hit_in_quote`, as Teams does (see `docs/teams-reader.md > Reading messages`).

## Mentions

Mentions: every message has `mentions_me` (the user personally; in OpenChat, the community's own member id) and `mentions_all`, each `true` / `false` / `null`. `null` means unknown: the message mentions a person while the user's id is unknown, its mention data is malformed (also in `failures`), or it was archived before these fields existed and LINE no longer holds it.

## Official accounts and folders

Official accounts & folders: official accounts are detected from `_contact._userType` and archived normally, then excluded from `conversations`, `search`, and `recent` unless listed in `line_include_official_conversations` (`messages <official>` still reads them by name or id without the allow list).

### Chat folders

`conversations`, `search`, and `recent` accept `--folder <name>` to limit output to Conversations in that LINE Desktop custom chat folder (read from `_setting['#chat.folder']` on the same snapshot, overriding the official-account exclusion rule and emitting `"folder": {"name", "conversations", "in_archive"}`, where `conversations` counts the folder's members and `in_archive` counts those the Archive holds, before `line_exclude_conversations` and `--limit` are applied: LINE Desktop can list members it never synced locally, and those cannot be read; unknown folder names fail with the list of available user folders; `messages` is unchanged). LINE Desktop limits users to 10 custom chat folders and at most **100 chats per custom folder** (chats beyond 100 cannot be added to that folder in LINE Desktop and therefore will not appear in `--folder` output).

### Excluding conversations

`line_exclude_conversations` excludes chosen conversation ids from `recent` before `--limit` is applied (and can be combined with `--folder`), and `recent` always emits `excluded_messages`.

## Refresh

Refresh: shares `readers/refresh.py` (`refresh_min_interval_seconds`, `--refresh`, `--no-refresh`, `refresh.status`, `refresh.reason`, `refresh.current_up_to`), keyed per `(channel, profile)`. As for Teams (see `docs/teams-reader.md > Data freshness`), `refresh.current_up_to` does not tell whether LINE Desktop had synced; see `skills/message-reader/SKILL.md` > "Is the channel behind?". For what these options and fields mean, see `docs/teams-reader.md > Refresh`.

## Incremental reads

Incremental reads: LINE `recent` returns the oldest messages strictly after `--since`, including all messages tied at the page boundary. Pass the last `time` unchanged to continue. Keep the previous cursor if the refresh is partial or failed. An ambiguous conversation name returns an error with `alternatives`; retry using an id.

## File download

File download (`download <message-id> --conversation <conversation> --to <dir>`): take `id` from `messages`/`search`/`recent` output. Copies what LINE Desktop has saved on this computer and fetches nothing from LINE's servers. Covered: files the user saved or sent from this computer, images the user saved, and, only through a decoder the user provides, a part of the cached images and video thumbnails (see Cached images and video thumbnails). Not covered: files never downloaded here (the user can save the file in LINE Desktop and try again), video bodies, audio, cached media the decoder cannot handle, and anything on network or mapped drives or behind links (reparse points). A message from someone else uses only the saved copy. The message is looked up in a fresh snapshot, and no path is stored in the Archive.

### Cached images and video thumbnails

LINE Desktop caches images and video thumbnails in a form that cannot be viewed. The setting `line_image_decoder` names a local command that may turn them into images; none ships with this project, and only a part of the cached media can be decoded. The contract is in `docs/line-image-decoder.md`.

- An image the user saved, and `download` accepts, wins; the decoder is not called. With the setting set, that item also has `image_size: "full"`. A saved copy that is rejected is named in `failures` and the decoder is tried.
- Otherwise the decoder is called for an image or video whose message data names a thumbnail. `image_size` says what came back: `full`, or `thumbnail` (`kind: "thumbnail"`). A video only gives a thumbnail. **A thumbnail is not the image.**
- Without a decoder, cached media whose thumbnail is there is `encrypted_unsupported` / `encrypted_or_unrecognized_image`.
- A decoder failure is `decoder_failed` with a `decoder_*` reason, and nothing is written to `--to`.

A video, or an image without a saved copy, whose data names no thumbnail is `unsupported_message_type`.

### Safety of the copy

`--to` must exist and be outside `%LOCALAPPDATA%\LINE\Data` and the folder of a database configured elsewhere; files inside those folders are not copied either. The source must be a stable regular file; a saved copy or a `full` image must have the original's size (another size, or an unknown original size, is refused), and nothing is overwritten (` (1)` suffixes). As with WeChat (see `docs/wechat-reader.md > Safety of the copy`), check-to-open races are not covered.

The one exception to not reading inside the LINE folder is the decoder: the media folder of the requested message (three folders below `%LOCALAPPDATA%\LINE`, taken from the path of its thumbnail) is copied into a temporary folder `line-reader-decode-*`. A path outside `%LOCALAPPDATA%\LINE`, one that is too shallow or goes through a link, or a media folder that is, is inside or contains a database folder is refused. Links inside the folder are not followed; entries left out are counted in `failures`. A media folder above 1 GiB is not copied (`media_folder_too_large`). Originals are only opened for reading, nothing is written in the LINE folder (`--to` inside `%LOCALAPPDATA%\LINE` is refused when the decoder is to run), and the temporary folder is deleted afterwards (if it cannot be, the command exits `3` and names it).

## Download JSON contract

Download JSON contract: `{"conversation": {id, name, is_group}, "message_id": "<id>", "time": "<iso>", "timestamp": <number>, "message_type": "...", "items": [{"kind": "file|image|thumbnail|null", "status": "resolved|not_found|unsupported|encrypted_unsupported|decoder_failed", "reason": "...", ...}], "refresh": {...}, "failures": []}` (`name`, `path`, `size` are included only when `status == "resolved"`; `never_downloaded` adds `hint`; a resolved image or thumbnail handled with a decoder, or produced by it, has `image_size`: `full|thumbnail`).

Exit code is `0` iff the item is `resolved`; `3` when a temporary folder of the decoder cannot be deleted; otherwise `1` (still printing the JSON above, or `{"error": "..."}` with `alternatives` for an ambiguous conversation name).

Reason codes: `resolved`, `never_downloaded`, `file_missing`, `size_differs_from_original`, `original_size_unknown`, `unsupported_message_type`, `unsafe_path_rejected`, `symlink_rejected`, `path_inside_line_data`, `source_changed_during_copy`, `malformed_content_info`, `encrypted_or_unrecognized_image`, `media_folder_too_large`, and the `decoder_*` reasons of `docs/line-image-decoder.md`.

## Smoke test

Smoke test: set `line = true` and `line_conversation_id` to a reference conversation with known messages under `[smoke]`, then run `uv run pytest tests/test_line_smoke.py` with LINE Desktop logged in. Without either key the tests skip.

The download check looks among the 5000 newest messages for files and images that have a saved copy on this computer (`downloadedPath`, the file the user saved) of the original's size, downloads a few of each through `line-reader download` into a private temporary folder, with no `line_image_decoder` set, and compares each copy with the saved file by hash. The folder is deleted in every case. It fails when a copy differs, when there are saved files of a kind and none of them could be downloaded, when the output contract is broken, or when a snapshot is left behind or cannot be deleted. With no saved file of either kind it skips and says that `download` was not verified. Cached images that need a decoder and video are not covered. It prints counts and reason codes only; add `-s` to see them on a pass.

## Install

Install: `uv sync`. The upstream `line-summary` is pinned at `52bbec9` via a packaging fork in `[tool.uv.sources]` in `pyproject.toml` (ADR-0012).
