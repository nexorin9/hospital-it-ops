"""Ticket state machine — 6 canonical states with strict transition table.

States (per ``config/fields.yaml#ticket.status``)::

    intake → classified → dispatched → acknowledged → resolved → archived

A ticket may also be re-classified (classified → intake), rejected (intake →
rejected), or marked duplicate (intake → duplicate). ``rejected`` and
``duplicate`` are terminal — they cannot transition out. ``archived`` is also
terminal and is reached by automated monthly archival in task 30.

All transitions go through :class:`itops.common.state.StateGuard`. We never
write ``Ticket.status`` directly; we always go through
:func:`apply_transition` so :class:`StateLog` always reflects reality.
"""

from __future__ import annotations

from typing import Mapping

# ---------------------------------------------------------------------------
# Transition table (SSOT — see config/fields.yaml#ticket.status)
# ---------------------------------------------------------------------------

TICKET_TRANSITIONS: dict[str, list[str]] = {
    "intake": ["classified", "rejected", "duplicate"],
    "classified": ["dispatched", "intake"],  # re-classify on rule change
    "dispatched": ["acknowledged", "classified"],  # bounce back if vendor unreachable
    "acknowledged": ["resolved", "dispatched"],  # bounce back if vendor says no
    "resolved": ["archived", "acknowledged"],  # bounce if QA rejects resolution
    "archived": [],
    "rejected": [],
    "duplicate": [],
}

# Used by other modules (CLI, dashboard) to render pretty status badges.
STATUS_LABELS: dict[str, str] = {
    "intake": "待分类",
    "classified": "已分类",
    "dispatched": "已分派",
    "acknowledged": "已接单",
    "resolved": "已解决",
    "archived": "已归档",
    "rejected": "已驳回",
    "duplicate": "重复工单",
}


class TicketStateMachine:
    """Thin wrapper that adds ticket-specific affordances on top of StateGuard.

    The class does not own any state itself; every method that mutates a
    :class:`Ticket` row goes through :func:`itops.common.state.apply_transition`
    so the audit log and the row stay consistent.
    """

    def __init__(self, transition_table: Mapping[str, list[str]] | None = None) -> None:
        self._table: Mapping[str, list[str]] = (
            transition_table if transition_table is not None else TICKET_TRANSITIONS
        )

    @property
    def table(self) -> Mapping[str, list[str]]:
        return self._table

    def can_transition(self, from_state: str, to_state: str) -> bool:
        return to_state in self._table.get(from_state, ())

    def require_transition(self, from_state: str, to_state: str) -> None:
        """Raise :class:`StateTransitionError` if ``from_state → to_state`` is
        not whitelisted. Thin wrapper so callers don't import the state module
        directly.
        """

        # Local import to avoid a cycle (state.py imports db.py which imports
        # nothing from ticket; this is fine but explicit is better).
        from itops.common.state import StateGuard  # noqa: WPS433

        StateGuard.verify_transition(
            entity="ticket",
            entity_id=0,  # placeholder; apply_transition re-checks with real id
            from_state=from_state,
            to_state=to_state,
            transition_table=self._table,
        )

    def apply(
        self,
        entity_id: int,
        from_state: str,
        to_state: str,
        actor: str = "system",
        reason: str = "",
    ) -> None:
        """Verify and persist a transition. See :func:`apply_transition`."""

        from itops.common.state import apply_transition  # noqa: WPS433

        apply_transition(
            entity="ticket",
            entity_id=entity_id,
            from_state=from_state,
            to_state=to_state,
            transition_table=self._table,
            actor=actor,
            reason=reason,
        )

    def dispatch(
        self,
        entity_id: int,
        actor: str = "operator",
        reason: str = "",
    ) -> str | None:
        """Specialised ``classified → dispatched`` transition that also
        publishes a cross-product event when the ticket is module-tagged
        for the P2 channel subsystem.

        Returns the published event name (``"channel.incident.create"``)
        if the ticket's module == ``"channel"``; otherwise ``None``.

        The cross-product subscriber is registered by
        :func:`itops.common.integration.register_default_subscribers`
        which is called once at module import. Calling ``dispatch`` does
        **not** roll back the state transition if the subscriber raises —
        the bus catches and logs the failure (see
        :class:`itops.common.events.EventBus` docstring).
        """

        self.apply(
            entity_id=entity_id,
            from_state="classified",
            to_state="dispatched",
            actor=actor,
            reason=reason,
        )

        # Read back the ticket row to learn the module. Local import keeps
        # machine.py from pulling db.py at module import time.
        from sqlmodel import Session, select

        from itops.common.db import Ticket, get_engine
        from itops.common.events import event_bus

        eng = get_engine()
        with Session(eng) as session:
            row = session.get(Ticket, entity_id)
            if row is None:
                return None
            module = row.module
            vendor = row.vendor
            intake_uuid = row.intake_uuid
            priority = row.priority

        if module != "channel":
            return None

        payload = {
            "ticket_id": entity_id,
            "intake_uuid": intake_uuid,
            "vendor": vendor,
            "priority": priority,
            "actor": actor,
            "reason": reason,
        }
        event_bus.publish("channel.incident.create", payload)
        return "channel.incident.create"

    def acknowledge(
        self,
        entity_id: int,
        actor: str = "vendor",
        reason: str = "",
    ) -> None:
        """Specialised ``dispatched → acknowledged`` transition. The
        cross-product ``ticket.ack`` path is handled by the P2 side
        (channel recovers → publishes ``ticket.ack`` → this same method
        is invoked by :func:`itops.common.integration.on_ticket_ack`).
        """

        self.apply(
            entity_id=entity_id,
            from_state="dispatched",
            to_state="acknowledged",
            actor=actor,
            reason=reason,
        )


__all__ = ["TICKET_TRANSITIONS", "STATUS_LABELS", "TicketStateMachine"]
