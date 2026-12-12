"""Cross-product event subscribers wiring P1 ↔ P2.

This module registers the two default subscribers that turn the in-process
event bus into a *facade* between the two products:

``channel.incident.create`` (P1 → P2)
    Fired when a P1 ticket transitions ``classified → dispatched`` and
    its ``module == "channel"``. The P2 handler writes a draft file
    under ``var/draft/incidents/<channel_id>_<intake_uuid>.json`` and
    appends a synthetic ``state_log`` row (entity_type=channel,
    from_state=``"draft"`` → to_state=``"draft"`` is intentionally
    rejected by :class:`StateGuard` so we instead use
    :func:`_record_draft_state_log` which inserts a *non-state*
    audit row tagged ``reason`` like ``draft_from_ticket``). This
    preserves the audit chain without bypassing the state machine.

``ticket.ack`` (P2 → P1)
    Fired when a P2 channel transitions ``resuming → recovered``. The
    P1 handler locates the oldest ticket whose ``module == "channel"``
    and ``status == "dispatched"`` *and* whose ``vendor`` matches the
    recovered channel's ``vendor`` (soft binding — the P1 schema
    carries no FK to ``channels``). If such a ticket exists, it is
    advanced ``dispatched → acknowledged`` via the state machine.

Both handlers are best-effort. The bus catches their exceptions (see
:class:`itops.common.events.EventBus`) and the originating state
transition is never rolled back — the bus is a facade, the
``state_log`` is the source of truth.

The default subscribers are registered **once** at module import
time. Tests that need a clean bus must call
:func:`itops.common.events.event_bus.reset` (or pass a fresh
``EventBus`` instance). Re-registration via
:func:`register_default_subscribers` is a no-op (idempotent).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import Session, select

from itops.common.db import Channel, ChannelResumeState, StateLog, Ticket, get_engine
from itops.common.events import event_bus
from itops.common.state import StateTransitionError, apply_transition

log = logging.getLogger("itops.integration")

_DRAFT_DIR = Path(os.environ.get("ITOPS_DRAFT_DIR", "var/draft/incidents"))

# ---------------------------------------------------------------------------
# Subscriber helpers
# ---------------------------------------------------------------------------


def _record_draft_state_log(
    *,
    channel_pk: int,
    ticket_id: int,
    intake_uuid: str,
    vendor: str | None,
    priority: str | None,
    actor: str,
    reason: str,
) -> int | None:
    """Append a non-state audit row marking the P2 draft creation.

    We deliberately do **not** call :func:`apply_transition` because no
    real state change happened on the channel — the channel may still be
    ``healthy`` or ``failed`` and we do not want to fabricate a
    transition. The ``state_log`` row is the audit chain ("this draft
    was created in response to this ticket"); the schema
    ``entity_type='channel'`` and ``from_state == to_state == 'draft'``
    marks it as a *marker*, not a transition. ``StateGuard`` is bypassed
    here on purpose — see module docstring.

    Returns the new ``state_log.id`` or ``None`` on failure (we
    swallow DB errors because the bus is best-effort).
    """

    eng = get_engine()
    try:
        with Session(eng) as session:
            row = StateLog(
                entity_type="channel",
                entity_id=channel_pk or 0,
                from_state="draft",
                to_state="draft",
                actor=actor or "ticket.dispatch",
                reason=(
                    f"draft_from_ticket ticket_id={ticket_id} "
                    f"intake_uuid={intake_uuid} "
                    f"vendor={vendor or ''} priority={priority or ''} "
                    f"reason={reason[:300]}"
                )[:500],
            )
            session.add(row)
            session.commit()
            session.refresh(row)
            return int(row.id) if row.id is not None else None
    except Exception as exc:  # noqa: BLE001
        log.warning("draft state_log insert failed: %s", exc)
        return None


def _write_incident_draft_file(
    *,
    channel_id: str | None,
    vendor: str | None,
    ticket_id: int,
    intake_uuid: str,
    priority: str | None,
    reason: str,
) -> Path | None:
    """Write a JSONL incident draft file under ``var/draft/incidents/``.

    The file is a *placeholder* — the operator still has to call
    ``itops channel incident draft`` to render the real ``.eml`` and
    ``itops channel incident send --draft … --confirm`` to dispatch
    via SMTP. The placeholder exists so the P1 → P2 cross-product
    chain has a durable, file-system-visible artifact that the audit
    team can grep (``grep X-Draft var/draft/incidents/*.json``).
    """

    try:
        _DRAFT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        stem = (channel_id or "channel") + "_" + (intake_uuid[:8] if intake_uuid else str(ticket_id))
        out = _DRAFT_DIR / f"{stem}_{ts}.json"
        payload = {
            "kind": "incident_draft_placeholder",
            "channel_id": channel_id,
            "vendor": vendor,
            "ticket_id": ticket_id,
            "intake_uuid": intake_uuid,
            "priority": priority,
            "reason": reason,
            "ts": ts,
        }
        out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("incident draft file write failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# P1 → P2: channel.incident.create
# ---------------------------------------------------------------------------


def on_channel_incident_create(payload: dict) -> dict:
    """Default P2 subscriber: when a P1 channel-tagged ticket is
    dispatched, create a P2 incident draft placeholder + audit row.

    The handler returns a small dict so tests can assert on the side
    effects (draft file path + state_log id). Production code may
    ignore the return value.
    """

    ticket_id = int(payload.get("ticket_id", 0))
    intake_uuid = str(payload.get("intake_uuid", ""))
    vendor = payload.get("vendor")
    priority = payload.get("priority")
    actor = str(payload.get("actor", "ticket.dispatch"))
    reason = str(payload.get("reason", ""))

    channel_id = _infer_channel_id(vendor=vendor, ticket_id=ticket_id)
    channel_pk = _ensure_channel_row(channel_id=channel_id, vendor=vendor)
    state_log_id = _record_draft_state_log(
        channel_pk=channel_pk or 0,
        ticket_id=ticket_id,
        intake_uuid=intake_uuid,
        vendor=vendor,
        priority=priority,
        actor=actor,
        reason=reason,
    )
    draft_path = _write_incident_draft_file(
        channel_id=channel_id,
        vendor=vendor,
        ticket_id=ticket_id,
        intake_uuid=intake_uuid,
        priority=priority,
        reason=reason,
    )
    log.info(
        "channel.incident.create: ticket_id=%d channel_id=%s draft=%s state_log_id=%s",
        ticket_id,
        channel_id,
        draft_path,
        state_log_id,
    )
    return {
        "channel_id": channel_id,
        "channel_pk": channel_pk,
        "draft_path": str(draft_path) if draft_path else None,
        "state_log_id": state_log_id,
    }


def _infer_channel_id(*, vendor: str | None, ticket_id: int) -> str:
    """Pick a channel_id to associate with the new draft.

    Heuristic (SSOT-free — overridable by the test fixtures via
    ``ITOPS_CHANNEL_BINDING`` env or by directly subscribing a custom
    handler):

    * if ``ITOPS_CHANNEL_BINDING`` env is set, use it (operator override
      for predictable end-to-end tests);
    * else use ``"<vendor>-link"`` if ``vendor`` looks like a
      ``*-vendor-*`` slug (e.g. ``pacs-vendor-a`` → ``pacs-link``);
    * else fall back to ``"draft-channel"``.
    """

    override = os.environ.get("ITOPS_CHANNEL_BINDING")
    if override:
        return override
    if vendor and vendor.endswith(tuple("abcdefghijklmnopqrstuvwxyz")):
        # crude: keep the prefix up to the first "-vendor-" suffix.
        marker = "-vendor-"
        idx = vendor.find(marker)
        if idx > 0:
            return vendor[:idx] + "-link"
    return "draft-channel"


def _ensure_channel_row(*, channel_id: str, vendor: str | None) -> int | None:
    """Create the channel row on demand (or fetch existing PK).

    Many P1 tickets are dispatched before the P2 channel has been
    observed by the heartbeat daemon (the operator files the ticket
    first; the channel then drops to ``failed`` minutes later). We
    still want a stable FK target for the draft state_log row, so we
    upsert a stub row here. The status is left at the default
    ``healthy`` — this is a metadata row, not a state event.
    """

    eng = get_engine()
    try:
        with Session(eng) as session:
            row = session.exec(
                select(Channel).where(Channel.channel_id == channel_id)
            ).first()
            if row is None:
                row = Channel(channel_id=channel_id, vendor=vendor, status="healthy")
                session.add(row)
                session.commit()
                session.refresh(row)
            return int(row.id) if row.id is not None else None
    except Exception as exc:  # noqa: BLE001
        log.warning("ensure_channel_row(%s) failed: %s", channel_id, exc)
        return None


# ---------------------------------------------------------------------------
# P2 → P1: ticket.ack
# ---------------------------------------------------------------------------


def on_ticket_ack(payload: dict) -> dict:
    """Default P1 subscriber: when a P2 channel recovers, advance any
    related dispatched ticket to ``acknowledged``.

    Returns a dict with ``matched_ticket_id`` (or ``None``) so tests can
    assert without scraping the audit log. The transition itself
    raises on illegal moves (e.g. ticket already resolved) — those
    exceptions are caught by the bus and logged, never propagated.
    """

    channel_pk = payload.get("channel_pk")
    channel_id = payload.get("channel_id")
    vendor = payload.get("vendor")
    actor = str(payload.get("actor", "channel.recover"))
    reason = str(payload.get("reason", ""))

    ticket_id = _find_pending_channel_ticket(vendor=vendor, channel_id=channel_id)
    if ticket_id is None:
        log.info(
            "ticket.ack: no pending ticket matched channel_id=%s vendor=%s",
            channel_id,
            vendor,
        )
        return {"matched_ticket_id": None, "transitioned": False}

    try:
        from itops.ticket.machine import TicketStateMachine

        sm = TicketStateMachine()
        sm.acknowledge(
            entity_id=ticket_id,
            actor=actor or "channel.recover",
            reason=(
                f"auto-ack from channel#{channel_id} pk={channel_pk} "
                f"vendor={vendor} {reason}"
            )[:500],
        )
        log.info(
            "ticket.ack: ticket_id=%d → acknowledged (channel_id=%s vendor=%s)",
            ticket_id,
            channel_id,
            vendor,
        )
        return {"matched_ticket_id": ticket_id, "transitioned": True}
    except StateTransitionError as exc:
        # E.g. ticket already resolved (bounce-back) — log and move on.
        log.warning("ticket.ack transition rejected: %s", exc)
        return {"matched_ticket_id": ticket_id, "transitioned": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        log.warning("ticket.ack transition failed: %s", exc)
        return {"matched_ticket_id": ticket_id, "transitioned": False, "error": str(exc)}


def _find_pending_channel_ticket(
    *, vendor: str | None, channel_id: str | None
) -> int | None:
    """Locate the oldest dispatched ticket bound to this channel.

    Binding priority:

    1. ``ITOPS_TICKET_BINDING`` env override (lets the test fixture
       pin a specific ticket_id without relying on the vendor heuristic).
    2. The P1 schema has no FK to ``channels``, so we approximate by
       ``module == "channel"`` + matching ``vendor``. This is a soft
       binding — it works for the round-009 release because the
       classifiers and the P2 channel_id convention both share the
       ``<system>-vendor-<x>`` ↔ ``<system>-<side>`` mapping. A future
       round may add a proper ``tickets.channel_id`` column.
    3. Fallback: any dispatched ticket with ``module == "channel"``
       and matching the channel_id prefix (e.g. ticket on
       ``pacs-vendor-a`` matches channel_id ``pacs-link`` if the
       :func:`_infer_channel_id` heuristic was used).
    """

    override = os.environ.get("ITOPS_TICKET_BINDING")
    if override:
        try:
            return int(override)
        except ValueError:
            log.warning("ITOPS_TICKET_BINDING not an int: %s", override)

    eng = get_engine()
    with Session(eng) as session:
        # Try vendor match first
        if vendor:
            row = session.exec(
                select(Ticket)
                .where(
                    Ticket.module == "channel",
                    Ticket.vendor == vendor,
                    Ticket.status == "dispatched",
                )
                .order_by(Ticket.id.asc())
            ).first()
            if row is not None and row.id is not None:
                return int(row.id)

        # Fallback: module match (operator may have re-tagged the ticket)
        if channel_id:
            prefix = channel_id.split("-")[0] if "-" in channel_id else channel_id
            row = session.exec(
                select(Ticket)
                .where(
                    Ticket.module == "channel",
                    Ticket.status == "dispatched",
                )
                .order_by(Ticket.id.asc())
            ).first()
            if row is not None and row.id is not None:
                # Only return if vendor prefix matches — else the match
                # is too loose (e.g. pacs ticket matched against lis
                # channel).
                if row.vendor and prefix and row.vendor.startswith(prefix):
                    return int(row.id)

    return None


# ---------------------------------------------------------------------------
# Subscriber registration
# ---------------------------------------------------------------------------

_REGISTRY_KEY = "_itops_default_subscribers_registered"


def register_default_subscribers() -> bool:
    """Register the two default subscribers. Idempotent."""

    if getattr(event_bus, _REGISTRY_KEY, False):
        return False
    event_bus.subscribe("channel.incident.create", on_channel_incident_create)
    event_bus.subscribe("ticket.ack", on_ticket_ack)
    setattr(event_bus, _REGISTRY_KEY, True)
    log.info("default cross-product subscribers registered")
    return True


def unregister_default_subscribers() -> None:
    """Remove the default subscribers. Test-only helper."""

    event_bus.unsubscribe("channel.incident.create", on_channel_incident_create)
    event_bus.unsubscribe("ticket.ack", on_ticket_ack)
    if hasattr(event_bus, _REGISTRY_KEY):
        delattr(event_bus, _REGISTRY_KEY)


# Eagerly register at import time so the cross-product glue is live
# the moment the FastAPI app boots or the CLI fires. Tests that need
# a clean bus may call :func:`unregister_default_subscribers` in
# conftest.
register_default_subscribers()


__all__ = [
    "on_channel_incident_create",
    "on_ticket_ack",
    "register_default_subscribers",
    "unregister_default_subscribers",
]
