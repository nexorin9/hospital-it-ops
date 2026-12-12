"""Ticket subsystem (P1 — informator intake & classification).

Exposes:

- :func:`normalize_intake`  — turn raw text/file/stdin into a normalized Intake
- :class:`RuleBasedClassifier` — deterministic vendor/module/priority assignment
- :func:`TICKET_TRANSITIONS` / :class:`TicketStateMachine` — 6-state state machine
- :class:`TicketRepository` — SQLite-backed CRUD with idempotency keys
- :mod:`itops.ticket.cli` — `python -m itops ticket ingest` subcommand
"""

from itops.ticket.ingest import Intake, normalize_intake  # noqa: F401
from itops.ticket.machine import (  # noqa: F401
    TICKET_TRANSITIONS,
    TicketStateMachine,
)
from itops.ticket.rules import (  # noqa: F401
    MODULE_KEYWORDS,
    PRIORITY_KEYWORDS,
    VENDOR_KEYWORDS,
    Classification,
    RuleBasedClassifier,
)
from itops.ticket.store import TicketRepository  # noqa: F401

__all__ = [
    "Intake",
    "normalize_intake",
    "TICKET_TRANSITIONS",
    "TicketStateMachine",
    "MODULE_KEYWORDS",
    "PRIORITY_KEYWORDS",
    "VENDOR_KEYWORDS",
    "Classification",
    "RuleBasedClassifier",
    "TicketRepository",
]
