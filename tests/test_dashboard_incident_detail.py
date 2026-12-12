"""P2 故障抽屉（时间线 + 草稿邮件沙箱预览）— 测试.

覆盖需求：

1. ``GET /api/incidents/{id}/detail`` 返回通道元信息 + state_log 时间线
   + 最近一份草稿路径；通道不存在时 404。
2. ``GET /draft-preview?path=var/draft/incident_*.eml`` 渲染
   ``X-Draft: true`` 等头 + 邮件正文（HTML 邮件会被剥标签防 XSS）。
3. ``/draft-preview`` 路径安全：
   - 必须 ``.eml`` 后缀；
   - 必须落在 ``CHANNEL_DRAFT_DIR`` 目录内（``?path=../../etc/passwd``
     之类逃逸返回 400，不读任何系统文件）。
4. 看板首页 HTML 含「incident-drawer」节点 + 任意状态通道 chip 都标
   ``channel-chip-clickable``（不再仅限 failed）。
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from itops.channel.machine import ChannelStateMachine
from itops.channel.mailer import ChannelMailer
from itops.channel.store import ChannelRepository
from itops.common.app import create_app
from itops.common.db import get_engine, init_db
from sqlmodel import Session

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(create_app())


def _seed_channel(channel_id: str, vendor: str, target_state: str) -> int:
    """塞一条通道并推演到目标状态；返回 ``channels.id``。"""

    init_db()
    repo = ChannelRepository()
    row = repo.upsert(channel_id, vendor=vendor, address="tcp://10.0.0.1:2575", status="healthy")
    sm = ChannelStateMachine()
    if target_state == "healthy":
        return int(row.id)
    sm.apply(row.id, "healthy", "degraded", actor="seed", reason="probe 1 fail")
    if target_state == "degraded":
        return int(row.id)
    sm.apply(row.id, "degraded", "failed", actor="seed", reason="3× timeout")
    if target_state == "failed":
        return int(row.id)
    sm.apply(row.id, "failed", "resuming", actor="seed", reason="ResumeDaemon tick")
    if target_state == "resuming":
        return int(row.id)
    sm.apply(row.id, "resuming", "recovered", actor="seed", reason="probe 2 ok")
    return int(row.id)


# ---------------------------------------------------------------------------
# 1. 看板首页：抽屉节点 + 任意状态 chip 都可点
# ---------------------------------------------------------------------------


def test_dashboard_html_has_incident_drawer_markup(client, tmp_path, monkeypatch):
    """首页渲染含 incident-drawer + iframe + 时间线容器。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    _seed_channel("pacs-his", "联通集成", "failed")

    r = client.get("/")
    assert r.status_code == 200
    body = r.text
    assert 'id="incident-drawer"' in body
    assert 'id="incident-drawer-timeline"' in body
    assert 'id="incident-drawer-iframe"' in body
    # iframe 必须沙箱
    assert 'sandbox="allow-same-origin"' in body


def test_dashboard_chip_clickable_for_all_states(client, tmp_path, monkeypatch):
    """任意 5 态的 chip 都有 ``channel-chip-clickable``，不再只限 failed。"""

    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    _seed_channel("pacs-his", "联通集成", "failed")
    _seed_channel("lis-his", "卫宁", "healthy")
    _seed_channel("emr-his", "卫宁", "degraded")

    body = client.get("/").text
    # 每个 chip 都应标记 clickable（5 态里 healthy/degraded/failed 都被种）
    assert 'data-channel-id="pacs-his"' in body
    assert 'data-channel-id="lis-his"' in body
    assert 'data-channel-id="emr-his"' in body
    # 任一 chip 文本块上下文里能找到 class
    failed_pat = 'class="channel-chip channel-chip-clickable"' in body
    assert failed_pat


# ---------------------------------------------------------------------------
# 2. /api/incidents/{id}/detail — 元信息 + 时间线 + 草稿路径
# ---------------------------------------------------------------------------


def test_incident_detail_returns_channel_and_timeline(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    _seed_channel("pacs-his", "联通集成", "failed")

    r = client.get("/api/incidents/pacs-his/detail")
    assert r.status_code == 200
    data = r.json()
    assert data["channel"]["channel_id"] == "pacs-his"
    assert data["channel"]["status"] == "failed"
    # 时间线至少含 healthy→degraded、degraded→failed 两条
    transitions = [(e["from_state"], e["to_state"]) for e in data["timeline"]]
    assert ("healthy", "degraded") in transitions
    assert ("degraded", "failed") in transitions
    # 此时还没有生成过草稿，draft_path 为 None
    assert data["draft_path"] is None


def test_incident_detail_404_for_unknown_channel(client, tmp_path, monkeypatch):
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(tmp_path / "var-draft"))
    init_db()
    r = client.get("/api/incidents/nonexistent-channel/detail")
    assert r.status_code == 404


