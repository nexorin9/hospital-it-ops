"""Tests for :meth:`itops.channel.mllp.MLLPClient.send_with_retry`.

What this module verifies:

* **ACK path** — a server that replies with ``AA`` lets the first
  attempt succeed; ``MLLPSendOutcome.success`` is True, ``attempts == 1``,
  and no ``dead_letter`` row is created.
* **NACK path** — a server that always replies with ``AE`` exhausts
  ``max_attempts`` retries; ``MLLPSendOutcome.success`` is False,
  ``kind == AckKind.NACK``, ``attempts == max_attempts``, a row is
  inserted into ``dead_letter`` (idempotent on
  ``(channel_id, message_id)``), and the channel transitions to
  ``failed`` (valid from ``healthy``).
* **Timeout / connection-error path** — a server that accepts then
  closes without responding (the ``silent`` mode triggers the same
  ``MLLPConnectionError`` that a true ``read_timeout_s`` would) causes
  ``send_with_retry`` to record a ``dead_letter`` row with
  ``retry_count == 1`` and transition the channel to ``resuming``
  (valid from ``failed`` only — the test pre-seeds the channel in
  ``failed`` state, mirroring how the production ResumeDaemon would
  leave the row after a previous NACK exhaustion).

The three tests together lock in the three-state contract of the
production P2 channel: ACK → success; NACK → ``failed``; timeout →
``resuming``. The test names map 1:1 to the channel-side states
plumbed into the audit / alert pipeline.
"""

from __future__ import annotations

import socket
from pathlib import Path
from textwrap import dedent

import pytest

from itops.channel.mllp import (
    MLLPClient,
    MLLPConfig,
    MLLPSendOutcome,
    AckKind,
)
from itops.channel.store import ChannelRepository
from itops.common.db import StateLog, get_engine, init_db
from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server


def _state_log_rows(entity_id: int, entity_type: str = "channel") -> list[StateLog]:
    """Return state_log rows for an entity, oldest first (test helper)."""

    from sqlmodel import Session, select

    eng = get_engine()
    with Session(eng) as session:
        return list(
            session.exec(
                select(StateLog)
                .where(StateLog.entity_id == entity_id)
                .where(StateLog.entity_type == entity_type)
                .order_by(StateLog.ts.asc())
            ).all()
        )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo():
    init_db()
    return ChannelRepository(log_dir=Path("/tmp"))


