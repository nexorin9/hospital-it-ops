"""Tests for the backoff / resumable loop of :mod:`itops.channel.resume`.

Scope (P2 通道深度 — Task 24):

* 单通道 failed → 探活恢复 → 至少一次续传调用（即 mock server 收到
  ≥ 1 条 heartbeat 帧）。
* 连续 3 次自愈失败 → ``channel_resume_state`` 表里 ``backoff_seconds``
  升至 300s（按 60 → 120 → 300 升级）。
* ``run_once`` 在 ``next_attempt_at`` 未到时跳过该通道（``backoff_skip``
  outcome），状态保持 failed。
* 成功恢复会清空退避状态：下一次失败重新从 60s 起算。
* 异步入口 ``arun(max_ticks=N)`` 能跑满 N 轮后返回。

和 ``test_resume.py`` 的差异：本文件重点验证**退避表**与**异步循环**，
不是单次 state machine 走位。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from itops.channel.resume import (
    RESUME_BACKOFF_STEPS_S,
    ResumeDaemon,
    ResumeReport,
    ResumeResult,
)
from itops.channel.store import ChannelRepository
from itops.common.db import ChannelResumeState, init_db
from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    init_db()
    return ChannelRepository(log_dir=tmp_path / "logs")


def _seed_failed_channel(repo: ChannelRepository, channel_id: str) -> int:
    row = repo.upsert(channel_id, vendor="acme", status="failed")
    assert row.id is not None
    return int(row.id)


# ---------------------------------------------------------------------------
# Backoff escalation
# ---------------------------------------------------------------------------


def test_resume_backoff_escalates_to_300s_after_three_failures(repo):
    """连续 3 次自愈失败 → channel_resume_state.backoff_seconds = 300。"""

    channel_id = "pacs-his"
    row_id = _seed_failed_channel(repo, channel_id)
    # 上游不存在（端口 1 一般空闲）→ 必定 conn_error
    addresses = {channel_id: "127.0.0.1:1"}
    daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=0.3)

    # 第一次：attempt_count 0→1，backoff 升到 60s
    report1 = daemon.run_once()
    assert report1.still_failed == 1
    state1 = repo.get_resume_state(channel_id)
    assert state1 is not None
    assert state1.attempt_count == 1
    assert state1.backoff_seconds == 60

    # 第二次：为了不被 backoff 跳过，把 next_attempt_at 提前到过去
    state1.next_attempt_at = datetime.now(timezone.utc)
    repo.upsert_resume_state(
        channel_id,
        attempt_count=state1.attempt_count,
        backoff_seconds=state1.backoff_seconds,
        last_attempt_at=state1.last_attempt_at,
        next_attempt_at=state1.next_attempt_at,
    )
    report2 = daemon.run_once()
    assert report2.still_failed == 1
    state2 = repo.get_resume_state(channel_id)
    assert state2.attempt_count == 2
    assert state2.backoff_seconds == 120

    # 第三次：再次绕过 backoff 窗口
    state2.next_attempt_at = datetime.now(timezone.utc)
    repo.upsert_resume_state(
        channel_id,
        attempt_count=state2.attempt_count,
        backoff_seconds=state2.backoff_seconds,
        last_attempt_at=state2.last_attempt_at,
        next_attempt_at=state2.next_attempt_at,
    )
    report3 = daemon.run_once()
    assert report3.still_failed == 1
    state3 = repo.get_resume_state(channel_id)
    # 第 3 次失败：backoff 已升级到 300s（最后一次升级，再失败也保持 300s）
    assert state3.attempt_count == 3
    assert state3.backoff_seconds == 300
    # 通道状态仍 failed（自愈失败不切回）
    row = repo.get_by_id(row_id)
    assert row.status == "failed"


def test_resume_backoff_sequence_matches_spec(repo):
    """RESUME_BACKOFF_STEPS_S 与 spec/channels.yaml 完全一致。"""

    assert RESUME_BACKOFF_STEPS_S == (60, 120, 300)
    # 失败次数 0/1/2 → 60/120/300；3+ → 300（封顶）
    assert ResumeDaemon.next_backoff_seconds(0) == 60
    assert ResumeDaemon.next_backoff_seconds(1) == 120
    assert ResumeDaemon.next_backoff_seconds(2) == 300
    assert ResumeDaemon.next_backoff_seconds(3) == 300
    assert ResumeDaemon.next_backoff_seconds(99) == 300
    # 异常输入也安全
    assert ResumeDaemon.next_backoff_seconds(-1) == 60


# ---------------------------------------------------------------------------
# Recovery clears backoff
# ---------------------------------------------------------------------------


def test_resume_successful_recovery_clears_backoff_state(repo):
    """恢复成功 → channel_resume_state 行被清空。"""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "emr-emr"
        _seed_failed_channel(repo, channel_id)
        # 先制造一份「之前曾失败过」的退避表
        repo.upsert_resume_state(
            channel_id,
            attempt_count=2,
            backoff_seconds=120,
            next_attempt_at=datetime.now(timezone.utc),
        )
        assert repo.get_resume_state(channel_id) is not None

        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)
        report = daemon.run_once()

        assert report.recovered == 1
        # 成功路径：表里没这行了
        state = repo.get_resume_state(channel_id)
        assert state is None
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# Resumption after backoff window expires
# ---------------------------------------------------------------------------


def test_resume_skips_channel_inside_backoff_window(repo):
    """next_attempt_at 在未来 → run_once 直接跳过（不重连）。"""

    channel_id = "lis-his"
    _seed_failed_channel(repo, channel_id)
    # next_attempt_at 设为 1 小时后：远在窗口外
    future = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta

    future = future + timedelta(hours=1)
    repo.upsert_resume_state(
        channel_id,
        attempt_count=5,
        backoff_seconds=300,
        next_attempt_at=future,
    )

    # mock server 也起一下；保证如果 daemon 真的去探活，会被我们感知到
    server = start_mock_server(port=0, fail_with="AA")
    try:
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=2.0)
        report = daemon.run_once()
        # 不该重连：mock server 一次也没收到（这是关键——避免退避窗口内
        # 反复把上游打挂）
        assert server.request_count == 0
        # 退避表保持原状
        state = repo.get_resume_state(channel_id)
        assert state is not None
        assert state.attempt_count == 5
        assert state.backoff_seconds == 300
        # 结果列表里只有一条 backoff_skip 审计行（既能让 caller 看见
        # 「跳过原因」，又不会去改 channel 状态）
        assert len(report.results) == 1
        skip = report.results[0]
        assert skip.outcome == "backoff_skip"
        assert skip.channel_id == channel_id
        assert skip.from_state == "failed"
        assert skip.to_state == "failed"
        # 通道行状态保持 failed
        row = repo.get_by_channel_id(channel_id)
        assert row is not None and row.status == "failed"
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# Single channel failed → 探活恢复 → 续传调用 ≥ 1 次
# ---------------------------------------------------------------------------


def test_resume_daemon_recovers_failed_channel_with_retry(repo):
    """1 通道 failed → 探活恢复 → mock server 收到 ≥ 1 条 heartbeat。

    与 ``test_resume.py::test_resume_recovers_failed_channel_when_upstream_back``
    的差异：这里显式断言**续传调用次数**（≥ 1）以及
    ``last_ack_message_id`` 被记录到 channel 行上，便于审计 / 续传。
    """

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        row_id = _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}

        captured: list[ResumeResult] = []
        daemon = ResumeDaemon(
            addresses=addresses,
            connect_timeout_s=2.0,
            on_result=captured.append,
        )
        report = daemon.run_once()

        # 1) 续传调用次数 ≥ 1
        assert server.request_count >= 1
        # 2) 状态机：recovered
        assert report.recovered == 1
        assert report.still_failed == 0
        # 3) callback 被调用一次，且 outcome=recovered
        assert len(captured) == 1
        assert captured[0].outcome == "recovered"
        # 4) 通道行：status=recovered + last_ack_message_id 写库
        row = repo.get_by_id(row_id)
        assert row is not None
        assert row.status == "recovered"
        assert row.last_ack_message_id == "HBT0000"
        # 5) 退避表已清空
        assert repo.get_resume_state(channel_id) is None
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# 异步 arun 入口
# ---------------------------------------------------------------------------


def test_resume_daemon_arun_runs_n_ticks(repo):
    """异步 ``arun(max_ticks=N)`` 跑满 N 轮后返回。"""

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(
            addresses=addresses,
            connect_timeout_s=2.0,
            probe_interval_s=0.05,  # 跑得快一点
        )
        reports = asyncio.run(daemon.arun(max_ticks=2))
        assert isinstance(reports, list)
        assert len(reports) == 2
        for r in reports:
            assert isinstance(r, ResumeReport)
        # 第一轮：恢复成功；第二轮：channel 已 recovered → 0 结果
        assert reports[0].recovered == 1
        assert reports[1].results == []
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# 仓库 CRUD 单元测试
# ---------------------------------------------------------------------------


def test_repo_upsert_and_clear_resume_state(repo):
    channel_id = "pacs-his"
    # 起始无行
    assert repo.get_resume_state(channel_id) is None
    # 首次 upsert
    row = repo.upsert_resume_state(
        channel_id,
        attempt_count=1,
        backoff_seconds=60,
    )
    assert isinstance(row, ChannelResumeState)
    assert row.attempt_count == 1
    assert row.backoff_seconds == 60
    # 二次 upsert：累加
    row2 = repo.upsert_resume_state(
        channel_id,
        attempt_count=2,
        backoff_seconds=120,
    )
    assert row2.id == row.id  # 同一行更新
    assert row2.attempt_count == 2
    assert row2.backoff_seconds == 120
    # list_resume_states 能查到
    all_rows = repo.list_resume_states()
    assert len(all_rows) == 1
    assert all_rows[0].channel_id == channel_id
    # clear
    assert repo.clear_resume_state(channel_id) is True
    assert repo.get_resume_state(channel_id) is None
    # 二次 clear：无副作用
    assert repo.clear_resume_state(channel_id) is False


def test_repo_list_resume_states_only_due_filter(repo):
    """``only_due=True`` 只返回 ``next_attempt_at <= now`` 的行。"""

    from datetime import timedelta

    now = datetime.now(timezone.utc)
    # 两条都登记
    repo.upsert_resume_state(
        "early-chan",
        attempt_count=1,
        backoff_seconds=60,
        next_attempt_at=now - timedelta(seconds=10),  # 早于 now → due
    )
    repo.upsert_resume_state(
        "late-chan",
        attempt_count=1,
        backoff_seconds=60,
        next_attempt_at=now + timedelta(hours=1),  # 远在未来 → not due
    )
    due = repo.list_resume_states(only_due=True)
    assert {r.channel_id for r in due} == {"early-chan"}
    all_rows = repo.list_resume_states(only_due=False)
    assert {r.channel_id for r in all_rows} == {"early-chan", "late-chan"}
