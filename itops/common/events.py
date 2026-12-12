"""In-process event bus for cross-product coupling (P1 需求工单池 ↔ P2 通道自愈).

The bus is intentionally minimal — a single-process synchronous dispatcher
sitting on top of Python's standard library. We do **not** use Celery / Redis
/ ZeroMQ because:

* the system runs in one process (FastAPI + CLI + IMAP daemon all share the
  same SQLite + DB connection pool);
* events are short-lived and recoverable from the ``state_log`` audit trail;
* the bus must be deterministic in tests — a queue would add wall-clock
  noise without changing the business semantics.

Two event types are wired in the round 009 release:

* ``channel.incident.create`` — fired by P1 when a ticket transitions
  ``classified → dispatched`` and the ticket's ``module == "channel"``.
  P2 listens and creates a **draft** incident (state stays in P2; the
  channel state machine is *not* advanced automatically).
* ``ticket.ack`` — fired by P2 when a channel transitions
  ``resuming → recovered``. P1 listens and advances any ticket linked
  to that channel from ``dispatched → acknowledged``.

Both subscribers run **synchronously** inside the calling thread so the
audit chain ``state_log → events → state_log`` is linear and the unit
tests can observe side-effects without ``asyncio`` / threading tricks.

Failure isolation
-----------------

A subscriber that raises an exception **does not** poison the bus. We
catch the failure, log it at WARNING with the event name + subscriber,
and let ``publish`` return successfully so the original state transition
(``apply_transition``) is not retroactively rolled back. The
``state_log`` row is the source of truth; the bus is best-effort glue.

This is documented in ``spec.md § 工作闭环`` — the bus is a **facade**,
not a transaction. The P1/P2 state machines keep their own transition
guard, and either side can re-derive the next action by reading
``state_log`` if the bus ever drops an event.

Testing helpers
---------------

``reset()`` clears all subscribers. Tests that need a clean slate
**must** call it (and it is called once in the test conftest for any
test that imports this module). Production code never calls ``reset``.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from typing import Any, Callable, DefaultDict, Iterable

log = logging.getLogger("itops.events")


# Event payload is intentionally ``dict[str, Any]`` — the bus is content-
# agnostic. Producers attach what subscribers need; subscribers are
# responsible for keying the payload safely.
EventHandler = Callable[[dict[str, Any]], None]


class EventBus:
    """In-process synchronous pub/sub. One global instance per process."""

    def __init__(self) -> None:
        self._subs: DefaultDict[str, list[EventHandler]] = defaultdict(list)
        self._lock = threading.Lock()

    # ------------------------------------------------------------ producer API

    def publish(self, event_type: str, payload: dict[str, Any]) -> int:
        """Dispatch *event_type* to all subscribers synchronously.

        Returns the number of handlers invoked. Subscriber exceptions are
        caught and logged so a buggy handler cannot undo the originating
        state transition (the bus is a facade, not a transaction — see
        module docstring).
        """

        with self._lock:
            handlers = list(self._subs.get(event_type, ()))
        if not handlers:
            log.debug("event bus: no subscribers for %s", event_type)
            return 0
        invoked = 0
        for handler in handlers:
            try:
                handler(payload)
                invoked += 1
            except Exception as exc:  # noqa: BLE001
                # Failure isolation: never let a subscriber error unwind
                # the publish() call stack. The state machine that
                # triggered the event already committed.
                log.warning(
                    "event bus handler failed event=%s handler=%s err=%s",
                    event_type,
                    getattr(handler, "__qualname__", repr(handler)),
                    exc,
                )
        return invoked

    # ------------------------------------------------------------ consumer API

    def subscribe(self, event_type: str, handler: EventHandler) -> EventHandler:
        """Register *handler* for *event_type*. Returns the handler (for use
        as a decorator). Re-registering the same callable is a no-op."""

        with self._lock:
            existing = self._subs.get(event_type, ())
            if handler in existing:
                return handler
            self._subs[event_type].append(handler)
        log.info(
            "event bus subscribe event=%s handler=%s total=%d",
            event_type,
            getattr(handler, "__qualname__", repr(handler)),
            len(self._subs[event_type]),
        )
        return handler

    def unsubscribe(self, event_type: str, handler: EventHandler) -> bool:
        """Remove a previously registered handler. Returns True if removed."""

        with self._lock:
            handlers = self._subs.get(event_type, ())
            if handler in handlers:
                self._subs[event_type].remove(handler)
                return True
        return False

    # ------------------------------------------------------------ diagnostics

    def subscribers(self, event_type: str) -> list[EventHandler]:
        with self._lock:
            return list(self._subs.get(event_type, ()))

    def event_types(self) -> Iterable[str]:
        with self._lock:
            return list(self._subs.keys())

    def reset(self) -> None:
        """Drop all subscribers. Test-only — production never calls this."""

        with self._lock:
            self._subs.clear()


# Module-level singleton. Importers should always use ``event_bus``
# rather than instantiating a new ``EventBus``; otherwise subscribers
# and publishers in different modules would see different busses.
event_bus = EventBus()


# --------------------------------------------------------------------- public API
__all__ = ["EventBus", "EventHandler", "event_bus"]
