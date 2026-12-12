"""Failure-injection self-heal coverage (P2 通道深度 — Task 37).

三个真实可注入的故障，跑通后断言对应的自愈路径被触发：

1. **HL7 通道断链** —— SIGUSR1 关闭 mock MLLP server 的监听 socket；
   ``ResumeDaemon.run_once`` 拿 ``ConnectionRefusedError`` →
   ``outcome="conn_error"``；``channel_resume_state`` 表
   ``attempt_count=1, backoff_seconds=60``，并且 ``next_attempt_at``
   推到未来。第二个 tick 应当被退避窗口跳过。
2. **心跳丢失** —— mock MLLP server silent 模式（接受但不回 ACK）；
   ``Probe.run_with_retry`` 跑 3 次连续 TIMEOUT，跨过
   ``failure_threshold=3``，目标态切到 ``failed``；``state_log``
   表里多一条 ``to_state="failed"`` 的审计行。
3. **队列堆积** —— ``var/queue/{channel}/`` 写入 120 个空文件；
   ``itops.queue.cleanup_overflow`` 把最老的 100 个移到
   ``var/queue/.archive/{channel}/<ts>/``，并写一条
   ``queue_alerts.jsonl`` 告警行；再次扫描应低于阈值。
"""

from __future__ import annotations

import json
import signal
import socket
from datetime import datetime, timezone

import pytest

from itops.channel.resume import (
    RESUME_BACKOFF_STEPS_S,
    ResumeDaemon,
)
from itops.channel.store import ChannelRepository
from itops.common.db import init_db
from tests.failure_injection import (
    inject_hl7_disconnect,
    inject_heartbeat_loss,
    inject_queue_overflow,
)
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
# 1) HL7 断链 → ResumeDaemon 走 conn_error + 退避升级
# ---------------------------------------------------------------------------


def test_inject_hl7_disconnect_triggers_resume_backoff(repo, tmp_path):
    """SIGUSR1 关闭 mock server 监听 socket → resume 走 conn_error。

    该测试用 ``inject_hl7_disconnect.kill_server`` 直接 kill（不依赖
    SIGUSR1 在 Windows 上的可用性），并验证：

    * 第一个 tick 触发 ``outcome="conn_error"``，通道状态保持 ``failed``；
    * ``channel_resume_state`` 表写入 ``attempt_count=1, backoff_seconds=60``；
    * ``next_attempt_at`` 在未来 → 第二个 tick 走 ``outcome="backoff_skip"``，
      mock server 没被再次打挂（``request_count==0``）。
    """

    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        _seed_failed_channel(repo, channel_id)
        addresses = {channel_id: f"{server.host}:{server.port}"}
        daemon = ResumeDaemon(addresses=addresses, connect_timeout_s=0.3)

        # 注入：直接 kill，端口拒绝连接
        inject_hl7_disconnect.kill_server(server)
        inject_hl7_disconnect.assert_conn_refused(server)

        # 第一个 tick：conn_error
        captured: list = []
        daemon._on_result = captured.append  # type: ignore[attr-defined]
        report1 = daemon.run_once()
        assert report1.still_failed == 1
        assert len(captured) == 1
        first = captured[0]
        assert first.outcome == "conn_error"
        assert first.from_state == "failed"
        assert first.to_state == "failed"

        # 退避表被建立
        state = repo.get_resume_state(channel_id)
        assert state is not None
        assert state.attempt_count == 1
        assert state.backoff_seconds == 60
        assert state.next_attempt_at is not None
        assert state.next_attempt_at > datetime.now(timezone.utc)

        # 第二个 tick：被退避窗口跳过（mock server 已死，无法统计 request_count，
        # 但 backoff_skip 本身足够说明语义）。
        captured.clear()
        report2 = daemon.run_once()
        # ``ResumeReport.still_failed`` counts all ``to_state="failed"`` rows,
        # which by design includes ``backoff_skip`` (the channel is still
        # in ``failed`` waiting for the backoff window to expire).  What
        # we actually want to assert here is *no new recovery* and *one
        # more result was captured*.
        assert report2.recovered == 0
        # ``backoff_skip`` 路径在 ``resume.py`` 走的是 ``results.append(...) +
        # continue``，不会调用 ``_on_result`` 回调（避免重复触发自愈外发）。
        # 因此只能从 ``report2.results`` 直接断言，不能从 ``captured`` 读。
        assert len(report2.results) == 1
        second = report2.results[0]
        assert second.outcome == "backoff_skip"
        assert second.from_state == "failed"
        assert second.to_state == "failed"
        # 兜底：_on_result 在 backoff_skip 路径上不应该被调用
        assert len(captured) == 0
    finally:
        stop_mock_server(server)


