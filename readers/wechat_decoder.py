"""Run the image decoder the user configured and check what it wrote.

The readers know nothing about how a file is protected: the decoder gets copies in a temp folder of this run, and
whatever it writes is untrusted until it passes the checks here. The contracts: docs/wechat-image-decoder.md (one
source file, one output path) and docs/line-image-decoder.md (a source folder, an output folder, standard input).
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from typing import IO

from readers.safe_copy import is_reparse_or_symlink
from readers.wechat_store import TEMP_PREFIX, PlaintextCleanupError

DECODER_TIMEOUT_SECONDS = 60
DECODER_OUTPUT_LIMIT_BYTES = 100 * 1024 * 1024
# How long to wait for killed processes to exit and for the temp folder to become deletable
CLEANUP_SECONDS = 5
_POLL_SECONDS = 0.05

REASON_NOT_STARTED = "decoder_not_started"
REASON_EXIT_NONZERO = "decoder_exit_nonzero"
REASON_TIMEOUT = "decoder_timeout"
REASON_OUTPUT_TOO_LARGE = "decoder_output_too_large"
REASON_NO_OUTPUT = "decoder_no_output"
REASON_OUTPUT_NOT_IMAGE = "decoder_output_not_image"
REASON_OUTPUT_TRUNCATED = "decoder_output_truncated"
REASON_MD5_MISMATCH = "decoder_md5_mismatch"


class DecodeFailure(Exception):
    """One decoder attempt failed; reason is a REASON_* code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def detect_image_suffix(header: bytes) -> str | None:
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp"
    return None


def _jpeg_complete(data: bytes) -> bool:
    """Walk the marker segments to an end-of-image marker that follows scan data; later bytes are allowed.

    Segments are skipped by their length, so the end marker of a thumbnail inside one of them does not count.
    """
    pos, scanned = 2, False
    while pos + 1 < len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
        elif marker == 0xD9:
            return scanned
        elif marker == 0x01 or 0xD0 <= marker <= 0xD7:  # markers without a length
            pos += 2
        else:
            length = int.from_bytes(data[pos + 2:pos + 4], "big")
            end = pos + 2 + length
            if length < 2 or end > len(data):
                return False
            pos = end
            if marker == 0xDA:  # entropy-coded data runs to the next real marker
                scanned = True
                while (pos := data.find(b"\xff", pos)) >= 0 and pos + 1 < len(data):
                    if data[pos + 1] != 0x00 and not 0xD0 <= data[pos + 1] <= 0xD7:
                        break
                    pos += 2
                if pos < 0:
                    return False
    return False


def _png_complete(data: bytes) -> bool:
    pos = 8
    while pos + 12 <= len(data):
        end = pos + 12 + int.from_bytes(data[pos:pos + 4], "big")
        if end > len(data):
            return False
        if data[pos + 4:pos + 8] == b"IEND":
            return True
        pos = end
    return False


def _complete(data: bytes, ext: str) -> bool:
    if ext == ".jpg":
        return _jpeg_complete(data)
    if ext == ".png":
        return _png_complete(data)
    if ext == ".gif":
        return data.endswith(b";")
    return len(data) >= 8 + int.from_bytes(data[4:8], "little")  # WEBP: the length the RIFF header declares


def _entries(folder: str) -> Iterator[tuple[str, os.stat_result]]:
    """Everything below folder, without following links or junctions."""
    try:
        with os.scandir(folder) as found:
            paths = [entry.path for entry in found]
    except OSError:
        return
    for path in paths:
        try:
            # Not DirEntry.stat(): on Windows its size lags behind for a file that is still being written
            st = os.lstat(path)
        except OSError:
            continue
        yield path, st
        if stat.S_ISDIR(st.st_mode) and not is_reparse_or_symlink(st):
            yield from _entries(path)


