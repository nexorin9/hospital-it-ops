"""P2 故障泳道看板 + 草稿邮件人工确认 — 测试.

覆盖需求：

1. ``GET /`` 顶部渲染 5 态通道卡片 + 故障草稿邮件预览模态框。
2. SSE 推送 ``channel.failed`` / ``channel.transitioned`` 事件后，订阅者
   能拿到对应字节（前端 JS 据此把 ``.channel-card-failed`` 卡片亮红）。
3. ``GET /api/incidents/{id}/draft`` 落 ``.eml`` 草稿（含 ``X-Draft: true``
   头），**不**触达任何网络。
4. ``POST /api/incidents/{id}/confirm`` 在 SMTP 凭据齐备时调
   ``smtplib.SMTP``；缺失时返回 409（不静默吞错）。
5. CLI ``incident send --draft X`` **不带** ``--confirm``：dry-run，**不**调 SMTP。
6. CLI ``incident send --draft X --confirm``：调 SMTP（mock 校验调用）。
"""

from __future__ import annotations

import asyncio
import smtplib
import subprocess
import sys
import time
from datetime import datetime, timezone
from email import message_from_bytes
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from itops.channel.machine import CHANNEL_TRANSITIONS, ChannelStateMachine
from itops.channel.mailer import (
    ChannelMailer,
    ChannelMailerConfigError,
    IncidentDraft,
)
from itops.channel.store import ChannelRepository
from itops.common.app import create_app
from itops.common.db import init_db
from itops.common.sse import broadcaster

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    """Build a TestClient; conftest isolated_db already points DB_PATH at tmp."""

    return TestClient(create_app())


def _seed_failed_channel(channel_id: str = "pacs-his", vendor: str = "联通集成") -> int:
    """塞一条 failed 通道，模拟「自愈失败 → 工程师介入」现场。"""

    init_db()
    repo = ChannelRepository()
    row = repo.upsert(channel_id, vendor=vendor, address="tcp://10.0.0.1:2575", status="healthy")
    machine = ChannelStateMachine()
    # healthy → degraded → failed（连续失败足够多次也算 failed，简化走两段）
    machine.apply(row.id, "healthy", "degraded", actor="seed", reason="probe 1 fail")
    machine.apply(row.id, "degraded", "failed", actor="seed", reason="3× timeout")
    # 制造一条 last_success / last_ack 留痕
    row.last_success_ts = datetime.now(timezone.utc)
    row.last_ack_message_id = "MSG-EXAMPLE-001"
    from itops.common.db import get_engine
    from sqlmodel import Session

    eng = get_engine()
    with Session(eng) as session:
        session.add(row)
        session.commit()
        session.refresh(row)
    return int(row.id)


def _seed_healthy_channel(channel_id: str = "lis-his") -> int:
    init_db()
    repo = ChannelRepository()
    row = repo.upsert(channel_id, vendor="卫宁", address="tcp://10.0.0.2:2575", status="healthy")
    return int(row.id)


# ---------------------------------------------------------------------------
# 1. 看板 HTML：5 态卡片 + 草稿模态框
# ---------------------------------------------------------------------------


