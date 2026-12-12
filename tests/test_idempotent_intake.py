"""P1 幂等与三键实体绑定 — Message-ID ↔ intake_uuid ↔ ticket_id.

Tasks covered:

* 5 条脱敏邮件样例（tests/fixtures/mailboxes/*.eml）可被
  :func:`itops.ticket.ingest.normalize_email_intake` 解析为合法 Intake。
* 同一 ``message_id`` 经 :class:`TicketRepository` 入站 3 次仍只产生
  1 条 ``tickets`` 行；3 次 ingest 各记一条 ``tool_calls`` 行。
* 三键绑定 Message-ID ↔ intake_uuid ↔ ticket_id 在
  ``(source, message_id)`` 维度幂等。

The five fixtures (HIS 价表 / EMR 模板 / PACS 检查 / LIS 危急值 / 医保接口)
were authored manually with sanitised hospital-IT wording; no real PHI,
no real identifiers. The only stable handle is the upstream ``Message-ID``
header, which is what the IMAP path will feed into the ingest chokepoint.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError as SAIntegrityError
from sqlmodel import Session, select

from itops.common.db import Ticket, ToolCall, get_engine, init_db
from itops.common.trace import write_tool_call_log
from itops.ticket.ingest import normalize_email_intake
from itops.ticket.store import TicketRepository


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

MAILBOX_DIR = Path(__file__).resolve().parent / "fixtures" / "mailboxes"

EXPECTED_EML_SUBJECTS = {
    "his_pricelist.eml": "HIS 价表 2026-Q1 调整通知",
    "emr_template.eml": "电子病历 模板无法打开",
    "pacs_exam.eml": "PACS 阅片 影像加载慢",
    "lis_critical_value.eml": "LIS 危急值告警失败 - 血钾",
    "insurance_interface.eml": "医保接口 调用超时",
}

EXPECTED_EML_MESSAGE_IDS = {
    "his_pricelist.eml": "<his-pricelist-2026q1-001@example-hospital.invalid>",
    "emr_template.eml": "<emr-template-2026-001@example-hospital.invalid>",
    "pacs_exam.eml": "<pacs-exam-2026-001@example-hospital.invalid>",
    "lis_critical_value.eml": "<lis-critical-2026-001@example-hospital.invalid>",
    "insurance_interface.eml": "<insurance-iface-2026-001@example-hospital.invalid>",
}


# ---------------------------------------------------------------------------
# 1. .eml fixtures parse cleanly into Intake
# ---------------------------------------------------------------------------


def test_all_five_email_fixtures_present():
    """The committed .eml fixtures must cover HIS / EMR / PACS / LIS / 医保.

    Task 14 (E2E-1) added five more fixtures covering 药房 / PACS 截图 /
    OA / 网络中断 / 重复主题 — those are present in addition to the
    five canonical ones, so this test asserts the canonical 5 are all
    present (and the directory has at least 5 files).
    """

    found = sorted(p.name for p in MAILBOX_DIR.glob("*.eml"))
    canonical = sorted(EXPECTED_EML_SUBJECTS.keys())
    missing = [n for n in canonical if n not in found]
    assert not missing, f"missing canonical fixtures: {missing}"
    assert len(found) >= 5, f"expected ≥5 .eml, got {len(found)}: {found}"


@pytest.mark.parametrize(
    "filename,expected_subject,expected_message_id",
    [
        ("his_pricelist.eml", EXPECTED_EML_SUBJECTS["his_pricelist.eml"], EXPECTED_EML_MESSAGE_IDS["his_pricelist.eml"]),
        ("emr_template.eml", EXPECTED_EML_SUBJECTS["emr_template.eml"], EXPECTED_EML_MESSAGE_IDS["emr_template.eml"]),
        ("pacs_exam.eml", EXPECTED_EML_SUBJECTS["pacs_exam.eml"], EXPECTED_EML_MESSAGE_IDS["pacs_exam.eml"]),
        ("lis_critical_value.eml", EXPECTED_EML_SUBJECTS["lis_critical_value.eml"], EXPECTED_EML_MESSAGE_IDS["lis_critical_value.eml"]),
        ("insurance_interface.eml", EXPECTED_EML_SUBJECTS["insurance_interface.eml"], EXPECTED_EML_MESSAGE_IDS["insurance_interface.eml"]),
    ],
)
def test_email_fixture_parses_to_valid_intake(filename, expected_subject, expected_message_id):
    path = MAILBOX_DIR / filename
    intake = normalize_email_intake(path, fallback_source="imap")

    # message_id is the idempotency handle for the IMAP path
    assert intake.message_id == expected_message_id, (
        f"Message-ID mismatch for {filename}: "
        f"expected {expected_message_id!r} got {intake.message_id!r}"
    )
    # source is stamped as imap (the upstream that delivered the .eml)
    assert intake.source == "imap"
    # subject header is preserved in extra so the dashboard can render
    # the original ask even when raw_text comes from a different content-type
    assert intake.extra.get("subject_header") == expected_subject
    # extra captures From / To / Date so the audit trail records who paged whom
    assert intake.extra.get("from")
    assert intake.extra.get("to")
    assert intake.extra.get("date")
    # raw_text is non-empty and UTF-8 (Chinese hospital mailers are GBK-rare
    # for subject; bodies here are explicit UTF-8)
    assert intake.raw_text.strip()
    # fingerprint is stable across re-parse
    assert len(intake.raw_sha256) == 64
    assert len(intake.intake_uuid) == 36


def test_email_fixtures_have_distinct_intake_uuids():
    """Each of the 5 fixtures must produce a distinct intake_uuid (different
    source+raw_sha256+message_id triple → different hash)."""
    seen = set()
    for name in EXPECTED_EML_SUBJECTS:
        intake = normalize_email_intake(MAILBOX_DIR / name, fallback_source="imap")
        assert intake.intake_uuid not in seen, (
            f"duplicate intake_uuid for {name}"
        )
        seen.add(intake.intake_uuid)
    assert len(seen) == 5


# ---------------------------------------------------------------------------
# 2. Same Message-ID ingested 3 times → 1 ticket, 3 tool_calls
# ---------------------------------------------------------------------------


def test_same_message_id_three_ingest_produces_one_ticket_three_tool_calls(tmp_path):
    """The P1 idempotency contract:

    * IMAP / mailbox re-delivery of the same Message-ID must NOT create
      duplicate ``tickets`` rows.
    * Each delivery attempt still records a ``tool_calls`` audit row
      so the IT engineer can see how many times the upstream re-paged.
    """
    init_db()

    fixture = MAILBOX_DIR / "lis_critical_value.eml"
    raw = fixture.read_bytes()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    rows = []
    for attempt in range(3):
        # Re-parse each time to simulate three independent IMAP fetches
        intake = normalize_email_intake(fixture, fallback_source="imap")
        # The first attempt lands as a real insert; attempts 2 and 3
        # hit the (source, message_id) idempotency lookup and return the
        # existing row unchanged.
        row = repo.create(intake, status="intake")
        rows.append(row)

        # Each attempt records an audit row in tool_calls. We vary the
        # tool_call_id so each row is independently queryable.
        write_tool_call_log(
            "ticket.dedupe",
            tool_call_id=f"dedupe-attempt-{attempt}",
            name="dedupe",
            args={"attempt": attempt, "message_id": intake.message_id},
            content={"is_duplicate": attempt > 0, "match_id": rows[0].id if attempt > 0 else None},
            ticket_id=row.id,
            latency_ms=10 + attempt,
            status="ok",
        )

    # Same Message-ID → same ticket row, same id
    first, second, third = rows
    assert first.id == second.id == third.id, (
        f"idempotency broken: {first.id} {second.id} {third.id}"
    )

    # Exactly one tickets row
    eng = get_engine()
    with Session(eng) as s:
        ticket_rows = s.exec(select(Ticket)).all()
    assert len(ticket_rows) == 1
    assert ticket_rows[0].message_id == EXPECTED_EML_MESSAGE_IDS["lis_critical_value.eml"]

    # Exactly three tool_calls rows (one per attempt)
    with Session(eng) as s:
        tool_rows = s.exec(select(ToolCall)).all()
    assert len(tool_rows) == 3, (
        f"expected 3 tool_calls rows (one per ingest attempt), got {len(tool_rows)}"
    )
    # All three are attributed to the same ticket_id
    assert {tr.ticket_id for tr in tool_rows} == {first.id}
    # tool_call_ids are unique (audit table enforces UNIQUE)
    assert {tr.tool_call_id for tr in tool_rows} == {
        "dedupe-attempt-0",
        "dedupe-attempt-1",
        "dedupe-attempt-2",
    }

    # var/intake/<uuid>.json written exactly once (the second/third
    # attempts re-parse the fixture and overwrite the same path; the
    # important invariant is that there is one intake dump per ticket)
    dump_path = tmp_path / "intake" / f"{first.intake_uuid}.json"
    assert dump_path.exists()
    body = json.loads(dump_path.read_text(encoding="utf-8"))
    assert body["message_id"] == EXPECTED_EML_MESSAGE_IDS["lis_critical_value.eml"]


# ---------------------------------------------------------------------------
# 3. Three-key entity binding: Message-ID ↔ intake_uuid ↔ ticket_id
# ---------------------------------------------------------------------------


def test_three_key_binding_message_id_to_intake_uuid_to_ticket_id(tmp_path):
    """For the IMAP path, three keys must bind 1:1:1 for the same upstream
    message:

    * upstream ``Message-ID`` header (constant across re-delivery)
    * computed ``intake_uuid`` (derived from source+raw_sha256+message_id,
      stable as long as the upstream message body is identical)
    * assigned ``ticket_id`` (the integer PK in ``tickets``)

    The test re-ingests the *same* Message-ID twice (once with the body
    fetched first, once with a re-fetched body where only ``raw_sha256``
    differs). The repository's (source, message_id) lookup is what
    guarantees binding 1:1 even when the body varies.
    """
    init_db()

    fixture = MAILBOX_DIR / "emr_template.eml"
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")

    # First fetch
    intake_a = normalize_email_intake(fixture, fallback_source="imap")
    row_a = repo.create(intake_a, status="intake")

    # Second fetch (IMAP re-delivery with a slightly different body
    # — we simulate this by appending a re-fetched trailer; Message-ID
    # stays the same so the (source, message_id) index still binds)
    eml_bytes = fixture.read_bytes()
    refetched = eml_bytes.replace(
        "请协助处理。急。".encode("utf-8"),
        "请协助处理。急。\n-- 2026-10-14 11:01 IMAP re-fetch 标记".encode("utf-8"),
    )
    intake_b = normalize_email_intake(refetched, fallback_source="imap")
    # intake_uuid DOES differ here because raw_sha256 changed — that's
    # intentional: it shows the binding chain is held by Message-ID, not
    # by raw_sha256.
    assert intake_a.intake_uuid != intake_b.intake_uuid, (
        "different body should yield different intake_uuid"
    )
    # message_id is the same (it's a header, not a body field)
    assert intake_a.message_id == intake_b.message_id

    row_b = repo.create(intake_b, status="intake")

    # Three-key binding: same Message-ID + same source → same ticket id
    assert row_a.id == row_b.id, (
        f"Message-ID binding broken: row_a.id={row_a.id} row_b.id={row_b.id}"
    )

    # The repository's lookup helpers see the same row by either key
    by_uuid = repo.get_by_intake_uuid(intake_a.intake_uuid)
    by_msgid = repo.get_by_message_id("imap", intake_a.message_id)
    assert by_uuid is not None and by_msgid is not None
    assert by_uuid.id == by_msgid.id == row_a.id

    # Only one row in the tickets table
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    # The persisted row carries the FIRST intake_uuid (idempotent
    # re-ingest does not overwrite the original)
    assert rows[0].intake_uuid == intake_a.intake_uuid


# ---------------------------------------------------------------------------
# 4. Distinct Message-IDs each get their own ticket
# ---------------------------------------------------------------------------


def test_distinct_message_ids_each_get_their_own_ticket(tmp_path):
    """Sanity: the idempotency is on the (source, message_id) key, NOT a
    blanket "never create a second row". Five different fixtures → five
    different rows, with intake_uuid, message_id, and ticket_id all
    mapping 1:1:1 across the five messages."""
    init_db()

    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    seen_keys = []
    for name in sorted(EXPECTED_EML_SUBJECTS):
        fixture = MAILBOX_DIR / name
        intake = normalize_email_intake(fixture, fallback_source="imap")
        row = repo.create(intake, status="intake")
        seen_keys.append((intake.message_id, intake.intake_uuid, row.id))

    # 5 distinct rows in the tickets table
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 5

    # All three keys are unique across the 5 messages
    msg_ids, uuids, ticket_ids = zip(*seen_keys)
    assert len(set(msg_ids)) == 5
    assert len(set(uuids)) == 5
    assert len(set(ticket_ids)) == 5

    # The repository can resolve each Message-ID back to the right row
    for msg_id, _uuid, ticket_id in seen_keys:
        found = repo.get_by_message_id("imap", msg_id)
        assert found is not None
        assert found.id == ticket_id


# ---------------------------------------------------------------------------
# 5. SQLite-side unique constraints enforce idempotency at the storage layer
# ---------------------------------------------------------------------------


def test_sqlite_unique_constraints_on_intake_uuid_and_message_id(tmp_path):
    """Even bypassing the repository, the storage layer must refuse a
    second row with the same intake_uuid or the same message_id. This
    guards against future code paths that call ``Session.add(Ticket(...))``
    directly without going through the repository's existence check."""
    init_db()
    eng = get_engine()

    base = dict(
        intake_uuid="fixed-intake-uuid-001",
        source="imap",
        message_id="<fixed-msg-001@example.invalid>",
        raw_text="body",
        status="intake",
    )

    with Session(eng) as s:
        s.add(Ticket(**base))
        s.commit()
        first_id = s.exec(select(Ticket)).first().id

    # Second insert with the same intake_uuid must fail at the DB level
    with pytest.raises((sqlite3.IntegrityError, SAIntegrityError)):
        with Session(eng) as s:
            s.add(
                Ticket(
                    **{**base, "message_id": "<different-msg@example.invalid>"}
                )
            )
            s.commit()

    # Second insert with the same message_id (different intake_uuid) also fails
    with pytest.raises((sqlite3.IntegrityError, SAIntegrityError)):
        with Session(eng) as s:
            s.add(
                Ticket(
                    **{**base, "intake_uuid": "different-intake-uuid-002"}
                )
            )
            s.commit()

    # Only the first row is present
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    assert rows[0].id == first_id
