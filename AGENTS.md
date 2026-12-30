# local-message-readers

Lets a Local Agent read content from chat applications that would otherwise have to be copied and pasted by hand. Covers channels other than email (WeChat, LINE, Teams); email has its own project, see ADR-0003.

Read-only, local-first, existing tools first. Vocabulary is defined in `GLOSSARY.md`, settled decisions are in `docs/adr/`, and open work is in GitHub Issues.

The three READMEs (`README.md`, `README.zh-TW.md`, `README.zh-CN.md`) are updated together: same sections in the same order, so a change to one is made in all three.

## Public home

This repository is the public home of the project (ADR-0009). In the docs, `#NNN` is an issue or pull request of this repository, except `#32` in ADR-0008, `#36` in ADR-0009 and any number marked "private era": those tickets are from before the repository went public and cannot be resolved here. A number marked "upstream" belongs to the upstream project. In code comments and docstrings a number may be from either era; it is this repository's only if the issue's subject matches. Issues, PRs and commits carry only fictional data: never put real conversations, names, account IDs or machine paths in them.

## Readers

In the commands below, `<repo>` is the folder where you cloned this repository. Inside `<repo>`, `uv run <reader> ...` runs the working tree: use it while developing and testing. Other projects call the installed snapshot by its bare name (`teams-reader ...`, `wechat-reader ...`), installed once with `uv tool install <repo>`. A snapshot holds the code of the moment it was installed, so other projects get a change when it is released: write the version's notes under `## [<x.y.z>]` in `CHANGELOG.md` (they become the GitHub Release notes), then from a clean `main` run `pwsh -File scripts/release.ps1 -Version <x.y.z>`, which waits for CI on the release commit, reinstalls the tool from it, checks that the installed skill is the one of that commit, and pushes the tag that publishes the GitHub Release (the script's help lists every step). Bump the minor version for a change that callers or the settings file must adapt to, the patch version otherwise. Install it non-editable: an editable install would run half-finished working-tree code against the archive (ADR-0011). Where the bare name is not installed, `uv run --project <repo> <reader> ...` runs the working tree from any folder.

### WeChat

Reads WeChat messages and locally cached media from the data the desktop app has written on this computer.

- Query: `uv run wechat-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time>` (`--help` lists the parameters).
- Media: `uv run wechat-reader download <message-id> --conversation <conversation> --to <dir> --time <time>`.
- Key, with WeChat open: `uv run wechat-cli init --db-dir <db_storage folder>`. Once, and again when `failures` names a database without a stored key.
- Smoke test: `uv run pytest tests/test_wechat_smoke.py`.

Read `docs/wechat-reader.md` before changing the WeChat reader, relying on an output field, exit code or reason code, downloading media, initializing the key, or checking the reader after a WeChat upgrade.

### Teams

Reads Teams messages and attachments through a local cumulative archive.

- Query: `uv run teams-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time>` (`--help` lists the parameters).
- Attachments: `uv run teams-reader download <message-id> --to <dir>`.
- History import: `uv run teams-reader import-export <export file>`.
- Backup: `uv run python -m readers.backup --dest <existing folder>`.

Read `docs/teams-reader.md` before changing the Teams reader or the backup, relying on an output field or exit code, downloading attachments, running a maintenance, import or backup command, or setting up the user's identity.

### LINE

Reads LINE messages and files saved on this computer through the same cumulative archive.

- Query: `uv run line-reader conversations | messages <conversation> | search <keyword> [keyword ...] | recent --since <time>` (`--help` lists the parameters).
- Files: `uv run line-reader download <message-id> --conversation <conversation> --to <dir>`.
- Smoke test: `uv run pytest tests/test_line_smoke.py`.

Read `docs/line-reader.md` before changing the LINE reader, relying on an output field, exit code or reason code, using chat folders or official accounts, downloading files, or running the smoke test; `docs/line-image-decoder.md` before changing or writing an image decoder.

## Skill

`skills/message-reader/` is the only source of the agent skill (ADR-0007). The wheel carries it (`force-include` in `pyproject.toml`), and `message-reader-skill-path` prints the installed folder, or the checkout's folder under `uv run`. `scripts/check_installed_skill.py <installed folder>` compares an installed copy with HEAD; CI and `scripts/release.ps1` run it. The skill text must work without a clone: no `<repo>` in `SKILL.md`.

## Partial refresh

Same for `teams-reader` and `line-reader` (`readers/refresh.py`). When a conversation was skipped, or a message in it could not be read, `refresh.status` is `"partial"`:

- `refresh.stale_conversations` lists `[{id, name, last_synced_at}]`. `last_synced_at` is the start of the last refresh that read that conversation completely, or `null` when unknown (never yet, or not since the version that records it was installed). The key is absent on any other status.
- `refresh.current_up_to` keeps its previous value, and no throttle token is left, so the next query refreshes again.
- All query commands still return the archived messages of the stale conversations; the other conversations were updated.
- The caller keeps its previous `--since`: messages recovered later can be older than the last one returned.

A problem that loses no message (a degraded field whose message was kept, a damaged Teams conversation record whose messages were read, an undeletable snapshot copy, a version conflict) is listed in `failures` only, and `refresh.status` stays `"ok"`. A failure whose conversation cannot be identified fails the whole refresh (`"failed"`).

## Leftover snapshots

