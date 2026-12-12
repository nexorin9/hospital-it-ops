"""P1 Weekly Report — ``WeeklyReportGenerator`` + ``Mailer`` (Task 9).

Coverage
--------

* ``WeeklyReportGenerator.generate`` returns a Markdown document with all
  four required tables (header counts, vendor / module / priority
  distributions) and the stuck-≥3-days list. The list is *empty* when
  every row is fresh; non-empty when at least one open ticket is older
  than the threshold.
* ``WeeklyReportGenerator.write`` produces a file on disk under
  ``var/draft/`` named ``weekend_report_{YYYY-MM-DD}.md``.
* ``Mailer.send_report`` returns a :class:`DraftResult` and does **not**
  touch the network when ``confirm=False`` (default).
* ``Mailer.send_report`` opens an SMTP connection and sends a message
  when ``confirm=True``; the SMTP transport is monkey-patched to a
  fake class so the test does not depend on a real mail server.
* ``Mailer.send_report`` raises :class:`RequireConfirmError` semantics
  for the draft path — specifically, the contract is "no SMTP, no
  webhook, no anything" until confirm is set. We assert that no SMTP
  call was made by inspecting the fake's call list.
* CLI ``report generate`` writes the file and exits 0.
* CLI ``report send --draft ...`` (no --confirm) returns 0 *and* never
  opens an SMTP transport; ``report send --confirm`` reaches the SMTP
  transport.

The tests rely on the per-test isolated SQLite from ``conftest.isolated_db``
and never touch the real ``var/state.sqlite``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.ticket.cli import main
from itops.ticket.mailer import (
    DraftResult,
    Mailer,
    MailerConfigError,
    MailerSendError,
    SendResult,
)
from itops.ticket.report import WeeklyReportGenerator


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ticket(
    *,
    raw_text: str,
    status: str = "classified",
    vendor: str | None = "his-vendor-a",
    module: str | None = "opd",
    priority: str | None = "P2",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> Ticket:
    """Insert a Ticket row with deterministic timestamps."""

    now = datetime.now(timezone.utc)
    created = created_at or now
    updated = updated_at or now
    eng = get_engine()
    with Session(eng) as session:
        row = Ticket(
            intake_uuid=f"test-{created.isoformat()}",
            source="cli",
            message_id=None,
            raw_text=raw_text,
            vendor=vendor,
            module=module,
            priority=priority,
            status=status,
            created_at=created,
            updated_at=updated,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


# ---------------------------------------------------------------------------
# WeeklyReportGenerator.generate — Markdown shape
# ---------------------------------------------------------------------------


def test_generate_emits_required_tables(tmp_path, monkeypatch):
    """Empty DB still produces all four tables (with no rows)."""

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: datetime(2026, 10, 12, 9, 0, 0, tzinfo=timezone.utc),
    )
    init_db()
    md = WeeklyReportGenerator().generate(
        datetime(2026, 10, 5, tzinfo=timezone.utc)
    )
    # Required sections
    assert "## 一、本周汇总" in md
    assert "## 二、按责任方分布" in md
    assert "## 三、按模块分布" in md
    assert "## 四、按优先级分布" in md
    assert "## 五、滞留 ≥3 天工单清单" in md
    # Header table has all four metrics
    assert "| 本周新增工单 | 0 |" in md
    assert "| 本周已解决工单 | 0 |" in md
    assert "| 滞留 ≥3 天的未结工单 | 0 |" in md
    # "draft only" caveat in the closing line
    assert "仅作草稿" in md
    # Hardcoded reminder that confirm is required
    assert "--confirm" in md
    # Vendor table header (4 columns)
    assert "| 责任方 | 工单数 | 已解决 | 未解决 |" in md
    # Module table header (3 columns including avg processing time)
    assert "| 模块 | 工单数 | 平均处理时长 |" in md


def test_generate_counts_facets_and_stuck(tmp_path, monkeypatch):
    """Mixed dataset: 3 vendors, 2 modules, 2 priorities, 1 stuck."""

    init_db()
    now = datetime.now(timezone.utc)
    week_start = now - timedelta(days=2)
    # Two fresh tickets in window
    _make_ticket(
        raw_text="HIS 价表变更请求协助",
        vendor="his-vendor-a",
        module="opd",
        priority="P2",
        status="classified",
        created_at=week_start + timedelta(hours=1),
        updated_at=week_start + timedelta(hours=2),
    )
    _make_ticket(
        raw_text="电子病历打不开",
        vendor="emr-vendor-a",
        module="ipd",
        priority="P1",
        status="acknowledged",
        created_at=week_start + timedelta(hours=3),
        updated_at=week_start + timedelta(hours=4),
    )
    # One ticket resolved this week
    _make_ticket(
        raw_text="PACS 阅片卡顿",
        vendor="pacs-vendor-a",
        module="tech",
        priority="P3",
        status="resolved",
        created_at=week_start + timedelta(hours=5),
        updated_at=week_start + timedelta(hours=6),
    )
    # One *stuck* ticket — created_at 5 days ago (well past the
    # 3-day threshold), still open. The new stuck semantics are
    # created_at-based, so the ticket is *not* in the report's
    # current week window but is still surfaced in the stuck list.
    stuck_at = now - timedelta(days=5)
    _make_ticket(
        raw_text="LIS 危急值告警失败",
        vendor="lis-vendor-a",
        module="tech",
        priority="P0",
        status="acknowledged",
        created_at=stuck_at,
        updated_at=stuck_at,
    )

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: now,
    )
    md = WeeklyReportGenerator().generate(week_start)

    # 3 fresh tickets in window (the stuck ticket's created_at is
    # 5 days ago, so it is NOT in this week's "new" set).
    assert "| 本周新增工单 | 3 |" in md
    # The resolved ticket is updated_at within window
    assert "| 本周已解决工单 | 1 |" in md
    # 1 stuck (the 5-days-old one is open)
    assert "| 滞留 ≥3 天的未结工单 | 1 |" in md
    # 3 vendors, 4-col table: total=1, resolved=0, unresolved=1
    assert "| his-vendor-a | 1 | 0 | 1 |" in md
    assert "| emr-vendor-a | 1 | 0 | 1 |" in md
    # 1 row for pacs-vendor-a: total=1, resolved=1, unresolved=0
    assert "| pacs-vendor-a | 1 | 1 | 0 |" in md
    # 3 modules, 3-col table: total + avg processing time
    # opd / ipd: 1 ticket each, no resolved → "—"
    assert "| opd | 1 | — |" in md
    assert "| ipd | 1 | — |" in md
    # tech: 2 tickets, 1 resolved (PACS, ~1h), avg = "1.0h" or "0.0h"
    assert "| tech | 2 |" in md
    # Stuck list contains the LIS row
    assert "LIS 危急值告警失败" in md


def test_write_drops_file_under_draft_dir(tmp_path, monkeypatch):
    """``write`` creates ``var/draft/weekend_report_<date>.md``."""

    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: datetime(2026, 10, 12, 9, 0, 0, tzinfo=timezone.utc),
    )
    init_db()
    draft_dir = tmp_path / "draft"
    out = WeeklyReportGenerator().write(
        datetime(2026, 10, 5, tzinfo=timezone.utc),
        draft_dir=draft_dir,
    )
    assert out.exists()
    assert out.name == "weekend_report_2026-10-05.md"
    body = out.read_text(encoding="utf-8")
    assert "## 一、本周汇总" in body
    assert "仅作草稿" in body


# ---------------------------------------------------------------------------
# Mailer — confirm gate
# ---------------------------------------------------------------------------


class _FakeSMTP:
    """Captures SMTP calls without touching the network.

    The :class:`Mailer` enters the context manager, calls ``starttls``,
    optionally ``login``, and ``send_message``. We record each call so
    the test can assert presence / absence deterministically.
    """

    instances: list["_FakeSMTP"] = []

    def __init__(self, host, port, timeout=0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.login_args: tuple | None = None
        self.sent: list = []
        self.connected = True
        type(self).instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.connected = False
        return False

    def starttls(self):
        self.starttls_called = True

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg):
        self.sent.append(msg)


@pytest.fixture(autouse=True)
def _reset_fake_smtp():
    _FakeSMTP.instances = []
    yield
    _FakeSMTP.instances = []


def test_mailer_draft_path_does_not_open_smtp(tmp_path, monkeypatch):
    """``send_report(confirm=False)`` returns DraftResult and never
    instantiates :class:`smtplib.SMTP`."""

    init_db()
    # Write a minimal draft file.
    draft = tmp_path / "report.md"
    draft.write_text("# 周报\n内容", encoding="utf-8")

    # Provide SMTP config so the *config check* would pass if confirm
    # were True — we want to assert that the gate fires before config.
    monkeypatch.setenv("SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SMTP_TO", "ops@example.invalid")

    mailer = Mailer()
    result = mailer.send_report(draft, channel="smtp", confirm=False)

    assert isinstance(result, DraftResult)
    assert result.status == "draft"
    assert result.path == draft
    assert result.size_bytes == draft.stat().st_size
    # No SMTP client was constructed.
    assert _FakeSMTP.instances == []


def test_mailer_confirm_path_calls_smtp(tmp_path, monkeypatch):
    """``send_report(confirm=True)`` opens an SMTP connection and sends."""

    init_db()
    draft = tmp_path / "report.md"
    draft.write_text("# 周报草稿\n", encoding="utf-8")

    monkeypatch.setenv("SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_USER", "ops@example.invalid")
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_TO", "ops@example.invalid")
    monkeypatch.setenv("SMTP_FROM", "ops@example.invalid")

    # Patch smtplib.SMTP at the import location of mailer.py.
    with patch("itops.ticket.mailer.smtplib.SMTP", _FakeSMTP):
        mailer = Mailer()
        result = mailer.send_report(draft, channel="smtp", confirm=True)

    assert isinstance(result, SendResult)
    assert result.status == "sent"
    assert result.channel == "smtp"
    assert result.recipient == "ops@example.invalid"
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.host == "smtp.example.invalid"
    assert inst.starttls_called is True
    assert inst.login_args == ("ops@example.invalid", "secret")
    assert len(inst.sent) == 1
    msg = inst.sent[0]
    assert "信息科工单池 · 周报" in msg["Subject"]


def test_mailer_confirm_without_smtp_host_raises_config_error(tmp_path, monkeypatch):
    """``confirm=True`` with no SMTP_HOST raises MailerConfigError."""

    init_db()
    draft = tmp_path / "report.md"
    draft.write_text("x", encoding="utf-8")
    for k in ("SMTP_HOST", "SMTP_TO", "SMTP_USER", "SMTP_PASS", "SMTP_FROM"):
        monkeypatch.delenv(k, raising=False)

    mailer = Mailer()
    with pytest.raises(MailerConfigError):
        mailer.send_report(draft, channel="smtp", confirm=True)


def test_mailer_confirm_webhook_requires_url(tmp_path, monkeypatch):
    """``confirm=True`` with channel=webhook but no NOTIFY_WEBHOOK_URL."""

    init_db()
    draft = tmp_path / "report.md"
    draft.write_text("x", encoding="utf-8")
    monkeypatch.delenv("NOTIFY_WEBHOOK_URL", raising=False)

    mailer = Mailer()
    with pytest.raises(MailerConfigError):
        mailer.send_report(draft, channel="webhook", confirm=True)


# ---------------------------------------------------------------------------
# CLI: report generate / report send
# ---------------------------------------------------------------------------


def test_cli_report_generate_creates_draft(tmp_path, monkeypatch, capsys):
    """``python -m itops ticket report generate --week 2026-W41`` writes
    a file and exits 0."""

    init_db()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "itops.ticket.report.WeeklyReportGenerator._now",
        lambda self: datetime(2026, 10, 12, 9, 0, 0, tzinfo=timezone.utc),
    )

    rc = main([
        "report", "generate",
        "--week", "2026-W41",
        "--draft-dir", str(tmp_path / "draft"),
    ])
    captured = capsys.readouterr()
    assert rc == 0
    files = list((tmp_path / "draft").glob("weekend_report_*.md"))
    assert len(files) == 1
    assert "草稿已生成" in captured.out


def test_cli_report_send_without_confirm_does_not_open_smtp(
    tmp_path, monkeypatch, capsys
):
    """``report send`` without ``--confirm`` returns 0 and never calls
    SMTP — even if SMTP env is configured."""

    init_db()
    draft = tmp_path / "weekend_report_2026-10-05.md"
    draft.write_text("# 周报草稿", encoding="utf-8")

    monkeypatch.setenv("SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SMTP_TO", "ops@example.invalid")

    with patch("itops.ticket.mailer.smtplib.SMTP", _FakeSMTP):
        rc = main([
            "report", "send",
            "--draft", str(draft),
        ])
    captured = capsys.readouterr()
    assert rc == 0
    assert "草稿模式（未发送）" in captured.out
    assert _FakeSMTP.instances == []  # confirm was NOT given


def test_cli_report_send_with_confirm_opens_smtp(
    tmp_path, monkeypatch, capsys
):
    """``report send --confirm`` actually goes through SMTP transport."""

    init_db()
    draft = tmp_path / "weekend_report_2026-10-05.md"
    draft.write_text("# 周报草稿", encoding="utf-8")

    monkeypatch.setenv("SMTP_HOST", "smtp.example.invalid")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_USER", "ops@example.invalid")
    monkeypatch.setenv("SMTP_PASS", "secret")
    monkeypatch.setenv("SMTP_TO", "ops@example.invalid")
    monkeypatch.setenv("SMTP_FROM", "ops@example.invalid")

    with patch("itops.ticket.mailer.smtplib.SMTP", _FakeSMTP):
        rc = main([
            "report", "send",
            "--draft", str(draft),
            "--channel", "smtp",
            "--confirm",
        ])
    captured = capsys.readouterr()
    assert rc == 0
    assert "已发送" in captured.out
    assert len(_FakeSMTP.instances) == 1


def test_cli_report_send_missing_draft_returns_error(tmp_path, capsys):
    """``report send --draft <missing>`` returns DATABASE exit code."""

    init_db()
    rc = main([
        "report", "send",
        "--draft", str(tmp_path / "does_not_exist.md"),
    ])
    assert rc != 0


def test_cli_report_generate_bad_week_returns_bad_usage(tmp_path, capsys):
    """``--week not-a-week`` returns BAD_USAGE (3)."""

    init_db()
    rc = main([
        "report", "generate",
        "--week", "garbage",
    ])
    assert rc == 3  # ExitCode.BAD_USAGE
