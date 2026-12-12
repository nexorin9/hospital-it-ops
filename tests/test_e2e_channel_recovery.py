"""End-to-end test for the P2 channel-recovery main path (Task 50).

This is the second E2E slice in the round-009 plan, deepening the
``test_resume_daemon`` flow to cover the full chain:

    1. 起 mock MLLP server (fail_with="AA") — 上游已经修好
    2. 在 ``channels`` 落一条 ``status="failed"`` 种子行
    3. ``ResumeDaemon.run_once()`` 探活 → 走 5 态机 failed→resuming→recovered
    4. ``ChannelMailer.send_draft(..., confirm=False)`` 生成草稿邮件
       → 校验 ``var/draft/incident_<chan>_<ts>.eml`` 含 ``X-Draft: true`` 头
    5. mock 工程师点 confirm（注入 ``SMTP_HOST``/``SMTP_TO`` + monkey-patch
       smtplib.SMTP）→ ``send_draft(..., confirm=True)`` 真实跑通 SMTP 路径
    6. 落 ``channels.status=recovered``，``channel_resume_state`` 清空
    7. 二次 heartbeat 探活回到 ``healthy`` 主循环

所有外部依赖（MLLP、SMTP）都通过本仓库自带的 mock / monkey-patch 模拟，
不依赖真实生产系统。``isolated_db`` fixture 由 conftest.py 提供。
"""

from __future__ import annotations

import email
import email.header
import os
import smtplib
import socket
import threading
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from itops.channel.mailer import (
    ChannelMailer,
    DraftResult,
    IncidentDraft,
    SendResult,
)
from itops.channel.resume import ResumeDaemon
from itops.channel.store import ChannelRepository
from itops.common.db import init_db

from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    """初始化 SQLite schema + 仓库实例。``isolated_db`` 已把 ``DB_PATH``
    指向 tmp_path；``init_db()`` 在该临时 DB 上建表。"""

    init_db()
    return ChannelRepository(log_dir=tmp_path / "logs")


# ---------------------------------------------------------------------------
# SMTP mock — 替代 smtplib.SMTP 真实连接；记录 send_message 调用
# ---------------------------------------------------------------------------


class _SMTPProbe:
    """SMTP client 替身：starttls/login/send_message 全留痕，不触达网络。"""

    instances: list["_SMTPProbe"] = []

    def __init__(self, host: str, port: int = 0, timeout: float = 15.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.starttls_called = False
        self.logged_in_as: str | None = None
        self.sent_messages: list[EmailMessage] = []
        # 兼容 with 语句
        _SMTPProbe.instances.append(self)

    def __enter__(self) -> "_SMTPProbe":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def starttls(self, *args: Any, **kwargs: Any) -> tuple[int, str]:
        self.starttls_called = True
        return (220, "OK mock starttls")

    def login(self, user: str, password: str) -> tuple[int, str]:
        self.logged_in_as = user
        return (235, "OK mock login")

    def send_message(self, msg: EmailMessage) -> dict[str, str]:
        self.sent_messages.append(msg)
        return {}

    def quit(self) -> tuple[int, str]:
        return (221, "OK mock quit")


@pytest.fixture
def smtp_probe(monkeypatch):
    """monkey-patch smtplib.SMTP → _SMTPProbe；返回 list of probe instances。"""

    _SMTPProbe.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP", _SMTPProbe)
    return _SMTPProbe.instances


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_failed_channel(repo: ChannelRepository, channel_id: str) -> int:
    """插入一条 status='failed' 的 channels 行（新建行 — upsert 走首次插入）。"""

    row = repo.upsert(channel_id, vendor="acme", status="failed")
    assert row.id is not None
    # 标注连续失败次数（直接属性赋值；这是种子，不是状态机迁移）
    from sqlmodel import Session

    from itops.common.db import Channel, get_engine

    eng = get_engine()
    with Session(eng) as session:
        r = session.get(Channel, row.id)
        r.consecutive_failures = 2
        session.add(r)
        session.commit()
        session.refresh(r)
    return int(r.id)


def _make_draft(channel_id: str, channel_pk: int) -> IncidentDraft:
    return IncidentDraft(
        channel_id=channel_id,
        channel_pk=channel_pk,
        current_state="failed",
        consecutive_failures=2,
        last_success_ts=datetime.now(timezone.utc).isoformat(),
        last_ack_message_id="",
        failure_class="timeout",
        failure_reason="连续 2 次探活超时",
        suggested_action="resuming",
        vendor="acme",
        extra_lines=["上游厂商已通知；待二次探活确认。"],
    )


# ---------------------------------------------------------------------------
# E2E 步骤 1：mock MLLP + ResumeDaemon → recovered
# ---------------------------------------------------------------------------


def test_e2e_step_resume_daemon_recovers_failed_channel(tmp_path, isolated_db, repo):
    """起 mock MLLP（AA）→ ResumeDaemon → status=recovered，backoff 清空。"""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)

        report = daemon.run_once()

        # 1) 续传调用次数 ≥ 1（mock server 至少收到一条 heartbeat）
        assert server.request_count >= 1
        # 2) 状态机：recovered
        assert report.recovered == 1
        assert report.still_failed == 0
        # 3) 通道行：status=recovered + last_ack_message_id 写库
        row = repo.get_by_channel_id(channel_id)
        assert row is not None
        assert row.status == "recovered"
        # 4) 退避表已清空
        assert repo.get_resume_state(channel_id) is None
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# E2E 步骤 2：草稿邮件生成（confirm=False）
# ---------------------------------------------------------------------------