`teams-reader` and `line-reader` copy the local data into a temp directory for each refresh and delete it at the end. `wechat-reader` keeps decrypted data in `wechat-reader-*` directories (decoded images in `wechat-reader-decode-*`; those of the LINE image decoder are `line-reader-decode-*`), and the backup stages unencrypted copies in a `local-readers-backup-*` directory. A terminated run cannot delete its directory, so a later run first deletes directories with its own prefix that are over an hour old and not in use (`readers/snapshot_dir.py`), and reports them as `leftover_snapshots` (`{"removed", "not_removed"}`, absent when there were none). A directory that cannot be deleted is listed in `not_removed` and does not change the result or the exit code.

- `teams-reader`, `line-reader` (`teams-reader-`, `line-reader-`): swept by a refresh and reported in `refresh.leftover_snapshots`.
- `wechat-reader` (`wechat-reader-`): swept by every command whose arguments are valid, before the store is opened; reported at the top level, also when the command then fails.
- Backup (`local-readers-backup-`): swept at the start of every run; reported at the top level of the backup report, also when the backup then fails. Folders left by versions that used a generic temp name are not recognized and stay.

## Settings file

Personal settings (backup destination, own Teams identity, location of the commit blocklist, archive and profile paths, targets of the real-data smoke tests) all live in `%LOCALAPPDATA%\local-message-readers\settings.toml` (the same folder as the default archive); environment variables are not used for settings. Copy `settings.example.toml` there as `settings.toml` and fill in your own values. A `settings.toml` in the repo root is not read (the readers warn about one when run from the checkout, and `.gitignore` keeps it from being committed). `settings.example.toml` is tracked and explains every key.

- Every entry point (`teams-reader`, `wechat-reader`, `line-reader`, `python -m readers.backup`, `scripts/check_commit_blocklist.py`) accepts `--settings <file>` to read another settings file; no `settings.toml` means no value is set.
- Command-line parameters (`--archive-path`, `--profile-dir`, `--dest`) take precedence over the settings file.
- A misspelled key, a wrong type or a malformed file makes the command return an error naming the file and key; nothing is silently ignored.
- Tests always pass `--settings <tmp file>` (see `settings_args` / `use_settings` in `tests/conftest.py`), so they never read the real `settings.toml` or archive. The real-data smoke tests read only the `[smoke]` table and skip when it is absent.
- The only environment variables still read are system locations: `LOCALAPPDATA`, `USERPROFILE`, `ProgramFiles`.

## Agent skills

The workflow skills are [pstack](https://github.com/cursor/plugins/tree/main/pstack), installed in `.claude/`. `.claude/docs/harness/claude-code.md` maps their Cursor names to Claude Code. Do not edit a file that `.claude/pstack.lock.json` lists: an edited file no longer gets updates.

### Issue tracker

Issues and specs live in this repo's GitHub Issues, operated with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` at the root plus `docs/adr/`. See `docs/agents/domain.md`.

## Before merging

Every branch that changes behavior passes these checks. Write the result of each one in the pull request, as check names and outcomes only.

1. **Full suite.** The branch contains the latest `main`, and the `test` and `package` jobs of CI concluded `success` for that exact commit. `skipped` is not a pass. The full suite runs only on GitHub Actions. Locally, agents and their subagents run only test files named in the command, at most 3.
2. **Real use.** Run the changed command as a user does, on real data that is only read. The `verify-readers` skill (`.claude/skills/verify-readers/`) does this for the query commands and says how to check the rest. Real data and captured output stay out of git and GitHub.
3. **Review.** A change that can overwrite or delete files or data (the archive, a download destination, a snapshot sweep, a backup), or that sends anything off this computer, is reviewed by an agent that did not write it. A reviewer from another vendor is preferred but never holds up the merge; say in the pull request when there was none. Review again only after fixing a serious finding.
4. **Privacy.** Read the diff for real names, CJK names and machine paths, which the blocklist hook misses.
5. **Comments.** Before the review, run `.claude/skills/no-comments/SKILL.md` on the lines this branch changes. A comment that records why a chat application or its database behaves as it does stays, or moves into a test first.

When all of them pass, the agent responsible for the repository squash-merges the pull request.

Ask the owner before you change documented behavior (output fields, exit codes, reason codes, defaults), delete or move data that is not in git, or send a message to anyone.

## Commit blocklist

Install the hook with `uv tool run pre-commit install`. Set `commit_blocklist` in the settings file (see Settings file) to the private UTF-8 blocklist path before committing; missing or unreadable configuration blocks the commit. To scan the entire committed tree, run `uv run python scripts/check_commit_blocklist.py --head`. Hits are reported as `<path>:<line>`; a path that itself matches is shown as `<file #N, name withheld>`, where N is its position in `git diff --cached --name-only` (or `git ls-tree -r --full-tree HEAD` with `--head`), so the output never contains a blocked string.

If a blocklist entry is a substring of a string that is public (for example the owner's GitHub handle), list that string under `commit_blocklist_public` in the settings file (see Settings file): each case-insensitive occurrence is masked in file content and paths before matching, so the entry still matches everywhere else.

Verify the executable with `uv tool run pre-commit --version` before installation. Blocklist lines beginning with `# ` are comments; a leading backslash escapes an entry (including one beginning with `# ` or a backslash). Other non-empty lines are literal entries.
