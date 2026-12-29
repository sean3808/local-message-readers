# Back up and maintain the archive

A user backs up the archive and the raw chat data, or imports an official Teams export.

## Sub-features

- `python -m readers.backup --dest <folder>` writes one encrypted file.
- `teams-reader import-export <file>` adds history.

## How to get to it (user POV)

- By hand, or through the scheduled weekly backup (`docs/teams-archive-backup.md`).

## Driving it with pytest

Preconditions: none. These commands can write to the real archive or the backup destination, so verify them on synthetic data.

- **Backup.** `uv run pytest -q tests/test_backup.py tests/test_backup_orchestration.py tests/test_backup_wechat.py`.
- **Import.** `uv run pytest -q tests/test_teams_export.py tests/test_teams_export_stream.py`.

## Gotchas

- A real backup run is the owner's decision. `backup.stale` in the output of `teams-reader` shows whether the last scheduled one is too old.
