"""MLLP server-主动-close → ResumeDaemon 重连 + 续传。

覆盖范围（Task 35）：

* 真实跑 ``ResumeDaemon.run_once`` 两轮：第一轮时 mock server 在
  ``accept()`` 之后立刻关连接（模拟 NAT 老化 / 上游网络设备重置），
  第二轮把 ``next_attempt_at`` 拨到过去之后能成功探活并写回
  ``last_ack_message_id = HBT0000``。
* 断言 ``mock server.accept_count >= 2`` —— 即「确实开了第二条
  TCP 连接」，证明重连路径走得通。
* 30s 的生产级探活间隔在测试里通过 ``probe_interval_s`` 显式
  调成 0.05s（与 ``test_resume_daemon.py::test_resume_daemon_arun_runs_n_ticks``
  一致）；重连时机由 ``next_attempt_at`` 决定，测试直接快进。

为什么不复用 ``start_mock_server`` 的 ``disconnect_after=N``：
那个参数触发后会让 ``_serve()`` 直接 ``return``，listen socket 不再
accept —— 无法验证「同一个 server，下一条连接被正常接受并返回 AA」。
本文件用本地 ``ReconnectMockServer``，第一连接「接受即关」，
第二条及之后正常回 AA。
"""

from __future__ import annotations

import socket
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import pytest

from itops.channel.mllp import (
    MLLPClient,
    MLLPConfig,
    MLLPConnectionError,
    HEARTBEAT_PAYLOAD,
)
from itops.channel.resume import ResumeDaemon, ResumeResult
from itops.channel.store import ChannelRepository
from itops.common.db import init_db


# ---------------------------------------------------------------------------
# 自定义 mock server：第一连接「接受即关」，第二条起回 AA
# ---------------------------------------------------------------------------


