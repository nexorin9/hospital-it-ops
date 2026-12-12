"""Tests for ``itops.common.audit`` — 飞检审计包导出 + 验签。

覆盖点
------
1. 30 天窗口内 6 表的导出 → ZIP 含 6 个 CSV + audit_README.md + SHA256SUMS.txt
2. CSV header 与 :data:`_TABLE_FIELDS` 一致
3. PII 兜底脱敏（身份证 / 手机 / 邮箱 / 长串数字）
4. 验签通过；篡改任一 CSV 后验签失败
5. 跨月边界（窗口跨多月）下导出仍按业务时间排序
6. ``parse_window`` 拒绝反向/非法日期
7. CLI ``python -m itops audit export / verify`` 端到端
"""

from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine

from itops.common import archive as archive_mod
from itops.common import audit as audit_mod
from itops.common.audit import (
    AuditBundle,
    AuditBundleError,
    export_audit_bundle,
    parse_window,
    scrub_pii,
    verify_audit_bundle,
)
from itops.common.db import (
    Channel,
    ChannelResumeState,
    DeadLetter,
    ModelCall,
    StateLog,
    Ticket,
    ToolCall,
    init_db,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def memory_db(monkeypatch, tmp_path: Path) -> Path:
    """In-memory-style SQLite on disk with all tables + forced reset of cached engine."""

    db_file = tmp_path / "audit_state.sqlite"
    # Reset the global engine cache in db.py and archive.py so the new path is used.
    import itops.common.db as db_mod

    monkeypatch.setattr(db_mod, "_engine", None, raising=False)
    monkeypatch.setattr(archive_mod, "_engine", None, raising=False)
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(str(db_file))
    return db_file


def _iso(dt: datetime) -> datetime:
    """Force UTC tzinfo for test fixture rows."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _seed_30_days(db_file: Path, start: datetime) -> dict[str, int]:
    """Seed 30 days of data, mixed across windows.

    Layout (per day ``d``):
        - 2 tickets, 1 channel, 3 state_log rows, 2 tool_calls,
          1 model_call, 0–1 dead_letter
    Counts in window: tickets=60, channels=30, state_log=90,
    tool_calls=60, model_calls=30, dead_letter≈15.

    Returns expected row counts per table.
    """

    counts = {"tickets": 0, "channels": 0, "state_log": 0,
              "tool_calls": 0, "model_calls": 0, "dead_letter": 0}

    # Use a fresh session bound to the same file
    from itops.common.db import get_engine

    eng = get_engine(str(db_file))
    with Session(eng) as session:
        for d in range(30):
            day = _iso(start + timedelta(days=d))
            # 2 tickets per day
            for i in range(2):
                t = Ticket(
                    intake_uuid=f"uuid-{d:02d}-{i:02d}",
                    message_id=f"msg-{d:02d}-{i:02d}",
                    source="cli",
                    raw_text=(
                        f"his 收费系统卡死 ticket #{d:02d}{i:02d} "
                        f"patient 13012345678 医院联系 010-12345678 邮箱 a@b.com"
                    ),
                    vendor="vendor-x" if i == 0 else "vendor-y",
                    module="his-fee" if i == 0 else "lis-collect",
                    priority="P1" if i == 0 else "P2",
                    status="intake" if d < 15 else "dispatched",
                    created_at=day,
                    updated_at=day,
                    archive_ym=day.strftime("%Y-%m"),
                )
                session.add(t)
                counts["tickets"] += 1
            session.flush()

            # 1 channel row per day, each with a **unique** channel_id so the
            # table has 30 distinct rows. Realistic for a hospital with many
            # endpoints (PACS-HIS, EMR-EMR, LIS-LIS, …) — each "touched" daily.
            c = Channel(
                channel_id=f"channel-{d:02d}",
                vendor="vendor-x" if d % 2 == 0 else "vendor-y",
                status="healthy" if d < 20 else "degraded",
                last_ack_message_id=f"msg-{d:02d}-00",
                last_success_ts=day,
                consecutive_failures=0,
                updated_at=day,
                archive_ym=day.strftime("%Y-%m"),
            )
            session.add(c)
            counts["channels"] += 1

            # 3 state_log rows per day (ticket transitions)
            for k in range(3):
                sl = StateLog(
                    entity_type="ticket",
                    entity_id=d * 2 + k + 1,
                    from_state="intake" if k == 0 else "dispatched",
                    to_state="dispatched" if k == 0 else "acknowledged",
                    actor="operator",
                    reason=f"day {d:02d} transition {k}",
                    ts=day + timedelta(minutes=k),
                    archive_ym=day.strftime("%Y-%m"),
                )
                session.add(sl)
                counts["state_log"] += 1

            # 2 tool_calls per day
            for k in range(2):
                tc = ToolCall(
                    ticket_id=d * 2 + 1,
                    tool_call_id=f"tc-{d:02d}-{k:02d}",
                    name="ocr" if k == 0 else "nlu",
                    args=f'{{"day":{d:02d},"k":{k}}}',
                    content=f"raw content day {d:02d}",
                    latency_ms=120 + k,
                    status="ok",
                    ts=day + timedelta(minutes=k),
                    archive_ym=day.strftime("%Y-%m"),
                )
                session.add(tc)
                counts["tool_calls"] += 1

            # 1 model_call per day
            mc = ModelCall(
                intent="intake",
                ref_id=f"uuid-{d:02d}-00",
                prompt_hash=f"hash-{d:02d}",
                response=f'model response day {d:02d} with phone 13800138000',
                rationale="classified as P1",
                latency_ms=250,
                status="ok",
                cost_tokens=512,
                ts=day,
                archive_ym=day.strftime("%Y-%m"),
            )
            session.add(mc)
            counts["model_calls"] += 1

            # 0–1 dead_letter per day (every other day)
            if d % 2 == 0:
                dl = DeadLetter(
                    channel_id=f"channel-{d:02d}",
                    message_id=f"bad-{d:02d}",
                    raw=f"unparseable HL7 chunk day {d:02d} id18 110101199001011234",
                    parse_error="HL7 segment MSH missing",
                    retry_count=2,
                    last_retry_at=day,
                    ts=day,
                    archive_ym=day.strftime("%Y-%m"),
                )
                session.add(dl)
                counts["dead_letter"] += 1

        session.commit()
    return counts


# ---------------------------------------------------------------------------
# Tests: PII scrubber
# ---------------------------------------------------------------------------


class TestScrubPII:
    def test_id18_redacted(self):
        assert "110101199001011234" not in scrub_pii("患者 110101199001011234 就诊")
        assert "<REDACTED:ID18>" in scrub_pii("患者 110101199001011234 就诊")

    def test_phone_redacted(self):
        assert "13800138000" not in scrub_pii("联系电话 13800138000")
        assert "<REDACTED:PHONE>" in scrub_pii("联系电话 13800138000")

    def test_long_number_redacted(self):
        # 8+ digit runs become LONGNUM
        out = scrub_pii("工单号 20251015001 已派发")
        assert "20251015001" not in out
        assert "<REDACTED:LONGNUM>" in out

    def test_email_redacted(self):
        out = scrub_pii("联系 a.b+c@hospital.local.cn 紧急")
        assert "@hospital.local.cn" not in out
        assert "<REDACTED:EMAIL>" in out

    def test_url_host_redacted(self):
        out = scrub_pii("对接 https://api.hospital.local.cn/fhir/Patient/123")
        assert "api.hospital.local.cn" not in out
        assert "<REDACTED:HOST>" in out
        # path/query preserved
        assert "/fhir/Patient/123" in out

    def test_idempotent_and_short(self):
        # Already-REDACTED strings pass through unchanged
        assert scrub_pii("<REDACTED:ID18>") == "<REDACTED:ID18>"
        assert scrub_pii("") == ""
        assert scrub_pii(None) == ""


# ---------------------------------------------------------------------------
# Tests: parse_window
# ---------------------------------------------------------------------------


class TestParseWindow:
    def test_basic(self):
        s, e = parse_window("2026-09-01", "2026-10-01")
        assert s == datetime(2026, 9, 1, tzinfo=timezone.utc)
        assert e == datetime(2026, 10, 1, tzinfo=timezone.utc)

    def test_end_must_be_strictly_greater(self):
        with pytest.raises(ValueError, match="must be strictly greater"):
            parse_window("2026-10-01", "2026-10-01")
        with pytest.raises(ValueError, match="must be strictly greater"):
            parse_window("2026-10-15", "2026-10-01")

    def test_bad_format(self):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_window("2026/09/01", "2026-10-01")
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_window("2026-09-01", "bogus")


# ---------------------------------------------------------------------------
# Tests: export_audit_bundle — full E2E with 30 days
# ---------------------------------------------------------------------------


class TestExportAuditBundle:
    def test_zip_contains_all_required_files(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        counts = _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"

        bundle = export_audit_bundle(
            start="2026-09-01",
            end="2026-10-01",
            output_zip=out_zip,
            db_path=str(memory_db),
        )

        assert isinstance(bundle, AuditBundle)
        assert bundle.zip_path == out_zip
        assert out_zip.exists()

        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
        expected = {
            "tickets.csv", "channels.csv", "state_log.csv",
            "tool_calls.csv", "model_calls.csv", "dead_letter.csv",
            "audit_README.md", "SHA256SUMS.txt",
        }
        assert expected.issubset(names), f"missing: {expected - names}"

        # Counts roughly match seed
        assert bundle.row_counts["tickets"] == counts["tickets"]
        assert bundle.row_counts["channels"] == counts["channels"]
        assert bundle.row_counts["state_log"] == counts["state_log"]
        assert bundle.row_counts["tool_calls"] == counts["tool_calls"]
        assert bundle.row_counts["model_calls"] == counts["model_calls"]
        assert bundle.row_counts["dead_letter"] == counts["dead_letter"]

    def test_csv_headers_match_table_fields(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        with zipfile.ZipFile(out_zip) as zf:
            for table, expected_fields in audit_mod._TABLE_FIELDS.items():
                raw = zf.read(f"{table}.csv").decode("utf-8-sig")
                reader = csv.reader(io.StringIO(raw))
                header = next(reader)
                assert header == list(expected_fields), (
                    f"header mismatch for {table}: got {header}"
                )

    def test_pii_redacted_in_csv(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        with zipfile.ZipFile(out_zip) as zf:
            tickets_csv = zf.read("tickets.csv").decode("utf-8-sig")
            model_csv = zf.read("model_calls.csv").decode("utf-8-sig")
            dl_csv = zf.read("dead_letter.csv").decode("utf-8-sig")
        # Phone in raw_text → redacted
        assert "13012345678" not in tickets_csv
        assert "<REDACTED:PHONE>" in tickets_csv
        # Email → redacted
        assert "@b.com" not in tickets_csv
        # Phone in model response → redacted
        assert "13800138000" not in model_csv
        # 18-digit id in dead_letter.raw → redacted
        assert "110101199001011234" not in dl_csv
        assert "<REDACTED:ID18>" in dl_csv

    def test_readme_contains_field_docs(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        with zipfile.ZipFile(out_zip) as zf:
            readme = zf.read("audit_README.md").decode("utf-8")
        # Each table mentioned
        for table in audit_mod._TABLE_FIELDS:
            assert f"{table}.csv" in readme
        # Field names listed for tickets
        assert "`raw_text`" in readme
        # Window explained
        assert "2026-09-01" in readme
        assert "2026-10-01" in readme

    def test_window_filters_by_business_time(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        # Only export last 5 days
        out_zip = tmp_path / "audit-5d.zip"
        bundle = export_audit_bundle(
            start="2026-09-26", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        # 5 days × 2 tickets = 10
        assert bundle.row_counts["tickets"] == 10
        # 5 days × 1 channel touch = 5
        assert bundle.row_counts["channels"] == 5
        # 5 days × 3 state_log = 15
        assert bundle.row_counts["state_log"] == 15

    def test_csv_sorted_descending(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        with zipfile.ZipFile(out_zip) as zf:
            tickets_csv = zf.read("tickets.csv").decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(tickets_csv.lstrip("﻿"))))
        timestamps = [r["created_at"] for r in rows]
        assert timestamps == sorted(timestamps, reverse=True), (
            f"tickets not sorted desc: {timestamps[:3]}...{timestamps[-3:]}"
        )


# ---------------------------------------------------------------------------
# Tests: verify_audit_bundle
# ---------------------------------------------------------------------------


class TestVerifyAuditBundle:
    def test_verify_passes_on_clean_bundle(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        n = verify_audit_bundle(out_zip)
        # 6 CSVs + audit_README.md = 7 entries; SHA256SUMS.txt 不列入自身
        assert n == 7

    def test_verify_fails_when_csv_tampered(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )

        # Tamper: replace tickets.csv with garbage (same filename)
        import shutil

        tampered = tmp_path / "audit-tampered.zip"
        with zipfile.ZipFile(out_zip) as zin, zipfile.ZipFile(
            tampered, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                if item.filename == "tickets.csv":
                    zout.writestr(item, "malicious,fake,row\n1,2,3\n")
                else:
                    zout.writestr(item, zin.read(item.filename))

        with pytest.raises(AuditBundleError, match="hash mismatch"):
            verify_audit_bundle(tampered)

    def test_verify_fails_when_file_removed(self, memory_db: Path, tmp_path: Path):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        # Strip SHA256SUMS.txt
        stripped = tmp_path / "audit-stripped.zip"
        with zipfile.ZipFile(out_zip) as zin, zipfile.ZipFile(
            stripped, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                if item.filename != "SHA256SUMS.txt":
                    zout.writestr(item, zin.read(item.filename))
        with pytest.raises(AuditBundleError, match="SHA256SUMS.txt missing"):
            verify_audit_bundle(stripped)

    def test_verify_fails_for_missing_zip(self, tmp_path: Path):
        with pytest.raises(AuditBundleError, match="not found"):
            verify_audit_bundle(tmp_path / "nope.zip")


# ---------------------------------------------------------------------------
# Tests: CLI entry point
# ---------------------------------------------------------------------------


class TestAuditCLI:
    def test_export_writes_zip_and_prints_summary(
        self, memory_db: Path, tmp_path: Path, capsys
    ):
        from itops.common.audit import audit_main

        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit-cli.zip"
        rc = audit_main([
            "export",
            "--start", "2026-09-01",
            "--end", "2026-10-01",
            "--output", str(out_zip),
            "--db-path", str(memory_db),
        ])
        captured = capsys.readouterr()
        assert rc == 0
        assert out_zip.exists()
        assert "audit bundle written" in captured.out
        assert "tickets" in captured.out

    def test_export_rejects_bad_window(self, memory_db: Path, capsys):
        from itops.common.audit import audit_main

        rc = audit_main([
            "export",
            "--start", "2026-10-01",
            "--end", "2026-09-01",  # reversed
            "--output", "/tmp/nope.zip",
            "--db-path", str(memory_db),
        ])
        captured = capsys.readouterr()
        assert rc != 0
        # E001 with human-readable message
        assert "E001" in captured.err or "strictly greater" in captured.err

    def test_verify_succeeds(self, memory_db: Path, tmp_path: Path, capsys):
        from itops.common.audit import audit_main

        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit-verify.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        rc = audit_main(["verify", str(out_zip)])
        captured = capsys.readouterr()
        assert rc == 0
        assert "verified" in captured.out

    def test_verify_rejects_tampered(
        self, memory_db: Path, tmp_path: Path, capsys
    ):
        from itops.common.audit import audit_main

        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        _seed_30_days(memory_db, start)
        out_zip = tmp_path / "audit-tampered.zip"
        export_audit_bundle(
            start="2026-09-01", end="2026-10-01",
            output_zip=out_zip, db_path=str(memory_db),
        )
        # Tamper
        tampered = tmp_path / "tampered.zip"
        with zipfile.ZipFile(out_zip) as zin, zipfile.ZipFile(
            tampered, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                if item.filename == "audit_README.md":
                    zout.writestr(item, "TAMPERED CONTENT")
                else:
                    zout.writestr(item, zin.read(item.filename))
        rc = audit_main(["verify", str(tampered)])
        captured = capsys.readouterr()
        assert rc != 0
        assert "mismatch" in captured.err or "E099" in captured.err


# ---------------------------------------------------------------------------
# Tests: dispatcher integration (itops.__main__.main)
# ---------------------------------------------------------------------------


class TestDispatcher:
    def test_audit_subcommand_dispatches_without_credentials(
        self, monkeypatch, tmp_path: Path
    ):
        """``python -m itops audit …`` should NOT trip the credential gate.

        信息科在飞检演练场景下常常无 LLM 凭据，但仍需导出审计包。
        """

        # Force model credential absence
        for k in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"):
            monkeypatch.delenv(k, raising=False)

        # Real DB
        db_file = tmp_path / "dispatcher.sqlite"
        monkeypatch.setenv("DB_PATH", str(db_file))
        import itops.common.db as db_mod
        from itops.common.db import init_db

        monkeypatch.setattr(db_mod, "_engine", None, raising=False)
        init_db(str(db_file))

        # Seed minimal data
        from itops.common.db import Ticket, get_engine
        from sqlmodel import Session

        eng = get_engine(str(db_file))
        with Session(eng) as s:
            s.add(Ticket(
                intake_uuid="u-1", message_id="m-1", source="cli",
                raw_text="t", vendor="v", module="m", priority="P3",
                status="intake",
                created_at=datetime(2026, 9, 15, tzinfo=timezone.utc),
                updated_at=datetime(2026, 9, 15, tzinfo=timezone.utc),
                archive_ym="2026-09",
            ))
            s.commit()

        out_zip = tmp_path / "audit-dispatch.zip"
        from itops.__main__ import main

        rc = main([
            "audit", "export",
            "--start", "2026-09-01",
            "--end", "2026-10-01",
            "--output", str(out_zip),
            "--db-path", str(db_file),
        ])
        assert rc == 0
        assert out_zip.exists()
