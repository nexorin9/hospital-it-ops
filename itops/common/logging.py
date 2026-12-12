"""Three-track JSONL logging with daily midnight rotation.

The hospital-it-ops runtime emits three parallel JSONL tracks so the
audit pipeline can partition by ownership without parsing payloads:

- ``logs/intake_*.jsonl``  — P1 ticket intake (HTTP / IMAP IDLE / Webhook)
- ``logs/channel_*.jsonl`` — P2 channel self-heal probes
- ``logs/model_*.jsonl``   — OpenAI-compatible LLM call audit

Each track is a dedicated :class:`logging.Logger` configured by
:func:`setup_logging` with a :class:`TimedRotatingFileHandler` that
rolls at midnight local time and keeps 30 days of backups. The on-disk
filename pattern is ``<track>_<YYYY-MM-DD>.jsonl`` (underscore
separator); the stdlib's default ``intake.YYYY-MM-DD.jsonl`` is
rewritten by a :func:`_dated_filename` namer callback.

Public surface
--------------

- :data:`LOG_DIR` — on-disk directory (re-evaluated at call time so test
  conftest's monkeypatch takes effect).
- :func:`setup_logging(intent)` — idempotently attach a rotating file
  handler. Returns the track logger.
- :class:`JsonLineFormatter` — emits one JSON object per line. If the
  call site passed a ``dict`` as ``log.info(msg)``, the dict is
  serialised directly; otherwise the record is wrapped in the standard
  audit envelope (``ts`` / ``level`` / ``intent`` / ``tool_call_id`` /
  ``name`` / ``args`` / ``content`` / ``message``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

# Top-level track prefixes. Sub-intents (e.g. "intake.http") route to
# their first segment so each track owns a single daily file.
_TRACKS = ("intake", "channel", "model")

# Pattern for files rotated by TimedRotatingFileHandler after our
# namer rewrites the dot separator to an underscore.
_DATED_RE = re.compile(r"^(?P<track>[a-z_]+)_(?P<date>\d{4}-\d{2}-\d{2})\.jsonl$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# ``extra=`` keys that logging.LogRecord refuses to overwrite.
# Documented in the stdlib; do not pass these as extra=.
_RESERVED = frozenset({
    "args", "asctime", "created", "exc_info", "exc_text", "filename",
    "funcName", "levelname", "levelno", "lineno", "message", "module",
    "msecs", "msg", "name", "pathname", "process", "processName",
    "relativeCreated", "stack_info", "thread", "threadName", "taskName",
})


def _log_dir() -> Path:
    """Return the active logs directory, reading ``TRACE_LOG_DIR`` per call.

    Tests patch ``TRACE_LOG_DIR`` via ``monkeypatch.setenv``; reading the
    env var at call time (not at import) makes that visible.
    """

    return Path(
        os.environ.get("TRACE_LOG_DIR")
        or Path(__file__).resolve().parents[2] / "logs"
    )


# Backward-compat module-level handle (default value at import time).
# Functions prefer ``_log_dir()`` so the env override is honoured.
LOG_DIR: Path = _log_dir()


class JsonLineFormatter(logging.Formatter):
    """Format each :class:`logging.LogRecord` as a single JSON object.

    If the call site passed a ``dict`` as the message
    (``log.info({"intent": ...})``) the dict is serialised directly and
    ``ts`` / ``level`` are merged in. Otherwise the record is wrapped in
    the standard audit envelope defined in the module docstring.

    Any non-reserved ``extra=`` keys are merged into the output so
    callers can attach e.g. ``latency_ms`` / ``status`` without changing
    the schema.
    """

    def format(self, record: logging.LogRecord) -> str:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
        if isinstance(record.msg, dict):
            payload: dict[str, Any] = dict(record.msg)
            payload.setdefault("ts", ts)
            payload.setdefault("level", record.levelname)
        else:
            payload = {
                "ts": ts,
                "level": record.levelname,
                "intent": getattr(record, "intent", record.name),
                "tool_call_id": getattr(record, "tool_call_id", ""),
                "name": getattr(record, "name", ""),
                "args": getattr(record, "args", ""),
                "content": getattr(record, "content", ""),
                "message": record.getMessage(),
            }
        for key, value in record.__dict__.items():
            if key.startswith("_"):
                continue
            if key in payload or key in _RESERVED:
                continue
            payload[key] = value
        if record.exc_info and "exc_info" not in payload:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _stringify(value: Any) -> Any:
    """Best-effort JSON-friendly coercion for nested structures."""

    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, (list, tuple, dict)):
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    return str(value)


def _track_for(intent: str) -> str:
    """Map a dotted intent (e.g. ``intake.http``) to one of the three tracks.

    Unknown intents fall back to ``intake`` so a typo never crashes the
    intake pipeline; downstream tooling can grep the file regardless.
    """

    head = (intent or "").split(".", 1)[0]
    return head if head in _TRACKS else "intake"


def _dated_filename(default_name: str) -> str:
    """Translate stdlib's ``intake.jsonl.YYYY-MM-DD`` to ``intake_YYYY-MM-DD.jsonl``.

    The stdlib builds the rotated name as ``<baseFilename>.<suffix>``; for
    our ``baseFilename = intake.jsonl`` the rotated form is
    ``intake.jsonl.2026-10-15``. :func:`pathlib.Path.name.rsplit(".", 2)`
    yields ``["intake", "jsonl", "2026-10-15"]`` (split from the right),
    so the date is at index 2, not 1.

    Called by :class:`TimedRotatingFileHandler` during the rollover
    rotation. Falls through unchanged if the default name does not
    match the expected ``<base>.<ext>.<date>`` shape (e.g. when the
    handler has been reconfigured for a non-daily interval).
    """

    path = Path(default_name)
    parts = path.name.rsplit(".", 2)
    if len(parts) == 3 and _DATE_RE.match(parts[2]):
        return str(path.with_name(f"{parts[0]}_{parts[2]}.{parts[1]}"))
    return default_name


def setup_logging(intent: str, *, log_dir: Path | None = None) -> logging.Logger:
    """Configure the rotating-file logger for one of the three tracks.

    Idempotent: calling twice for the same track + directory does not
    stack handlers. ``intake`` / ``channel`` / ``model`` are the only
    three valid top-level tracks; any other intent is bucketed under
    ``intake`` (see :func:`_track_for`).

    Returns the configured :class:`logging.Logger` so the caller can
    emit messages with ``log.info({...})``.
    """

    track = _track_for(intent)
    base = Path(log_dir) if log_dir else _log_dir()
    base.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(f"itops.{track}")
    log.setLevel(os.environ.get("ITOPS_LOG_LEVEL", "INFO").upper())
    log.propagate = False
    target = (base / f"{track}.jsonl").resolve()
    for h in list(log.handlers):
        if isinstance(h, TimedRotatingFileHandler):
            try:
                if Path(h.baseFilename).resolve() == target:
                    return log
            except OSError:
                # baseFilename may not exist yet on some platforms; safe
                # to fall through and add a new handler.
                pass
    handler = TimedRotatingFileHandler(
        filename=str(target),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
        utc=False,
    )
    handler.namer = _dated_filename
    handler.setFormatter(JsonLineFormatter())
    log.addHandler(handler)
    return log


__all__ = ["LOG_DIR", "setup_logging", "JsonLineFormatter"]
