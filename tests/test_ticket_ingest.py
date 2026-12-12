"""End-to-end test of the P1 ticket ingest main path (Task 3).

Covers the full chain:

    normalize_intake → RuleBasedClassifier → TicketRepository.create
    → TicketStateMachine.apply(intake → classified)
    → var/intake/<uuid>.json dump
    → SQLite row visible via get_by_intake_uuid

Plus unit-level coverage for the rules classifier, state-machine guard, and
intake normalization (text / bytes / GBK). All tests run against the per-test
isolated SQLite file from ``conftest.isolated_db``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, select

from itops.common.db import StateLog, Ticket, get_engine, init_db
from itops.common.state import StateTransitionError
from itops.ticket.cli import build_parser, cmd_ingest, cmd_list, cmd_show, main
from itops.ticket.ingest import Intake, normalize_intake
from itops.ticket.machine import (
    STATUS_LABELS,
    TICKET_TRANSITIONS,
    TicketStateMachine,
)
from itops.ticket.rules import (
    MODULE_KEYWORDS,
    PRIORITY_KEYWORDS,
    VENDOR_KEYWORDS,
    Classification,
    RuleBasedClassifier,
)
from itops.ticket.store import DuplicateTicketError, TicketRepository


# ---------------------------------------------------------------------------
# normalize_intake
# ---------------------------------------------------------------------------


def test_normalize_intake_from_text_strips_crlf():
    raw = "HIS 价表变更请协助核对\r\n联系张工 ext-1234\r\n"
    intake = normalize_intake(raw=raw, source="cli")
    assert intake.source == "cli"
    assert "\r" not in intake.raw_text
    assert intake.raw_text.endswith("联系张工 ext-1234")
    assert "HIS 价表变更请协助核对" in intake.subject
    assert len(intake.raw_sha256) == 64
    assert len(intake.intake_uuid) == 36  # UUIDv4


def test_normalize_intake_is_idempotent_for_same_text():
    raw = "PACS 阅片卡顿，影响门诊 立刻处理"
    a = normalize_intake(raw=raw, source="cli")
    b = normalize_intake(raw=raw, source="cli")
    assert a.intake_uuid == b.intake_uuid
    assert a.raw_sha256 == b.raw_sha256
    # different source should still produce different UUID (idempotency is
    # scoped per source+message_id)
    c = normalize_intake(raw=raw, source="imap", message_id="msg-1")
    assert c.intake_uuid != a.intake_uuid


def test_normalize_intake_handles_gbk_bytes():
    raw_gbk = "医保对账差异 申诉材料草稿".encode("gbk")
    intake = normalize_intake(raw=raw_gbk, source="cli")
    assert "医保对账差异" in intake.raw_text
    assert intake.raw_sha256  # non-empty


def test_normalize_intake_rejects_invalid_source():
    with pytest.raises(ValueError):
        normalize_intake(raw="x", source="bogus")


def test_intake_fingerprint_ignores_timestamps():
    a = normalize_intake(raw="y", source="cli")
    b = normalize_intake(raw="y", source="cli")
    # Same raw → same fingerprint
    assert a.fingerprint() == b.fingerprint()


def test_intake_subject_clips_long_lines():
    long_line = "公告：" + ("医院信息化运维建议 " * 30)
    intake = normalize_intake(raw=long_line, source="cli")
    assert len(intake.subject) <= 121  # 120 chars + ellipsis
    assert intake.subject.endswith("…") or len(intake.subject) <= 120


def test_intake_subject_empty_body_falls_back_to_placeholder():
    intake = normalize_intake(raw="   \n\n  ", source="cli")
    assert intake.subject == "(空)"


# ---------------------------------------------------------------------------
# RuleBasedClassifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,vendor,module,priority",
    [
        ("HIS 价表变更请协助核对，联系张工 ext-1234", "his-vendor-a", "tech", "P3"),
        ("his-b 核心宕机，全院挂号瘫痪", "his-vendor-b", "opd", "P0"),
        ("电子病历住院病区打不开，影响病房", "emr-vendor-a", "ipd", "P3"),
        ("PACS 阅片影像加载慢", "pacs-vendor-a", "tech", "P3"),
        ("LIS 检验危急值告警失败", "lis-vendor-a", "tech", "P3"),
        ("医保 DRG 对账差异需要申诉", "insurance-platform", "insurance", "P3"),
        ("接口 HL7 mllp 丢包，请求协助", "unknown", "channel", "P3"),
        ("一些完全无关的咨询文字", "unknown", "other", "P3"),
    ],
)
def test_rule_based_classifier_covers_dimensions(raw, vendor, module, priority):
    intake = normalize_intake(raw=raw, source="cli")
    cls = RuleBasedClassifier().classify(intake)
    assert cls.vendor == vendor, f"raw={raw!r} hits={cls.hits}"
    assert cls.module == module, f"raw={raw!r} hits={cls.hits}"
    assert cls.priority == priority, f"raw={raw!r} hits={cls.hits}"


def test_rule_based_classifier_records_hits_for_audit():
    intake = normalize_intake(raw="HIS 价表变更，联系张工 ext-1234", source="cli")
    cls = RuleBasedClassifier().classify(intake)
    assert "vendor" in cls.hits
    assert "module" in cls.hits or cls.module == "other"
    # hits values are regex source strings — they must be JSON-serializable
    json.dumps(cls.as_dict())


def test_rule_based_classifier_priority_p0_trumps_p1():
    """When a body mixes P0 + P1 keywords, P0 (full outage) must win."""

    intake = normalize_intake(
        raw="PACS 影像系统全院 down，今天立刻处理", source="cli"
    )
    cls = RuleBasedClassifier().classify(intake)
    assert cls.priority == "P0"


# ---------------------------------------------------------------------------
# TicketStateMachine
# ---------------------------------------------------------------------------


def test_state_machine_allows_canonical_transitions():
    sm = TicketStateMachine()
    assert sm.can_transition("intake", "classified")
    assert sm.can_transition("classified", "dispatched")
    assert sm.can_transition("dispatched", "acknowledged")
    assert sm.can_transition("acknowledged", "resolved")
    assert sm.can_transition("resolved", "archived")


def test_state_machine_rejects_skipping_states():
    sm = TicketStateMachine()
    with pytest.raises(StateTransitionError):
        sm.require_transition(from_state="intake", to_state="dispatched")
    with pytest.raises(StateTransitionError):
        sm.require_transition(from_state="intake", to_state="resolved")


def test_state_machine_terminal_states_are_sinks():
    sm = TicketStateMachine()
    for terminal in ("archived", "rejected", "duplicate"):
        for target in ("intake", "classified", "resolved", "dispatched", "acknowledged"):
            assert not sm.can_transition(terminal, target)


def test_state_machine_status_labels_cover_all_states():
    for state in TICKET_TRANSITIONS:
        assert state in STATUS_LABELS


# ---------------------------------------------------------------------------
# TicketRepository
# ---------------------------------------------------------------------------


def test_repository_create_persists_row_and_dump(tmp_path):
    init_db()
    intake = normalize_intake(raw="LIS 检验危急值告警失败", source="cli")
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    row = repo.create(intake, status="intake")
    assert row.id is not None
    assert row.intake_uuid == intake.intake_uuid
    assert row.status == "intake"
    # var/intake/<uuid>.json was written
    dump_path = tmp_path / "intake" / f"{intake.intake_uuid}.json"
    assert dump_path.exists()
    body = json.loads(dump_path.read_text(encoding="utf-8"))
    assert body["intake_uuid"] == intake.intake_uuid
    assert body["source"] == "cli"
    assert "LIS 检验危急值告警失败" in body["raw_text"]


def test_repository_duplicate_intake_returns_existing(tmp_path):
    init_db()
    intake = normalize_intake(raw="duplicate body", source="cli")
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    first = repo.create(intake, status="intake")
    second = repo.create(intake, status="intake")
    # Idempotent re-ingest: same row, same id, no new row written.
    assert second.id == first.id
    assert second.intake_uuid == first.intake_uuid
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1


def test_repository_message_id_dedup_returns_existing(tmp_path):
    init_db()
    intake_a = normalize_intake(
        raw="body A", source="imap", message_id="<msg-001@example.invalid>"
    )
    intake_b = normalize_intake(
        raw="body B (same upstream message, body slightly different due to re-fetch)",
        source="imap",
        message_id="<msg-001@example.invalid>",
    )
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    first = repo.create(intake_a, status="intake")
    second = repo.create(intake_b, status="intake")
    # Same Message-ID → same row returned, no duplicate.
    assert second.id == first.id
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1


def test_repository_update_classification_stamps_vendor_module_priority(tmp_path):
    init_db()
    intake = normalize_intake(raw="PACS 阅片慢", source="cli")
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    row = repo.create(intake, status="intake")
    assert row.vendor is None
    updated = repo.update_classification(
        row.id or 0, vendor="pacs-vendor-a", module="tech", priority="P3"
    )
    assert updated.vendor == "pacs-vendor-a"
    assert updated.module == "tech"
    assert updated.priority == "P3"
    # row should be readable by intake_uuid
    again = repo.get_by_intake_uuid(intake.intake_uuid)
    assert again is not None
    assert again.priority == "P3"


def test_repository_get_by_message_id_finds_cli_ingest(tmp_path):
    init_db()
    intake = normalize_intake(
        raw="webhook test body", source="http", message_id="req-12345"
    )
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    repo.create(intake, status="intake")
    found = repo.get_by_message_id("http", "req-12345")
    assert found is not None
    assert found.intake_uuid == intake.intake_uuid
    assert found.source == "http"


def test_repository_list_recent_orders_by_updated_at(tmp_path):
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    ids = []
    for body in ("alpha", "beta", "gamma"):
        intake = normalize_intake(raw=body, source="cli")
        row = repo.create(intake, status="intake")
        ids.append(row.id)
    rows = repo.list_recent(limit=10)
    assert len(rows) == 3
    # most recent first
    assert rows[0].raw_text.startswith("gamma")


# ---------------------------------------------------------------------------
# End-to-end: cmd_ingest
# ---------------------------------------------------------------------------


def test_cmd_ingest_end_to_end_persists_classified_ticket(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(
        ["ingest", "HIS 价表变更请协助核对，联系张工 ext-1234"]
    )
    rc = cmd_ingest(args)
    assert rc == 0
    captured = capsys.readouterr()
    # structured table summary printed
    assert "已上墙" in captured.out
    assert "his-vendor-a" in captured.out
    assert "classified" in captured.out
    # ticket should be persisted as classified
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    assert rows[0].status == "classified"
    assert rows[0].vendor == "his-vendor-a"
    # body "HIS 价表变更请协助核对" has no 门诊/挂号/收费 keyword, so module
    # falls to ``tech`` via the ``his`` standalone pattern.
    assert rows[0].module == "tech"
    # body has no P0/P1/P2 keyword, so priority is the default P3.
    assert rows[0].priority == "P3"
    # state_log should record the intake → classified transition
    with Session(eng) as s:
        log_rows = s.exec(select(StateLog)).all()
    assert len(log_rows) == 1
    assert log_rows[0].from_state == "intake"
    assert log_rows[0].to_state == "classified"
    assert log_rows[0].actor == "cli-ingest"


def test_cmd_ingest_idempotent_for_repeat_calls(tmp_path, capsys):
    init_db()
    body = "PACS 阅片影像加载慢，影响门诊，请尽快处理"
    args1 = build_parser().parse_args(["ingest", body])
    rc1 = cmd_ingest(args1)
    assert rc1 == 0
    args2 = build_parser().parse_args(["ingest", body])
    rc2 = cmd_ingest(args2)
    assert rc2 == 0
    captured = capsys.readouterr()
    # The cmd_ingest dedupe path now reports a hit via the dedupe tool
    # itself ("去重命中") and does not raise DuplicateTicketError; the
    # CLI prints the match score and keeps a single DB row.
    assert "去重命中" in captured.out
    # only one row in DB
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1


def test_cmd_ingest_no_transition_keeps_intake_status(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(
        ["ingest", "--no-transition", "DRG 对账异常先观察"]
    )
    rc = cmd_ingest(args)
    assert rc == 0
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    assert rows[0].status == "intake"
    # no state_log row created
    with Session(eng) as s:
        log_rows = s.exec(select(StateLog)).all()
    assert log_rows == []


def test_cmd_ingest_json_output_contains_classification(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(
        ["ingest", "--json", "LIS 检验危急值告警失败，请立刻处理"]
    )
    rc = cmd_ingest(args)
    assert rc == 0
    captured = capsys.readouterr()
    # rich.console.print_json writes to stdout
    payload = json.loads(captured.out)
    assert payload["ticket"]["vendor"] == "lis-vendor-a"
    assert payload["ticket"]["module"] == "tech"
    # ``立刻`` matches the P1 keyword list (default P3 only fires when no
    # P0/P1/P2 keyword is present).
    assert payload["ticket"]["priority"] == "P1"
    assert payload["classifier"]["engine"] == "rule_based"


def test_cmd_ingest_rejects_empty_text(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(["ingest", "   "])
    rc = cmd_ingest(args)
    assert rc == 3  # BAD_USAGE


def test_cmd_ingest_rejects_missing_file(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(["ingest", "--file", str(tmp_path / "nope.txt")])
    rc = cmd_ingest(args)
    assert rc == 3  # BAD_USAGE


# ---------------------------------------------------------------------------
# End-to-end: cmd_list / cmd_show
# ---------------------------------------------------------------------------


def test_cmd_list_shows_recent_tickets(tmp_path, capsys):
    init_db()
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    for body in ("alpha ticket", "beta ticket", "gamma ticket"):
        intake = normalize_intake(raw=body, source="cli")
        repo.create(intake, status="intake")
    args = build_parser().parse_args(["list", "-n", "10"])
    rc = cmd_list(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "alpha ticket" in out
    assert "beta ticket" in out
    assert "gamma ticket" in out


def test_cmd_list_empty_shows_placeholder(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(["list"])
    rc = cmd_list(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "暂无工单" in out


def test_cmd_show_returns_full_intake_json_from_disk(tmp_path, capsys):
    init_db()
    intake = normalize_intake(
        raw="PACS 阅片卡顿\n第二行\n第三行",
        source="cli",
        message_id="cli-msg-001",
    )
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    repo.create(intake, status="intake")
    args = build_parser().parse_args(
        [
            "show",
            intake.intake_uuid,
            "--from-disk",
            "--dump-dir",
            str(tmp_path / "intake"),
        ]
    )
    rc = cmd_show(args)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["intake_uuid"] == intake.intake_uuid
    assert payload["source"] == "cli"
    assert "PACS 阅片卡顿" in payload["raw_text"]


def test_cmd_show_returns_db_row_when_no_disk_flag(tmp_path, capsys):
    init_db()
    intake = normalize_intake(raw="病案首页编码需要协助", source="cli")
    repo = TicketRepository(intake_dump_dir=tmp_path / "intake")
    repo.create(intake, status="intake")
    args = build_parser().parse_args(["show", intake.intake_uuid])
    rc = cmd_show(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["intake_uuid"] == intake.intake_uuid
    assert "raw_text_head" in payload
    assert "病案首页编码需要协助" in payload["raw_text_head"]


def test_cmd_show_unknown_intake_uuid_returns_db_error(tmp_path, capsys):
    init_db()
    args = build_parser().parse_args(["show", "00000000-0000-0000-0000-000000000000"])
    rc = cmd_show(args)
    assert rc == 50  # DATABASE


# ---------------------------------------------------------------------------
# `main()` entry point
# ---------------------------------------------------------------------------


def test_main_dispatches_ingest_subcommand(tmp_path, capsys):
    init_db()
    rc = main(["ingest", "医保对账差异 申诉材料草稿"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "已上墙" in out
    assert "insurance-platform" in out


def test_main_requires_subcommand():
    with pytest.raises(SystemExit):
        main([])


def test_build_parser_prog_is_itops_ticket():
    parser = build_parser()
    assert parser.prog == "itops ticket"
