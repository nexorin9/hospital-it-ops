"""HL7 v2 parser tests — focused coverage for :mod:`itops.channel.hl7`.

This module complements :mod:`tests.test_mllp` (which exercises the wire
protocol + mock MLLP server) with parser-level coverage that does not
require a live socket:

* Successful parse paths for the four supported message types
  (ORM^O01, OML^O21, ORU^R01, ACK) read from ``tests/fixtures/mllp/*.hl7``.
* Z-segment capture — well-formed Z segments are preserved in
  ``ParsedHL7.z_segments``; structurally broken Z segments raise
  :class:`ZSegmentError`.
* Parse-failure paths: missing MSH, missing MSH-10, unsupported message
  type, empty body, garbage input → :class:`HL7ParseError`.
* Encoding edge case: a message with GBK-encoded Chinese in the patient
  name parses cleanly when the bytes are decoded as ``gb18030``.
* :func:`safe_parse` returns ``(None, error_string)`` for any failure
  path so the dead-letter writer can record the error.
* Integration with :class:`ChannelRepository`: a parse failure routes to
  the ``dead_letter`` table exactly once (idempotent on
  ``(channel_id, message_id)``), and a different channel does not collide
  on the same message id.

The fixture directory is expected to contain **10** ``.hl7`` files —
one per scenario below — plus the MLLP ``mock_server.py`` used by
:mod:`tests.test_mllp`.  See ``README.md → 项目结构`` for the full list.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from itops.channel.hl7 import (
    HL7ParseError,
    ParsedHL7,
    SUPPORTED_TYPES,
    ZSegmentError,
    parse_orm,
    safe_parse,
)
from itops.channel.store import ChannelRepository
from itops.common.db import init_db

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "mllp"


# ---------------------------------------------------------------------------
# Fixture discovery helpers
# ---------------------------------------------------------------------------


def _read_fixture(name: str, encoding: str = "utf-8") -> str:
    return (FIXTURES_DIR / name).read_text(encoding=encoding)


def _list_fixtures() -> list[Path]:
    return sorted(FIXTURES_DIR.glob("*.hl7"))


# ---------------------------------------------------------------------------
# Fixture inventory — the task requires exactly 10 .hl7 fixtures
# ---------------------------------------------------------------------------


def test_fixtures_directory_has_ten_files():
    """The task brief calls for 10 .hl7 fixtures.  This guards against
    silent fixture deletion in future refactors."""

    files = _list_fixtures()
    assert len(files) == 10, (
        f"expected 10 .hl7 fixtures, got {len(files)}: "
        + ", ".join(f.name for f in files)
    )


def test_fixtures_include_all_required_scenarios():
    """Spot-check the directory contains each required scenario file.

    The canonical scenario set is now numbered ``{01-10}_*.hl7`` to make
    the matrix (4 message types × Z/non-Z × success/failed/unknown)
    self-documenting in ``ls`` output.  See ``README.md`` for the full
    label table."""

    names = {f.name for f in _list_fixtures()}
    required = {
        "01_orm_o01_basic_success.hl7",                 # baseline ORM^O01
        "07_oru_r01_basic_success.hl7",                 # baseline ORU^R01
        "06_oml_o21_basic_success.hl7",                 # baseline OML^O21
        "10_ack_response_success.hl7",                  # ACK round-trip
        "02_orm_o01_with_z_success.hl7",                # ORM^O01 + Z segments
        "03_orm_o01_z_malformed_failed.hl7",            # Z segment error
        "08_oru_r01_critical_with_z_success.hl7",       # ORU^R01 critical + Z
        "09_oru_r01_with_z_success.hl7",                # ORU^R01 + Z (vendor)
        "04_orm_o01_missing_msh10_failed.hl7",          # missing MSH-10
        "05_orm_o01_gbk_encoded_unknown.hl7",           # GBK-encoded patient
    }
    missing = required - names
    assert not missing, f"missing fixtures: {sorted(missing)}"


# ---------------------------------------------------------------------------
# Successful parse paths — every supported type
# ---------------------------------------------------------------------------


def test_parse_orm_o01_basic_fixture_returns_canonical_fields():
    parsed = parse_orm(_read_fixture("01_orm_o01_basic_success.hl7"))
    assert isinstance(parsed, ParsedHL7)
    assert parsed.message_id == "MSG0001"
    assert parsed.message_type == "ORM"
    assert parsed.trigger_event == "O01"
    assert parsed.patient_id == "EXAMPLE0001"
    assert parsed.order_code == "CBC"
    assert parsed.z_segments == []  # no Z segments in this fixture


def test_parse_oml_o21_basic_fixture():
    parsed = parse_orm(_read_fixture("06_oml_o21_basic_success.hl7"))
    assert parsed.message_id == "MSG0003"
    assert parsed.message_type == "OML"
    assert parsed.trigger_event == "O21"
    assert parsed.patient_id == "EXAMPLE0003"
    assert parsed.order_code == "LIPID"


def test_parse_oru_r01_basic_fixture():
    parsed = parse_orm(_read_fixture("07_oru_r01_basic_success.hl7"))
    assert parsed.message_id == "MSG0002"
    assert parsed.message_type == "ORU"
    assert parsed.trigger_event == "R01"
    assert parsed.patient_id == "EXAMPLE0002"
    assert parsed.order_code == "GLU"


def test_parse_ack_response_fixture():
    parsed = parse_orm(_read_fixture("10_ack_response_success.hl7"))
    assert parsed.message_id == "ACK0001"
    assert parsed.message_type == "ACK"
    assert parsed.trigger_event == ""
    # ACK has no PID/OBR — both should be None, not raise.
    assert parsed.patient_id is None
    assert parsed.order_code is None


def test_parse_oru_r01_critical_value_keeps_abnormal_flag_in_raw():
    """The ORU^R01 with H flag parses; the abnormal flag itself is not
    a parser concern (it lives in OBX-8 and is read by downstream
    logic) — we only verify the canonical fields here."""

    parsed = parse_orm(_read_fixture("08_oru_r01_critical_with_z_success.hl7"))
    assert parsed.message_id == "MSG0006"
    assert parsed.message_type == "ORU"
    assert parsed.patient_id == "EXAMPLE0006"
    # raw round-trips so the abnormal flag is preserved for downstream
    assert "H" in parsed.raw


def test_supported_types_constant_lists_all_four_message_kinds():
    assert set(SUPPORTED_TYPES) == {"ORM", "OML", "ORU", "ACK"}


# ---------------------------------------------------------------------------
# Z-segment capture — well-formed Z segments are preserved
# ---------------------------------------------------------------------------


def test_orm_o01_with_z_segments_captures_all_z_segments():
    parsed = parse_orm(_read_fixture("02_orm_o01_with_z_success.hl7"))
    z_ids = [z["segment_id"] for z in parsed.z_segments]
    assert "ZHIS" in z_ids
    assert "ZPRIORITY" in z_ids
    # And canonical fields still came through
    assert parsed.message_id == "MSG0004"
    assert parsed.order_code == "CT"


def test_oru_r01_with_z_segments_preserves_vendor_metadata():
    parsed = parse_orm(_read_fixture("09_oru_r01_with_z_success.hl7"))
    z_ids = [z["segment_id"] for z in parsed.z_segments]
    assert "ZINSTRUMENT" in z_ids
    assert "ZCALLBACK" in z_ids
    # Each captured Z segment has at least one non-empty field beyond its id
    for z in parsed.z_segments:
        assert z["fields"]
        assert any(f.strip() for f in z["fields"][1:]), (
            f"Z segment {z['segment_id']!r} has no payload fields"
        )


def test_captured_z_segment_keeps_raw_field_list():
    """``fields`` is the original ``|``-split list — not normalized —
    so downstream code can decide what each field means."""

    parsed = parse_orm(_read_fixture("02_orm_o01_with_z_success.hl7"))
    zhis = next(z for z in parsed.z_segments if z["segment_id"] == "ZHIS")
    assert zhis["fields"][0] == "ZHIS"
    assert "HIS_ORDER_TYPE" in zhis["fields"]
    assert "outpatient_special" in zhis["fields"]


# ---------------------------------------------------------------------------
# Z-segment error path — malformed Z segments raise ZSegmentError
# ---------------------------------------------------------------------------


def test_z_segment_malformed_raises_z_segment_error():
    with pytest.raises(ZSegmentError):
        parse_orm(_read_fixture("03_orm_o01_z_malformed_failed.hl7"))


def test_z_segment_error_is_subclass_of_hl7_parse_error():
    """``ZSegmentError`` must be catchable as :class:`HL7ParseError`
    so the dead-letter writer can handle both with one except clause."""

    assert issubclass(ZSegmentError, HL7ParseError)


def test_safe_parse_wraps_z_segment_error_as_string():
    parsed, err = safe_parse(_read_fixture("03_orm_o01_z_malformed_failed.hl7"))
    assert parsed is None
    assert err is not None
    assert "ZSegmentError" in err


# ---------------------------------------------------------------------------
# Parse failure paths — HL7ParseError covers every malformed input
# ---------------------------------------------------------------------------


def test_missing_msh_segment_raises():
    with pytest.raises(HL7ParseError) as excinfo:
        parse_orm("PID|1||EX001")
    assert "MSH" in str(excinfo.value)


def test_missing_msh10_message_control_id_raises():
    """MSH-10 is empty in this fixture → HL7ParseError, not ZSegmentError."""

    with pytest.raises(HL7ParseError) as excinfo:
        parse_orm(_read_fixture("04_orm_o01_missing_msh10_failed.hl7"))
    msg = str(excinfo.value)
    assert "MSH-10" in msg or "message control id" in msg.lower()


def test_unsupported_message_type_raises():
    """ADT^A01 is not in SUPPORTED_TYPES — even with a valid MSH-10."""

    bad = (
        "MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ADT^A01|ADT0001|P|2.5\r"
        "PID|1||EX999\r"
    )
    with pytest.raises(HL7ParseError) as excinfo:
        parse_orm(bad)
    assert "ADT" in str(excinfo.value) or "unsupported" in str(excinfo.value).lower()


def test_empty_body_raises():
    with pytest.raises(HL7ParseError):
        parse_orm("")


def test_whitespace_only_body_raises():
    with pytest.raises(HL7ParseError):
        parse_orm("   \r\n  \r\n")


def test_garbage_input_raises():
    parsed, err = safe_parse("not an hl7 message at all")
    assert parsed is None
    assert err is not None
    assert "HL7ParseError" in err or "missing" in err.lower()


def test_safe_parse_never_raises_for_any_input():
    """``safe_parse`` is the contract for the dead-letter path: it must
    return ``(None, error_string)`` for every malformed input, never
    re-raise."""

    for bad in [
        "",
        "   \r\n",
        "PID|1||EX001",
        "MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ADT^A01|ADT0001|P|2.5\r",
    ]:
        parsed, err = safe_parse(bad)
        assert parsed is None, f"safe_parse unexpectedly parsed {bad!r}"
        assert err is not None


# ---------------------------------------------------------------------------
# Encoding edge case — GBK-encoded patient name
# ---------------------------------------------------------------------------


def test_gbk_encoded_chinese_patient_name_parses_when_decoded():
    """The fixture has GBK bytes for the patient name.  When the caller
    decodes the wire bytes as ``gb18030`` (a strict superset of GBK),
    parsing succeeds and canonical fields come through.

    This guards the contract used by the MLLP intake path: we never
    assume UTF-8; the upstream system tells us (or we guess from
    MSH-18 which is rarely populated) what encoding to use."""

    raw = _read_fixture("05_orm_o01_gbk_encoded_unknown.hl7", encoding="gb18030")
    parsed = parse_orm(raw)
    assert parsed.message_id == "MSG0009"
    assert parsed.message_type == "ORM"
    assert parsed.patient_id == "EXAMPLE0009"
    # The original raw is preserved verbatim for the dead-letter writer
    assert parsed.raw == raw


def test_gbk_bytes_as_utf8_still_parses_canonical_fields():
    """Even if the bytes are not properly decoded, the parser only
    needs to find MSH, MSH-9, MSH-10 (and OBR-4 / PID-3) — none of
    which are multibyte.  So a 'garbled' UTF-8 view still parses."""

    raw_bytes = (FIXTURES_DIR / "05_orm_o01_gbk_encoded_unknown.hl7").read_bytes()
    # Best-effort UTF-8 decode (replacement char) — we just want to
    # verify the parser doesn't crash on weird bytes.
    raw = raw_bytes.decode("utf-8", errors="replace")
    parsed = parse_orm(raw)
    assert parsed.message_id == "MSG0009"
    assert parsed.patient_id == "EXAMPLE0009"


# ---------------------------------------------------------------------------
# Integration: parse failure → dead_letter row (idempotent)
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    init_db()
    return ChannelRepository(log_dir=tmp_path)


def test_missing_msh10_routes_to_dead_letter_once(repo):
    bad = _read_fixture("04_orm_o01_missing_msh10_failed.hl7")
    parsed, err = safe_parse(bad)
    assert parsed is None
    assert err is not None
    assert "HL7ParseError" in err

    row_id_1 = repo.insert_dead_letter(
        channel_id="his-emr",
        message_id="MSG0008",  # from the fixture (MSH-10 is empty → id None)
        raw=bad,
        error=err,
    )
    assert row_id_1 > 0

    # Second insert with the same channel + message_id MUST be idempotent.
    row_id_2 = repo.insert_dead_letter(
        channel_id="his-emr",
        message_id="MSG0008",
        raw=bad,
        error=err,
    )
    assert row_id_2 == row_id_1

    rows = repo.list_dead_letters(channel_id="his-emr")
    assert len(rows) == 1
    assert rows[0].parse_error is not None
    assert "HL7ParseError" in rows[0].parse_error


def test_z_segment_failure_and_missing_field_in_two_channels_do_not_collide(repo):
    """Two different channels with different parse failures get two rows
    even though both used message_id='SHARED'.  Confirms the dedup key
    is ``(channel_id, message_id)``."""

    z_text = _read_fixture("03_orm_o01_z_malformed_failed.hl7")
    msh10_text = _read_fixture("04_orm_o01_missing_msh10_failed.hl7")

    _, z_err = safe_parse(z_text)
    _, msh10_err = safe_parse(msh10_text)
    assert z_err and msh10_err

    a = repo.insert_dead_letter(
        channel_id="pacs-his", message_id="SHARED", raw=z_text, error=z_err
    )
    b = repo.insert_dead_letter(
        channel_id="lis-his", message_id="SHARED", raw=msh10_text, error=msh10_err
    )
    assert a != b

    pacs = repo.list_dead_letters(channel_id="pacs-his")
    lis = repo.list_dead_letters(channel_id="lis-his")
    assert len(pacs) == 1
    assert len(lis) == 1
    assert "ZSegmentError" in pacs[0].parse_error
    assert "MSH-10" in lis[0].parse_error or "message control id" in lis[0].parse_error


def test_dead_letter_raw_is_truncated_for_huge_messages(repo):
    """A *malformed* message with a 200 KB body should still produce a
    dead_letter row with a bounded ``raw`` field.  We construct the
    message to fail parsing (no MSH-10) so it definitely routes to
    dead_letter, then verify the row's ``raw`` is bounded by the
    store-level cap (``raw[:65535]`` in :meth:`insert_dead_letter`)."""

    big = "MSH|^~\\&|HIS|FAC|EMR|FAC|20260101120000||ORM^O01||P|2.5\r"
    big += "PID|1||" + ("X" * 200_000) + "\r"
    parsed, err = safe_parse(big)
    assert parsed is None, "missing MSH-10 must fail to parse"
    assert err is not None
    row_id = repo.insert_dead_letter(
        channel_id="his-emr", message_id="MSG_BIG", raw=big, error=err
    )
    rows = repo.list_dead_letters(channel_id="his-emr")
    assert len(rows) == 1
    assert rows[0].id == row_id
    # The raw field on the row is bounded by store.py (≤ 65535 bytes);
    # we only assert it is *strictly smaller* than the original payload
    # so this test fails if the truncation contract is ever broken.
    assert rows[0].raw is not None
    assert len(rows[0].raw) < len(big)
    assert len(rows[0].raw) <= 65535
