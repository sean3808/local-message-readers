# Coding Standards

Rules that a review checks diffs against. Every rule comes from a defect or decision in this repo and cites its source.
Real-world use: `docs/real-world-context.md` (who uses this work, how much data, what is unsupported, which errors matter). Judge Speculative Generality against it: code built for a need the real use does not have is a finding.
Mechanical rules live in `ruff.toml` and `.pre-commit-config.yaml`; they are not repeated here.

## A. Failures and recorded status

**A1. A cache record that fails to parse is appended to `failures`; it is never skipped silently (`continue`, `except ...: pass`, returning a default). Every caller of the Teams loaders passes `failed_keys` as well as `failures` and acts on it. Code that returns cache content to a caller also excludes every conversation whose key failed, because the loader keeps the newest readable record per key and an older version would otherwise stand in.**
A bare skip makes a partial read look complete, and the older version reads as if it were current.
Source: `readers/teams/snapshot.py` > `_load_latest_store_records` (`failures`, `failed_keys`, `UNKNOWN_KEY`) and `read_cache_messages` (tainted conversations dropped); 3b6dc83 (a caller that passed only `failures` left the status at `ok`)

**A2. Status that a later run trusts (the refresh throttle token) is written pessimistically: drop it before the work starts and set it only after the work finished cleanly (success and no `failures`). A path that skips the work (throttle, `--no-refresh`) never sets it, and a caller that needs fresh data passes `--refresh`.**
Otherwise an exception mid-refresh, or a throttled skip, leaves a token that makes the next run skip a refresh it needs.
Source: 6b39eb0 and c049878 (fixes for review-found defects), 2839c09 (now `readers/refresh.py` > `_execute_refresh`: `clear_clean_refresh` before the ingest, `set_clean_refresh` after a clean one), 1de97e0 (`recent` always passes `--refresh`)

**A3. A function that cleans up in `finally` uses one `failures` list from start to end, also for an early failed `return`, and a path that prints only `error` includes that list.**
A new list on an early return (`failures=[err]`) loses what `finally` adds, such as a copy of chat data that could not be deleted.
Source: 8dd5f0b (`readers/teams/snapshot.py` > `ingest_cache`)

**A4. The time that says how recent the data is (`current_up_to`, `last_synced_at`) is taken before the source is copied.**
A message that arrives during the refresh is not in the copy. A time taken afterward claims that it was read.
Source: 3b6dc83 (`read_at` in `ingest_cache` and in `readers/line/sync.py` > `ingest_line`)

**A5. The list of sources to read comes from the disk, not from a list that an upstream tool or a stored file gives. Each source on disk that cannot be read is a `failures` entry.**
An upstream list leaves out what it does not know. When WeChat started a new message database, the queries returned none of its messages and no failure.
Source: #15 (`download`), #109 (`readers/wechat_store.py` > `open_message_shards`)

## B. Output contract

**B1. Reader stdout is a JSON contract; a new diagnostic goes to stderr only. Where code consumes a child process's output, a newly added stderr line is filtered out by a constant shared with the code that emits it, and the existing choice of which stream becomes the error detail is left unchanged.**
Reordering that choice to hide one new line changed the error detail of unrelated failures; the reorder was made and reverted on the branch.
Source: 7017c27, PR #17 (`readers/backup.py` > `run_refresh`, `REPO_SETTINGS_WARNING_PREFIX` in `readers/settings.py`)

## C. Tests

**C1. A test that calls an entry point in process (`main([...])`) isolates every default that resolves to real data before the call: the settings file (handled by the autouse fixture in `tests/conftest.py`), and also the archive path, the Teams profile folder, the WeChat data read through `readers.wechat`, and the refresh child process started by `readers.backup`. Each is passed as an argument or patched.**
With no settings file the defaults still point at the real archive and real chat data; settings isolation alone does not cover them.
Source: 7017c27, PR #17 (`tests/test_settings.py` > the repository-settings warning test over all entry points; review round that added the WeChat and refresh-child isolation)

**C2. A test whose name or docstring claims a state (edited, deleted, quoted, skipped) asserts that its fixture actually reached that state, not only the final outcome.**
A fixture set `skypeeditedid` while the normalizer reads `properties.edittime`, so the "edited" case never ran; the test still passed on its outcome assertion.
Source: 7017c27, PR #17 (`tests/test_teams_placeholder_cleanup.py` > `test_ingest_cache_edited_deleted_or_quoted_confirmed_copy_never_ingests_minus_one`, the assertion that the fixture reaches the edited and deleted states)

**C3. A smoke test on real data gives the reader a temp folder of its own and looks for leftovers only there.**
The shared `%TEMP%` also holds the folders of other readers that run at the same time, so the check failed although nothing was wrong.
Source: 3b6dc83 (`run` in `tests/test_wechat_smoke.py`, `run_cli` in `tests/test_teams_smoke.py`)

## D. Changelog

**D1. After you merge a released `main` into a branch, check that the branch's lines are still under `## [Unreleased]`.**
Git puts them into the section of the released version without a conflict.
Source: f1edbc4 (PR #93)

## Maintenance

- Add a rule only from an observed defect in this repo, and cite its source.
- When a linter, type checker, or test can enforce a rule, move it there and delete it here.
- Delete a rule once the code it governs is gone or the decision behind it is reversed.