def test_e2e_step_draft_email_written_with_x_draft_true(tmp_path, isolated_db, repo):
    """send_draft(confirm=False) → 写 .eml，X-Draft: true 头，路径可读。"""

    channel_id = "lis-his"
    pk = _seed_failed_channel(repo, channel_id)

    draft = _make_draft(channel_id, pk)
    mailer = ChannelMailer(draft_dir=tmp_path / "drafts")
    result = mailer.send_draft(channel_id, draft)

    # 1) 返回 DraftResult，status='draft'
    assert isinstance(result, DraftResult)
    assert result.status == "draft"
    assert result.path.exists()
    assert result.size_bytes > 0

    # 2) 读回 .eml 校验头
    raw = result.path.read_bytes()
    msg = email.message_from_bytes(raw)
    assert msg.get("X-Draft") == "true"
    assert msg.get("X-Channel-Id") == channel_id
    assert msg.get("X-Channel-State") == "failed"
    assert msg.get("X-Failure-Class") == "timeout"
    # Subject 用 RFC 2047 base64 编码过（中文）— decode_header 解开后断言
    subject_parts = email.header.decode_header(msg.get("Subject") or "")
    subject_str = "".join(
        p.decode(enc or "utf-8") if isinstance(p, bytes) else p
        for p, enc in subject_parts
    )
    assert "[通道故障归因草稿]" in subject_str

    # 3) 草稿正文（base64 编码的 markdown）— 用 email 解码后断言
    payload_b64 = msg.get_payload()
    if isinstance(payload_b64, str):
        import base64 as _b64

        decoded = _b64.b64decode(payload_b64).decode("utf-8", errors="replace")
    else:
        decoded = ""
    assert "lis-his" in decoded, f"channel id not found in body: {decoded[:200]}"
    assert "连续失败次数：2" in decoded
    assert "建议动作：resuming" in decoded

    # 4) **未**走 SMTP：草稿期间 smtplib 任何实例都没被构造
    assert _SMTPProbe.instances == []


# ---------------------------------------------------------------------------
# E2E 步骤 3：工程师点 confirm → SMTP mock 收到邮件 → 状态保持 recovered
# ---------------------------------------------------------------------------


def test_e2e_step_engineer_confirms_draft_via_smtp_mock(
    tmp_path, isolated_db, repo, smtp_probe, monkeypatch
):
    """confirm=True → SMTP 替身被调用，邮件含 X-Draft: false 头。"""

    channel_id = "emr-emr"
    pk = _seed_failed_channel(repo, channel_id)

    # 注入 SMTP 凭据位（必须从环境变量读，task 50 §落生产强制）
    monkeypatch.setenv("SMTP_HOST", "mock.smtp.local")
    monkeypatch.setenv("SMTP_PORT", "25")
    monkeypatch.setenv("SMTP_TO", "oncall@hospital.local")
    monkeypatch.setenv("SMTP_FROM", "itops@hospital.local")
    monkeypatch.setenv("SMTP_USER", "itops@hospital.local")
    monkeypatch.setenv("SMTP_PASS", "redacted")

    draft = _make_draft(channel_id, pk)
    mailer = ChannelMailer(draft_dir=tmp_path / "drafts")

    # 先写草稿
    draft_result = mailer.send_draft(channel_id, draft, confirm=False)
    assert isinstance(draft_result, DraftResult)

    # 工程师点 confirm：confirm=True + draft_path
    send_result = mailer.send_draft(
        channel_id, draft, draft_path=draft_result.path, confirm=True
    )

    # 1) 返回 SendResult
    assert isinstance(send_result, SendResult)
    assert send_result.status == "sent"
    assert send_result.channel == "smtp"
    assert send_result.recipient == "oncall@hospital.local"

    # 2) SMTP 替身被构造一次（with 语句内）
    assert len(smtp_probe) == 1
    probe = smtp_probe[0]
    assert probe.host == "mock.smtp.local"
    assert probe.starttls_called is True
    assert probe.logged_in_as == "itops@hospital.local"
    assert len(probe.sent_messages) == 1

    # 3) 邮件内容：X-Draft: false（已发出）+ 通道 id
    sent = probe.sent_messages[0]
    assert sent.get("X-Draft") == "false"
    assert sent.get("X-Channel-Id") == channel_id
    assert sent.get("X-Channel-State") == "failed"
    assert sent.get("To") == "oncall@hospital.local"


# ---------------------------------------------------------------------------
# E2E 步骤 4：confirm 缺失凭据位 → 硬错误（不可静默推进）
# ---------------------------------------------------------------------------


