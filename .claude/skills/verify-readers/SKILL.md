---
name: verify-readers
description: "Prove that teams-reader, line-reader and wechat-reader still tell the truth: drive the commands on the real data of this computer and compare the output with the raw databases, or with another commit. Use before merging a change to `readers/`, after a chat application upgrade, or when a reader's output looks wrong."
---

# Verify the readers

The readers are short-lived commands, so there is no server to start. Run everything from the repository root after `uv sync`. `<v>` stands for `.claude/skills/verify-readers/scripts/verify_readers.py`.

## Doctor

```shell
uv run python <v> doctor
```

It prints `ready` or `NOT READY` for each channel. LINE and WeChat need their key: LINE must have been read once by `line-reader`, WeChat needs `wechat-cli init` (`docs/wechat-reader.md`). Name a channel that is not ready in your result. Do not report it as verified.

## Drive

Choose by what changed:

- **Any change to `readers/`.** `check` runs `recent`, `messages`, `conversations` and `search` as a user does, and compares them with an answer computed from the raw rows.

  ```shell
  uv run python <v> check
  ```

- **A change that must not alter the output** (refactoring, speed). Also run `compare`. It runs the base commit and the working tree on one frozen copy and compares the whole JSON.

  ```shell
  uv run python <v> compare --base origin/main
  ```

`--channel teams` limits a run to one channel, and `--days 60` reads further back. Teams takes about a minute for `check` and two for `compare`; the others take seconds. `--tree <folder>` tests the `readers` package in another folder, for example a copy that you broke on purpose.

[features/](features/README.md) lists what a user can do and how to verify each part. `check` does not cover downloads, the backup or the archive maintenance commands.

## Evidence

Each run writes a JSON report to `%TEMP%\verify-readers-evidence\` and prints its path. The report holds check names, counts and booleans, so you may quote it. Never print a message, name, id or path of the real data, also not while you look into a failure.

A run counts only when the last line says `ALL PASSED`. In a pull request, write the mode, the channels and that line.

## Cleanup

The script copies private data into `%TEMP%\verify-readers-*` and deletes it at the end, also after a failure. The check `private copies deleted` proves it. After a killed run, delete that folder yourself. The reports stay.

## When you change the script

Break a copy of `readers/` outside the repository in one place for each check that you touched, and run `check --tree` on it. A check that still passes proves nothing.