def _free_port() -> int:
    """Return a TCP port that was free at the time of the call.

    Using ``port=0`` is the most robust way to let the OS pick, but the
    threaded mock server's ``server.server_address`` is the only
    authoritative source. The helper exists so the tests stay readable
    when the fixtures below want to assert on a port range.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ---------------------------------------------------------------------------
# 1) ACK path — first try succeeds
# ---------------------------------------------------------------------------


def test_send_with_retry_ack_succeeds_no_dead_letter(repo):
    """AA on the first attempt: success=True, no dead_letter row."""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        client = MLLPClient(
            config=MLLPConfig(
                host=server.host,
                port=server.port,
                heartbeat_s=60.0,
            )
        )
        repo.upsert(channel_id="pacs-his", vendor="PACS")
        try:
            outcome = client.send_with_retry(
                b"MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ORM^O01|"
                b"ORD-ACK-001|P|2.5\rPID|1||EX001\r",
                channel_id="pacs-his",
                message_id="ORD-ACK-001",
                max_attempts=3,
                min_seconds=0.001,
                max_seconds=0.002,
            )
        finally:
            client.close()
    finally:
        stop_mock_server(server)

    assert isinstance(outcome, MLLPSendOutcome)
    assert outcome.success is True
    assert outcome.kind is AckKind.ACK
    assert outcome.attempts == 1
    assert outcome.dead_letter_id is None
    assert outcome.final_state is None
    assert outcome.channel_id == "pacs-his"
    assert outcome.message_id == "ORD-ACK-001"

    # Channel must remain in its original healthy state — no failure path
    # ran, so no state transition should have been requested.
    row = repo.get_by_channel_id("pacs-his")
    assert row is not None
    assert row.status == "healthy"
    assert repo.list_dead_letters(channel_id="pacs-his") == []


# ---------------------------------------------------------------------------
# 2) NACK path — AE 3 times → dead_letter + state=failed
# ---------------------------------------------------------------------------


def test_send_with_retry_nack_exhausted_writes_dead_letter_and_failed_state(repo):
    """AE on every attempt: success=False, dead_letter row, state=failed."""

    server = start_mock_server(port=0, fail_with="AE")
    try:
        client = MLLPClient(
            config=MLLPConfig(
                host=server.host,
                port=server.port,
                heartbeat_s=60.0,
            )
        )
        # Channel starts healthy — healthy → failed is a valid transition
        # in the 5-state machine, so the test does not need to pre-seed
        # the row into a particular state.
        repo.upsert(channel_id="lis-his", vendor="LIS")
        try:
            outcome = client.send_with_retry(
                b"MSH|^~\\&|HIS|FAC|LIS|FAC|20260101120000||ORM^O01|"
                b"ORD-NACK-001|P|2.5\rPID|1||EX001\r",
                channel_id="lis-his",
                message_id="ORD-NACK-001",
                max_attempts=3,
                min_seconds=0.001,
                max_seconds=0.002,
            )
        finally:
            client.close()
    finally:
        stop_mock_server(server)

    assert outcome.success is False
    assert outcome.kind is AckKind.NACK
    assert outcome.attempts == 3
    assert outcome.dead_letter_id is not None and outcome.dead_letter_id > 0
    assert outcome.final_state == "failed"
    assert outcome.error.startswith("NACK after 3 attempts")

    # DB-side: dead_letter row written, channel transitioned to failed.
    rows = repo.list_dead_letters(channel_id="lis-his")
    assert len(rows) == 1
    dl = rows[0]
    assert dl.channel_id == "lis-his"
    assert dl.message_id == "ORD-NACK-001"
    # First dead-letter insert: retry_count=0 (no prior row).
    assert dl.retry_count == 0
    assert "NACK" in (dl.parse_error or "")

    ch = repo.get_by_channel_id("lis-his")
    assert ch is not None
    assert ch.status == "failed"

    # State log: at least one channel transition to failed.
    history = _state_log_rows(entity_id=ch.id, entity_type="channel")
    assert any(
        h.from_state == "healthy" and h.to_state == "failed"
        for h in history
    )


# ---------------------------------------------------------------------------
# 3) Timeout / connection-error path — silent mode → retry_count=1, resuming
# ---------------------------------------------------------------------------


def test_send_with_retry_timeout_writes_dead_letter_with_retry_count_and_resuming_state(
    repo,
):
    """Peer closes mid-frame (silent mode) → dead_letter(retry_count=1) + resuming.

    The 5-state machine only allows ``resuming`` from ``failed`` (or
    ``recovered``); the test mirrors the production ResumeDaemon
    contract by pre-seeding the channel into ``failed`` so the
    transition is legal.
    """

    server = start_mock_server(port=0, fail_with="silent")
    try:
        client = MLLPClient(
            config=MLLPConfig(
                host=server.host,
                port=server.port,
                read_timeout_s=0.6,
                heartbeat_s=60.0,
            )
        )
        # Pre-seed: healthy → failed (legal). send_with_retry will then
        # ask for failed → resuming (also legal).
        repo.upsert(channel_id="emr-emr", vendor="EMR")
        repo.update_state("emr-emr", "failed", actor="setup", reason="seed for test")
        try:
            outcome = client.send_with_retry(
                b"MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ORM^O01|"
                b"ORD-TMO-001|P|2.5\rPID|1||EX001\r",
                channel_id="emr-emr",
                message_id="ORD-TMO-001",
                max_attempts=1,
                min_seconds=0.001,
                max_seconds=0.002,
            )
        finally:
            client.close()
    finally:
        stop_mock_server(server)

    # send_with_retry exhausted after one attempt (silent mode = EOF mid-frame).
    assert outcome.success is False
    assert outcome.attempts == 1
    assert outcome.kind is AckKind.UNKNOWN
    assert outcome.dead_letter_id is not None and outcome.dead_letter_id > 0
    assert outcome.final_state == "resuming"
    assert "timeout" in outcome.error or "closed" in outcome.error

    # dead_letter row must carry retry_count=1 (the timeout path's signature)
    rows = repo.list_dead_letters(channel_id="emr-emr")
    assert len(rows) == 1
    dl = rows[0]
    assert dl.channel_id == "emr-emr"
    assert dl.message_id == "ORD-TMO-001"
    assert dl.retry_count == 1
    assert dl.last_retry_at is not None
    assert "timeout" in (dl.parse_error or "").lower() or \
        "closed" in (dl.parse_error or "").lower() or \
        "conn" in (dl.parse_error or "").lower()

    # Channel transitioned failed → resuming.
    ch = repo.get_by_channel_id("emr-emr")
    assert ch is not None
    assert ch.status == "resuming"

    history = _state_log_rows(entity_id=ch.id, entity_type="channel")
    assert any(
        h.from_state == "failed" and h.to_state == "resuming"
        for h in history
    )


# ---------------------------------------------------------------------------
# 4) Idempotency: a second send_with_retry on the same message bumps retry_count
# ---------------------------------------------------------------------------


def test_send_with_retry_nack_idempotent_bumps_retry_count(repo):
    """Two consecutive failed sends for the same message bump retry_count."""

    server = start_mock_server(port=0, fail_with="AE")
    try:
        client = MLLPClient(
            config=MLLPConfig(
                host=server.host,
                port=server.port,
                heartbeat_s=60.0,
            )
        )
        repo.upsert(channel_id="pacs-his", vendor="PACS")
        try:
            payload = (
                b"MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ORM^O01|"
                b"ORD-IDEMP|P|2.5\rPID|1||EX001\r"
            )
            out1 = client.send_with_retry(
                payload,
                channel_id="pacs-his",
                message_id="ORD-IDEMP",
                max_attempts=2,
                min_seconds=0.001,
                max_seconds=0.002,
            )
            # Re-send the same message id after the first dead-letter row
            # was created. The second call should bump retry_count from 0
            # to 1 instead of inserting a new row.
            out2 = client.send_with_retry(
                payload,
                channel_id="pacs-his",
                message_id="ORD-IDEMP",
                max_attempts=2,
                min_seconds=0.001,
                max_seconds=0.002,
            )
        finally:
            client.close()
    finally:
        stop_mock_server(server)

    assert out1.dead_letter_id is not None
    assert out2.dead_letter_id == out1.dead_letter_id  # same row, not a new one

    rows = repo.list_dead_letters(channel_id="pacs-his")
    assert len(rows) == 1
    assert rows[0].retry_count == 1
    assert rows[0].last_retry_at is not None
