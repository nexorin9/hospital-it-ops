"""Append-only JSONL trace writer for tool calls.

The trace writer is the single chokepoint for tool-call observability. Each
call:

1. Always emits one JSONL line to ``<LOG_DIR>/<track>_<YYYY-MM-DD>.jsonl``
   via a dedicated daily :class:`logging.FileHandler` (one file per
   ``(track, day)`` pair). The same file is reused within a day so
   :func:`verify_chain` can replay the full hash chain end-to-end; when
   midnight rolls, a fresh daily file starts from genesis on the next
   call. The general rotating handler in :mod:`itops.common.logging`
   still serves the human-readable console / backup track separately.
2. When ``ticket_id`` is provided, also inserts a row into the
   :class:`itops.common.db.ToolCall` table so the dashboard and the
   idempotent-intake tests can query the tool history per ticket in SQL
   rather than grepping JSONL files on disk.

The two writes are best-effort and independent — a DB failure never blocks
the JSONL append, and vice versa. Callers that want strict dual-write
semantics should not rely on this module; they should wrap it in their own
transaction.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Mapping

from sqlmodel import Session

from itops.common.db import ToolCall, get_engine
from itops.common.logging import JsonLineFormatter, _track_for, setup_logging
from itops.common.redact import redact_payload

log = logging.getLogger("itops.common.trace")

# Per-process genesis hash for the chain. Fixed across restarts so the
# hash chain remains linkable across reloads; the first line of every
# fresh daily file therefore carries ``prev_hash = SHA-256("")`` (the
# canonical 64-hex-digest zero point of a SHA-256 chain). The full
# 64-char form is what every subsequent ``line_hash`` will look like
# after the first real write, so the chain stays uniformly sized.
_CHAIN_GENESIS = hashlib.sha256(b"").hexdigest()

# Per-track + per-day chain lock so concurrent writers in the same
# process serialise around the in-memory tail hash without holding a
# process-wide lock. Keyed by ``(track, yyyy-mm-dd)``.
_chain_locks: dict[tuple[str, str], threading.Lock] = {}
_chain_locks_guard = threading.Lock()

# In-memory tail of the hash chain. Keyed by the same tuple; populated
# lazily on first write for that (track, day). When the daily file rolls
# over (midnight) the next call computes ``_current_track_path`` again
# and resets the tail to genesis — the on-disk file for the previous day
# is untouched and remains chain-verifiable.
_chain_tail: dict[tuple[str, str], str] = {}

# Dedicated daily audit file handlers. Each ``(track, day)`` pair owns
# one :class:`logging.FileHandler` pointed at ``<track>_<day>.jsonl``;
# the handler is created lazily on first write and shared by every
# subsequent call within that day so the file is appended (not rolled)
# and :func:`verify_chain` can replay the full chain end-to-end. The
# guard lock protects the dict; per-handler locking is delegated to
# :mod:`logging` (which already serialises handler emits internally).
_audit_handlers: dict[tuple[str, str], logging.FileHandler] = {}
_audit_handlers_guard = threading.Lock()

# Backward-compat module-level handle. Reads TRACE_LOG_DIR at import time
# for any caller that still imports ``LOG_DIR``; the file path actually
# written is computed at call time via ``_resolve_log_dir()`` so test
# conftest's monkeypatch takes effect.
LOG_DIR = Path(
    os.environ.get("TRACE_LOG_DIR")
    or Path(__file__).resolve().parents[2] / "logs"
)


def _resolve_log_dir() -> Path:
    """Re-read ``TRACE_LOG_DIR`` so monkeypatched env values apply."""

    return Path(
        os.environ.get("TRACE_LOG_DIR")
        or Path(__file__).resolve().parents[2] / "logs"
    )


def _current_track_path(intent: str) -> Path:
    """Return the on-disk path of today's daily JSONL for the intent's track."""

    track = _track_for(intent)
    day = time.strftime("%Y-%m-%d", time.localtime())
    return _resolve_log_dir() / f"{track}_{day}.jsonl"


def _audit_handler(track: str, day: str) -> logging.FileHandler:
    """Return (lazily create) the :class:`FileHandler` for the daily audit file.

    One handler per ``(track, day)`` pair; the file path is
    ``<LOG_DIR>/<track>_<day>.jsonl``. A fresh handler is created on the
    first call for that day; subsequent calls reuse the same handler so
    the file is appended (not rolled) within a day. When the day
    changes, the new key misses the cache and a new file is created,
    matching the chain's per-day genesis semantics.
    """

    key = (track, day)
    with _audit_handlers_guard:
        handler = _audit_handlers.get(key)
        if handler is not None:
            return handler
        path = _resolve_log_dir() / f"{track}_{day}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
        handler.setFormatter(JsonLineFormatter())
        handler.setLevel(logging.INFO)
        # Attach to the track logger so emit() routes through the daily
        # file rather than the rotating handler. We add with a low
        # ``propagate`` value so it doesn't fan out twice.
        track_log = logging.getLogger(f"itops.{track}")
        track_log.setLevel(logging.INFO)
        track_log.addHandler(handler)
        track_log.propagate = False
        _audit_handlers[key] = handler
        return handler


def reset_audit_handlers(track: str | None = None, *, day: str | None = None) -> None:
    """Detach and close daily audit handlers (test fixture helper).

    With no arguments every cached handler is dropped. When ``track`` is
    given (optionally also ``day``) only the matching subset is cleared.
    Used by the test suite to keep each test's handler cache isolated;
    production code never calls this.
    """

    with _audit_handlers_guard:
        if track is None:
            keys = list(_audit_handlers.keys())
        else:
            keys = [k for k in _audit_handlers if k[0] == track and (day is None or k[1] == day)]
        for key in keys:
            handler = _audit_handlers.pop(key, None)
            if handler is None:
                continue
            tname = f"itops.{key[0]}"
            track_log = logging.getLogger(tname)
            try:
                track_log.removeHandler(handler)
            except Exception:
                pass
            try:
                handler.close()
            except Exception:
                pass


def _serialise_field(value: Any) -> str:
    """Coerce a free-form value to a JSON string for the DB column."""

    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def write_tool_call_log(
    intent: str,
    *,
    tool_call_id: str,
    name: str,
    args: Any = "",
    content: Any = "",
    extra: Mapping[str, Any] | None = None,
    ticket_id: int | None = None,
    latency_ms: int = 0,
    status: str = "ok",
) -> Path:
    """Append one JSONL line via the rotating track logger and (optionally)
    insert one ``tool_calls`` row.

    Parameters
    ----------
    intent:
        Dotted name (e.g. ``intake.http``, ``channel.fhir``,
        ``model.gateway``). The first segment routes to one of the three
        daily JSONL tracks; see :func:`itops.common.logging._track_for`.
    tool_call_id:
        ULID-shaped id from :func:`itops.ticket.tools.base._new_tool_call_id`.
    name:
        Tool name (e.g. ``dedupe``, ``nlu``, ``vendor_infer``).
    args, content, extra:
        Free-form JSON-friendly values serialised into the JSONL payload.
    ticket_id:
        If set, also insert a row in the ``tool_calls`` SQLModel table,
        linking this call to a specific ``tickets.id``. When the dedupe
        tool short-circuits on a duplicate, callers pass the *existing*
        ticket id here so the audit history stays attached to the row
        that originally ingested the body.
    latency_ms, status:
        Populate the corresponding columns on the ``tool_calls`` row and
        are also merged into the JSONL payload so the rotating file has
        the same shape for both first-party and DB-bound consumers.

    Returns the JSONL file path written to.
    """

    payload: dict[str, Any] = {
        "intent": intent,
        "tool_call_id": tool_call_id,
        "name": name,
        "args": args,
        "content": content,
        "latency_ms": int(latency_ms or 0),
        "status": status or "ok",
    }
    if extra:
        payload["extra"] = dict(extra)

    # All patient / contact fields must be replaced before the line
    # leaves this module; the audit JSONL is the durable record and must
    # not contain PII even if the upstream caller forgot to scrub.
    payload = redact_payload(payload)

    # Compute the prev_hash / line_hash chain entry so any single-line
    # tampering is detectable on audit replay. The chain advances *under
    # the per-track lock*; the JSONL write happens after the digest is
    # computed, so the on-disk line already carries the canonical
    # ``prev_hash`` field readers will replay against.
    track = _track_for(intent)
    day = _current_day()
    prev_hash, line_hash = _chain_compute(track, day, payload)

    # The chain fields are appended last so the canonical payload used
    # for hashing does **not** include them (verify_chain strips them
    # before recomputing). We add them here for the on-disk JSONL only.
    payload_with_chain = dict(payload)
    payload_with_chain["prev_hash"] = prev_hash
    payload_with_chain["line_hash"] = line_hash

    # Emit through the dedicated daily audit handler (one file per
    # (track, day)) rather than the rotating handler used for general
    # logging. The rotating handler would write to ``<track>.jsonl`` and
    # only roll at midnight, which would leave the test suite — and
    # any day-aligned reader — unable to find the on-disk chain.
    handler = _audit_handler(track, day)
    record = logging.LogRecord(
        name=f"itops.{track}",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg=payload_with_chain,
        args=(),
        exc_info=None,
    )
    record.created = time.time()
    record.msecs = (record.created % 1) * 1000
    record.process = os.getpid()
    handler.emit(record)

    if ticket_id is not None:
        _insert_tool_call_row(
            ticket_id=ticket_id,
            tool_call_id=tool_call_id,
            name=name,
            args=_serialise_field(args),
            content=_serialise_field(content),
            latency_ms=latency_ms,
            status=status,
        )
    return _current_track_path(intent)


def _insert_tool_call_row(
    *,
    ticket_id: int,
    tool_call_id: str,
    name: str,
    args: str,
    content: str,
    latency_ms: int,
    status: str,
) -> None:
    """Insert a :class:`ToolCall` row, swallowing non-fatal failures.

    A duplicate ``tool_call_id`` (e.g. retry of the same tool) is *not* a
    failure: we keep the JSONL line and skip the DB write. Any other DB
    error is logged and swallowed so the JSONL audit trail is never lost.
    """

    from sqlalchemy.exc import IntegrityError

    eng = get_engine()
    try:
        with Session(eng) as session:
            session.add(
                ToolCall(
                    ticket_id=ticket_id,
                    tool_call_id=tool_call_id,
                    name=name,
                    args=args or "",
                    content=content or "",
                    latency_ms=int(latency_ms or 0),
                    status=status or "ok",
                )
            )
            session.commit()
    except IntegrityError:
        # Same tool_call_id already recorded — that's the idempotent path
        # of the audit table; the JSONL line is still the source of truth.
        pass
    except Exception as exc:  # noqa: BLE001
        log.warning("tool_calls DB insert failed: %s (tool_call_id=%s)", exc, tool_call_id)


# ---------------------------------------------------------------------------
# Hash chain (ToolCallLog integrity)
# ---------------------------------------------------------------------------


def _day_key(path: Path) -> str:
    """Extract the ``YYYY-MM-DD`` segment from a track file path."""

    name = path.name
    if "_" not in name:
        return time.strftime("%Y-%m-%d", time.localtime())
    return name.split("_", 1)[1].split(".", 1)[0]


def _lock_for(track: str, day: str) -> threading.Lock:
    """Return (and lazily create) the per-``(track, day)`` chain lock."""

    key = (track, day)
    with _chain_locks_guard:
        lock = _chain_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _chain_locks[key] = lock
        return lock


def _chain_append(track: str, payload: Mapping[str, Any]) -> None:
    """Advance the in-memory tail of the chain for ``track`` (post-write).

    Kept as a thin wrapper for backwards compatibility with any caller
    that used to invoke the in-memory chain without wanting to read the
    computed pair. New code should call :func:`_chain_compute` instead.
    """

    path = _resolve_log_dir() / f"{track}_{_current_day()}.jsonl"
    day = _day_key(path)
    _chain_compute(track, day, payload)


def _chain_compute(track: str, day: str, payload: Mapping[str, Any]) -> tuple[str, str]:
    """Atomically advance the chain tail and return ``(prev_hash, line_hash)``.

    The returned pair is what the caller should embed into the on-disk
    JSONL line so that :func:`verify_chain` can replay the same digest
    later. Both hashes use the SHA-256 of ``prev|canonical_json(payload)``;
    ``payload`` passed here is the **post-redaction** payload without the
    chain fields themselves.
    """

    key = (track, day)
    lock = _lock_for(track, day)
    with lock:
        prev = _chain_tail.get(key, _CHAIN_GENESIS)
        body = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True)
        digest = hashlib.sha256(f"{prev}|{body}".encode("utf-8")).hexdigest()
        _chain_tail[key] = digest
        return prev, digest


def _current_day() -> str:
    """Return today's date in ``YYYY-MM-DD`` form (matches the file name)."""

    return time.strftime("%Y-%m-%d", time.localtime())