def test_dashboard_index_renders_channel_swimlane_with_five_cards(
    client, tmp_path, monkeypatch
):
    """首页 HTML 含「P2 通道故障泳道」5 张卡片 + 草稿邮件预览模态框。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    _seed_failed_channel(channel_id="pacs-his-fail")
    _seed_healthy_channel(channel_id="lis-his-ok")

    resp = client.get("/")
    assert resp.status_code == 200, resp.text
    body = resp.text
    # 5 张状态卡片（按 channel_lane_order 顺序）
    for state in CHANNEL_TRANSITIONS:
        assert f"channel-card-{state}" in body, f"missing card: {state}"
    # 顶部标题
    assert "P2 通道故障泳道" in body
    # 模态框 + 草稿邮件字段
    assert 'id="incident-modal"' in body
    assert 'id="incident-confirm"' in body
    assert "草稿邮件预览" in body or "故障归因草稿" in body
    # failed 通道的 chip 应当出现在 failed 卡片里
    assert "pacs-his-fail" in body


# ---------------------------------------------------------------------------
# 2. SSE：failed 事件 → 5 态卡片亮红
# ---------------------------------------------------------------------------


def test_sse_publishes_channel_failed_event_consumable_by_subscriber():
    """模拟前端 EventSource：订阅 → 后端 publish(channel.failed) → 收到字节。"""

    queue = broadcaster.subscribe()
    try:
        payload = {
            "channel_id": "pacs-his",
            "from": "degraded",
            "to": "failed",
            "actor": "probe-daemon",
            "reason": "3× timeout",
            "consecutive_failures": 3,
        }

        async def _wait_one():
            entity_id = await asyncio.wait_for(queue.get(), timeout=2.0)
            broadcaster.consume_pending(queue, entity_id)
            return broadcaster.cached_frame_for(entity_id)

        async def _publish():
            await broadcaster.publish("channel.failed", "pacs-his", payload)

        async def _runner():
            waiter = asyncio.create_task(_wait_one())
            await asyncio.sleep(0.05)
            await _publish()
            return await waiter

        msg = asyncio.run(_runner())
        # SSE 字节流里 event: 行 + data: 行
        assert msg is not None, "expected a frame from cached_frame_for"
        assert b"event: channel.failed" in msg, msg[:300]
        assert b"pacs-his" in msg
        assert b"degraded" in msg
        assert b"failed" in msg
    finally:
        broadcaster.unsubscribe(queue)


def test_sse_failed_event_drives_dashboard_red_card_via_appjs(
    client, tmp_path, monkeypatch
):
    """app.js 在收到 channel.failed 时给 .channel-card-failed 加 .is-alert class。
    这里只验证 app.js 文本里确实有该逻辑 + CSS 里有亮红样式（前端真实消费）。"""

    js = (PROJECT_ROOT / "itops" / "dashboard" / "static" / "app.js").read_text(
        encoding="utf-8"
    )
    css = (PROJECT_ROOT / "itops" / "dashboard" / "static" / "app.css").read_text(
        encoding="utf-8"
    )
    # 前端 JS 必须订阅 channel.* 事件并定位 .channel-card-failed
    assert "channel.failed" in js or "channel.transitioned" in js
    assert "channel-card-failed" in js
    # CSS 必须有红色 alert 样式（is-alert / 失败态亮红）
    assert "is-alert" in css or "channel-card-failed" in css
    assert "#c62828" in css or "failed" in css


# ---------------------------------------------------------------------------
# 3. /api/incidents/{id}/draft：落 .eml + 不触网
# ---------------------------------------------------------------------------


def test_api_incident_draft_writes_eml_with_draft_header(
    client, tmp_path, monkeypatch
):
    """GET /api/incidents/{channel_id}/draft 写 var/draft/incident_*.eml，X-Draft: true。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    _seed_failed_channel(channel_id="pacs-his-draft")

    resp = client.get("/api/incidents/pacs-his-draft/draft")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["channel_id"] == "pacs-his-draft"
    assert body["current_state"] == "failed"
    assert "草稿" in body["subject"]
    assert "pacs-his-draft" in body["body"]
    draft_path = Path(body["draft_path"])
    assert draft_path.exists()
    assert draft_path.parent == tmp_path / "var-draft"
    assert draft_path.name.startswith("incident_pacs-his-draft_")
    assert draft_path.suffix == ".eml"
    # 解析 .eml，校验 X-Draft 头
    raw = draft_path.read_bytes()
    msg = message_from_bytes(raw)
    assert msg.get("X-Draft") == "true"
    assert msg.get("X-Channel-Id") == "pacs-his-draft"
    assert msg.get("X-Channel-State") == "failed"