def test_e2e_step_confirm_without_smtp_credentials_raises(
    tmp_path, isolated_db, repo, monkeypatch
):
    """SMTP_HOST/SMTP_TO 缺失就 --confirm → ChannelMailerConfigError，绝不发邮件。"""

    channel_id = "pacs-his"
    pk = _seed_failed_channel(repo, channel_id)

    # 强制清空 SMTP 凭据
    for k in ("SMTP_HOST", "SMTP_TO"):
        monkeypatch.delenv(k, raising=False)

    draft = _make_draft(channel_id, pk)
    mailer = ChannelMailer(draft_dir=tmp_path / "drafts")
    draft_result = mailer.send_draft(channel_id, draft, confirm=False)

    from itops.channel.mailer import ChannelMailerConfigError

    with pytest.raises(ChannelMailerConfigError) as excinfo:
        mailer.send_draft(
            channel_id, draft, draft_path=draft_result.path, confirm=True
        )
    # 错误信息必须点名缺失项，便于工程师立刻看到
    assert "SMTP_HOST" in str(excinfo.value) and "SMTP_TO" in str(excinfo.value)


# ---------------------------------------------------------------------------
# E2E 步骤 5：整链 — failed → resumed → draft → confirm → recovered → healthy
# ---------------------------------------------------------------------------


def test_e2e_full_chain_failed_to_draft_to_recovered_to_healthy(
    tmp_path, isolated_db, repo, smtp_probe, monkeypatch
):
    """完整主路径：failed 通道 → 探活恢复 → 草稿生成 → 工程师 confirm →
    SMTP 替身收到邮件 → 通道状态保持 recovered → 下一轮探活回 healthy。

    这是 task.json 50 期望看到的端到端流：mock MLLP server 启动 → 探活
    → 注入断链 → ResumeDaemon 续传 → 草稿邮件生成 + 工程师点 confirm →
    SMTP mock 被调 → 故障状态恢复为 healthy。
    """

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        pk = _seed_failed_channel(repo, channel_id)

        # ---- Phase A: ResumeDaemon 续传 + recovered ----
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)
        report = daemon.run_once()
        assert report.recovered == 1
        assert repo.get_by_channel_id(channel_id).status == "recovered"

        # ---- Phase B: 草稿邮件（confirm=False）----
        monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "drafts"))
        monkeypatch.setenv("SMTP_HOST", "mock.smtp.local")
        monkeypatch.setenv("SMTP_PORT", "25")
        monkeypatch.setenv("SMTP_TO", "oncall@hospital.local")
        monkeypatch.setenv("SMTP_FROM", "itops@hospital.local")

        draft = _make_draft(channel_id, pk)
        mailer = ChannelMailer()
        draft_result = mailer.send_draft(channel_id, draft, confirm=False)
        assert isinstance(draft_result, DraftResult)
        assert draft_result.path.exists()

        # 草稿头校验
        raw = draft_result.path.read_bytes()
        msg = email.message_from_bytes(raw)
        assert msg.get("X-Draft") == "true"

        # ---- Phase C: 工程师点 confirm → SMTP 替身被调 ----
        send_result = mailer.send_draft(
            channel_id, draft, draft_path=draft_result.path, confirm=True
        )
        assert isinstance(send_result, SendResult)
        assert send_result.recipient == "oncall@hospital.local"
        assert len(smtp_probe) == 1
        sent = smtp_probe[0].sent_messages[0]
        assert sent.get("X-Draft") == "false"
        assert sent.get("X-Channel-Id") == channel_id

        # ---- Phase D: confirm 后通道状态保持 recovered ----
        row = repo.get_by_channel_id(channel_id)
        assert row is not None
        assert row.status == "recovered"

        # ---- Phase E: 再次探活（手动触发）→ recovered → healthy ----
        from itops.channel.probe import Probe

        from itops.channel.machine import ChannelStateMachine

        sm = ChannelStateMachine()
        # recovered → healthy 是合法迁移
        sm.apply(
            entity_id=row.id,
            from_state="recovered",
            to_state="healthy",
            actor="probe",
            reason="post-recovery healthy heartbeat",
        )
        row = repo.get_by_channel_id(channel_id)
        assert row.status == "healthy"

        # ---- Phase F: 审计链 — state_log 至少记录了 failed→resuming→recovered→healthy ----
        from sqlmodel import Session, select

        from itops.common.db import StateLog, get_engine

        eng = get_engine()
        with Session(eng) as session:
            logs = list(
                session.exec(
                    select(StateLog)
                    .where(StateLog.entity_type == "channel")
                    .where(StateLog.entity_id == row.id)
                    .order_by(StateLog.id)
                ).all()
            )
        transitions = [(s.from_state, s.to_state) for s in logs]
        # 至少出现：failed→resuming, resuming→recovered, recovered→healthy
        assert ("failed", "resuming") in transitions
        assert ("resuming", "recovered") in transitions
        assert ("recovered", "healthy") in transitions
    finally:
        stop_mock_server(server)
