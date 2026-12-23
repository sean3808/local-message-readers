# WeChat image decoder contract

`wechat-reader download` can hand an encrypted image to a program that you provide. This project ships no decoder. This page is what a decoder has to do to work with the reader, and what the reader does with its output.

## Configuration

```toml
wechat_image_decoder = ["D:/example/tools/example-image-decoder.exe", "--example-option"]
```

The value is a list of strings in the settings file (`settings.example.toml`): the program, then its fixed arguments. Unset or empty means no decoder. Batch files (`.bat`, `.cmd`) are refused, because Windows would run them through a shell. To run a script, name its interpreter as the program and the script as an argument.

## How the decoder is called

```
<program> <fixed arguments...> <source file> <output path>
```

- `<source file>` is a copy of the image file, under its original name, in a temporary folder. Treat it as read-only input.
- `<output path>` does not exist yet. Write the image there, as one regular file. Its name has no extension; the reader picks one from the content.
- Optional, for a decoder that converts the image to an accepted format: also write the decoded image as it was before the conversion to `<output path>.original` (the output path with `.original` appended), as one regular file. See [Images that had to be converted](#images-that-had-to-be-converted).
- The working directory is the temporary folder of this attempt. It is deleted afterwards, so put any scratch file there.
- No shell is involved. Standard input, output and error are not connected: report failure through the exit code.
- The environment is that of `wechat-reader`.
- One call handles one file. A message can lead to several calls, one per size tried.

## Exit codes and limits

- Exit `0` after the output is completely written. Any other exit code means failure, and the output is ignored.
- Time limit: 60 seconds.
- Size limit: 100 MiB for everything the decoder puts in its temporary folder, output, `.original` file and scratch files together (the source copy does not count). The limit applies while the decoder runs.
- Processes the decoder starts are killed when it exits or is stopped (on Windows).

## Accepted output

| Format | Complete when |
| --- | --- |
| JPEG | the end-of-image marker follows the scan data (later bytes are allowed) |
| PNG | the chunks reach a whole `IEND` chunk |
| GIF | the file ends with the trailer byte |
| WEBP | the file is at least as long as its RIFF header says |

The reader trusts nothing else about the output. It checks that the output is a regular file (not a link or a folder), is not empty, has the signature of one of these formats, is complete, and, when the MD5 of this particular file is known from the message and WeChat's own index, that the output or else the `.original` file has that MD5. Only then is the output copied to `--to`, named after the source file with the matching extension, without overwriting anything.

## Images that had to be converted

The known MD5 is that of the image before any conversion, so a converted output cannot have it. The reader then takes the MD5 of `<output path>.original`. It uses that file only if it is a regular file (not a link or a folder) and not empty; it does not have to be in an accepted format, and it is never copied to `--to`. When neither file has the MD5, the result is `decoder_md5_mismatch`. The output itself must still pass every other check above. When no MD5 is known, or the output already has it, the `.original` file is not needed.

A matching `.original` file shows that the decoder decoded the right file with the right key. That the output shows the same picture as the `.original` file rests on the decoder: the reader cannot check it.

## Result

The reader tries the full-size image, then the medium one, then the thumbnail, whichever of them are on this computer. A file that already is a plain image is copied without the decoder. Each image item with a file has `image_size`: `full`, `medium` or `thumbnail`; a thumbnail found through the message itself has `kind: "thumbnail"`.

- Success: `status: "resolved"`. When a larger size failed first, the item also has `decoder_failures: [{"image_size", "reason"}]`.
- Every size failed: `status: "decoder_failed"`, with the `reason` and `image_size` of the largest size tried and all attempts in `decoder_failures`. Nothing is written to `--to`.
- No decoder configured and no plain file: `status: "encrypted_unsupported"`, `reason: "encrypted_or_unrecognized_image"`, with the largest `image_size` found.

A file of a larger size that is there but cannot be read, or is a link, is skipped and named in the result's `failures`.

| Reason | Meaning |
| --- | --- |
| `decoder_not_started` | the program is missing or cannot be run, or is a batch file |
| `decoder_exit_nonzero` | it exited with a code other than `0` |
| `decoder_timeout` | it ran longer than the time limit |
| `decoder_output_too_large` | it wrote more than the size limit |
| `decoder_no_output` | the output is missing, empty or not a regular file |
| `decoder_output_not_image` | the output has none of the accepted signatures |
| `decoder_output_truncated` | the image is not complete |
| `decoder_md5_mismatch` | neither the output nor the `.original` file has the known MD5 of the image the message refers to |

If a temporary folder cannot be deleted, the command fails with exit code `3` and names the folder, so you can delete it: it may hold decoded content.
