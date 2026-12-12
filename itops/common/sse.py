"""SSE message helpers + in-process broadcaster with 30s entity-level dedup.

Provides a tiny pub-sub for dashboards. In-process; not distributed.

Dedup contract (task 46)::

    Two consecutive publishes for the same ``entity_id`` within
    ``DEDUP_WINDOW_SECONDS`` collapse to **one** delivery per subscriber
    queue. The frame the subscriber receives is the **latest** payload
    (not the first), because the broadcaster maintains a per-entity
    ``latest frame`` slot that is overwritten on every subsequent
    publish within the window — and the subscriber's queue carries
    ``entity_id`` keys (not raw frames) so a consumer reading the queue
    will look up the slot and receive the most recent frame.

    After the 30s window expires, the next publish for that entity is
    delivered again as a fresh slot.

Replay contract::

    A bounded ring buffer of the last ``REPLAY_BUFFER_SIZE`` published
    frames is kept (along with their monotonic ``event_id``). A
    subscriber that reconnects with ``?last_event_id=N`` can call
    :meth:`replay_since` to fetch every frame with ``event_id > N``
    and have the route drain them into the live queue before continuing
    the stream — so an EventSource that drops and reconnects does not
    lose updates even if the dedup window happens to have swallowed them.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from typing import Any, AsyncIterator, Deque


def sse_format(event: str, data: Any, event_id: str | None = None) -> bytes:
    """Format a single SSE frame (data is JSON-encoded if not a string)."""

    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, default=str)
    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {data}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class SseBroadcaster:
    """In-process pub-sub with 30s entity-level dedup + bounded replay buffer.

    The subscriber's queue carries ``entity_id`` keys (strings), not raw
    frames. When the consumer dequeues, they look up the latest frame in
    the per-entity slot. This lets us dedup at the broadcaster side
    (collapse N publishes for one entity into 1 queue entry) while still
    serving the most recent payload on read.

    Concurrency note: the queue is asyncio.Queue; ``put_nowait`` is
    safe across coroutines, and ``_latest`` is only mutated in
    :meth:`publish`, which is itself an ``async`` coroutine — but we
    read it from another coroutine in :meth:`cached_frame_for`. Python's
    asyncio is single-threaded (one event loop), so as long as we don't
    await between read-then-check, atomicity is preserved per coroutine.
    """

    DEDUP_WINDOW_SECONDS = 30.0
    REPLAY_BUFFER_SIZE = 256

    def __init__(self) -> None:
        # One queue per subscriber; each item is an entity_id (str).
        # The consumer calls cached_frame_for(entity_id) to fetch the
        # latest frame from the per-entity slot.
        self._subscribers: set[asyncio.Queue[str]] = set()
        # entity_id -> (last_publish_ts, frame_bytes, payload)
        self._latest: dict[str, tuple[float, bytes, Any]] = {}
        # Per-subscriber dedup tracking: which entity_ids are already
        # pending in this subscriber's queue (so we don't enqueue the
        # same entity_id twice within a window).
        self._pending: dict[asyncio.Queue[str], set[str]] = {}
        # Monotonic counter combined with time.time() to disambiguate same-ms
        # frames in the replay buffer.
        self._counter = 0
        # Replay ring: (event_id_int, event_name, entity_id, payload)
        self._replay: Deque[tuple[int, str, str, Any]] = deque(maxlen=self.REPLAY_BUFFER_SIZE)

    # ----- subscription -----

    def subscribe(self) -> asyncio.Queue[str]:
        """Subscribe to live frames. The queue carries ``entity_id`` keys."""

        q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        self._pending[q] = set()
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        self._subscribers.discard(q)
        self._pending.pop(q, None)

    # ----- publish -----

    async def publish(self, event: str, entity_id: str, payload: Any) -> bool:
        """Publish event; dedup within 30s window keyed by ``entity_id``.

        Returns True if the event was added to a subscriber queue
        (new entity in window or window expired), False if it collapsed
        into an already-pending entity (subscriber will see the latest
        on read).
        """

        now = time.time()
        self._purge_old(now)
        # Monotonic event_id: int(time.time() * 1000) * 10_000 + counter
        self._counter += 1
        event_id_int = int(now * 1000) * 10_000 + (self._counter % 10_000)
        event_id = str(event_id_int)
        msg = sse_format(event, payload, event_id=event_id)
        # Store in replay buffer (every published frame, deduped or not)
        self._replay.append((event_id_int, event, entity_id, payload))

        existing = self._latest.get(entity_id)
        if existing is not None:
            # Within window: overwrite the per-entity slot.
            self._latest[entity_id] = (existing[0], msg, payload)
            # No new enqueue — the entity is already in subscribers' pending
            # sets (from the first publish); they will read the latest on
            # dequeue. Return False to signal "no new delivery, just refresh."
            return False

        # First publish for this entity in the window.
        self._latest[entity_id] = (now, msg, payload)
        for q in list(self._subscribers):
            self._enqueue_for(q, entity_id)
        return True

    def _enqueue_for(self, q: asyncio.Queue[str], entity_id: str) -> None:
        pending = self._pending.get(q)
        if pending is None:
            return
        if entity_id in pending:
            # Already in this subscriber's queue; the cached frame will
            # be updated by publish(); the consumer will see the latest.
            return
        try:
            q.put_nowait(entity_id)
            pending.add(entity_id)
        except asyncio.QueueFull:  # pragma: no cover - back-pressure
            pass

    def _purge_old(self, now: float) -> None:
        # Drop entity entries whose last publish is older than the window.
        # The next publish after purge will deliver a new frame.
        stale = [
            eid
            for eid, (ts, _frame, _payload) in self._latest.items()
            if now - ts > self.DEDUP_WINDOW_SECONDS
        ]
        for eid in stale:
            self._latest.pop(eid, None)
            # Also clear from per-subscriber pending sets so the next
            # publish re-enqueues cleanly.
            for pending in self._pending.values():
                pending.discard(eid)

    # ----- read helpers (used by sse_stream / routes) -----

    def cached_frame_for(self, entity_id: str) -> bytes | None:
        """Return the latest cached frame for an entity_id (or None)."""

        entry = self._latest.get(entity_id)
        return entry[1] if entry is not None else None

    def consume_pending(self, q: asyncio.Queue[str], entity_id: str) -> None:
        """Mark an entity_id as no longer pending in subscriber q's queue.

        The route calls this right after dequeueing so subsequent
        publishes for the same entity_id (after window expiry) will be
        enqueued again.
        """

        pending = self._pending.get(q)
        if pending is not None:
            pending.discard(entity_id)

    # ----- replay -----

    def replay_since(self, last_event_id: int) -> list[tuple[str, str, bytes]]:
        """Return all replayable frames with ``event_id > last_event_id``.

        Each item is ``(event_name, event_id_str, frame_bytes)`` so the
        caller can write the bytes verbatim to a StreamingResponse.
        """

        out: list[tuple[str, str, bytes]] = []
        for event_id_int, event_name, entity_id, payload in list(self._replay):
            if event_id_int <= last_event_id:
                continue
            event_id = str(event_id_int)
            frame = sse_format(event_name, payload, event_id=event_id)
            out.append((event_name, event_id, frame))
        return out

    def replay_buffer_size(self) -> int:
        return len(self._replay)

    def dedup_cache_size(self) -> int:
        return len(self._latest)


# module-level singleton; tests can override.
broadcaster = SseBroadcaster()


async def sse_stream(broadcaster: SseBroadcaster, q: asyncio.Queue[str]) -> AsyncIterator[bytes]:
    """Yield SSE frames as entities become available.

    Each queue item is an ``entity_id``. We look up the latest cached
    frame for that entity and yield it. After yielding, we mark the
    entity as no longer pending so the next publish (after the window
    expires) will enqueue again.
    """

    while True:
        entity_id = await q.get()
        frame = broadcaster.cached_frame_for(entity_id)
        broadcaster.consume_pending(q, entity_id)
        if frame is not None:
            yield frame


__all__ = ["sse_format", "SseBroadcaster", "broadcaster", "sse_stream"]
