# Reader verification map

What a user can do with the readers, and how to prove that it works. Read the matching file before you verify a change.

- [Read messages](read-messages.md): `conversations`, `messages`, `search`, `recent` of all three readers.
- [Download files](download-files.md): `download` of all three readers.
- [Back up and maintain the archive](archive.md): the backup, `import-export` and the one-time repairs.

## Rules for every recipe

- Never pass the real archive as `--archive-path` to a command that refreshes or writes.
- Give the reader a settings file of your own with `--settings`, so that the owner's settings are not used.
- Report counts, exit codes and reason codes only.