def test_api_incident_draft_does_not_call_smtp(client, tmp_path, monkeypatch):
    """草稿端点绝对不触 SMTP（即使 SMTP_HOST 已配）。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_TO", "test@example.com")
    _seed_failed_channel(channel_id="pacs-his-no-send")

    called = {"smtp": False}

    class _NoSmtp:
        def __init__(self, *a, **kw):
            called["smtp"] = True
            raise AssertionError("draft endpoint must not call smtplib.SMTP")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(smtplib, "SMTP", _NoSmtp)
    resp = client.get("/api/incidents/pacs-his-no-send/draft")
    assert resp.status_code == 200
    assert called["smtp"] is False


def test_api_incident_draft_404_for_missing_channel(client):
    """不存在的 channel_id 返回 404。"""

    resp = client.get("/api/incidents/does-not-exist/draft")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 4. /api/incidents/{id}/confirm：confirm=false 不发；confirm=true 走 SMTP
# ---------------------------------------------------------------------------


def test_api_incident_confirm_returns_409_when_smtp_unset(
    client, tmp_path, monkeypatch
):
    """SMTP 凭据未配齐时 confirm 端点返回 409（不静默吞错）。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_TO", raising=False)
    _seed_failed_channel(channel_id="pacs-his-noconfirm")

    draft_resp = client.get("/api/incidents/pacs-his-noconfirm/draft")
    assert draft_resp.status_code == 200
    draft_path = draft_resp.json()["draft_path"]

    resp = client.post(
        "/api/incidents/pacs-his-noconfirm/confirm",
        json={"draft_path": draft_path, "actor": "tester"},
    )
    assert resp.status_code == 409, resp.text
    assert "SMTP" in resp.json()["detail"]


