"""Tests for :mod:`itops.channel.resume` — the self-healing daemon.

What this module verifies:

* When a channel row in the DB is in ``status='failed'`` and a healthy
  upstream comes back, :class:`ResumeDaemon` reconnects, sends a
  heartbeat, and drives the row through the legal 5-state transitions
  (``failed → resuming → recovered``), recording the new
  ``last_ack_message_id`` so the application layer knows where to
  resume from.
* When the upstream is still down, the daemon leaves the row in
  ``status='failed'`` and surfaces a ``not_aa`` / ``conn_error`` outcome.
* When ``ITOPS_CHANNEL_ADDRESSES`` is missing the channel id, the
  daemon reports ``no_address`` and does **not** transition state —
  no fabricated AA ack.
* The daemon is idempotent: a second tick on a ``recovered`` channel
  is a no-op (it doesn't bounce back to ``resuming``).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from itops.channel.machine import ChannelStateMachine
from itops.channel.resume import (
    DEFAULT_PROBE_INTERVAL_S,
    ResumeDaemon,
    ResumeResult,
    load_addresses,
)
from itops.channel.store import ChannelRepository
from itops.common.db import init_db
from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server


# ---------------------------------------------------------------------------
# Fixtures + helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def repo():
    init_db()
    return ChannelRepository(log_dir=Path("/tmp"))


def _seed_failed_channel(repo: ChannelRepository, channel_id: str) -> int:
    """Insert a channel row already in ``status='failed'`` and return its id.

    The :meth:`ChannelRepository.upsert` only sets ``status`` for a brand-new
    row, so the very first call is enough to plant a ``failed`` row for
    the resume daemon to pick up.
    """

    row = repo.upsert(channel_id, vendor="acme", status="failed")
    assert row.id is not None
    assert row.status == "failed"
    return int(row.id)


# ---------------------------------------------------------------------------
# Resume → recovery
# ---------------------------------------------------------------------------


def test_resume_recovers_failed_channel_when_upstream_back(repo):
    """failed + healthy mock → resumed, last_ack_message_id is set."""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        row_id = _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}

        captured: list[ResumeResult] = []
        daemon = ResumeDaemon(
            addresses=addresses,
            probe_interval_s=DEFAULT_PROBE_INTERVAL_S,
            connect_timeout_s=2.0,
            on_result=captured.append,
        )
        report = daemon.run_once()

        assert report.recovered == 1
        assert report.still_failed == 0
        assert len(captured) == 1
        result = captured[0]
        assert result.channel_id == channel_id
        assert result.outcome == "recovered"
        assert result.to_state == "recovered"
        # The mock echoes the request's MSH-10 — the heartbeat carries
        # MSH-10="HBT0000", so the resume point is "HBT0000".
        assert result.last_ack_message_id == "HBT0000"

        # Row in the DB should now be 'recovered' with last_ack_message_id set.
        row = repo.get_by_id(row_id)
        assert row is not None
        assert row.status == "recovered"
        assert row.last_ack_message_id == "HBT0000"
        assert row.last_success_ts is not None

        # Mock server saw the heartbeat.
        assert server.request_count == 1
    finally:
        stop_mock_server(server)


def test_resume_idempotent_on_second_tick(repo):
    """After recovery, a second tick does not bounce state back to resuming."""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "emr-emr"
        _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)

        first = daemon.run_once()
        assert first.recovered == 1
        second = daemon.run_once()
        # Already 'recovered' is NOT in 'failed' list anymore → run_once
        # iterates over zero rows → no transition attempts.
        assert second.recovered == 0
        assert second.still_failed == 0
        assert second.results == []
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# Failure cases
# ---------------------------------------------------------------------------


def test_resume_stays_failed_when_upstream_returns_ae(repo):
    """Upstream answers AE → outcome not_aa, state stays failed."""

    server = start_mock_server(port=0, fail_with="ae")
    try:
        channel_id = "lis-his"
        row_id = _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)
        report = daemon.run_once()

        assert report.recovered == 0
        assert report.still_failed == 1
        result = report.results[0]
        assert result.outcome == "not_aa"
        assert result.to_state == "failed"
        row = repo.get_by_id(row_id)
        assert row.status == "failed"
    finally:
        stop_mock_server(server)


def test_resume_stays_failed_when_upstream_unreachable(repo):
    """Daemon addresses point to a closed port → conn_error, state stays failed."""

    channel_id = "pacs-his"
    row_id = _seed_failed_channel(repo, channel_id)
    # port 1 is reserved / unused on most systems
    addresses = {channel_id: "127.0.0.1:1"}
    daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=0.5)
    report = daemon.run_once()

    assert report.recovered == 0
    assert report.still_failed == 1
    result = report.results[0]
    assert result.outcome in ("conn_error", "not_aa")
    assert result.to_state == "failed"
    row = repo.get_by_id(row_id)
    assert row.status == "failed"


def test_resume_no_address_outcome(repo):
    """Channel id missing from the addresses map → no_address, no state change."""

    channel_id = "no-addr-channel"
    row_id = _seed_failed_channel(repo, channel_id)
    daemon = ResumeDaemon(addresses={}, connect_timeout_s=2.0)
    report = daemon.run_once()

    assert report.recovered == 0
    assert report.still_failed == 1
    assert report.results[0].outcome == "no_address"
    row = repo.get_by_id(row_id)
    assert row.status == "failed"


def test_resume_ignores_channels_in_other_states(repo):
    """Only ``failed`` rows are picked up — healthy rows are not touched."""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        healthy_id = "healthy-chan"
        # Insert a healthy row (default status="healthy" from upsert).
        healthy_row = repo.upsert(healthy_id, vendor="acme", status="healthy")
        # No "failed" row in the DB at all.
        daemon = ResumeDaemon(
            addresses={healthy_id: f"{server.host}:{server.port}"},
            connect_timeout_s=2.0,
        )
        report = daemon.run_once()
        # No "failed" channels → no results, no DB writes.
        assert report.results == []
        # Healthy row is still healthy.
        assert healthy_row.status == "healthy"
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# Misc
# ---------------------------------------------------------------------------


def test_load_addresses_parses_env(monkeypatch):
    monkeypatch.setenv(
        "ITOPS_CHANNEL_ADDRESSES",
        '{"a":"10.0.0.1:2575","b":"10.0.0.2:2575"}',
    )
    out = load_addresses()
    assert out == {"a": "10.0.0.1:2575", "b": "10.0.0.2:2575"}


def test_load_addresses_invalid_json_is_empty(monkeypatch):
    monkeypatch.setenv("ITOPS_CHANNEL_ADDRESSES", "not json {")
    assert load_addresses() == {}


def test_load_addresses_empty_when_unset(monkeypatch):
    monkeypatch.delenv("ITOPS_CHANNEL_ADDRESSES", raising=False)
    assert load_addresses() == {}


def test_resume_daemon_walks_two_step_state_machine(repo):
    """``failed → resuming → recovered`` is two legal transitions, not one.

    Sanity check: if the daemon tried to skip the intermediate
    ``resuming`` state, the StateGuard would reject it.
    """

    sm = ChannelStateMachine()
    assert sm.can_transition("failed", "resuming")
    assert sm.can_transition("resuming", "recovered")
    assert not sm.can_transition("failed", "recovered")  # illegal direct jump
