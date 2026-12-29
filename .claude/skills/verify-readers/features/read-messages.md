# Read messages

A user lists conversations, reads one, searches all of them, or reads everything since a point in time. The result is JSON on stdout.

## Sub-features

- `conversations`, `messages`, `search`, `recent` for Teams, LINE and WeChat.
- Refresh (Teams, LINE): new, edited and deleted messages reach the archive before the answer.
- Partial refresh: a conversation that could not be read is named in `refresh.stale_conversations`.

## How to get to it (user POV)

- `teams-reader`, `line-reader` or `wechat-reader`, then the subcommand. `--help` lists the parameters.
- Through the `message-reader` skill, which runs the same commands.

## Driving it with verify_readers.py

Preconditions: `doctor` prints `ready` for the channel.

- **All four commands on real data.** Run `check`. Every line starts with `PASS`.
- **Same output as before.** Run `compare --base <commit>`. `different=0` on every line.
- **Damaged records and partial refreshes.** Real data rarely has them. Run `uv run pytest -q tests/test_partial_refresh.py tests/test_teams_resilience.py`.

## Gotchas

- WeChat is read live. `check` ignores messages that arrive during the run, and `compare` uses only commands that take `--end`.
- `check` skips the texts of messages with markup, quotes or attachments, and of WeChat groups. The number compared is in the output. A change to text conversion needs `compare` and the fixture tests.
- A new archive holds only what the application still caches. Older history comes from the real archive and is not covered here.
