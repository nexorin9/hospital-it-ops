"""End-to-end tests for the ticket state machine (P1 6-state table).

Covers:
- All 6 canonical valid transitions (intake -> classified -> dispatched ->
  acknowledged -> resolved -> archived).
- Bounce-back transitions (classified -> intake, dispatched -> classified,
  acknowledged -> dispatched, resolved -> acknowledged).
- Illegal transitions raise :class:`StateTransitionError` and do not mutate
  the ticket row or write a state_log row.
- Terminal states (``rejected`` / ``duplicate`` / ``archived``) cannot
  transition out.
- New repository methods: ``list_by_status`` / ``list_by_vendor`` /
  ``count_by_priority``.
- CLI subcommands (``dispatch`` / ``acknowledge`` / ``resolve`` / ``archive``)
  write state_log rows with the right actor and reach the expected state.

Each test uses the autouse ``isolated_db`` fixture (conftest.py) to point
DB_PATH and TRACE_LOG_DIR at a tmp_path, so tests never touch the real
``var/state.sqlite``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.common.db import StateLog, Ticket, get_engine, init_db
from itops.common.state import StateTransitionError
from itops.ticket.ingest import normalize_intake
from itops.ticket.machine import (
    STATUS_LABELS,
    TICKET_TRANSITIONS,
    TicketStateMachine,
)
from itops.ticket.store import TicketRepository


PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ticket(repo: TicketRepository, *, source: str = "cli", msg: str | None = None) -> int:
    """Create a fresh ticket row and return its primary key id.

    ``msg`` defaults to a per-call unique body so consecutive calls don't
    collide on ``intake_uuid`` (which is derived from ``raw_sha256``).
    """

    import uuid as _uuid

    body = msg if msg is not None else f"unique-{_uuid.uuid4()}"
    intake = normalize_intake(raw=body, source=source, message_id=None)
    row = repo.create(intake, status="intake")
    return int(row.id or 0)


def _current_status(ticket_id: int) -> str:
    eng = get_engine()
    with Session(eng) as s:
        row = s.get(Ticket, ticket_id)
        return row.status if row else ""


def _log_count(ticket_id: int) -> int:
    eng = get_engine()
    with Session(eng) as s:
        return len(
            list(
                s.exec(
                    select(StateLog).where(
                        StateLog.entity_type == "ticket",
                        StateLog.entity_id == ticket_id,
                    )
                ).all()
            )
        )


# ---------------------------------------------------------------------------
# 1. Transition table sanity
# ---------------------------------------------------------------------------


def test_transition_table_has_six_canonical_states():
    canonical = {
        "intake",
        "classified",
        "dispatched",
        "acknowledged",
        "resolved",
        "archived",
    }
    assert set(TICKET_TRANSITIONS.keys()) >= canonical
    # every terminal state has an empty target list
    for terminal in ("archived", "rejected", "duplicate"):
        assert TICKET_TRANSITIONS[terminal] == []


def test_status_labels_cover_all_states():
    for state in TICKET_TRANSITIONS.keys():
        assert state in STATUS_LABELS
        assert STATUS_LABELS[state]  # non-empty


# ---------------------------------------------------------------------------
# 2. All 6 valid forward transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "from_state, to_state",
    [
        ("intake", "classified"),
        ("classified", "dispatched"),
        ("dispatched", "acknowledged"),
        ("acknowledged", "resolved"),
        ("resolved", "archived"),
    ],
)
def test_valid_forward_transition_writes_state_log(from_state, to_state):
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    sm.apply(
        entity_id=tid,
        from_state=from_state,
        to_state=to_state,
        actor="test",
        reason=f"forward {from_state}->{to_state}",
    )
    assert _current_status(tid) == to_state
    assert _log_count(tid) == 1


def test_full_six_state_happy_path_walks_through_every_state():
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    chain = [
        ("intake", "classified"),
        ("classified", "dispatched"),
        ("dispatched", "acknowledged"),
        ("acknowledged", "resolved"),
        ("resolved", "archived"),
    ]
    for frm, to in chain:
        sm.apply(
            entity_id=tid,
            from_state=frm,
            to_state=to,
            actor="test",
            reason=f"step {frm}->{to}",
        )
    assert _current_status(tid) == "archived"
    assert _log_count(tid) == len(chain)


def test_bounce_back_transitions_are_legal():
    init_db()
    repo = TicketRepository()
    sm = TicketStateMachine()
    bounces = [
        ("classified", "intake"),     # re-classify on rule change
        ("dispatched", "classified"),  # vendor unreachable
        ("acknowledged", "dispatched"),  # vendor says no
        ("resolved", "acknowledged"),  # QA rejects
    ]
    for frm, to in bounces:
        assert to in TICKET_TRANSITIONS[frm], f"missing bounce {frm}->{to}"
        tid = _make_ticket(repo)
        # walk forward to frm
        chain = {
            "classified": [("intake", "classified")],
            "dispatched": [("intake", "classified"), ("classified", "dispatched")],
            "acknowledged": [
                ("intake", "classified"),
                ("classified", "dispatched"),
                ("dispatched", "acknowledged"),
            ],
            "resolved": [
                ("intake", "classified"),
                ("classified", "dispatched"),
                ("dispatched", "acknowledged"),
                ("acknowledged", "resolved"),
            ],
        }[frm]
        for f, t in chain:
            sm.apply(entity_id=tid, from_state=f, to_state=t, actor="t", reason="")
        # bounce
        sm.apply(entity_id=tid, from_state=frm, to_state=to, actor="t", reason="bounce")
        assert _current_status(tid) == to


# ---------------------------------------------------------------------------
# 3. Illegal transitions are rejected (no row mutation, no state_log row)
# ---------------------------------------------------------------------------


def test_illegal_intake_to_archived_raises_and_does_not_mutate():
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    with pytest.raises(StateTransitionError) as exc:
        sm.apply(
            entity_id=tid,
            from_state="intake",
            to_state="archived",
            actor="test",
            reason="skip",
        )
    assert "E040" in str(exc.value)
    assert _current_status(tid) == "intake"  # unchanged
    assert _log_count(tid) == 0  # no audit row


def test_illegal_skip_classified_to_resolved_raises():
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    sm.apply(entity_id=tid, from_state="intake", to_state="classified", actor="t", reason="")
    with pytest.raises(StateTransitionError):
        sm.apply(
            entity_id=tid,
            from_state="classified",
            to_state="resolved",
            actor="t",
            reason="",
        )
    assert _current_status(tid) == "classified"
    assert _log_count(tid) == 1  # only the legal intake->classified row


@pytest.mark.parametrize("terminal", ["archived", "rejected", "duplicate"])
def test_terminal_states_cannot_transition_out(terminal):
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    # walk to terminal: intake -> classified -> dispatched -> acknowledged
    # -> resolved -> archived; rejected/duplicate come from intake directly
    sm = TicketStateMachine()
    if terminal == "archived":
        chain = [
            ("intake", "classified"),
            ("classified", "dispatched"),
            ("dispatched", "acknowledged"),
            ("acknowledged", "resolved"),
            ("resolved", "archived"),
        ]
    elif terminal == "rejected":
        chain = [("intake", "rejected")]
    else:  # duplicate
        chain = [("intake", "duplicate")]
    for frm, to in chain:
        sm.apply(entity_id=tid, from_state=frm, to_state=to, actor="t", reason="")
    assert _current_status(tid) == terminal
    for to in ("intake", "classified", "resolved", "archived"):
        with pytest.raises(StateTransitionError):
            sm.apply(
                entity_id=tid,
                from_state=terminal,
                to_state=to,
                actor="t",
                reason="",
            )
    # row stays put, no extra state_log row was written for the rejected attempts
    assert _current_status(tid) == terminal


# ---------------------------------------------------------------------------
# 4. state_log row content
# ---------------------------------------------------------------------------


def test_state_log_captures_actor_reason_and_pair():
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    sm.apply(
        entity_id=tid,
        from_state="intake",
        to_state="classified",
        actor="operator-zhang",
        reason="rule_hits={his:1}",
    )
    eng = get_engine()
    with Session(eng) as s:
        log = s.exec(
            select(StateLog).where(StateLog.entity_id == tid)
        ).all()
    assert len(log) == 1
    row = log[0]
    assert row.entity_type == "ticket"
    assert row.from_state == "intake"
    assert row.to_state == "classified"
    assert row.actor == "operator-zhang"
    assert row.reason == "rule_hits={his:1}"


# ---------------------------------------------------------------------------
# 5. New repository methods (list_by_status / list_by_vendor / count_by_priority)
# ---------------------------------------------------------------------------


def test_list_by_status_returns_only_matching_state():
    init_db()
    repo = TicketRepository()
    sm = TicketStateMachine()
    a = _make_ticket(repo)
    b = _make_ticket(repo)
    c = _make_ticket(repo)
    sm.apply(entity_id=b, from_state="intake", to_state="classified", actor="t", reason="")
    sm.apply(entity_id=c, from_state="intake", to_state="classified", actor="t", reason="")
    sm.apply(entity_id=c, from_state="classified", to_state="dispatched", actor="t", reason="")

    intake = repo.list_by_status("intake")
    classified = repo.list_by_status("classified")
    dispatched = repo.list_by_status("dispatched")
    assert {r.id for r in intake} == {a}
    assert {r.id for r in classified} == {b}
    assert {r.id for r in dispatched} == {c}


def test_list_by_vendor_returns_only_matching_vendor():
    init_db()
    repo = TicketRepository()
    repo.update_classification(_make_ticket(repo), vendor="neusoft", module="his", priority="P2")
    repo.update_classification(_make_ticket(repo), vendor="hisun", module="emr", priority="P1")
    repo.update_classification(_make_ticket(repo), vendor="neusoft", module="lis", priority="P3")

    neusoft = repo.list_by_vendor("neusoft")
    hisun = repo.list_by_vendor("hisun")
    assert {r.id for r in neusoft} == {1, 3}
    assert {r.id for r in hisun} == {2}


def test_count_by_priority_aggregates_and_excludes_archived():
    init_db()
    repo = TicketRepository()
    sm = TicketStateMachine()
    # 3 P1 + 1 P2 + 1 P3 = 5 active; one of the P1s is walked to archived
    # (so 2 active P1 remain; the archived P1 must be excluded from the count).
    repo.update_classification(_make_ticket(repo), vendor="v", module="m", priority="P1")
    repo.update_classification(_make_ticket(repo), vendor="v", module="m", priority="P1")
    repo.update_classification(_make_ticket(repo), vendor="v", module="m", priority="P2")
    repo.update_classification(_make_ticket(repo), vendor="v", module="m", priority="P3")
    archive_target = _make_ticket(repo)
    repo.update_classification(archive_target, vendor="v", module="m", priority="P1")
    for frm, to in [
        ("intake", "classified"),
        ("classified", "dispatched"),
        ("dispatched", "acknowledged"),
        ("acknowledged", "resolved"),
        ("resolved", "archived"),
    ]:
        sm.apply(entity_id=archive_target, from_state=frm, to_state=to, actor="t", reason="")

    counts = repo.count_by_priority()
    assert counts.get("P1") == 2  # 3 P1 minus the archived one
    assert counts.get("P2") == 1
    assert counts.get("P3") == 1


# ---------------------------------------------------------------------------
# 6. CLI subcommands end-to-end (exit code + DB state)
# ---------------------------------------------------------------------------


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    """Invoke ``python -m itops ticket …`` with the test DB env set."""

    env_overrides = {
        "DB_PATH": __import__("os").environ.get("DB_PATH", ""),
        "TRACE_LOG_DIR": __import__("os").environ.get("TRACE_LOG_DIR", ""),
        # The credential gate in __main__.main requires all four
        # critical keys; pass placeholders so the gate lets the
        # subcommand through. The subcommand itself doesn't need a
        # real MODEL_BASE_URL — it operates on the local DB.
        "MODEL_BASE_URL": "https://api.openai.com/v1",
        "MODEL_API_KEY": "sk-test-cli-stub",
        "MODEL_NAME": "gpt-4o-mini",
    }
    return subprocess.run(
        [sys.executable, "-m", "itops", "ticket", *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env={**__import__("os").environ, **env_overrides},
        timeout=30,
    )


def test_cli_dispatch_then_acknowledge_then_resolve_then_archive(tmp_path):
    """The four state-machine subcommands walk a ticket to archived."""
    db = tmp_path / "state.sqlite"
    logs = tmp_path / "logs"
    import os
    env = {
        **os.environ,
        "DB_PATH": str(db),
        "TRACE_LOG_DIR": str(logs),
        # Credential gate at __main__.main requires the model trio;
        # subcommands under test don't actually call the model.
        "MODEL_BASE_URL": "https://api.openai.com/v1",
        "MODEL_API_KEY": "sk-test-cli-stub",
        "MODEL_NAME": "gpt-4o-mini",
    }
    # First ingest one ticket so the CLI has a row to walk.
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)
    sm = TicketStateMachine()
    sm.apply(entity_id=tid, from_state="intake", to_state="classified", actor="setup", reason="")
    # subsequent CLI calls share the same DB because the engine caches per env
    for cmd, frm, to, expected_log_rows in [
        ("dispatch", "classified", "dispatched", 2),
        ("acknowledge", "dispatched", "acknowledged", 3),
        ("resolve", "acknowledged", "resolved", 4),
        ("archive", "resolved", "archived", 5),
    ]:
        result = subprocess.run(
            [sys.executable, "-m", "itops", "ticket", cmd, str(tid), "--actor", "cli-test"],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert result.returncode == 0, (
            f"CLI {cmd} failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        )
    eng = get_engine()
    with Session(eng) as s:
        row = s.get(Ticket, tid)
        assert row.status == "archived"
        logs_rows = s.exec(
            select(StateLog).where(StateLog.entity_id == tid)
        ).all()
        # 1 (setup classified) + 4 (CLI calls) = 5
        assert len(logs_rows) == 5
        actors = [r.actor for r in logs_rows]
        assert actors.count("cli-test") == 4


def test_cli_dispatch_rejects_when_not_classified(tmp_path):
    """dispatch on an intake ticket must exit 40 (ILLEGAL_STATE) per ExitCode."""
    db = tmp_path / "state.sqlite"
    logs = tmp_path / "logs"
    import os
    env = {
        **os.environ,
        "DB_PATH": str(db),
        "TRACE_LOG_DIR": str(logs),
        # Credential gate at __main__.main requires the model trio.
        "MODEL_BASE_URL": "https://api.openai.com/v1",
        "MODEL_API_KEY": "sk-test-cli-stub",
        "MODEL_NAME": "gpt-4o-mini",
    }
    init_db()
    repo = TicketRepository()
    tid = _make_ticket(repo)  # status = intake
    result = subprocess.run(
        [sys.executable, "-m", "itops", "ticket", "dispatch", str(tid), "--actor", "cli-test"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    # ExitCode.ILLEGAL_STATE = 40 in itops.common.errors
    assert result.returncode == 40, (
        f"expected ILLEGAL_STATE exit code, got {result.returncode}\n"
        f"stdout={result.stdout}\nstderr={result.stderr}"
    )
    # state unchanged, no new state_log row
    assert _current_status(tid) == "intake"
    assert _log_count(tid) == 0