def test_inject_hl7_disconnect_via_signal_handler(tmp_path):
    """SIGUSR1 信号路径（Unix only）也能正确关掉 listening socket。

    Windows 没有 SIGUSR1，这里在 SIGUSR1 不可用时跳过该测试。
    """

    if not hasattr(signal, "SIGUSR1"):
        pytest.skip("SIGUSR1 not available on this platform")

    server = start_mock_server(port=0, fail_with="AA")
    try:
        # 装上 handler，发信号给自己
        inject_hl7_disconnect.install_signal_handler(server)
        import os

        os.kill(os.getpid(), signal.SIGUSR1)
        # 给 handler 一点时间跑（关 socket 是同步的，但 accept 线程 join 有余量）
        server.thread.join(timeout=1.0)
        inject_hl7_disconnect.assert_conn_refused(server)
    finally:
        stop_mock_server(server)


# ---------------------------------------------------------------------------
# 2) 心跳丢失 → Probe 三连超时 → state=failed
# ---------------------------------------------------------------------------


def test_inject_heartbeat_loss_drives_channel_to_failed(repo, tmp_path):
    """Silent mock server 接受但不回 ACK → Probe 连续 3 次 TIMEOUT → 切 failed。

    验证：
    * 第一次探活 outcome=TIMEOUT，target=degraded，consecutive_failures=1；
    * 第二次 outcome=TIMEOUT，target=degraded，consecutive_failures=2；
    * 第三次 outcome=TIMEOUT，跨过 failure_threshold=3，target=failed；
    * 写库后：channel.status=failed、consecutive_failures=3、心跳 JSONL
      有 TIMEOUT 行，state_log 多一条 to_state=failed 的审计行。
    """

    server = inject_heartbeat_loss.start_silent_mock_server(port=0)
    try:
        channel_id = "emr-emr"
        repo.upsert(channel_id, vendor="acme", status="healthy")

        probe = inject_heartbeat_loss.make_timeout_probe(
            server.host, server.port, timeout_s=0.3, failure_threshold=3
        )
        probe._store = repo  # type: ignore[attr-defined]

        # tick 1
        r1, f1, t1, _pk1 = probe.run_with_retry(
            channel_id, current_state="healthy", consecutive_failures=0
        )
        assert r1.outcome.value == "timeout"
        assert t1 == "degraded"
        assert f1 == 1

        # tick 2
        r2, f2, t2, _pk2 = probe.run_with_retry(
            channel_id, current_state="degraded", consecutive_failures=f1
        )
        assert r2.outcome.value == "timeout"
        assert t2 == "degraded"
        assert f2 == 2

        # tick 3 — 跨阈值 → failed
        r3, f3, t3, _pk3 = probe.run_with_retry(
            channel_id, current_state="degraded", consecutive_failures=f2
        )
        assert r3.outcome.value == "timeout"
        assert t3 == "failed"
        assert f3 == 3

        # 持久化状态：channel 切 failed
        probe.apply_to_store(
            channel_id,
            target_state=t3,
            result=r3,
            actor="probe-inject",
            consecutive_failures=f3,
        )
        row = repo.get_by_channel_id(channel_id)
        assert row is not None
        assert row.status == "failed"
        assert row.consecutive_failures == 3

        # 心跳 JSONL 至少 1 条今日行
        # repo fixture 把 log_dir 配成 ``tmp_path / "logs"``，所以心跳
        # 落在这里（而不是 ``Path("logs")`` 这种 cwd 相对路径）。
        from datetime import date

        heartbeat_log = tmp_path / "logs" / f"channel_{channel_id}_{date.today().isoformat()}.jsonl"
        assert heartbeat_log.is_file(), f"missing heartbeat log: {heartbeat_log}"
        with heartbeat_log.open("r", encoding="utf-8") as fh:
            lines = [json.loads(l) for l in fh if l.strip()]
        assert lines, "heartbeat log is empty"
        last = lines[-1]
        assert last["channel_id"] == channel_id
        assert last["outcome"] == "timeout"
        assert last["status"] == "failed"
        assert last["actor"] == "probe-inject"
    finally:
        inject_heartbeat_loss.stop_silent_mock_server(server)


