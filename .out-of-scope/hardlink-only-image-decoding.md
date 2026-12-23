# Decoding images found only through hardlink.db

`wechat-reader download` does not hand an encrypted image to the configured decoder when `hardlink.db` is the only thing that leads to the file. Such an image is reported as `encrypted_unsupported`.

## Why this is out of scope

An encrypted image reaches the decoder through the file reference in its message row. The case needs a message row that leads to no local file while `hardlink.db` leads to an encrypted one, and it has not been seen: in a read-only count over 11,940 image messages on one computer (2023 to 2026), the row led to a local file for 11,938. The other two had no `hardlink.db` entry either.

`docs/real-world-context.md` says to handle problems that have happened, and to make an exception for those that could leak or damage data. This one does neither: the image is reported as unsupported, so nothing is lost silently.

Reconsider when a real message shows it: a decoder is configured, `download` returns `encrypted_unsupported`, and the message row leads to no local file.

## Prior requests

- #89: "wechat-reader download: an encrypted image found only through hardlink.db never reaches the decoder"
