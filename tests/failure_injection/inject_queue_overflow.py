"""Queue overflow injector.

Writes 100+ empty spill files into ``var/queue/{channel}/`` to simulate
upstream back-pressure (HL7 retries queueing up while the downstream
consumer is slow). The cleanup self-heal path
(:func:`itops.queue.cleanup_overflow`) is expected to:

1. Detect ``len(files) > threshold`` (default 100).
2. Move the oldest ``count - keep`` files to
   ``var/queue/.archive/{channel}/<ts>/``.
3. Append a JSONL alert line to ``var/queue/queue_alerts.jsonl``.

The injector is a thin helper that just creates the files — the actual
self-heal logic lives in :mod:`itops.queue` so production code paths
exercise the same surface as tests.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger("tests.failure_injection.inject_queue_overflow")


def inject(
    queue_root: Path,
    channel_id: str,
    *,
    count: int = 120,
    prefix: str = "spill_",
    suffix: str = ".msg",
) -> list[Path]:
    """Create ``count`` empty files under ``queue_root/{channel_id}/``.

    Returns the list of created paths in the order they were created.
    The function is idempotent in the sense that re-running it just
    re-creates the same number of files (existing files with the same
    name get truncated).  This keeps the test repeatable.
    """

    if count < 1:
        return []
    queue_root = Path(queue_root)
    chan_dir = queue_root / channel_id
    chan_dir.mkdir(parents=True, exist_ok=True)
    # Wipe any previous spill so counts are deterministic
    for stale in chan_dir.iterdir():
        if stale.is_file():
            stale.unlink()
    created: list[Path] = []
    # pad count to 3 digits so lexicographic order matches creation order
    for i in range(count):
        path = chan_dir / f"{prefix}{i:03d}{suffix}"
        path.write_bytes(b"")
        created.append(path)
    log.info("queue overflow injected: %d files under %s", len(created), chan_dir)
    return created


def teardown(queue_root: Path, channel_id: str) -> None:
    """Remove the channel dir and any archive subdir created by the test."""

    queue_root = Path(queue_root)
    chan_dir = queue_root / channel_id
    if chan_dir.is_dir():
        for child in chan_dir.iterdir():
            if child.is_file():
                child.unlink()
            elif child.is_dir():
                import shutil

                shutil.rmtree(child, ignore_errors=True)
        chan_dir.rmdir()
    archive = queue_root / ".archive" / channel_id
    if archive.is_dir():
        import shutil

        shutil.rmtree(archive, ignore_errors=True)


def run_cleanup(
    queue_root: Path,
    channel_id: str,
    *,
    threshold: int = 100,
    keep: int = 20,
    alert_log: Optional[Path] = None,
):
    """Run :func:`itops.queue.cleanup_overflow` with the standard thresholds.

    Convenience wrapper — keeps the test file free of import noise.
    """

    from itops.queue import cleanup_overflow

    return cleanup_overflow(
        queue_root,
        channel_id,
        threshold=threshold,
        keep=keep,
        alert_log=alert_log,
    )


__all__ = ["inject", "teardown", "run_cleanup"]
