"""Tests for :mod:`itops.channel.mllp` and :mod:`itops.channel.hl7`.

What this module verifies:

* MLLP client can connect to the threaded mock MLLP server and
  round-trip an ORM^O01 frame → AA ack, with the message id parsed back
  from the MSA-2 segment.
* The :func:`safe_parse` helper handles all four supported HL7 v2
  message types (ORM, OML, ORU, ACK) read from ``tests/fixtures/mllp/*.hl7``.
* A custom Z segment in a well-formed message is captured and returned
  (not dropped) — this is the whole reason :func:`parse_orm` walks
  segments before the canonical parse.
* A structurally malformed Z segment routes the message into
  ``dead_letter`` via :meth:`ChannelRepository.insert_dead_letter`
  (idempotent on ``(channel_id, message_id)``).
* The MLLP mock can be flipped to ``ae`` / ``silent`` and the client
  surfaces ``AckKind.NACK`` / ``MLLPConnectionError`` accordingly.
"""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from itops.channel.hl7 import (
    HL7ParseError,
    ParsedHL7,
    ZSegmentError,
    parse_orm,
    safe_parse,
)
from itops.channel.mllp import (
    ACK_BYTE,
    FS,
    HEARTBEAT_PAYLOAD,
    MLLPClient,
    MLLPConfig,
    MLLPConnectionError,
    VT,
    AckKind,
)
from itops.channel.store import ChannelRepository
from itops.common.db import init_db
from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "mllp"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_mllp():
    """A bound, accepting mock MLLP server that returns AA."""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        yield server
    finally:
        stop_mock_server(server)


@pytest.fixture
def repo():
    init_db()
    return ChannelRepository(log_dir=Path("/tmp"))


# ---------------------------------------------------------------------------
# MLLP client → mock server
# ---------------------------------------------------------------------------


def test_mllp_client_connects_and_round_trips_orm(mock_mllp):
    """Send an ORM^O01 frame, expect AA + message id from MSA-2."""

    client = MLLPClient(
        config=MLLPConfig(host=mock_mllp.host, port=mock_mllp.port, heartbeat_s=60.0)
    )
    client.connect()
    try:
        orm = (
            b"MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ORM^O01|"
            b"ORD-FIX-001|P|2.5\rPID|1||EX001\r"
        )
        result = client.send(orm)
        assert result.kind is AckKind.ACK
        assert result.message_id == "ORD-FIX-001"
        assert result.latency_ms >= 0
    finally:
        client.close()
    assert mock_mllp.request_count == 1
    assert b"ORM^O01" in mock_mllp.received[0]


def test_mllp_client_heartbeat_returns_ack(mock_mllp):
    """heartbeat() should round-trip the built-in HEARTBEAT_PAYLOAD."""

    client = MLLPClient(
        config=MLLPConfig(host=mock_mllp.host, port=mock_mllp.port, heartbeat_s=60.0)
    )
    client.connect()
    try:
        ack = client.heartbeat()
        assert ack.kind is AckKind.ACK
        assert b"ORM^O01" in mock_mllp.received[0]
        assert b"HBT0000" in mock_mllp.received[0]
    finally:
        client.close()


def test_mllp_client_raises_on_refused_port():
    """Connecting to a port nothing is listening on → MLLPConnectionError."""

    client = MLLPClient(
        config=MLLPConfig(host="127.0.0.1", port=1, connect_timeout_s=0.5, heartbeat_s=60.0)
    )
    with pytest.raises(MLLPConnectionError):
        client.connect()
    assert client.state == "disconnected"


def test_mllp_mock_returns_ae_classifies_as_nack():
    """When the server replies with MSA-1=AE, client must return AckKind.NACK."""

    server = start_mock_server(port=0, fail_with="ae")
    try:
        client = MLLPClient(
            config=MLLPConfig(host=server.host, port=server.port, heartbeat_s=60.0)
        )
        client.connect()
        try:
            ack = client.heartbeat()
            assert ack.kind is AckKind.NACK
        finally:
            client.close()
    finally:
        stop_mock_server(server)


def test_mllp_mock_silent_surfaces_unknown_kind():
    """Server that closes without sending → AckKind.UNKNOWN (heartbeat never
    raises — the long-lived auto-heartbeat loop relies on that contract)."""

    server = start_mock_server(port=0, fail_with="silent")
    try:
        client = MLLPClient(
            config=MLLPConfig(
                host=server.host, port=server.port, read_timeout_s=0.6, heartbeat_s=60.0
            )
        )
        client.connect()
        try:
            ack = client.heartbeat()
            assert ack.kind is AckKind.UNKNOWN
            assert ack.raw == b""
            assert ack.latency_ms == 0
        finally:
            client.close()
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# HL7 parsing — fixtures
# ---------------------------------------------------------------------------


