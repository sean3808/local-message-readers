"""Failure reporting for smoke tests that read private data."""

import functools
import contextlib
import json
import logging
import os
import sys
import warnings

import pytest


@contextlib.contextmanager
def silence_private_output():
    """Discard output produced by in-process readers, including logs and warnings."""
    previous = logging.root.manager.disable
    try:
        logging.disable(sys.maxsize)
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                yield
    finally:
        logging.disable(previous)


def check(ok, what):
    """Fail with a description containing no private data."""
    if not ok:
        frame = sys._getframe(1)
        while frame and frame.f_code.co_filename == __file__:
            frame = frame.f_back
        filename = frame.f_code.co_filename if frame else None
        lines = []
        while frame:
            if frame.f_code.co_filename == filename:
                lines.append(frame.f_lineno)
            frame = frame.f_back
        locations = ", ".join(str(line) for line in reversed(lines))
        pytest.fail(f"{what} (lines {locations})", pytrace=False)


def counts_only(function):
    """Keep fixture injection and report unexpected exceptions by class and local line."""
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (Exception, SystemExit) as exc:  # noqa: BLE001
            tb = exc.__traceback__
            line = function.__code__.co_firstlineno
            while tb is not None:
                if tb.tb_frame.f_code.co_filename == function.__code__.co_filename:
                    line = tb.tb_lineno
                tb = tb.tb_next
            summary = f"unexpected {type(exc).__name__} at line {line}"
        pytest.fail(summary, pytrace=False)

    return wrapper


def parse_output(command, exit_code, stdout):
    """Return the JSON object or report only the command and exit code."""
    try:
        result = json.loads(stdout)
    except ValueError:
        result = None
    check(isinstance(result, dict), f"{command}: exit {exit_code}, stdout is not a JSON object")
    return result
