"""LINE database refresh and throttle integration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from readers.archive import Archive, sync_time_now
from readers.line.db import TEMP_PREFIX, open_line_snapshot, resolve_line_db_path
from readers.line.extract import LineSnapshotData, build_quote, read_line_data
from readers.line.keycache import get_line_key_cache_path
from readers.refresh import RefreshOutcome, profile_key, run_refresh

CHANNEL = "line"
CHANNEL_LABEL = "LINE"


def _now() -> datetime:
    return datetime.now(UTC)


class LineRefreshError(RuntimeError):
    def __init__(self, refresh: dict[str, Any], failures: list[str]):
        super().__init__(refresh["error"])
        self.refresh = refresh
        self.failures = failures


def _quote_from_archive(archive: Archive, snapshot: LineSnapshotData) -> None:
    """Fill quotes whose original the snapshot could not supply from the Archive, which keeps what LINE dropped.

    An original that is in the snapshot but could not be read, and is not archived either, is a failure:
    its quote would otherwise look like one whose original no longer exists.
    """
    for missing in snapshot.missing_originals:
        message = missing.message
        conversation_id = message["conversation_id"]
        original = next(
            (
                m
                for m in archive.find_messages_by_id(CHANNEL, missing.original_id)
                if m["conversation_id"] == conversation_id
            ),
            None,
        )
        if original is not None:
            message["quoted"] = build_quote(original, missing.own_id)
        elif missing.read_failed:
            snapshot.failures.append(
                f"LINE message {message['id']} in conversation {conversation_id} quotes message "
                f"{missing.original_id}, which could not be read; its quoted original is reported as null"
            )


def ingest_line(archive: Archive, db_path: Path, cleanup_failures: list[str]) -> RefreshOutcome:
    """Read conversations and messages from a LINE database snapshot and merge them into the archive.

    A snapshot that cannot be deleted is added to `cleanup_failures`, so the caller has it even when this raises.
    """
    cache_path = get_line_key_cache_path(archive.db_path)
    read_at = sync_time_now()
    with open_line_snapshot(db_path, cache_path=cache_path, failures=cleanup_failures) as conn:
        snapshot = read_line_data(conn)
    _quote_from_archive(archive, snapshot)
    archive.ingest_conversations(CHANNEL, snapshot.conversations, source="local")
    archive.ingest_messages(CHANNEL, snapshot.messages, source="local")
    archive.replace_channel_folders(CHANNEL, snapshot.folders, error=snapshot.folder_error)
    read = {c["id"] for c in snapshot.conversations} | {m["conversation_id"] for m in snapshot.messages}
    archive.record_cache_read(CHANNEL, read, snapshot.stale_conversations, read_at)
    return RefreshOutcome(
        success=True,
        failures=snapshot.failures,
        stale_conversations=snapshot.stale_conversations,
    )


def refresh_line(
    archive: Archive,
    *,
    db_path: str | Path | None = None,
    force_refresh: bool = False,
    no_refresh: bool = False,
    now: Callable[[], datetime] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Refresh the LINE archive and report freshness and failures."""
    resolved_db_path = None
    initial_error: str | None = None
    source_failed = False
    key = ""
    if not no_refresh:
        try:
            resolved_db_path = resolve_line_db_path(db_path)
            key = profile_key(resolved_db_path)
        except (OSError, RuntimeError) as exc:
            initial_error = str(exc)
            source_failed = True
    clock = _now if now is None else now
    cleanup_failures: list[str] = []

    def _do_refresh() -> RefreshOutcome:
        nonlocal source_failed
        if initial_error is not None:
            return RefreshOutcome(success=False, failures=[initial_error], error=initial_error)
        assert resolved_db_path is not None
        try:
            outcome = ingest_line(archive, resolved_db_path, cleanup_failures)
        except Exception as exc:  # noqa: BLE001 - treat source and merge errors as failed refreshes
            source_failed = True
            err = str(exc)
            return RefreshOutcome(success=False, failures=[err, *cleanup_failures], error=err)
        outcome.failures = outcome.failures + cleanup_failures
        return outcome

    status, failures = run_refresh(
        channel=CHANNEL,
        profile_key=key,
        archive=archive,
        refresh_fn=_do_refresh,
        force_refresh=force_refresh or initial_error is not None,
        no_refresh=no_refresh,
        now=clock,
        channel_label=CHANNEL_LABEL,
        snapshot_prefix=TEMP_PREFIX,
    )
    if source_failed:
        raise LineRefreshError(status, failures)
    return status, failures