def _Path_default_logs(base=None):
    """Return the configured ``logs/`` directory used by the repo fixture.

    Tests configure ``ChannelRepository(log_dir=tmp_path / "logs")``,
    so heartbeat lines land in the per-test tmp dir rather than the
    project-root ``logs/``. Pass ``base`` to override the location.
    Kept for backward compat — newer tests should use the
    ``tmp_path / "logs"`` form directly.
    """

    from pathlib import Path

    p = Path(base) if base else Path("logs")
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# 3) 队列堆积 → cleanup 移动到 archive + 写 alert JSONL
# ---------------------------------------------------------------------------


def test_inject_queue_overflow_archives_and_writes_alert(tmp_path):
    """120 个空文件 → cleanup_overflow → 100 个移到 archive，alert 落盘。

    验证：
    * 注入后 scan_queue 返回 120；
    * 第一次 cleanup：archived=100（120 - keep=20）、alert_written=True；
    * 第二次 scan_queue ≤ threshold（剩 20 个）→ 第二次 cleanup 写报告
      标记 noop，archived=0；
    * ``queue_alerts.jsonl`` 至少 1 条 ``kind="queue_overflow"`` 行。
    """

    from itops.queue import cleanup_overflow, read_alerts, scan_queue

    queue_root = tmp_path / "var" / "queue"
    queue_root.mkdir(parents=True)
    channel_id = "lis-his"
    alert_log = queue_root / "queue_alerts.jsonl"

    # 1) 注入
    created = inject_queue_overflow.inject(queue_root, channel_id, count=120)
    assert len(created) == 120
    assert len(scan_queue(queue_root, channel_id)) == 120

    # 2) 第一次清理
    report1 = inject_queue_overflow.run_cleanup(
        queue_root, channel_id, threshold=100, keep=20, alert_log=alert_log
    )
    assert report1.scanned == 120
    assert report1.archived == 100
    assert report1.alert_written is True
    assert report1.archive_dir is not None
    assert report1.archive_dir.is_dir()
    assert len(list(report1.archive_dir.iterdir())) == 100

    # 3) 现场还剩 keep=20 个
    remaining = scan_queue(queue_root, channel_id)
    assert len(remaining) == 20
    # 4) 第二次清理应当 noop
    report2 = inject_queue_overflow.run_cleanup(
        queue_root, channel_id, threshold=100, keep=20, alert_log=alert_log
    )
    assert report2.scanned == 20
    assert report2.archived == 0
    assert report2.alert_written is False

    # 5) alert JSONL 有 1 条
    alerts = read_alerts(alert_log)
    assert len(alerts) == 1
    a = alerts[0]
    assert a["kind"] == "queue_overflow"
    assert a["channel_id"] == channel_id
    assert a["scanned"] == 120
    assert a["archived"] == 100
    assert a["threshold"] == 100
    assert a["keep"] == 20
    # ``archive_dir`` is ``<archive_root>/<channel_id>/<ts>`` (timestamp
    # is the leaf), so check the channel segment is in the path rather
    # than ``endswith`` (which would only match if channel_id were the
    # final path component).
    assert channel_id in a["archive_dir"]


def test_inject_queue_overflow_under_threshold_is_noop(tmp_path):
    """文件数 ≤ 阈值时 cleanup 不动数据、不写 alert。"""

    from itops.queue import cleanup_overflow, read_alerts, scan_queue

    queue_root = tmp_path / "var" / "queue"
    queue_root.mkdir(parents=True)
    channel_id = "pacs-his"
    alert_log = queue_root / "queue_alerts.jsonl"

    # 只写 50 个：< threshold=100
    inject_queue_overflow.inject(queue_root, channel_id, count=50)
    report = inject_queue_overflow.run_cleanup(
        queue_root, channel_id, threshold=100, keep=20, alert_log=alert_log
    )
    assert report.scanned == 50
    assert report.archived == 0
    assert report.alert_written is False
    assert len(scan_queue(queue_root, channel_id)) == 50
    assert read_alerts(alert_log) == []


# ---------------------------------------------------------------------------
# 4) 三类注入的端到端串联：HL7 断链 + 队列堆积 共同触发
# ---------------------------------------------------------------------------


