"""Local on-disk queue utilities for the failure-injection self-heal path.

Why this module exists
----------------------

``var/queue/{channel}/`` is the spill-over area when upstream intake
back-pressures (HL7 retries, IMAP batch backlogs, etc.). When the spill
exceeds a threshold, we archive the oldest files to
``var/queue/.archive/{channel}/<ts>/`` and write one structured alert
JSONL row.  This keeps the live queue small without losing forensics.

The module is intentionally dependency-free (no SQLModel / FastAPI) so
the failure-injection tests can drive it from a bare ``tmp_path``.

Public surface:

* :class:`CleanupReport` — counts + paths
* :func:`scan_queue`      — count files in ``var/queue/{channel}/``
* :func:`cleanup_overflow` — main entry: scan → archive → alert
* :func:`read_alerts`     — read back alerts for assertion in tests
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional


DEFAULT_THRESHOLD = 100
"""Soft limit. When ``len(files) > threshold`` we archive down to ``keep``."""

DEFAULT_KEEP = 20
"""How many newest files to leave behind after cleanup."""


@dataclass
class CleanupReport:
    channel_id: str
    scanned: int = 0
    archived: int = 0
    alert_written: bool = False
    archive_dir: Optional[Path] = None
    threshold: int = DEFAULT_THRESHOLD
    keep: int = DEFAULT_KEEP
    notes: list[str] = field(default_factory=list)


def scan_queue(queue_root: Path, channel_id: str) -> list[Path]:
    """Return all regular files under ``queue_root/{channel_id}/``.

    Returns an empty list if the channel dir does not exist (no spill is
    itself a valid state — caller decides whether to alert or noop).
    """

    if not queue_root:
        return []
    chan_dir = queue_root / channel_id
    if not chan_dir.is_dir():
        return []
    return sorted(p for p in chan_dir.iterdir() if p.is_file())


def _archive_targets(files: list[Path], keep: int) -> list[Path]:
    """Pick the oldest files to archive, leaving the newest ``keep`` in place."""

    if len(files) <= keep:
        return []
    # mtime ascending → oldest first
    ordered = sorted(files, key=lambda p: p.stat().st_mtime)
    return ordered[: max(0, len(files) - keep)]


def cleanup_overflow(
    queue_root: Path,
    channel_id: str,
    *,
    threshold: int = DEFAULT_THRESHOLD,
    keep: int = DEFAULT_KEEP,
    archive_root: Optional[Path] = None,
    alert_log: Optional[Path] = None,
    now: Optional[float] = None,
) -> CleanupReport:
    """Run one cleanup pass for ``channel_id``.

    Behaviour:

    1. Scan ``queue_root/{channel_id}/``.
    2. If file count ≤ ``threshold`` → return a no-op report.
    3. Otherwise archive the oldest ``count - keep`` files into
       ``archive_root/{channel_id}/<ts>/`` (default
       ``queue_root/.archive/{channel_id}/<ts>/``).
    4. Append one alert JSONL line to ``alert_log`` (default
       ``queue_root/queue_alerts.jsonl``).

    Returns a :class:`CleanupReport` with counts and the archive directory
    (if any).  The function is **idempotent**: running twice on the same
    spill leaves the second call with ``scanned=archived_pre_remainder``
    and ``alert_written=False`` (because the second call sees ≤ threshold).
    """

    report = CleanupReport(channel_id=channel_id, threshold=threshold, keep=keep)
    if not queue_root:
        report.notes.append("queue_root is None; noop")
        return report
    queue_root = Path(queue_root)
    files = scan_queue(queue_root, channel_id)
    report.scanned = len(files)
    if len(files) <= threshold:
        report.notes.append(f"scanned={len(files)} ≤ threshold={threshold}; noop")
        return report

    targets = _archive_targets(files, keep=keep)
    if not targets:
        report.notes.append("no eligible archive targets; noop")
        return report

    ts = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    archive_root = Path(archive_root) if archive_root else (queue_root / ".archive")
    dest = archive_root / channel_id / ts
    dest.mkdir(parents=True, exist_ok=True)
    for src in targets:
        try:
            shutil.move(str(src), str(dest / src.name))
            report.archived += 1
        except OSError as exc:  # noqa: BLE001
            report.notes.append(f"move failed: {src.name}: {exc}")
    report.archive_dir = dest
    report.notes.append(f"scanned={len(files)} archived={report.archived} threshold={threshold}")

    # Write alert JSONL line
    log_path = Path(alert_log) if alert_log else (queue_root / "queue_alerts.jsonl")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    alert = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "channel_id": channel_id,
        "scanned": report.scanned,
        "archived": report.archived,
        "threshold": threshold,
        "keep": keep,
        "archive_dir": str(dest),
        "kind": "queue_overflow",
    }
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(alert, ensure_ascii=False) + "\n")
        fh.flush()
    report.alert_written = True
    return report


def read_alerts(alert_log: Path) -> list[dict]:
    """Read back alerts written by :func:`cleanup_overflow` (test helper)."""

    if not Path(alert_log).is_file():
        return []
    rows: list[dict] = []
    with open(alert_log, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


__all__ = [
    "DEFAULT_THRESHOLD",
    "DEFAULT_KEEP",
    "CleanupReport",
    "scan_queue",
    "cleanup_overflow",
    "read_alerts",
]