def chain_tail(track: str, *, day: str | None = None) -> str:
    """Return the current chain tail hash for ``track``/``day``.

    Tests use this to assert the chain advanced after a write without
    having to recompute the full file. ``day`` defaults to today.
    """

    key = (track, day or _current_day())
    return _chain_tail.get(key, _CHAIN_GENESIS)


def reset_chain(track: str | None = None, *, day: str | None = None) -> None:
    """Forget the in-memory tail for ``track``/``day`` (or all of them).

    Only intended for test fixtures: when a test points
    ``TRACE_LOG_DIR`` at a fresh tmp_path, the on-disk chain has already
    been cleared but the in-memory tail still points at the previous
    run's hash. Calling ``reset_chain()`` without arguments wipes every
    cached tail so the next write starts from genesis again.
    """

    with _chain_locks_guard:
        if track is None:
            _chain_tail.clear()
            _chain_locks.clear()
            return
        # Drop entries for this track (any day, or the specified day).
        keys_to_drop = [k for k in _chain_tail if k[0] == track and (day is None or k[1] == day)]
        for k in keys_to_drop:
            _chain_tail.pop(k, None)
            _chain_locks.pop(k, None)


def verify_chain(track: str, *, day: str | None = None) -> tuple[bool, str]:
    """Replay every line of ``logs/<track>_<day>.jsonl`` and verify the chain.

    Returns ``(True, "")`` if every line carries a valid ``prev_hash``
    that matches the SHA-256 over ``prev|canonical_json(line.payload)``.
    Returns ``(False, "<reason>")`` on the first mismatch (either a
    missing ``prev_hash``, an unexpected ``prev_hash`` value, or a hash
    that does not match the recomputed digest).

    The function is read-only: it never rewrites or repairs the file.
    """

    day = day or _current_day()
    path = _resolve_log_dir() / f"{track}_{day}.jsonl"
    if not path.exists():
        return True, ""
    # The on-disk line includes fields added by ``JsonLineFormatter``
    # (``ts`` / ``level``) which were not present when the hash was
    # computed. Strip them so the recomputed digest matches the one
    # recorded at write time.
    _CHAIN_NON_PAYLOAD = {"prev_hash", "line_hash", "ts", "level"}
    prev = _CHAIN_GENESIS
    with path.open("r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                return False, f"line {lineno}: invalid JSON ({exc})"
            line_hash = obj.get("line_hash")
            prev_hash = obj.get("prev_hash")
            if prev_hash != prev:
                return False, (
                    f"line {lineno}: prev_hash mismatch "
                    f"(expected {prev!r}, got {prev_hash!r})"
                )
            # Recompute digest over (prev|canonical_json(payload)).
            payload = {k: v for k, v in obj.items() if k not in _CHAIN_NON_PAYLOAD}
            body = json.dumps(payload, ensure_ascii=False, default=str, sort_keys=True)
            expected = hashlib.sha256(f"{prev}|{body}".encode("utf-8")).hexdigest()
            if line_hash != expected:
                return False, (
                    f"line {lineno}: line_hash mismatch "
                    f"(expected {expected!r}, got {line_hash!r})"
                )
            prev = expected
    return True, ""


__all__ = ["write_tool_call_log", "LOG_DIR", "chain_tail", "reset_chain", "reset_audit_handlers", "verify_chain", "_CHAIN_GENESIS"]