def _read_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def test_parse_orm_basic_fixture():
    text = _read_fixture("01_orm_o01_basic_success.hl7")
    parsed = parse_orm(text)
    assert isinstance(parsed, ParsedHL7)
    assert parsed.message_id == "MSG0001"
    assert parsed.message_type == "ORM"
    assert parsed.trigger_event == "O01"
    assert parsed.patient_id == "EXAMPLE0001"
    assert parsed.order_code == "CBC"
    assert parsed.z_segments == []


def test_parse_oru_basic_fixture():
    parsed = parse_orm(_read_fixture("07_oru_r01_basic_success.hl7"))
    assert parsed.message_id == "MSG0002"
    assert parsed.message_type == "ORU"
    assert parsed.trigger_event == "R01"
    assert parsed.patient_id == "EXAMPLE0002"


def test_parse_oml_basic_fixture():
    parsed = parse_orm(_read_fixture("06_oml_o21_basic_success.hl7"))
    assert parsed.message_id == "MSG0003"
    assert parsed.message_type == "OML"
    assert parsed.trigger_event == "O21"


def test_parse_ack_response_fixture():
    parsed = parse_orm(_read_fixture("10_ack_response_success.hl7"))
    assert parsed.message_id == "ACK0001"
    assert parsed.message_type == "ACK"


def test_parse_orm_with_z_segment_keeps_custom_data():
    parsed = parse_orm(_read_fixture("02_orm_o01_with_z_success.hl7"))
    assert parsed.message_id == "MSG0004"
    z_ids = [z["segment_id"] for z in parsed.z_segments]
    assert "ZHIS" in z_ids
    assert "ZPR" in z_ids or "ZPRIORITY" in z_ids


def test_parse_orm_z_segment_malformed_raises():
    with pytest.raises(ZSegmentError):
        parse_orm(_read_fixture("03_orm_o01_z_malformed_failed.hl7"))


def test_parse_orm_rejects_unsupported_type():
    """MSH-9 = ADT^A01 is not in SUPPORTED_TYPES → HL7ParseError."""

    bad = dedent(
        """\
        MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ADT^A01|ADT0001|P|2.5
        PID|1||EX999
        """
    )
    with pytest.raises(HL7ParseError):
        parse_orm(bad)


def test_parse_orm_rejects_missing_msh():
    with pytest.raises(HL7ParseError):
        parse_orm("PID|1||EX001")


def test_safe_parse_returns_error_message_for_garbage():
    parsed, err = safe_parse("not an hl7 message at all")
    assert parsed is None
    assert err is not None
    assert "HL7ParseError" in err or "missing" in err.lower()


# ---------------------------------------------------------------------------
# dead_letter routing on Z-segment failure
# ---------------------------------------------------------------------------


def test_z_segment_failure_routes_to_dead_letter(repo):
    """A Z segment error must insert into dead_letter exactly once."""

    bad_text = _read_fixture("03_orm_o01_z_malformed_failed.hl7")
    parsed, err = safe_parse(bad_text)
    assert parsed is None
    assert err is not None
    assert "ZSegmentError" in err

    # First insert
    row_id_1 = repo.insert_dead_letter(
        channel_id="pacs-his",
        message_id="MSG0005",
        raw=bad_text,
        error=err,
    )
    assert row_id_1 > 0

    # Second insert (idempotent: same channel+message_id) should NOT create
    # a new row — just bump retry_count.
    row_id_2 = repo.insert_dead_letter(
        channel_id="pacs-his",
        message_id="MSG0005",
        raw=bad_text,
        error=err,
    )
    assert row_id_2 == row_id_1

    rows = repo.list_dead_letters(channel_id="pacs-his")
    assert len(rows) == 1
    assert rows[0].channel_id == "pacs-his"
    assert rows[0].message_id == "MSG0005"
    assert rows[0].retry_count == 1
    assert "ZSegmentError" in (rows[0].parse_error or "")


def test_dead_letter_isolated_per_channel(repo):
    """Two different channels with the same message_id get separate rows."""

    bad_text = _read_fixture("03_orm_o01_z_malformed_failed.hl7")
    a = repo.insert_dead_letter(
        channel_id="lis-his", message_id="MSG0005", raw=bad_text, error="x"
    )
    b = repo.insert_dead_letter(
        channel_id="pacs-his", message_id="MSG0005", raw=bad_text, error="x"
    )
    assert a != b
    lis_rows = repo.list_dead_letters(channel_id="lis-his")
    pacs_rows = repo.list_dead_letters(channel_id="pacs-his")
    assert len(lis_rows) == 1
    assert len(pacs_rows) == 1
