"""State machine guard. Single chokepoint: never silently change status."""

from __future__ import annotations

import logging
import sqlite3
from typing import Iterable, Mapping

from sqlalchemy.exc import IntegrityError

from sqlmodel import Session, select

from itops.common.db import StateLog, get_engine
from itops.common.errors import format_error

log = logging.getLogger("itops.state")


class StateTransitionError(RuntimeError):
    """Raised when a state change violates the transition table."""


class StateGuard:
    """Stateless helper that wraps ``verify_transition`` and writes audit log."""

    @staticmethod
    def verify_transition(
        entity: str,
        entity_id: int,
        from_state: str,
        to_state: str,
        transition_table: Mapping[str, Iterable[str]],
        actor: str = "system",
        reason: str = "",
    ) -> None:
        """Raise :class:`StateTransitionError` if the transition isn't whitelisted.

        Side-effect: append a row to ``state_log`` table even for rejected
        attempts? No — rejected attempts MUST NOT modify state_log; only allowed
        transitions record success rows.

        Security audit pipeline (Task #41)
        ----------------------------------

        On illegal transition we **always** append a row to ``alerts``
        (actor / entity / from / to / reason / ts). This is fast (single
        INSERT) and gives the audit team a durable record of "who tried
        to do what" even if the operator never runs the CLI again.

        We also opportunistically call
        :func:`itops.common.alerts.notify_webhook_if_threshold` which
        no-ops unless the trailing 1h count already crossed the
        threshold. The webhook push is **best-effort** — failure is
        logged at WARNING and swallowed, because a flaky webhook must
        never be allowed to mask a legitimate state-machine rejection.

        Both side effects are wrapped in a single try/except so a
        broken audit layer (DB down, webhook DNS failure, …) cannot
        turn a rejected attempt into an accepted one.
        """

        allowed = set(transition_table.get(from_state, ()))
        if to_state not in allowed:
            err = format_error(
                "E040",
                f"{entity}#{entity_id} cannot transition {from_state} -> {to_state} (allowed: {sorted(allowed) or '∅'})",
            )
            log.warning("illegal transition rejected: %s", err)

            # --- Security audit side effects (best-effort, never raise) ---
            try:
                # Local import keeps `state.py` importable even before
                # `alerts.py` is fully wired (alerts.py only needs db.py,
                # which state.py already imports above, so this is cheap).
                from itops.common.alerts import (
                    AlertsRepository,
                    AlertsRepositoryError,
                    notify_webhook_if_threshold,
                )

                try:
                    AlertsRepository.insert(
                        entity_type=entity,
                        entity_id=entity_id,
                        from_state=from_state,
                        to_state=to_state,
                        actor=actor or "system",
                        reason=err,
                    )
                except AlertsRepositoryError as exc:
                    log.warning("alerts insert failed: %s", exc)

                # The threshold check happens inside notify_…; it's a
                # no-op when the trailing-1h count is below 10. We do
                # not retry on network failure — the next legal or
                # illegal transition will pick up the slack.
                result = notify_webhook_if_threshold()
                if result.sent:
                    log.info(
                        "alerts webhook pushed count=%d threshold=%d status=%d",
                        result.count, result.threshold, result.status_code,
                    )
            except Exception as exc:  # pragma: no cover - defensive
                log.warning("alert pipeline side-effect failed: %s", exc)

            raise StateTransitionError(err)


def verify_transition(
    entity: str,
    entity_id: int,
    from_state: str,
    to_state: str,
    transition_table: Mapping[str, Iterable[str]],
) -> None:
    """Module-level convenience wrapper."""

    StateGuard.verify_transition(entity, entity_id, from_state, to_state, transition_table)


def apply_transition(
    *,
    entity: str,
    entity_id: int,
    from_state: str,
    to_state: str,
    transition_table: Mapping[str, Iterable[str]],
    actor: str = "system",
    reason: str = "",
) -> None:
    """Verify + persist. Raises on illegal transition; never silently mutates state."""

    StateGuard.verify_transition(entity, entity_id, from_state, to_state, transition_table, actor, reason)
    eng = get_engine()
    with Session(eng) as session:
        # Append state_log first
        session.add(
            StateLog(
                entity_type=entity,
                entity_id=entity_id,
                from_state=from_state,
                to_state=to_state,
                actor=actor,
                reason=reason[:500] if reason else "",
            )
        )
        # Update the source row
        if entity == "ticket":
            from itops.common.db import Ticket  # local import to avoid cycle

            row = session.get(Ticket, entity_id)
            if row is None:
                raise StateTransitionError(f"ticket#{entity_id} not found")
            row.status = to_state
        elif entity == "channel":
            from itops.common.db import Channel

            row = session.get(Channel, entity_id)
            if row is None:
                raise StateTransitionError(f"channel#{entity_id} not found")
            row.status = to_state
        else:
            raise StateTransitionError(f"unknown entity type {entity!r}")
        try:
            session.commit()
        except IntegrityError as exc:  # pragma: no cover - safety net
            raise StateTransitionError(format_error("E050", str(exc))) from exc


__all__ = ["StateGuard", "StateTransitionError", "verify_transition", "apply_transition"]
