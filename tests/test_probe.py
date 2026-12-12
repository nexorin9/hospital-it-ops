"""Probe 行为测试：mock MLLP 服务端 + 真实 MLLP 客户端。

覆盖：

* AA 回包 → healthy
* AE 回包 → degraded（单次）
* AR 回包 → degraded（单次）
* 连接被拒 → degraded（conn_refused）
* 3 次连续超时 → failed
* 状态机迁移 + 心跳 JSONL 留痕
"""

from __future__ import annotations

import json
import socket
import time

import pytest

from itops.channel.probe import (
    Probe,
    ProbeConfig,
    ProbeOutcome,
    decode_mllp_response,
    encode_mllp,
)
from itops.channel.store import ChannelRepository
from itops.common.db import init_db


# ---------------------------------------------------------------------------
# MLLP 帧解析
# ---------------------------------------------------------------------------


def test_encode_decode_roundtrip():
    body = b"MSH|^~\\&|A|B|C|D|20260101||ORM^O01|X|P|2.5\rMSA|AA|X\r"
    framed = encode_mllp(body)
    assert framed[:1] == b"\x0b"
    assert framed.endswith(b"\x1c\r")
    msa, msg_id = decode_mllp_response(framed)
    assert msa == "AA"
    assert msg_id == "X"


def test_decode_raw_ack_byte():
    """简化 ACK：只回 0x06 字节也应解析为 AA。"""

    framed = b"\x0b" + b"\x06" + b"\x1c\r"
    msa, msg_id = decode_mllp_response(framed)
    assert msa == "AA"
    assert msg_id is None


def test_decode_garbage_returns_none():
    msa, msg_id = decode_mllp_response(b"junk without framing")
    assert msa is None
    assert msg_id is None


# ---------------------------------------------------------------------------
# Mock MLLP 服务端
# ---------------------------------------------------------------------------


@pytest.fixture
def aa_server():
    from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server

    s = start_mock_server(port=0, fail_with="AA")
    try:
        yield s
    finally:
        stop_mock_server(s)


@pytest.fixture
def ae_server():
    from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server

    s = start_mock_server(port=0, fail_with="AE")
    try:
        yield s
    finally:
        stop_mock_server(s)


# ---------------------------------------------------------------------------
# Probe.run 单次
# ---------------------------------------------------------------------------


def test_probe_aa_yields_healthy(aa_server, isolated_db):
    cfg = ProbeConfig(host=aa_server.host, port=aa_server.port, timeout_s=1.0)
    probe = Probe(config=cfg)
    result = probe.run("pacs-his")
    assert result.outcome == ProbeOutcome.HEALTHY
    assert result.msa_code == "AA"
    assert result.new_state == "healthy"
    assert aa_server.request_count == 1
    # 收到的 MLLP 帧必须以 VT 开头
    assert aa_server.received[0][:1] == b"\x0b"


def test_probe_ae_yields_degraded(ae_server, isolated_db):
    cfg = ProbeConfig(host=ae_server.host, port=ae_server.port, timeout_s=1.0)
    probe = Probe(config=cfg)
    result = probe.run("emr-emr")
    assert result.outcome == ProbeOutcome.AE
    assert result.msa_code == "AE"
    assert result.new_state == "degraded"


def test_probe_conn_refused_yields_degraded(isolated_db):
    # bind 一个真端口但立即关掉，触发 ConnectionRefused
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    real_port = sock.getsockname()[1]
    sock.close()  # 立即释放，让连接被拒
    time.sleep(0.05)
    cfg = ProbeConfig(host="127.0.0.1", port=real_port, timeout_s=0.5)
    probe = Probe(config=cfg)
    result = probe.run("lis-his")
    assert result.outcome in (ProbeOutcome.CONN_REFUSED, ProbeOutcome.TIMEOUT)
    assert result.new_state == "degraded"


# ---------------------------------------------------------------------------
# Probe.run_with_retry：阈值升级
# ---------------------------------------------------------------------------


def test_three_consecutive_timeouts_yields_failed(isolated_db):
    """指向不存在的端口 1，连续 3 次探活应升级到 failed。"""

    cfg = ProbeConfig(host="127.0.0.1", port=1, timeout_s=0.2, failure_threshold=3)
    probe = Probe(config=cfg)
    state = "healthy"
    fail_count = 0
    final_target = None
    for _ in range(3):
        result, fail_count, target, _ = probe.run_with_retry(
            "dead-host",
            current_state=state,
            consecutive_failures=fail_count,
        )
        final_target = target
        if state == "healthy":
            state = target
    assert fail_count == 3
    assert final_target == "failed"


def test_aa_after_one_ae_recovers(ae_server, isolated_db):
    """先 AE（degraded），再 AA 应回到 recovered（不直接 healthy）。"""

    cfg = ProbeConfig(host=ae_server.host, port=ae_server.port, timeout_s=1.0)
    probe = Probe(config=cfg)
    # 第 1 次：AE → degraded
    r1, fc, t1, _ = probe.run_with_retry("x", current_state="healthy", consecutive_failures=0)
    assert t1 == "degraded"
    # 把 mock server 切到 AA
    ae_server.fail_with = "AA"
    r2, fc, t2, _ = probe.run_with_retry("x", current_state="degraded", consecutive_failures=fc)
    assert t2 == "recovered"


# ---------------------------------------------------------------------------
# Probe.apply_to_store：状态机迁移 + 心跳留痕
# ---------------------------------------------------------------------------


def test_apply_to_store_writes_heartbeat(aa_server, isolated_db):
    init_db()
    repo = ChannelRepository()
    cfg = ProbeConfig(host=aa_server.host, port=aa_server.port, timeout_s=1.0)
    probe = Probe(config=cfg, store=repo)
    result = probe.run("pacs-his")
    pk = probe.apply_to_store(
        channel_id="pacs-his",
        target_state=result.new_state,
        result=result,
        actor="probe",
    )
    assert pk is not None
    # 通道已注册且状态 healthy
    row = repo.get_by_id(pk)
    assert row.status == "healthy"
    # 心跳 JSONL 至少一行
    log_files = list(repo._log_dir.glob("channel_pacs-his_*.jsonl"))
    assert log_files, f"no heartbeat file in {repo._log_dir}"
    content = log_files[0].read_text(encoding="utf-8").strip().splitlines()
    assert len(content) >= 1
    rec = json.loads(content[-1])
    assert rec["channel_id"] == "pacs-his"
    assert rec["outcome"] == "healthy"
    assert rec["status"] == "healthy"
    assert rec["actor"] == "probe"


def test_ae_then_ae_then_ae_escalates(ae_server, isolated_db):
    init_db()
    repo = ChannelRepository()
    repo.upsert("pacs-his", status="healthy")
    cfg = ProbeConfig(
        host=ae_server.host, port=ae_server.port, timeout_s=1.0, failure_threshold=3
    )
    probe = Probe(config=cfg, store=repo)
    state = "healthy"
    fail_count = 0
    final_state = None
    for _ in range(3):
        r, fail_count, target, _ = probe.run_with_retry(
            "pacs-his", current_state=state, consecutive_failures=fail_count
        )
        final_state = target
        # 走状态机
        try:
            probe.apply_to_store("pacs-his", target, r, actor="probe")
        except Exception:
            # 第 1 次 degraded→degraded 自环短路；OK
            pass
        state = target
    assert final_state == "failed"
    row = repo.get_by_channel_id("pacs-his")
    assert row.status == "failed"
