"""StateGuard / verify_transition / apply_transition behavior."""

from __future__ import annotations

import pytest

from itops.common.db import StateLog, Ticket, init_db
from itops.common.state import (
    StateTransitionError,
    apply_transition,
    verify_transition,
)


TICKET_TRANSITIONS = {
    "intake": ["classified", "rejected", "duplicate"],
    "classified": ["assigned", "intake"],  # intake reverts on re-classify
    "assigned": ["in_progress", "classified"],
    "in_progress": ["resolved", "assigned"],
    "resolved": ["closed", "in_progress"],
    "closed": [],
    "rejected": [],
    "duplicate": [],
}


def test_verify_transition_accepts_whitelisted():
    verify_transition("ticket", 1, "intake", "classified", TICKET_TRANSITIONS)
    verify_transition("ticket", 1, "resolved", "closed", TICKET_TRANSITIONS)


def test_verify_transition_rejects_unknown_pair():
    with pytest.raises(StateTransitionError) as exc:
        verify_transition("ticket", 1, "intake", "closed", TICKET_TRANSITIONS)
    assert "E040" in str(exc.value)
    assert "intake -> closed" in str(exc.value)


def test_verify_transition_rejects_terminal_to_anywhere():
    for to_state in ["intake", "in_progress", "resolved"]:
        with pytest.raises(StateTransitionError):
            verify_transition("ticket", 1, "closed", to_state, TICKET_TRANSITIONS)


def test_verify_transition_uses_explicit_table_not_module_global():
    """verify_transition must consult the passed-in table, not module state."""
    custom = {"intake": ["processed"]}
    verify_transition("ticket", 1, "intake", "processed", custom)
    with pytest.raises(StateTransitionError):
        verify_transition("ticket", 1, "intake", "classified", custom)


def test_apply_transition_persists_state_log_and_row(tmp_path):
    init_db()
    from sqlmodel import Session
    from itops.common.db import get_engine

    eng = get_engine()
    with Session(eng) as s:
        s.add(Ticket(intake_uuid="u1", source="cli", raw_text="x"))
        s.commit()
        ticket_id = s.exec(__import__("sqlmodel").select(Ticket).where(Ticket.intake_uuid == "u1")).one().id

    apply_transition(
        entity="ticket",
        entity_id=ticket_id,
        from_state="intake",
        to_state="classified",
        transition_table=TICKET_TRANSITIONS,
        actor="tester",
        reason="unit test",
    )

    with Session(eng) as s:
        row = s.get(Ticket, ticket_id)
        assert row.status == "classified"
        log = s.exec(__import__("sqlmodel").select(StateLog).where(StateLog.entity_id == ticket_id)).all()
        assert len(log) == 1
        assert log[0].from_state == "intake"
        assert log[0].to_state == "classified"
        assert log[0].actor == "tester"


def test_apply_transition_illegal_does_not_persist(tmp_path):
    init_db()
    from sqlmodel import Session
    from itops.common.db import get_engine

    eng = get_engine()
    with Session(eng) as s:
        s.add(Ticket(intake_uuid="u2", source="cli", raw_text="x"))
        s.commit()
        tid = s.exec(__import__("sqlmodel").select(Ticket).where(Ticket.intake_uuid == "u2")).one().id

    with pytest.raises(StateTransitionError):
        apply_transition(
            entity="ticket",
            entity_id=tid,
            from_state="intake",
            to_state="closed",
            transition_table=TICKET_TRANSITIONS,
        )

    with Session(eng) as s:
        row = s.get(Ticket, tid)
        assert row.status == "intake"  # unchanged
        log = s.exec(__import__("sqlmodel").select(StateLog).where(StateLog.entity_id == tid)).all()
        assert log == []  # no audit row on rejection
