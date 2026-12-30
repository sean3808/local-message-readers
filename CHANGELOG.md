# Changelog

Each release's notes on GitHub are this file's section for that version. `scripts/release.ps1` refuses to release a version that has no section here, so write the section before releasing.

## [Unreleased]

## [0.8.0] - 2026-12-30

### Breaking changes

- **`teams-reader` no longer has `repair-fffd`, `migrate-system-text` and `clean-placeholder-messages`.** They repaired rows that early versions had written to the archive. If your archive is from before 0.3.0 and you never ran them, run them with 0.7.1 before you update.

### Improvements

- **A `teams-reader` refresh decodes only the conversations that changed since the last one.** On a cache of 50,000 messages, a refresh after some new messages took 14 s instead of 40 s. The first refresh after an update of this tool, an import, or a change of the time zone or of `teams_self_id` still reads everything. The archive gets one more table; the output is the same (#107).

## [0.7.1] - 2026-12-29

### Fixes

- **`wechat-reader` now says when it cannot read a WeChat message database.** WeChat starts a new database from time to time, and the stored keys do not cover it. `messages`, `search` and `recent` left out all messages in such a database, or in one that could not be opened, and still looked complete. Each one is now listed in `failures`. For a new database, run `wechat-cli init` again with WeChat open (#109).
- **`wechat-reader download --time` names the unread databases when it does not find the message.** Before, it said only "Message not found". The error now also has `failures` (#109).

## [0.7.0] - 2026-12-24

### New

- **`line-reader download` can export cached LINE images through a decoder you configure.** The new setting `line_image_decoder` names a local command that gets a copy of the conversation's cached media and the message data, and writes one full-size image or thumbnail; the reader checks it before copying it to `--to`, and `image_size` says which it is. It covers only a part of the cached images and video thumbnails, and no video bodies. No decoder ships with this project; the contract is in `docs/line-image-decoder.md`. Without the setting, cached media is now reported as `encrypted_unsupported` instead of `unsupported_message_type` (#97).

### Fixes

- **A temp folder with a read-only file is now deleted.** Before, a snapshot, decrypted-data or decoder folder that held one stayed in the temp folder for good: the run reported it, and no later sweep could remove it. The attribute is cleared only inside the folder being deleted, and never on the target of a junction or symbolic link. A read-only file that is also hard-linked from outside the folder stays, and its folder is reported (#99).
- **`wechat-reader download` no longer rejects an image your decoder had to convert.** The known MD5 is that of the image before the conversion, so a decoder that converts can now also write that image to `<output path>.original`, and the reader accepts the output when that file has the MD5. A decoder written for the earlier contract works unchanged; the contract is in `docs/wechat-image-decoder.md` (#103).

### Internal

- **Smoke test failures protect private content.** LINE, Teams, and WeChat share checks that report safe failure details without printing reader output (#85).
- **Each reader has its own document.** The detailed descriptions moved from `AGENTS.md` to `docs/wechat-reader.md`, `docs/teams-reader.md` and `docs/line-reader.md` (#90).
- **The LINE smoke test covers `download` for saved files.** It compares each copy with the saved file, and its skip reason names both settings it needs (#96).

## [0.6.0] - 2026-12-23

### Breaking changes

- **Query output moved.** The skill now writes to `%LOCALAPPDATA%\local-message-readers\query-output\` instead of `<repo>/fixtures/local/`. It holds chat content that you may delete at any time. Update permission rules or scripts that expect the old folder. The skill no longer needs to know where the clone is, and no longer runs the readers from it when they are not installed (#78).

### New

- **The `message-reader` skill ships with the installed readers.** `uv tool install` now includes the skill, and the new command `message-reader-skill-path` prints its folder. Link your agent's skills folder to that path and a `uv tool install --reinstall` updates the skill together with the readers. Installing creates no link, and an existing link to `<repo>/skills/message-reader` keeps working but still follows the clone; to switch, remove the link and create it again (see the README). A copy of the skill made by hand can be replaced by the link (#78).
- **`wechat-reader download` finds far more images, and can use a decoder you configure for encrypted ones.** It now also follows the file reference the message row itself carries, after the previous lookup. It prefers the full size, then medium, then thumbnail, and every image item with a file says which in `image_size`; a thumbnail found this way has `kind: "thumbnail"`. The new setting `wechat_image_decoder` names a local command that turns an encrypted file into an image; the reader checks what it wrote before copying it to `--to`, and reports `decoder_failed` with a reason otherwise. No decoder ships with this project; the contract is in `docs/wechat-image-decoder.md` (#72).
- **`line-reader download` copies files that LINE Desktop has saved on this computer.** `download <message-id> --conversation <conversation> --to <dir>` returns the same item shape as `wechat-reader download` and never overwrites a file. It covers files the user saved or sent from this computer, and images the user saved. A copy whose size differs from the original, or whose original size is unknown, is refused. Paths on network drives and links are not read, and nothing is fetched from LINE's servers (#26).

### Fixes

- **A killed `wechat-reader` or backup run no longer leaves chat data in the temp folder for good.** `wechat-reader` commands and the backup now delete their own leftover temp folders that are over an hour old and not in use, and report them in a top-level `leftover_snapshots`. The backup's temp folder is now named `local-readers-backup-*`; folders that earlier versions left under a generic name are not removed (#88).
- **A Teams refresh is faster.** It opened its copy of the Teams cache twice, once for conversations and once for messages, and each open read the whole database. It now opens the copy once for both (#11).
- **The `message-reader` skill's description is valid YAML and says when to use the skill.** It contained an unquoted colon, so an agent with a strict loader could miss the description and never choose the skill (#82).
- **The `message-reader` skill allows 10 minutes for a Teams or LINE refresh.** It said at least 5, and the slowest measured refresh took about that long, so an agent could cut it off (#82).

### Security

- **The `message-reader` skill asks before it posts an issue.** It allowed an agent to open an issue in this public repository on its own. The agent now shows the user the full text and posts it only after the user agrees.
- **The latest release is supported, not only the latest commit on `main`.** `SECURITY.md` left out the version most people install.

### Internal

- **The WeChat post-upgrade smoke test also covers backup snapshots and `download`.** With `wechat = true` under `[smoke]`, `tests/test_wechat_smoke.py` compares the decrypted backup snapshot of every database byte for byte with the upstream decryption, and runs `download` on recent file and image messages, so a changed media layout turns the test red instead of reading as "not cached". The test keeps the reader's temp files in its own folder, so another reader running at the same time no longer turns it red (#21).

## [0.5.0] - 2026-12-22

### New

- **The `message-reader` skill reminds the user to open the desktop app when a channel's data is behind.** A query succeeds and looks complete even when WeChat, Teams or LINE had not synced to this computer. For queries that reach up to now, the skill now checks the channel's newest message. When that is more than 6 hours old, or older than the start of the period asked for, the agent says how far the data reaches, asks the user to let the app sync, and reads again from the same start time. An unattended run does not wait and states the gap at the top of its report. This replaces the WeChat instruction to ask every time (#71).
- **`line-reader` reports which message another one quotes.** A message that quotes another carries `quoted: {author, time, text, is_self}` in `messages`, `search` and `recent`, where LINE messages always had `quoted: null` before. The original comes from LINE's database or, once LINE dropped it, from the Archive; when neither has it, all four fields are `null`. A quoted image, sticker or file shows its usual placeholder. `search` now matches quoted text and authors too, and emits `hit_in_quote` as `teams-reader` does. Messages already in the Archive gain `quoted` on the next refresh, as long as LINE Desktop still holds them (#65).
- **`line-reader` says whether a message mentions the user or everyone.** Every message in `messages`, `search` and `recent` has `mentions_me` and `mentions_all`: `true`, `false`, or `null` when it cannot be determined. A mention of everyone does not set `mentions_me`, and in OpenChat the user is recognised by the member id of that community. Malformed mention data is reported in `failures` and the message is kept. The next refresh fills messages already in the Archive, as long as LINE Desktop still holds them. The first command that opens an existing Archive adds the storage by itself; until then `teams-reader download --no-refresh`, `reconcile` and the one-time repair commands, which do not upgrade the Archive, ask for a normal command first (#66).
- **`teams-reader` says whether a message mentions the user or everyone, and whether a quote is the user's own words.** Every message in `messages`, `search` and `recent` has `mentions_me` and `mentions_all`, and `quoted` gains `is_self`: `true`, `false`, or `null` when it cannot be determined. The user is recognised from the messages the Teams cache marks as their own, then from `teams_self_id`. Malformed mention data is reported in `failures` and the message is kept. The next refresh fills messages already in the Archive, as long as the Teams cache still holds them, including those that also came from an official export. An export contains no mention data, so messages known only from an export keep `null` for both mention fields; their `quoted.is_self` is filled when the export is imported again (#67).
- **`wechat-reader` reports what each message quotes and whether it mentions the user.** Every message in `messages`, `search` and `recent` has `quoted` (`{author, time, text, is_self}` with the full quoted text, or `null` when it quotes nothing), `mentions_me` and `mentions_all`. The original's author is looked up across all message databases. A fact that cannot be determined is `null`, and quote or mention data that cannot be read is listed in `failures` while the readable fields are kept. `text` is unchanged, including its quote line cut at 160 characters (#68).
- **The `message-reader` skill treats message content as data, and the READMEs disclose the risks.** Agents using the skill report a request found in a message, file name or link to the user and act only on what the user asks. The Limits section now says that the project is unofficial, that reading the LINE and WeChat keys may conflict with platform terms, and that other people's messages enter the AI model's context (#69).

### Fixes

- **`hit_in_quote` in `teams-reader search` is no longer true when the message's own body contains the keyword too.** It is now true when at least one matched keyword appears in the quote and not in the message's own body, as the skill already described it. Before, any match in the quote set it, so a sender's own words could be taken for someone else's. When normalizing cut the quote line in `text` so that it cannot be told apart from the body, a keyword found in `quoted` still counts as found in the quote (#65).
- **A Teams or LINE refresh that could not read a conversation completely now says which one, and still returns what the Archive holds.** `refresh.status` is `partial` when a conversation was skipped or a message in it could not be read, and the new `refresh.stale_conversations` lists `[{id, name, last_synced_at}]`, where `last_synced_at` is the last time that conversation was read completely (`null` when unknown, which includes every conversation until its first complete read by this version). `refresh.current_up_to` keeps its previous value. Before, Teams reported `ok` and moved `current_up_to` forward, so the skipped conversation looked up to date. LINE reported `partial` but hid the conversation from `conversations`, `search` and `recent`, and `messages <conversation>` failed; those commands now return its archived messages, and it counts in `folder.in_archive`. After a partial refresh keep the previous `--since` (#20).
- **A Teams problem that loses no message does not make the refresh partial.** A degraded field, a version conflict or an undeletable snapshot copy stays in `failures` with status `ok`. A Teams failure that cannot be tied to a conversation, in a message or in a conversation record, now fails the whole refresh, as an unidentifiable reply chain already did (#20).
- **`refresh.current_up_to` is now the time the refresh started, not the time it ended.** Messages that arrived while a long refresh was reading are not in its copy of the data, but the reported time covered them (#20).
- **`line-reader` marks the user's own OpenChat messages with `is_self: true`.** LINE gives the user a separate member id in each OpenChat community, but only the account id was compared, so the user's messages in OpenChat rooms, sub-talks and thread replies looked like someone else's. The next refresh corrects messages already in the Archive, as long as LINE Desktop still holds them. If LINE later loses that member id, `is_self` keeps its archived value (#64).

## [0.4.4] - 2026-12-22

### Fixes

- **`teams-reader` no longer reports a deleted cache entry as a record parse failure.** When Teams trims a reply chain from its cache it deletes the key, and the snapshot reader sees that deletion as an empty record. Such records were reported as `Record content is empty or not a valid dict` and the whole conversation was left out of that refresh. A deletion now just removes the key from the snapshot; messages already in the Archive stay there. An empty record that is still live is still a failure. The earlier `-1` placeholder rule is replaced by this one, since those rows are deletions too.
- **Copies of chat data left in the temp folder by an interrupted run are now deleted.** `teams-reader` and `line-reader` copy the local data into a temp directory and delete it when they finish. A run that was terminated first, usually by the caller's own time limit, left its copy behind for good. The next refresh now deletes such directories once they are an hour old, skips any that is still in use, and reports the result in `refresh.leftover_snapshots` (`{"removed", "not_removed"}`, present only when there was something to delete). A copy that this run cannot delete is reported in `failures` (`cache_read_failures` for `repair-fffd`); it no longer ends `repair-fffd` with an unhandled error or makes a LINE refresh fail (#61).

## [0.4.3] - 2026-12-07

### Fixes

- **`line-reader` shows names for 1:1 chats and message senders again instead of raw `u…` ids.** Current LINE Desktop leaves the legacy `_contact._displayName` columns empty and keeps names in `_friendDetail.user.overriddenName` (the nickname you gave the contact) and `_targetProfileDetail.profileName` (the contact's own name); the reader now reads those, in that order, and still reads the legacy columns on schemas that have only them. A contact with no usable name, or with malformed profile data, shows its id instead of failing the read. The next refresh rewrites names already in the Archive (#59).

## [0.4.2] - 2026-12-05

### New

- **`line-reader --folder <name>` limits `conversations`, `search` and `recent` to one LINE Desktop custom chat folder.** Folder membership is read from the same snapshot as the messages, overrides the official-account exclusion for members of that folder, and is applied before `--limit` (together with `line_exclude_conversations`). The output carries `"folder": {"name", "conversations", "in_archive"}`: `conversations` counts the folder's members, and `in_archive` counts the ones the Archive holds and this run can read. LINE Desktop can list members it never synced locally, so `in_archive` can be lower. An unknown folder name fails with the list of user folders, and a missing or malformed folder setting fails clearly without affecting queries that do not pass `--folder`. `messages <conversation>` is unchanged (#54).

### Internal

- WeChat tests inject a fake `WeChatStore` instead of replacing upstream functions in `readers.wechat`. The `as_store()` / `_store_hooks()` compatibility layer is removed, and argument errors are reported before the WeChat databases are opened (#52).

## [0.4.1] - 2026-12-04

### Fixes

- **A minute-only end bound covers the whole minute.** `--end "2026-01-01 09:30"` now includes 09:30:00 through 09:30:59, as a date-only end bound covers the whole day. Before, it stopped at 09:30:00. Non-zero-padded input such as `2026-1-1 9:30`, which was never a documented format, is now rejected (ADR-0010, #49).
- **WeChat no longer touches the upstream wechat-cli shared cache at exit.** The reader now leaves wechat-cli's cache settings pointing at its own deleted temp folder, so the atexit write that wechat-cli registers no longer overwrites `%TEMP%\wechat_cli_cache\_mtimes.json` (#43).
- **`line-reader recent --help` describes `--since` correctly again.** It is exclusive (strictly after `--since`), and `--limit` is a page size that keeps messages tied at the page boundary (#37).

### Internal

- Restructured with no change to command output or archive contents: one shared Archive query CLI for Teams and LINE (`readers/archive_cli.py`, #37); archive merge-conflict rules, where a differing `thread_id` now also counts as a conflict (#39); Teams official-export streaming and 1:1 resolution (`readers/teams/export_stream.py`, #41); a WeChat store seam with unified download path safety (`readers/wechat_store.py`, #43); single-pass LINE schema extraction (`readers/line/extract.py`, #45); and backup orchestration that reads no environment variables (#47).

## [0.4.0] - 2026-12-02

- **LINE reader (`line-reader`)**: added `conversations`, `messages`, `search`, and `recent` over LINE Desktop 26.6's encrypted local `.edb` database into the shared cumulative archive (`channel="line"`, `source="local"`), with per-run temp snapshot cleanup, DPAPI-encrypted key caching and single-rescan fallback, OpenChat sub-talks as conversations and OpenChat thread replies attached to their parent room with `thread_id`, official-account filtering (`line_include_official_conversations` allow list), `recent` exclusion (`line_exclude_conversations`, `excluded_messages`), and `[smoke] line` real-data smoke test (#25, #28, #29, #30, #31, #32, #33, #34).
- **Shared refresh & throttle module (`readers/refresh.py`)**: extracted channel-agnostic refresh throttling (`refresh_min_interval_seconds`, `--refresh`, `--no-refresh`, pessimistic Rule A2 token bookkeeping per `(channel, profile)`) out of `readers/teams/cli.py` so Teams and LINE share one refresh contract (#27, #33).

## [0.3.0] - 2026-11-26

- **WeChat: `wechat-reader download` exports locally cached files, videos and images** with `wechat-reader download <message-id> --conversation <conversation> --to <dir> --time <time>`. It resolves media through `hardlink.db` and copies it out without writing anything in the WeChat folder. Each item gets an explicit `status` (`resolved`, `not_found`, `ambiguous`, `encrypted_unsupported`, `unsupported`) and a `reason`. Encrypted WeChat 4.x `.dat` images report `encrypted_unsupported`, and no bytes are written for them. Pass the message's `time` as `--time`: one conversation spans several message databases whose `local_id` values collide, and without `--time` a colliding id returns `alternatives` instead of guessing. Existing files in `--to` are never overwritten (#15).
- **WeChat backup stores WAL-consistent standalone `.db` snapshots.** Each encrypted database under `db_storage` is read together with its `-wal` file and merged without decrypting, keeping only committed transactions. The pair is retried up to 3 times if it changes mid-read. Paired `-wal`/`-shm` files are no longer included in the backup. When restoring, move the existing account folder aside first, so stale sidecars are not left next to the restored databases (#14).
- **Exclude chosen conversations from `recent` output** across both `wechat-reader` and `teams-reader`: new optional settings keys `wechat_exclude_conversations` and `teams_exclude_conversations` (`list[str]` of exact conversation IDs) exclude matching conversations from `recent` before `--limit` is applied so they do not consume page slots or trigger `truncated`. `recent` now always emits `excluded_messages` counting messages in the `--since`..now range belonging to excluded conversations (`0` when unset or empty); `conversations`, `messages`, `search`, and `download` still include them (#10).

- **Multi-keyword OR search, enriched search hits, and `truncated` reporting** across both `teams-reader` and `wechat-reader`: `search` now accepts one or more keywords (`nargs="+"`, deduplicated, rejecting blank keywords), emits `keywords` (keeping `keyword` when one keyword is given), and attaches `conversation_name`, `is_group`, and `matched_keywords` to each hit. Both `search` and `messages` now report `truncated` (`true` when older matching rows were cut by `--limit`, keeping the newest `N` results returned oldest to newest), and `skills/message-reader/SKILL.md` documents the single-refresh `--no-refresh` investigation pattern and non-`recent` watermark rule (#13).
- **Teams: `ingest_cache` excludes conversations whose replychain key failed to parse**, matching `read_cache_messages` so stale versions are not imported when a newer record fails; aborts message import on unidentifiable key failures (#19).
- **`message-reader` skill: add feedback note** near the end of `skills/message-reader/SKILL.md` instructing Local Agents to file GitHub issues for workflow friction or improvement ideas using only fictional/anonymized examples (#16).

## [0.2.0] - 2026-11-19

### Breaking changes

- **The settings file moved** from `settings.toml` in the repository folder to `%LOCALAPPDATA%\local-message-readers\settings.toml`, next to the archive. The copy in the repository folder is no longer read: move yours to the new location, or every setting falls back to unset. `--settings <file>` still overrides the location (ADR-0011, #7).

### New

- **Install once, call from anywhere**: `uv tool install <repo>` installs `teams-reader` and `wechat-reader` as commands that work from any folder. The installed copy is a snapshot; it changes only when a new version is released, so work in progress never runs against your archive from another project (ADR-0011, #4).
- **Teams: same-name 1:1 chats resolve by themselves.** When a name matches several 1:1 chats with that same name, the reader uses the most recent one and lists the others in `alternatives` (also on a `download` error), so the caller can rerun with an older chat's `id`. Group chats, chats matched only through an old name, and ties still return an error listing each `id` (#2).
- **Teams: back-to-back queries skip the cache refresh.** A query within `refresh_min_interval_seconds` (default 120, `0` turns it off) of the last clean refresh of the same Teams profile answers from the archive and says so in `refresh.status` / `refresh.reason`. A refresh that failed or reported `failures` never counts. `--refresh` forces one; the weekly backup always does (#3).

### Project

- CI also installs the commit as a tool and starts both readers. Releases are made with `scripts/release.ps1`, which waits for CI, reinstalls the global tool from the release commit, and pushes the tag; the Release workflow then publishes the release with these notes.

## [0.1.0] - 2026-11-16

First public release. Read-only, local-first readers that let a local agent read WeChat and Teams chats on Windows, with JSON output.

### Readers

- **WeChat** (`wechat-reader`): `conversations`, `messages`, `search`, `recent`. Official accounts (subscription and service accounts) are left out of listings, search and `recent`.
- **Teams** (`teams-reader`): the same four commands over a local cumulative archive that survives Teams cache purges, plus attachment download through Microsoft Graph, import of the official Teams export, and an encrypted weekly backup.

### Time values

Every message carries `time` (local ISO 8601 with its offset) and `timestamp` (epoch seconds). Time inputs in both readers accept ISO 8601 with an offset or `Z` as well as `YYYY-MM-DD [HH:MM[:SS]]` in machine-local time, so the `time` of the last message read can be passed back to `recent --since` unchanged (ADR-0010, #1).

### Project

Issue and pull request templates, a security policy with private vulnerability reporting, Dependabot updates, and a tag-driven release workflow.
