# LINE image decoder contract

`line-reader download` can hand an image that LINE Desktop has cached to a program that you provide. This project ships no decoder. This page is what a decoder has to do to work with the reader, and what the reader does with its output.

## Configuration

```toml
line_image_decoder = ["D:/example/tools/example-line-decoder.exe", "--example-option"]
```

The value is a list of strings in the settings file (`settings.example.toml`): the program, then its fixed arguments. Unset or empty means no decoder. Batch files (`.bat`, `.cmd`) are refused, because Windows would run them through a shell. To run a script, name its interpreter as the program and the script as an argument.

## What the decoder is responsible for

The reader cannot tell which message an image belongs to: **the decoder alone is responsible for that**. It must write nothing unless it has verified that the output is the media of the message described on standard input, proven against that message's own data. A matching size or file name is not proof. This applies to a `thumbnail` as much as to a `full` image. A wrong image attributed to a message is worse than no image, so when in doubt, write nothing.

The message data on standard input can hold secrets. The decoder must never write it to a file and never print it.

## When the decoder is called

`download` calls it for an image or video message whose data names a thumbnail, once per message. A copy of an image that you saved in LINE Desktop, and that `download` accepts, is used first; the decoder is then not called.

## How the decoder is called

```
<program> <fixed arguments...> <source folder> <output folder>
```

- `<source folder>` is a copy of the media folder of the message, in a temporary folder, with the relative names kept. It holds other messages' media too. Treat it as read-only input. Links and files that cannot be read are left out.
- `<output folder>` is empty.
- Standard input is one JSON object, then closed:

  ```json
  {"content_info": "<JSON string or null>", "content_metadata": "<JSON string or null>", "thumbnail_file": "<path>"}
  ```

  `content_info` and `content_metadata` are the message's own data as LINE Desktop stores it, with every local path removed. `thumbnail_file` is the path of the message's thumbnail relative to `<source folder>`, with `/` separators; the file may be missing.
- The working directory is the temporary folder of this call. It is deleted afterwards, so put any scratch file there.
- No shell is involved. Standard output and error are not connected: report failure through the exit code.
- The environment is that of `line-reader`.

## Output

Write exactly one regular file in `<output folder>`:

| Name | Meaning |
| --- | --- |
| `full` | the image in the size it was sent |
| `thumbnail` | a smaller preview of the image or video |

A video can only give `thumbnail`. Anything else in the folder (nothing, another name, both, a link or a folder, an empty file) is a failure.

## Exit codes and limits

- Exit `0` after the output is completely written. Any other exit code means failure, and the output is ignored.
- Time limit: 60 seconds.
- Size limit: 100 MiB for everything the decoder adds to its temporary folder, output and scratch files together (the source copy does not count). The limit applies while the decoder runs.
- The media folder itself is limited to 1 GiB; above that nothing is copied and the decoder is not called.
- Processes the decoder starts are killed when it exits or is stopped (on Windows).

## Accepted output

The output must be a complete JPEG, PNG, GIF or WEBP image, checked as for the WeChat decoder (see `docs/wechat-image-decoder.md > Accepted output`). There is no MD5 check. A `full` image must also have the size of the original as LINE recorded it. Only then is it copied to `--to`, named after the message id and `full` or `thumbnail`, without overwriting anything.

## Result

- Success: `status: "resolved"` with `image_size` `full` (`kind: "image"`) or `thumbnail` (`kind: "thumbnail"`).
- Decoder failure: `status: "decoder_failed"` with a `reason`, `kind: "image"` (`thumbnail` for a video), no `image_size`.
- A `full` image of the wrong or an unknown original size: `status: "not_found"`, `reason: "size_differs_from_original"` or `"original_size_unknown"`.
- Media folder above the limit: `status: "unsupported"`, `reason: "media_folder_too_large"`.

Nothing is written to `--to` on any failure.

| Reason | Meaning |
| --- | --- |
| `decoder_not_started` | the program is missing or cannot be run, or is a batch file |
| `decoder_exit_nonzero` | it exited with a code other than `0` |
| `decoder_timeout` | it ran longer than the time limit |
| `decoder_output_too_large` | it wrote more than the size limit |
| `decoder_no_output` | the output folder does not hold exactly one accepted, non-empty regular file |
| `decoder_output_not_image` | the output has none of the accepted signatures |
| `decoder_output_truncated` | the image is not complete |

If a temporary folder cannot be deleted, the command fails with exit code `3` and names the folder, so you can delete it: it may hold copies of cached media and decoded content.