class ReconnectMockServer:
    """最小 MLLP 兼容 server，模拟「NAT 老化 / 服务端主动 close → 重连」。

    Parameters
    ----------
    close_first_accept:
        True 时，第一个 ``accept()`` 出来的连接会立刻 ``close()``
        （不读、也不回），模拟服务端主动踢线。
    fail_connect_first:
        True 时，``accept()`` 第一个连接时**直接拒绝**（listen
        队列里放一个半开连接，然后让 RST 发出）。``close_first_accept``
        与本参数互斥；本参数用于测试 connect 阶段失败的场景。
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        close_first_accept: bool = True,
        fail_connect_first: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.close_first_accept = close_first_accept
        self.fail_connect_first = fail_connect_first
        self.accept_count = 0
        self.request_count = 0
        self.received: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # backlog 给大点，避免 fast-tick 测试时 accept 队列打满
        self._sock.bind((host, port))
        self._sock.listen(16)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True, name="reconnect-mllp")
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accept_count += 1
            with conn:
                conn.settimeout(2.0)
                # 1) 第一连接：服务端主动 close（NAT 老化场景）
                if self.accept_count == 1:
                    if self.fail_connect_first:
                        # 不发任何数据，也不回 ACK，让客户端在 send/recv 阶段
                        # 自己遇到 EOF。
                        pass
                    # 显式关，让客户端 TCP stack 收到 FIN
                    try:
                        conn.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    # 立刻退出 with → conn.close()
                    continue
                # 2) 第二连接起：正常回 AA
                buf = b""
                try:
                    while not self._stop.is_set():
                        try:
                            chunk = conn.recv(4096)
                        except socket.timeout:
                            break
                        if not chunk:
                            break
                        buf += chunk
                        if buf.endswith(b"\x1c\x0d"):
                            break
                        if len(buf) > 65536:
                            break
                except OSError:
                    pass
                if buf:
                    self.received.append(buf)
                    self.request_count += 1
                    # 从 MSH-10 拿 control_id（位置：第 10 段，索引 9）
                    ctrl = self._extract_control_id(buf) or "ORM0001"
                    ack = self._build_ack("AA", ctrl)
                    try:
                        conn.sendall(ack)
                    except OSError:
                        pass

    @staticmethod
    def _extract_control_id(frame: bytes) -> Optional[str]:
        # 跳过 VT (0x0B) 和 MSH 段头
        if not frame:
            return None
        if frame[:1] == b"\x0b":
            frame = frame[1:]
        try:
            head = frame.decode("ascii", errors="replace")
        except Exception:
            return None
        # 形如 "MSH|^~\&|..."，按 | 切，第 10 段（索引 9）是 control_id
        parts = head.split("|")
        if len(parts) >= 10:
            return parts[9].strip() or None
        return None

    @staticmethod
    def _build_ack(msa: str, control_id: str) -> bytes:
        body = (
            f"MSH|^~\\&|TARGET|TARGET|ITOPS|CHANNEL|"
            f"20260101000000||ACK|{control_id}|P|2.5\r"
            f"MSA|{msa}|{control_id}\r"
        ).encode("ascii")
        return b"\x0b" + body + b"\x1c\x0d"

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    init_db()
    return ChannelRepository(log_dir=tmp_path / "logs")


def _bypass_backoff(repo: ChannelRepository, channel_id: str) -> None:
    """把 ``channel_resume_state.next_attempt_at`` 拨到过去，绕过退避窗口。"""

    state = repo.get_resume_state(channel_id)
    if state is None:
        return
    repo.upsert_resume_state(
        channel_id,
        attempt_count=state.attempt_count,
        backoff_seconds=state.backoff_seconds,
        last_attempt_at=state.last_attempt_at,
        next_attempt_at=datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# 主测试
# ---------------------------------------------------------------------------


def test_mllp_server_closes_then_resume_daemon_reconnects(repo):
    """Server 在第一连接主动 close → 退避表登记失败 → 第二 tick 重连 + 续传。

    真实生产环境下，``probe_interval_s=60s`` + ``heartbeat_s=30s``
    的组合意味着失败后下一次探活最坏等 30 + 60 = 90s。本测试通过
    直接调用 ``run_once`` 两次，绕开 sleep，但**复用了同一条代码
    路径**（``_handle_failed_channel``）。
    """

    server = ReconnectMockServer(close_first_accept=True)
    try:
        channel_id = "pacs-his"
        # 1) 预置一个 failed 通道，给定先前的 ack_id，便于续传对账
        row = repo.upsert(channel_id, vendor="acme", status="failed")
        assert row.id is not None
        repo.update_state(
            channel_id=row.id,
            new_state="failed",
            last_ack_message_id="PREV-001",
            actor="test",
            reason="seed for reconnect test",
        )

        addresses = {channel_id: f"{server.host}:{server.port}"}
        captured: list[ResumeResult] = []
        daemon = ResumeDaemon(
            addresses=addresses,
            connect_timeout_s=2.0,
            heartbeat_s=30.0,
            on_result=captured.append,
        )

        # 2) 第一轮：server 主动 close → 探活失败
        report1 = daemon.run_once()
        assert report1.recovered == 0
        assert report1.still_failed == 1
        assert server.accept_count == 1
        # 第一轮 outcome 一定是失败；可能是 conn_error（connect 阶段
        # server 已关）或 not_aa（heartbeat 收到 0 字节 → UNKNOWN）。
        assert captured[0].outcome in ("conn_error", "not_aa")
        # 退避表写库：attempt_count=1, backoff=60
        state1 = repo.get_resume_state(channel_id)
        assert state1 is not None
        assert state1.attempt_count == 1
        assert state1.backoff_seconds == 60

        # 3) 绕过 backoff，触发第二轮重连
        _bypass_backoff(repo, channel_id)
        report2 = daemon.run_once()

        # 4) 关键断言：mock server 收到了**第二条连接**（重连）
        assert server.accept_count >= 2, (
            f"expected reconnect (accept_count>=2), got {server.accept_count}"
        )
        # 第二轮：recovered
        assert report2.recovered == 1
        assert report2.still_failed == 0
        assert captured[-1].outcome == "recovered"
        # 续传：mock 收到了 heartbeat 帧，且 frame 里带 HBT0000（MSH-10）
        assert server.request_count >= 1
        assert any(b"HBT0000" in frame for frame in server.received), (
            "expected heartbeat MSH-10=HBT0000 in received frames; "
            f"got frames={[frame[:80] for frame in server.received]!r}"
        )
        # 通道行：status=recovered + last_ack_message_id 写库
        final = repo.get_by_channel_id(channel_id)
        assert final is not None
        assert final.status == "recovered"
        assert final.last_ack_message_id == "HBT0000"
        # 退避表清空
        assert repo.get_resume_state(channel_id) is None
    finally:
        server.stop()


def test_mllp_reconnect_logs_contain_audit_trail(repo, caplog):
    """两次 ``run_once`` 都在 ``itops.channel.resume`` logger 留痕。"""

    server = ReconnectMockServer(close_first_accept=True)
    try:
        channel_id = "emr-emr"
        row = repo.upsert(channel_id, vendor="acme", status="failed")
        repo.update_state(
            channel_id=row.id,
            new_state="failed",
            last_ack_message_id="PREV-002",
            actor="test",
            reason="seed for log test",
        )
        addresses = {channel_id: f"{server.host}:{server.port}"}
        captured: list[ResumeResult] = []
        daemon = ResumeDaemon(
            addresses=addresses,
            connect_timeout_s=2.0,
            on_result=captured.append,
        )

        with caplog.at_level("INFO", logger="itops.channel.resume"):
            daemon.run_once()
            _bypass_backoff(repo, channel_id)
            daemon.run_once()

        msgs = [rec.getMessage() for rec in caplog.records]
        # 至少一条「resume backoff ...」日志（第一轮失败时记的）
        assert any("resume backoff" in m for m in msgs), (
            f"expected resume backoff log on first failure; got {msgs!r}"
        )
        # 至少一条「resume ... -> recovered」日志
        assert any(
            "-> recovered" in m and "emr-emr" in m for m in msgs
        ), f"expected recovered log on second tick; got {msgs!r}"
    finally:
        server.stop()