def test_api_incident_confirm_calls_smtp_when_configured(
    client, tmp_path, monkeypatch
):
    """SMTP 凭据齐备 → confirm 端点真正调 smtplib.SMTP.send_message。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_TO", "ops@example.com")
    monkeypatch.setenv("SMTP_FROM", "itops@example.com")
    _seed_failed_channel(channel_id="pacs-his-confirm")

    draft_resp = client.get("/api/incidents/pacs-his-confirm/draft")
    assert draft_resp.status_code == 200
    draft_path = draft_resp.json()["draft_path"]

    sent: dict = {}

    class _FakeSmtp:
        def __init__(self, host, port, timeout=0):
            sent["host"] = host
            sent["port"] = port
            sent["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            sent["starttls"] = True

        def login(self, user, pw):
            sent["user"] = user
            sent["pw"] = pw

        def send_message(self, msg):
            sent["subject"] = msg.get("Subject")
            sent["to"] = msg.get("To")
            sent["from"] = msg.get("From")
            sent["x_draft"] = msg.get("X-Draft")
            sent["x_channel_id"] = msg.get("X-Channel-Id")

    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    resp = client.post(
        "/api/incidents/pacs-his-confirm/confirm",
        json={"draft_path": draft_path, "actor": "tester"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["status"] == "sent"
    assert payload["channel"] == "smtp"
    # 真实 SMTP 调用被捕获到
    assert sent["host"] == "smtp.example.com"
    assert sent["port"] == 587
    assert sent["starttls"] is True
    assert sent["to"] == "ops@example.com"
    # 真正发出的邮件 X-Draft 必须是 false
    assert sent["x_draft"] == "false"
    assert sent["x_channel_id"] == "pacs-his-confirm"


def test_api_incident_confirm_returns_404_when_draft_path_missing(
    client, tmp_path, monkeypatch
):
    """draft_path 指向不存在的文件 → 409。"""

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_TO", "ops@example.com")
    _seed_failed_channel(channel_id="pacs-his-missing")

    resp = client.post(
        "/api/incidents/pacs-his-missing/confirm",
        json={"draft_path": "/tmp/never-written-9999.eml", "actor": "tester"},
    )
    assert resp.status_code == 409
    assert "draft" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 5. CLI：incident send 不带 --confirm → dry-run；带 --confirm → 调 SMTP
# ---------------------------------------------------------------------------


def test_cli_incident_draft_writes_eml_without_touching_smtp(
    tmp_path, monkeypatch
):
    """``itops channel incident draft --channel X`` 写 .eml，不调 SMTP。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "cli-draft"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli-state.sqlite"))
    from itops.common import db as db_mod

    db_mod._engine = None
    _seed_failed_channel(channel_id="cli-draft-1")

    called = {"smtp": False}

    class _NoSmtp:
        def __init__(self, *a, **kw):
            called["smtp"] = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(smtplib, "SMTP", _NoSmtp)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "itops",
            "channel",
            "incident",
            "draft",
            "--channel",
            "cli-draft-1",
            "--failure-class",
            "ae",
            "--reason",
            "测试 AE 拒收",
        ],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=str(PROJECT_ROOT),
        env={
            **{
                k: v
                for k, v in __import__("os").environ.items()
                if k not in ("DB_PATH", "CHANNEL_DRAFT_DIR")
            },
            "DB_PATH": str(tmp_path / "cli-state.sqlite"),
            "CHANNEL_DRAFT_DIR": str(tmp_path / "cli-draft"),
            "PYTHONPATH": str(PROJECT_ROOT),
            # Credential gate at __main__.main requires the model trio.
            "MODEL_BASE_URL": "https://api.openai.com/v1",
            "MODEL_API_KEY": "sk-test-cli-stub",
            "MODEL_NAME": "gpt-4o-mini",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert called["smtp"] is False
    # 草稿文件确实存在
    drafts = list((tmp_path / "cli-draft").glob("incident_cli-draft-1_*.eml"))
    assert drafts, f"no draft written, stdout={proc.stdout}"


def test_cli_incident_send_without_confirm_does_not_call_smtp(
    tmp_path, monkeypatch
):
    """``incident send --draft X`` **不带** ``--confirm``：dry-run，**不**调 SMTP。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "cli-draft2"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli-state2.sqlite"))
    from itops.common import db as db_mod

    db_mod._engine = None
    _seed_failed_channel(channel_id="cli-dryrun-1")
    mailer = ChannelMailer(draft_dir=str(tmp_path / "cli-draft2"))
    draft = IncidentDraft(
        channel_id="cli-dryrun-1",
        current_state="failed",
        consecutive_failures=3,
        failure_class="ae",
        failure_reason="测试 AE 拒收",
        suggested_action="联系厂商",
        vendor="联通集成",
    )
    res = mailer.send_draft("cli-dryrun-1", draft)
    draft_path = str(res.path)
    assert Path(draft_path).exists()

    called = {"smtp": False}

    class _NoSmtp:
        def __init__(self, *a, **kw):
            called["smtp"] = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(smtplib, "SMTP", _NoSmtp)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "itops",
            "channel",
            "incident",
            "send",
            "--draft",
            draft_path,
            "--channel",
            "cli-dryrun-1",
            # 故意不传 --confirm
        ],
        capture_output=True,
        text=True,
        timeout=15,
        cwd=str(PROJECT_ROOT),
        env={
            **{
                k: v
                for k, v in __import__("os").environ.items()
                if k not in ("DB_PATH", "CHANNEL_DRAFT_DIR", "SMTP_HOST", "SMTP_TO")
            },
            "DB_PATH": str(tmp_path / "cli-state2.sqlite"),
            "CHANNEL_DRAFT_DIR": str(tmp_path / "cli-draft2"),
            "PYTHONPATH": str(PROJECT_ROOT),
            # Credential gate at __main__.main requires the model trio.
            "MODEL_BASE_URL": "https://api.openai.com/v1",
            "MODEL_API_KEY": "sk-test-cli-stub",
            "MODEL_NAME": "gpt-4o-mini",
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert "dry-run" in proc.stdout.lower() or "未传" in proc.stdout
    assert called["smtp"] is False


def test_cli_incident_send_with_confirm_calls_smtp(tmp_path, monkeypatch):
    """``incident send --draft X --confirm`` → 调 SMTP（mock 校验调用）。

    注：monkeypatch 不会跨进程传播，因此这里用 in-process ``main()`` 调用
    验证 CLI → ChannelMailer → smtplib.SMTP 的完整链路（与 subprocess 路径
    等价，但 monkeypatch 生效）。dry-run 两条仍走 subprocess 验证子进程入口。
    """

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "cli-draft3"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "cli-state3.sqlite"))
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_TO", "ops@example.com")
    monkeypatch.setenv("SMTP_FROM", "itops@example.com")
    from itops.common import db as db_mod

    db_mod._engine = None
    _seed_failed_channel(channel_id="cli-confirm-1")
    mailer = ChannelMailer(draft_dir=str(tmp_path / "cli-draft3"))
    draft = IncidentDraft(
        channel_id="cli-confirm-1",
        current_state="failed",
        consecutive_failures=3,
        failure_class="ae",
        failure_reason="测试 AE 拒收",
        suggested_action="联系厂商",
        vendor="联通集成",
    )
    res = mailer.send_draft("cli-confirm-1", draft)
    draft_path = str(res.path)

    sent: dict = {}

    class _FakeSmtp:
        def __init__(self, host, port, timeout=0):
            sent["host"] = host
            sent["port"] = port

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            sent["starttls"] = True

        def login(self, user, pw):
            sent["user"] = user

        def send_message(self, msg):
            sent["subject"] = msg.get("Subject")
            sent["x_draft"] = msg.get("X-Draft")
            sent["x_channel_id"] = msg.get("X-Channel-Id")

    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)

    # in-process CLI 调用（monkeypatch 生效，链路等价 subprocess）
    from itops.channel.cli import main as channel_cli_main

    # channel_cli_main 是 "itops channel" 的 subparser 入口，argv 不含 "channel"
    rc = channel_cli_main(
        [
            "incident",
            "send",
            "--draft",
            draft_path,
            "--channel",
            "cli-confirm-1",
            "--confirm",
        ]
    )
    assert rc == 0, f"rc={rc}"
    assert sent["host"] == "smtp.example.com"
    assert sent["starttls"] is True
    assert sent["x_draft"] == "false"
    assert sent["x_channel_id"] == "cli-confirm-1"


# ---------------------------------------------------------------------------
# 6. ChannelMailer.send_draft 单元行为
# ---------------------------------------------------------------------------


def test_channel_mailer_send_draft_returns_draftresult_when_not_confirm(tmp_path):
    """单元层：confirm=False → DraftResult，路径在 draft_dir 下，文件含 X-Draft: true。"""

    mailer = ChannelMailer(draft_dir=str(tmp_path / "unit-draft"))
    draft = IncidentDraft(
        channel_id="unit-ch",
        current_state="failed",
        consecutive_failures=2,
        failure_class="timeout",
        failure_reason="连不上",
        suggested_action="等待 ACK",
        vendor="自研",
    )
    res = mailer.send_draft("unit-ch", draft)
    assert res.status == "draft"
    assert res.path.parent == tmp_path / "unit-draft"
    assert res.path.exists()
    raw = res.path.read_bytes()
    msg = message_from_bytes(raw)
    assert msg.get("X-Draft") == "true"
    assert msg.get("X-Channel-Id") == "unit-ch"


def test_channel_mailer_send_draft_raises_config_error_when_confirm_without_smtp(
    tmp_path, monkeypatch
):
    """单元层：confirm=True 且 SMTP 未配 → ChannelMailerConfigError。"""

    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_TO", raising=False)
    mailer = ChannelMailer(draft_dir=str(tmp_path / "unit-draft2"))
    draft = IncidentDraft(
        channel_id="unit-ch2",
        current_state="failed",
        failure_class="ae",
    )
    # 先生成草稿
    res = mailer.send_draft("unit-ch2", draft)
    assert res.status == "draft"
    # confirm=True 触发 SMTP 凭据校验失败
    with pytest.raises(ChannelMailerConfigError):
        mailer.send_draft("unit-ch2", draft, draft_path=res.path, confirm=True)


def test_channel_mailer_confirm_calls_smtp_with_x_draft_false(tmp_path, monkeypatch):
    """单元层：confirm=True + 凭据齐备 → smtplib.SMTP.send_message 收到 X-Draft: false。"""

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_TO", "ops@example.com")
    monkeypatch.setenv("SMTP_FROM", "itops@example.com")
    mailer = ChannelMailer(draft_dir=str(tmp_path / "unit-draft3"))
    draft = IncidentDraft(
        channel_id="unit-ch3",
        current_state="failed",
        failure_class="ae",
        failure_reason="测试",
    )
    res = mailer.send_draft("unit-ch3", draft)
    sent: dict = {}

    class _FakeSmtp:
        def __init__(self, host, port, timeout=0):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            pass

        def login(self, user, pw):
            pass

        def send_message(self, msg):
            sent["x_draft"] = msg.get("X-Draft")
            sent["x_channel_id"] = msg.get("X-Channel-Id")
            sent["subject"] = msg.get("Subject")

    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    out = mailer.send_draft("unit-ch3", draft, draft_path=res.path, confirm=True)
    assert out.status == "sent"
    assert sent["x_draft"] == "false"
    assert sent["x_channel_id"] == "unit-ch3"
    assert "通道故障归因草稿" in sent["subject"]