def _bytes_in(folder: str, copied: dict[str, int]) -> int:
    """Bytes the decoder has added to its directory: a source copy (path: size) counts only for what it grew."""
    total = 0
    for path, st in _entries(folder):
        if stat.S_ISREG(st.st_mode):
            total += max(0, st.st_size - copied.get(path, 0))
    return total


@contextlib.contextmanager
def attempt_folder(prefix: str = f"{TEMP_PREFIX}decode-") -> Iterator[str]:
    """A temp folder for one decoder attempt, deleted in every case because it holds plaintext."""
    folder = tempfile.mkdtemp(prefix=prefix)
    try:
        yield folder
    finally:
        _delete(folder)


def _delete(folder: str) -> None:
    deadline = time.monotonic() + CLEANUP_SECONDS
    while True:
        shutil.rmtree(folder, ignore_errors=True)
        if not os.path.lexists(folder):
            return
        if time.monotonic() >= deadline:
            raise PlaintextCleanupError(folder)
        for path, st in _entries(folder):
            if not is_reparse_or_symlink(st):
                with contextlib.suppress(OSError):
                    os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IWRITE)
        time.sleep(_POLL_SECONDS)


if sys.platform == "win32":
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x00000004
    _KILL_ON_JOB_CLOSE = 0x00002000
    _PROCESS_ID_LIST = 3
    _EXTENDED_LIMIT = 9
    _SYNCHRONIZE = 0x00100000

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _ProcessIds(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * 1024),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
    ]
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]

    def _create_job() -> int:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(job, _EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            _kernel32.CloseHandle(job)
            raise ctypes.WinError(error)
        return job

    def _end_job(job: int) -> None:
        """Kill every process in the job and wait until they have exited, so their files can be deleted."""
        # The job counts a killed process as gone before it has exited, so wait on the processes themselves
        ids = _ProcessIds()
        _kernel32.QueryInformationJobObject(job, _PROCESS_ID_LIST, ctypes.byref(ids), ctypes.sizeof(ids), None)
        listed = ids.ProcessIdList[:ids.NumberOfProcessIdsInList]
        handles = [handle for pid in listed if (handle := _kernel32.OpenProcess(_SYNCHRONIZE, False, pid))]
        _kernel32.TerminateJobObject(job, 1)
        deadline = time.monotonic() + CLEANUP_SECONDS
        for handle in handles:
            _kernel32.WaitForSingleObject(handle, max(0, int((deadline - time.monotonic()) * 1000)))
            _kernel32.CloseHandle(handle)
        _kernel32.CloseHandle(job)


def _feed(pipe: IO[bytes], data: bytes) -> None:
    """Write data to the decoder's standard input and close it; a decoder that does not take it all is not an error."""
    with contextlib.suppress(OSError, ValueError):
        pipe.write(data)
    with contextlib.suppress(OSError, ValueError):
        pipe.close()


@contextlib.contextmanager
def _process(args: list[str], cwd: str, stdin_data: bytes | None) -> Iterator[subprocess.Popen]:
    """Start args without a shell and leave no process of it running on exit.

    On Windows the process starts suspended and joins a kill-on-close Job Object before it runs, so no child of it
    can escape. stdin_data is written from a thread, so a decoder that never reads it cannot block the run.
    """
    process = job = feeder = None
    try:
        try:
            options = {"stdin": subprocess.DEVNULL if stdin_data is None else subprocess.PIPE,
                       "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                       "cwd": cwd, "shell": False}
            if sys.platform == "win32":
                job = _create_job()
                process = subprocess.Popen(args, creationflags=_CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                                           **options)
                handle = int(process._handle)
                if not _kernel32.AssignProcessToJobObject(job, handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                if _ntdll.NtResumeProcess(handle):
                    raise OSError("the decoder process could not be resumed")
            else:
                process = subprocess.Popen(args, **options)
        except (OSError, ValueError):
            raise DecodeFailure(REASON_NOT_STARTED) from None
        if stdin_data is not None:
            feeder = threading.Thread(target=_feed, args=(process.stdin, stdin_data), daemon=True)
            feeder.start()
        yield process
    finally:
        if job is not None:
            _end_job(job)
        if process is not None:
            process.kill()
            process.wait()
            if feeder is not None:
                feeder.join(CLEANUP_SECONDS)  # with the processes gone, a blocked write has failed
            elif process.stdin is not None:
                process.stdin.close()


def _run(
    command: list[str], operands: list[str], folder: str, copied: dict[str, int], stdin_data: bytes | None = None
) -> None:
    """Run the decoder under the time and size limits, which hold while it runs."""
    # Windows runs a batch file through cmd.exe, which would interpret the arguments (trailing dots and spaces are ignored)
    if command[0].rstrip(" .").lower().endswith((".bat", ".cmd")):
        raise DecodeFailure(REASON_NOT_STARTED)

    def check_size() -> None:
        if _bytes_in(folder, copied) > DECODER_OUTPUT_LIMIT_BYTES:
            raise DecodeFailure(REASON_OUTPUT_TOO_LARGE)

    deadline = time.monotonic() + DECODER_TIMEOUT_SECONDS
    with _process([*command, *operands], folder, stdin_data) as process:
        while True:
            exit_code = process.poll()
            if time.monotonic() > deadline:
                raise DecodeFailure(REASON_TIMEOUT)
            check_size()
            if exit_code is not None:
                break
            time.sleep(_POLL_SECONDS)
    if exit_code:
        raise DecodeFailure(REASON_EXIT_NONZERO)
    check_size()  # again, now that nothing is writing any more


def _read_image(path: str) -> tuple[bytes, str]:
    """The bytes and suffix of one complete image the decoder wrote; raises DecodeFailure for anything else."""
    try:
        st = os.lstat(path)
        if is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
            raise DecodeFailure(REASON_NO_OUTPUT)
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        raise DecodeFailure(REASON_NO_OUTPUT) from None
    if not data:
        raise DecodeFailure(REASON_NO_OUTPUT)
    ext = detect_image_suffix(data[:12])
    if ext is None:
        raise DecodeFailure(REASON_OUTPUT_NOT_IMAGE)
    if not _complete(data, ext):
        raise DecodeFailure(REASON_OUTPUT_TRUNCATED)
    return data, ext


def decode(command: list[str], source: str, folder: str, known_md5s: set[str]) -> tuple[str, str, str]:
    """Let the decoder turn source (a copy inside folder) into an image, and check the result.

    Returns (output path, image suffix, SHA-256 of the output); raises DecodeFailure.
    """
    output = os.path.join(folder, "decoded")
    _run(command, [source, output], folder, {source: os.path.getsize(source)})
    data, ext = _read_image(output)
    if known_md5s and hashlib.md5(data).hexdigest() not in known_md5s:
        raise DecodeFailure(REASON_MD5_MISMATCH)
    return output, ext, hashlib.sha256(data).hexdigest()


def decode_folder(
    command: list[str],
    source_dir: str,
    folder: str,
    copied: dict[str, int],
    stdin_data: bytes,
    names: tuple[str, ...],
) -> tuple[str, str, bytes, str]:
    """Let the decoder pick an image out of source_dir (copies inside folder, path: size) and check what it wrote.

    The output folder must end up with exactly one file, named as one of names. Returns (that name, output path, the
    image, image suffix); raises DecodeFailure.
    """
    output = os.path.join(folder, "output")
    os.mkdir(output)
    _run(command, [source_dir, output], folder, copied, stdin_data)
    try:
        # A link in place of the folder would let a file from elsewhere pass as the output
        if is_reparse_or_symlink(os.lstat(output)):
            raise DecodeFailure(REASON_NO_OUTPUT)
        written = os.listdir(output)
    except OSError:
        raise DecodeFailure(REASON_NO_OUTPUT) from None
    if len(written) != 1 or written[0] not in names:
        raise DecodeFailure(REASON_NO_OUTPUT)
    path = os.path.join(output, written[0])
    data, ext = _read_image(path)
    return written[0], path, data, ext