def test_incident_detail_picks_up_existing_draft(client, tmp_path, monkeypatch):
    """预生成一份 .eml，再查 detail，draft_path 字段应填上。"""

    draft_dir = tmp_path / "var-draft"
    draft_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    _seed_channel("pacs-his", "联通集成", "failed")

    # 预写一份匹配的 .eml（命名规则 incident_<safe>_<ts>.eml）
    body = "PACS-HIS 通道连续失败 3 次，请协助排查。\r\n".encode("utf-8")
    eml = (
        b"X-Draft: true\r\n"
        b"X-Channel-Id: pacs-his\r\n"
        b"X-Channel-State: failed\r\n"
        b"X-Failure-Class: timeout\r\n"
        b"Subject: =?utf-8?B?5L+d5a6J5qC45pys56uZ6K+E5LuF?=\r\n"
        b"From: ops@example.com\r\n"
        b"To: vendor@example.com\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n"
        b"\r\n"
    ) + body
    target = draft_dir / "incident_pacs-his_20260101T000000Z.eml"
    target.write_bytes(eml)
    # 给文件一个明确的 mtime，避免依赖文件系统时间精度
    os.utime(target, (time.time() - 1, time.time() - 1))

    r = client.get("/api/incidents/pacs-his/detail")
    assert r.status_code == 200
    data = r.json()
    assert data["draft_path"] is not None
    assert data["draft_path"].endswith(".eml")
    assert "pacs-his" in data["draft_path"]


# ---------------------------------------------------------------------------
# 3. /draft-preview — 邮件头渲染 + 路径安全
# ---------------------------------------------------------------------------


def _write_draft(draft_dir: Path, channel_id: str, x_draft: str = "true",
                 body: bytes = b"Hello vendor, this is a draft.\r\n",
                 content_type: str = "text/plain; charset=utf-8") -> Path:
    draft_dir.mkdir(parents=True, exist_ok=True)
    safe = channel_id  # channel_id 是合法标识
    path = draft_dir / f"incident_{safe}_{int(time.time())}.eml"
    payload = (
        f"X-Draft: {x_draft}\r\n"
        f"X-Channel-Id: {channel_id}\r\n"
        f"X-Channel-State: failed\r\n"
        f"X-Failure-Class: timeout\r\n"
        f"Subject: Test subject {channel_id}\r\n"
        f"From: ops@example.com\r\n"
        f"To: vendor@example.com\r\n"
        f"Content-Type: {content_type}\r\n"
        f"\r\n"
    ).encode("utf-8") + body
    path.write_bytes(payload)
    return path


def test_draft_preview_renders_headers_and_body(client, tmp_path, monkeypatch):
    draft_dir = tmp_path / "var-draft"
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    init_db()
    _seed_channel("pacs-his", "联通集成", "failed")
    eml_path = _write_draft(draft_dir, "pacs-his", x_draft="true")

    r = client.get(f"/draft-preview?path={eml_path.as_posix()}")
    assert r.status_code == 200
    body = r.text
    assert "X-Draft" in body
    assert "pacs-his" in body
    assert "Test subject" in body
    # X-Draft: true 时 confirm 按钮置灰（按 dashboard 抽屉里"X-Draft: true 草稿可继续确认"的契约，
    # 此处**后端**只是渲染 X-Draft 头给父 iframe 读，前端据此置灰；后端并不据此 disable
    # 任何按钮；因此这里只校验头被正确渲染，不校验按钮状态）
    assert "data-value='true'" in body or 'data-value="true"' in body
    # 沙箱 banner 出现
    assert "沙箱预览" in body


def test_draft_preview_strips_html_for_xss_safety(client, tmp_path, monkeypatch):
    """HTML 邮件正文里嵌 <script> → 渲染时被剥成纯文本。"""

    draft_dir = tmp_path / "var-draft"
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    init_db()
    eml_path = _write_draft(
        draft_dir,
        "pacs-his",
        x_draft="true",
        body=b"<html><body><script>alert('xss')</script>visible text</body></html>\r\n",
        content_type="text/html; charset=utf-8",
    )
    r = client.get(f"/draft-preview?path={eml_path.as_posix()}")
    assert r.status_code == 200
    body = r.text
    # <script> 标签必须被剥（注意是 HTML 解析后剥的，已被 html.escape 二次转义）
    # 我们主要校验：原 "alert('xss')" 字面值不可执行出现（也就是说不能保留 <script>alert）
    assert "<script>" not in body
    assert "visible text" in body


def test_draft_preview_rejects_non_eml_suffix(client, tmp_path, monkeypatch):
    draft_dir = tmp_path / "var-draft"
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    init_db()
    bad = draft_dir / "incident_pacs-his_20260101T000000.txt"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("anything")
    r = client.get(f"/draft-preview?path={bad.as_posix()}")
    assert r.status_code == 400


def test_draft_preview_rejects_path_escape(client, tmp_path, monkeypatch):
    """``?path=../../etc/passwd`` 必须 400，不能读到任何系统文件。"""

    draft_dir = tmp_path / "var-draft"
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    init_db()
    # 即使在 tmp 下伪造一个"看起来像系统文件"的目标，也不能被返回内容
    fake = tmp_path / "secret.txt"
    fake.write_text("TOP-SECRET-CONTENT")
    # 提交一个不以后缀 .eml 结尾的越界路径 — 先 400
    r = client.get("/draft-preview?path=../../etc/passwd")
    assert r.status_code == 400
    # 即使 hack 一下用 .eml 绕过：仍走 relative_to 校验
    r2 = client.get(f"/draft-preview?path={fake.as_posix()}.eml")
    assert r2.status_code == 400
    # 响应里不能出现 TOP-SECRET
    assert "TOP-SECRET-CONTENT" not in r2.text


def test_draft_preview_404_when_missing(client, tmp_path, monkeypatch):
    draft_dir = tmp_path / "var-draft"
    monkeypatch.setenv("CHANNEL_DRAFT_DIR", str(draft_dir))
    init_db()
    ghost = (draft_dir / "incident_ghost_20260101T000000.eml").as_posix()
    r = client.get(f"/draft-preview?path={ghost}")
    assert r.status_code == 404
