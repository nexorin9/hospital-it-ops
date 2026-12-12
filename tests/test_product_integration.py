"""Cross-product glue tests (P1 ↔ P2).

These tests verify that the in-process event bus wires the two products
together as the spec requires:

* P1 ticket dispatch (with ``module == 'channel'``) → publishes
  ``channel.incident.create`` → P2 side writes an incident draft
  placeholder + an audit row in ``state_log``.
* P2 channel recover → publishes ``ticket.ack`` → P1 side advances
  any related ``module == 'channel'`` ticket from ``dispatched`` to
  ``acknowledged``.

Both cross-product events are wired by
:mod:`itops.common.integration`, which registers the default
subscribers at module-import time. The ``isolated_db`` fixture in
``conftest.py`` is autouse and points the DB at ``tmp_path`` for every
test, so the writes never collide with the real ``var/state.sqlite``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.channel.machine import ChannelStateMachine
from itops.common.db import Channel, StateLog, Ticket, get_engine, init_db
from itops.ticket.machine import TicketStateMachine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_ticket(
    *,
    intake_uuid: str,
    vendor: str = "pacs-vendor-a",
    module: str = "channel",
    status: str = "classified",
    priority: str = "P1",
    raw_text: str = "pacs 接口丢包，HL7 消息通道心跳断了",
) -> int:
    """Insert a Ticket row directly in the desired status, return its id.

    The state machine rejects arbitrary inserts, so we plant a row in
    the target status (e.g. ``classified`` for a dispatch test). The
    :class:`TicketStateMachine` then performs the next legal move.
    """

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        row = Ticket(
            intake_uuid=intake_uuid,
            source="cli",
            raw_text=raw_text,
            vendor=vendor,
            module=module,
            priority=priority,
            status=status,
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        assert row.id is not None
        return int(row.id)


def _seed_channel(
    *,
    channel_id: str,
    vendor: str = "pacs-vendor-a",
    status: str = "resuming",
) -> int:
    """Insert a Channel row in the target status, return its id."""

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        row = Channel(
            channel_id=channel_id,
            vendor=vendor,
            status=status,
        )
        s.add(row)
        s.commit()
        s.refresh(row)
        assert row.id is not None
        return int(row.id)


@pytest.fixture
def draft_dir(tmp_path, monkeypatch):
    """Point ``ITOPS_DRAFT_DIR`` at a tmp_path so draft writes are
    isolated per-test."""

    d = tmp_path / "incidents"
    monkeypatch.setenv("ITOPS_DRAFT_DIR", str(d))
    monkeypatch.setenv("ITOPS_CHANNEL_BINDING", "pacs-link")
    # The integration module captured ``_DRAFT_DIR`` at import time, so
    # we also patch the module-level constant to match.
    from itops.common import integration as integ

    integ._DRAFT_DIR = d
    return d


# ---------------------------------------------------------------------------
# P1 → P2: dispatch → draft
# ---------------------------------------------------------------------------


def test_ticket_dispatch_publishes_event_and_creates_p2_draft(draft_dir):
    """A P1 ticket with ``module='channel'`` that transitions to
    ``dispatched`` should:

    * publish ``channel.incident.create`` (verified by side-effects —
      draft file + audit row — since the bus is a facade);
    * cause a JSON draft file to be written under
      ``ITOPS_DRAFT_DIR``;
    * cause a non-state ``state_log`` audit row tagged
      ``draft_from_ticket`` to be inserted.
    """

    ticket_id = _seed_ticket(
        intake_uuid="intake-pacs-001",
        vendor="pacs-vendor-a",
        module="channel",
        status="classified",
    )

    event_name = TicketStateMachine().dispatch(
        entity_id=ticket_id,
        actor="dispatcher",
        reason="PACS 接口告警自动分派",
    )
    assert event_name == "channel.incident.create"

    # 1. The ticket row itself is now in ``dispatched``.
    eng = get_engine()
    with Session(eng) as s:
        row = s.get(Ticket, ticket_id)
        assert row is not None
        assert row.status == "dispatched"

    # 2. A draft file landed in the test's draft dir.
    files = sorted(Path(draft_dir).glob("*.json"))
    assert files, "expected at least one incident draft file"
    body = files[-1].read_text(encoding="utf-8")
    assert '"kind": "incident_draft_placeholder"' in body
    assert '"channel_id": "pacs-link"' in body
    assert f'"ticket_id": {ticket_id}' in body
    assert '"vendor": "pacs-vendor-a"' in body

    # 3. An audit row was recorded.
    with Session(eng) as s:
        rows = s.exec(
            select(StateLog).where(StateLog.entity_type == "channel")
        ).all()
    draft_rows = [r for r in rows if "draft_from_ticket" in (r.reason or "")]
    assert draft_rows, "expected a draft_from_ticket state_log row"
    assert draft_rows[0].from_state == "draft"
    assert draft_rows[0].to_state == "draft"
    assert f"ticket_id={ticket_id}" in draft_rows[0].reason


def test_ticket_dispatch_with_non_channel_module_does_not_publish():
    """A P1 ticket whose ``module != 'channel'`` should publish no
    event and create no draft — the cross-product glue is opt-in.
    """

    ticket_id = _seed_ticket(
        intake_uuid="intake-emr-002",
        vendor="emr-vendor-a",
        module="emr",
        status="classified",
        raw_text="电子病历书写问题",
    )

    event_name = TicketStateMachine().dispatch(
        entity_id=ticket_id,
        actor="dispatcher",
        reason="EMR 流程审批",
    )
    # No cross-product event for non-channel tickets.
    assert event_name is None

    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "channel",
                StateLog.reason.like("%draft_from_ticket%"),
            )
        ).all()
    assert rows == [], "no draft rows should exist for non-channel tickets"


# ---------------------------------------------------------------------------
# P2 → P1: recover → ack
# ---------------------------------------------------------------------------


def test_channel_recover_advances_related_dispatched_ticket(draft_dir):
    """A P2 channel transitioning ``resuming → recovered`` should
    publish ``ticket.ack`` and the P1 subscriber should advance the
    matching dispatched ticket to ``acknowledged``.
    """

    # Seed a dispatched channel ticket first.
    ticket_id = _seed_ticket(
        intake_uuid="intake-pacs-007",
        vendor="pacs-vendor-a",
        module="channel",
        status="dispatched",
    )
    # And a channel in ``resuming`` ready to be recovered.
    channel_pk = _seed_channel(
        channel_id="pacs-link",
        vendor="pacs-vendor-a",
        status="resuming",
    )

    event_name = ChannelStateMachine().recover(
        entity_id=channel_pk,
        actor="resume-daemon",
        reason="upstream heartbeat recovered",
    )
    assert event_name == "ticket.ack"

    eng = get_engine()
    with Session(eng) as s:
        # 1. The channel row is now ``recovered``.
        ch = s.get(Channel, channel_pk)
        assert ch is not None
        assert ch.status == "recovered"
        # 2. The related ticket is now ``acknowledged``.
        tk = s.get(Ticket, ticket_id)
        assert tk is not None
        assert tk.status == "acknowledged"
        # 3. The transition shows up in the audit log with the auto-ack marker.
        rows = s.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == ticket_id,
            )
        ).all()
    ack_rows = [r for r in rows if r.to_state == "acknowledged"]
    assert ack_rows, "expected at least one ack transition row"
    assert "auto-ack from channel" in (ack_rows[-1].reason or "")


def test_channel_recover_without_pending_ticket_does_not_error(draft_dir):
    """Recovering a channel when no related ticket is in
    ``dispatched`` is a no-op on the P1 side: the bus subscriber
    returns ``transitioned=False`` but does not raise."""

    # No related ticket — only a channel row.
    channel_pk = _seed_channel(
        channel_id="lis-link",
        vendor="lis-vendor-a",
        status="resuming",
    )

    event_name = ChannelStateMachine().recover(
        entity_id=channel_pk,
        actor="resume-daemon",
        reason="no matching ticket expected",
    )
    assert event_name == "ticket.ack"

    eng = get_engine()
    with Session(eng) as s:
        ch = s.get(Channel, channel_pk)
        assert ch is not None
        assert ch.status == "recovered"
