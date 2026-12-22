"""Channel-agnostic cache refresh, throttle, and outcome formatting."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from readers.archive import Archive
from readers.settings import get_setting
from readers.snapshot_dir import sweep_leftovers

DEFAULT_REFRESH_MIN_INTERVAL_SECONDS = 120


@dataclass
class RefreshOutcome:
    """Standard result returned by a channel's refresh callable.

    `failures` holds every problem; `stale_conversations` holds the ids of the conversations that lost
    something to one of them (skipped, or a message in them could not be read). Only the latter makes a
    successful refresh partial.
    """

    success: bool
    failures: list[str] = field(default_factory=list)
    error: str | None = None
    stale_conversations: set[str] = field(default_factory=set)


def _default_now() -> datetime:
    return datetime.now(UTC)


def profile_key(profile_dir: Path) -> str:
    """Return a normalized string key for a local profile directory."""
    return os.path.normcase(str(profile_dir.resolve()))


def add_refresh_flags(
    parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    """Register --no-refresh and --refresh on an argparse parser."""
    default: Any = argparse.SUPPRESS if suppress_defaults else False
    parser.add_argument(
        "--no-refresh",
        action="store_true",
        default=default,
        help="Skip the cache refresh and query the existing archive directly",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        default=default,
        help="Force a cache refresh even if the last refresh was recent",
    )


def validate_refresh_flags(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
) -> None:
    """Reject --refresh and --no-refresh when passed together."""
    if getattr(args, "refresh", False) and getattr(args, "no_refresh", False):
        parser.error("--refresh and --no-refresh cannot be used together")


def _throttle_reason(
    archive: Archive,
    channel: str,
    key: str,
    now: Callable[[], datetime],
) -> str | None:
    """Return a skip reason when the last clean refresh of this channel/profile is within the interval, else None."""
    interval = get_setting("refresh_min_interval_seconds")
    if interval is None:
        interval = DEFAULT_REFRESH_MIN_INTERVAL_SECONDS
    if interval <= 0:
        return None
    token = archive.get_clean_refresh(channel)
    if token is None or token[1] != key:
        return None
    elapsed = now().timestamp() - token[0]
    if 0 <= elapsed < interval:
        return f"Last clean refresh was {int(elapsed)}s ago (within {interval}s interval)"
    return None


def _execute_refresh(
    archive: Archive,
    channel: str,
    key: str,
    refresh_fn: Callable[[], RefreshOutcome],
    now: Callable[[], datetime],
) -> tuple[str, RefreshOutcome]:
    """Run one cache refresh and own all throttle bookkeeping. Returns (status, outcome).

    The throttle token is dropped when the refresh starts and, unless the refresh finished cleanly
    (success and no per-item failures), dropped again when it ends. A refresh that raises, is killed,
    reports failures, or fails after a concurrent clean refresh therefore never leaves a token behind.
    """
    archive.clear_clean_refresh(channel)
    clean = False
    try:
        outcome = refresh_fn()
        if not outcome.success:
            return "failed", outcome
        if outcome.stale_conversations:
            return "partial", outcome
        if not outcome.failures:
            archive.set_clean_refresh(channel, now().timestamp(), key)
            clean = True
        return "ok", outcome
    finally:
        if not clean:
            archive.clear_clean_refresh(channel)


def run_refresh(
    *,
    channel: str,
    profile_key: str,
    archive: Archive,
    refresh_fn: Callable[[], RefreshOutcome],
    force_refresh: bool = False,
    no_refresh: bool = False,
    now: Callable[[], datetime] = _default_now,
    channel_label: str | None = None,
    snapshot_prefix: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Maybe refresh a channel's cache into the archive, returning (refresh_outcome, failures).

    Respects --no-refresh, --refresh, and the refresh_min_interval_seconds throttle. A refresh that runs
    first sweeps the snapshot directories earlier runs left under `snapshot_prefix`.
    """
    if force_refresh and no_refresh:
        raise ValueError("--refresh and --no-refresh cannot be used together")

    refresh_reason: str | None = None
    outcome = RefreshOutcome(success=True)
    leftovers: dict[str, Any] | None = None

    if no_refresh:
        refresh_status = "skipped"
        refresh_reason = "Refresh skipped because --no-refresh was specified"
    elif not force_refresh and (throttle_reason := _throttle_reason(archive, channel, profile_key, now)) is not None:
        refresh_status = "skipped"
        refresh_reason = throttle_reason
    else:
        if snapshot_prefix is not None:
            leftovers = sweep_leftovers(snapshot_prefix).as_json()
        refresh_status, outcome = _execute_refresh(archive, channel, profile_key, refresh_fn, now)

    current_up_to = archive.get_data_current_up_to(channel)
    refresh_outcome: dict[str, Any] = {
        "status": refresh_status,
        "current_up_to": current_up_to,
    }
    if refresh_reason:
        refresh_outcome["reason"] = refresh_reason
    if current_up_to is None:
        label = channel_label or channel
        refresh_outcome["current_up_to_reason"] = (
            f"The {label} cache has never been synced successfully; data currency is unknown"
        )
    if refresh_status == "failed":
        refresh_outcome["error"] = outcome.error or next(iter(outcome.failures), "Cache refresh failed")
    if refresh_status == "partial":
        refresh_outcome["stale_conversations"] = archive.describe_stale_conversations(
            channel, outcome.stale_conversations
        )
    if leftovers:
        refresh_outcome["leftover_snapshots"] = leftovers

    return refresh_outcome, list(outcome.failures)