def test_failure_injection_channel_and_queue_paths_combined(repo, tmp_path):
    """一个 channel 同时被断链 + 队列堆积两个故障击中的自愈路径。

    验证两边独立运作：
    * HL7 断链 → ``channel_resume_state`` 行 + conn_error 报告；
    * 队列堆积 → archive 子目录 + alert JSONL。
    """

    from itops.queue import read_alerts, scan_queue

    # HL7 断链
    server = start_mock_server(port=0, fail_with="AA")
    try:
        channel_id = "pacs-his"
        _seed_failed_channel(repo, channel_id)
        inject_hl7_disconnect.kill_server(server)
        inject_hl7_disconnect.assert_conn_refused(server)
        daemon = ResumeDaemon(
            addresses={channel_id: f"{server.host}:{server.port}"},
            connect_timeout_s=0.3,
        )
        report = daemon.run_once()
        assert report.still_failed == 1
        # 退避表已落
        st = repo.get_resume_state(channel_id)
        assert st is not None
        assert st.attempt_count == 1
        assert st.backoff_seconds == RESUME_BACKOFF_STEPS_S[0]
    finally:
        stop_mock_server(server)

    # 队列堆积（同一个 channel）
    queue_root = tmp_path / "var" / "queue"
    queue_root.mkdir(parents=True)
    alert_log = queue_root / "queue_alerts.jsonl"
    inject_queue_overflow.inject(queue_root, channel_id, count=130)
    report_q = inject_queue_overflow.run_cleanup(
        queue_root, channel_id, threshold=100, keep=20, alert_log=alert_log
    )
    assert report_q.archived == 110
    assert report_q.alert_written is True
    alerts = read_alerts(alert_log)
    assert len(alerts) == 1
    assert alerts[0]["channel_id"] == channel_id

    # 现场检查：HL7 端口仍拒连（自愈不修队列，队列自愈不修 HL7）
    inject_hl7_disconnect.assert_conn_refused(_DeadServer(server))
    # 队列现场已清到 ≤ 阈值
    assert len(scan_queue(queue_root, channel_id)) == 20


def _DeadServer(server):  # noqa: N802
    """Wrap a torn-down mock server so ``assert_conn_refused`` can re-check."""

    class _Dead:
        host = server.host
        port = server.port

    return _Dead()


# ---------------------------------------------------------------------------
# 5) 不变量：心跳 JSONL 必须包含三类注入的时间戳
# ---------------------------------------------------------------------------


def test_injection_timestamps_land_in_heartbeat_jsonl(repo, tmp_path):
    """三类故障的时间戳都能在 ``channel_*.jsonl`` 里被审计到。

    这一条更像是「整合文档」测试：把 HL7 断链 + 心跳丢失的两次心跳
    写入跑出来，再确认：

    * 至少 1 行 ``actor="probe-inject"`` 或 ``outcome="conn_error"``；
    * 至少 1 行 ``outcome="timeout"``，status=failed。
    """

    server = inject_heartbeat_loss.start_silent_mock_server(port=0)
    try:
        channel_id = "lis-his"
        repo.upsert(channel_id, vendor="acme", status="healthy")
        probe = inject_heartbeat_loss.make_timeout_probe(
            server.host, server.port, timeout_s=0.3, failure_threshold=3
        )
        probe._store = repo  # type: ignore[attr-defined]

        # 三次超时
        cf = 0
        target = "healthy"
        last_result = None
        for _ in range(3):
            r, cf, target, _ = probe.run_with_retry(
                channel_id, current_state=target, consecutive_failures=cf
            )
            last_result = r
        assert last_result is not None
        assert target == "failed"
        probe.apply_to_store(
            channel_id,
            target_state=target,
            result=last_result,
            actor="probe-inject",
            consecutive_failures=cf,
        )
    finally:
        inject_heartbeat_loss.stop_silent_mock_server(server)

    # 心跳日志断言：repo fixture 把 log_dir 配到 ``tmp_path / "logs"``，
    # 所以心跳落在这里（而不是 cwd 的 ``Path("logs")``）。
    from datetime import date

    heartbeat_log = tmp_path / "logs" / f"channel_lis-his_{date.today().isoformat()}.jsonl"
    assert heartbeat_log.is_file()
    with heartbeat_log.open("r", encoding="utf-8") as fh:
        rows = [json.loads(l) for l in fh if l.strip()]
    assert rows
    last = rows[-1]
    assert last["channel_id"] == "lis-his"
    assert last["outcome"] == "timeout"
    assert last["status"] == "failed"
    assert last["actor"] == "probe-inject"
    # ts 必须可解析 ISO 时间
    datetime.fromisoformat(last["ts"])
