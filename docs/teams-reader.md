# Teams reader

## Commands

`uv run teams-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time>` (`--help` lists the parameters).

## Reading messages

The reader maintains a local cumulative archive (ADR-0006); Teams does not need to be running, and the unread state is not changed. The caller keeps the `--since` value for `recent`; pass back the last message's `time` unchanged (time inputs follow ADR-0010). `search` accepts one or more keywords (OR semantics, deduplicated), emits `keywords` (and `keyword` for a single keyword), and attaches `conversation_name`, `is_group`, `matched_keywords`, and `hit_in_quote` to each hit (`hit_in_quote` is true when at least one matched keyword appears in the quote and not in the message's own body). Both `messages` and `search` keep the newest `--limit` rows (returned oldest to newest) and report `truncated`. `teams_exclude_conversations` in the settings file excludes chosen conversation ids from `recent` before `--limit` is applied, and `recent` always emits `excluded_messages` (the count in the `--since`..now range, `0` when empty or unset; `conversations`, `messages`, `search` and `download` are unaffected).

## Refresh

Refresh: before answering, the reader merges the Teams cache into the archive, except when `--no-refresh` is passed or the throttle skips it. The throttle skips when the last clean refresh (it succeeded and reported no `failures`) of the same Teams profile is younger than `refresh_min_interval_seconds`: 120 when the key is not set in the settings file, `0` refreshes every time. `--refresh` forces a refresh, and passing both flags is a usage error. A skip sets `refresh.status` to `"skipped"` with `refresh.reason`. A partial refresh is described under `AGENTS.md > Partial refresh`. For multi-step investigations, pass `--refresh` once on the first query and `--no-refresh` on follow-up queries while citing that single `refresh.current_up_to`.

## Same name

Same name: when every conversation matching a name is a 1:1 chat with exactly that current name and their `last_time` values all differ, the reader uses the newest one and lists the others in `alternatives` (`[{id, last_time}]`, newest first; also on a `download` error; absent when unambiguous). A `last_time` that is missing, blank, unparseable or has no offset is unknown: it sorts oldest, and two unknowns tie. Any group, any candidate matched only through an old name, or any tie returns an error listing each `id`; select by `id` instead.

## Attachments

Each message's `attachments` lists the attachment `name` and `url` (may be null). Download a message's attachments with `uv run teams-reader download <message-id> --to <dir>`; add `--name <file name>` to filter and `--conversation <name or id>` to disambiguate. An attachment without a link is reported as skipped; a failure returns a non-zero exit code and a JSON error. If a file name already exists, a suffix such as ` (1)` or ` (2)` is added and nothing is overwritten.

### Sign-in for downloads

On the first download, a Microsoft device-code sign-in URL and code are shown on stderr. The credential is stored in `%LOCALAPPDATA%\local-message-readers\graph-token-cache.bin`, encrypted with DPAPI and bound to the Windows user. The `Files.Read.All` permission can read the entire personal OneDrive; delete the cache file to remove the local credential, or remove Microsoft Graph Command Line Tools under the Microsoft account privacy page (Apps and services) to revoke the grant.

## One-time maintenance

One-time repair of old U+FFFD decoding damage: `uv run teams-reader repair-fffd` previews; after confirming, add `--write` to apply. It is limited to the default archive and requires a non-stale backup.

One-time rewrite of archived Chinese system-event texts (such as the old "member added" text) to the current English text: `uv run teams-reader migrate-system-text` previews; after confirming, add `--write` to apply. It touches only rows of type `system` whose text is exactly an old description, keeps versions unchanged, is idempotent, and has the same default-archive and non-stale-backup guards as `repair-fffd`.

One-time removal of already-archived cache-only placeholder messages (`id = "-1"`): `uv run teams-reader clean-placeholder-messages` previews; after confirming, add `--write` to apply. It removes only `sources == ["cache"]` rows from `messages` and `cache_messages`, recalculates affected conversations' `last_message_time` / `last_message_timestamp`, is idempotent, and has the same default-archive and non-stale-backup guards as `repair-fffd`.

## Data freshness

Data freshness: check `refresh.status` and `refresh.current_up_to` in the output (`null` when the cache was never synced successfully; the reason is in `refresh.current_up_to_reason`). `refresh.current_up_to` is when the reader read the local data, not when Teams last synced, so the reader cannot tell that Teams was closed or behind; the agent checks that as described in `skills/message-reader/SKILL.md` > "Is the channel behind?". `backup.stale` being true means no successful backup for more than 8 days, and the user must be told.

## History import

History outside the cache window comes from importing the official export (`uv run teams-reader import-export <export file>`; an encrypted backup must exist before importing into the real archive).

## Install

Install: `uv sync`; no key is needed.

## Own identity

Own identity: the cache prefers `isSentByCurrentUser` and the export prefers `userId`. When the data lacks both, set `teams_self_id` in the settings file (see `AGENTS.md > Settings file`) to your Teams user ID (for example `8:example`); if the sender still cannot be determined, `is_self` is false. The same identity decides `mentions_me` and `quoted.is_self`.

## Quotes and mentions

Quotes and mentions: every message has `mentions_me` (the user personally), `mentions_all`, and `quoted` (`null` when it quotes nothing, otherwise `{author, time, text, is_self}`; an unknown `author` or `time` is `""`). A fact that cannot be determined is `null`: the message mentions a person while the user's id is unknown, its mention data is malformed (also in `failures`), the body shows a mention but no data says of whom, or the quote carries no author id. An official export has the quoted author's id but no mention data, so a message known only from an export has `null` for both mention facts. A refresh fills messages archived earlier while the Teams cache still holds them, also when they came from an export too; older ones stay `null`.

## Backup

The backup destination is required: set `backup_dest` in the settings file (see `AGENTS.md > Settings file`), or pass `--dest` (which wins over the settings file). Run manually with `uv run python -m readers.backup --dest <existing folder>`; when registering the schedule, pass `-Destination <existing folder>`.

Backup: the weekly encrypted backup contains the raw Teams and WeChat data; always check `wechat.ok` in the result. For backup and restore see `docs/teams-archive-backup.md`.
