# Download files

A user saves the file, image or video of one message into a folder.

## Sub-features

- Teams downloads attachments through Microsoft Graph and needs a sign-in.
- LINE and WeChat copy what is on this computer. Encrypted images need a decoder that the user provides.
- An existing file is never overwritten. The new one gets a suffix such as ` (1)`.

## How to get to it (user POV)

- `<reader> download <message-id> --to <folder>`, with `--conversation` for LINE and WeChat, and `--time` for WeChat.

## Driving it with the smoke tests

Preconditions: `[smoke]` is filled in in the settings file (`settings.example.toml`).

- **LINE.** `uv run pytest -q tests/test_line_smoke.py` compares downloads with the saved files by hash.
- **WeChat.** `uv run pytest -q tests/test_wechat_smoke.py` does the same for the cached media.
- **Teams.** No automatic check on real data, because it uses the network and the user's sign-in. Download one attachment into a temporary folder by hand, twice. The second copy gets the suffix, and both have the same hash.

## Gotchas

- `skipped` in the pytest summary means that the settings are missing. It is not a pass.
- Delete the downloaded files afterward.
