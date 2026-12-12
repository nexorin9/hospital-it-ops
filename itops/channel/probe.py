"""MLLP 探活：发送 ORM^O01 等回 ACK，分类成 5 态机状态。

协议要点（HL7 v2 over MLLP，参考 :rfc:`MLLP` 与 HL7 v2.5 ORM 章节）：

* MLLP 帧 = ``<VT> payload <FS><CR>``；``<VT>=0x0B``、``<FS>=0x1C``、``<CR>=0x0D``
* 接收方在 ``<FS><CR>`` 后回 ``<ACK><FS><CR>`` 或 ``<NACK><FS><CR>``
  （``<ACK>=0x06``、``<NACK>=0x15``）。完整 ACK 消息是 HL7 v2 ``ACK`` 段，
  第一个字段 MSA-1 为 ``AA``（accept）/ ``AE``（error）/ ``AR``（reject）。
* 本探活只关心 MSA-1：``AA``=healthy，``AE``/``AR``=degraded，
  超时/连接错误=按超时计。

模块级常量与异常：

* :class:`ProbeOutcome`  — 探活结果分类（healthy/ae/ar/timeout/conn_refused）
* :class:`ProbeResult`   — 单次探活的完整返回（outcome、latency、message_id 等）
* :class:`Probe`         — 实际探活器（``run`` 一次，``run_with_retry`` 多次）
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Mapping

log = logging.getLogger("itops.channel.probe")

# MLLP framing bytes
VT = b"\x0b"
FS = b"\x1c"
CR = b"\x0d"
ACK_BYTE = b"\x06"
NACK_BYTE = b"\x15"

# A minimal ORM^O01 message with MSH-10 (control id) = ORM0001; downstream
# just needs to echo back ACK with MSA-1 = AA. We don't validate ORC/OBR
# segments — this is a liveness probe, not a payload test.
ORM_O01 = (
    b"MSH|^~\\&|ITOPS|CHANNEL|TARGET|TARGET|"
    b"20260101000000||ORM^O01|ORM0001|P|2.5\r"
    b"PID|1||PROBE0001\r"
)


class ProbeOutcome(str, Enum):
    """探活结果分类。"""

    HEALTHY = "healthy"
    AE = "ae"
    AR = "ar"
    TIMEOUT = "timeout"
    CONN_REFUSED = "conn_refused"
    PROTOCOL = "protocol"


@dataclass
class ProbeConfig:
    """单次探活的配置。"""

    host: str = "127.0.0.1"
    port: int = 2575
    timeout_s: float = 1.0
    failure_threshold: int = 3  # 连续 N 次 timeout/AE 算 failed
    # HL7 上游可能要求 Control Id 不同；本探活固定 ORM0001。
    control_id: str = "ORM0001"

    def endpoint(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class ProbeResult:
    """单次探活的完整返回。"""

    channel_id: str
    outcome: ProbeOutcome
    latency_ms: int
    msa_code: str | None  # AA/AE/AR/None
    message_id: str | None
    reason: str
    new_state: str  # 5 态机的目标态
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict:
        return {
            "ts": self.ts,
            "channel_id": self.channel_id,
            "outcome": self.outcome.value,
            "latency_ms": int(self.latency_ms),
            "msa_code": self.msa_code,
            "message_id": self.message_id,
            "reason": self.reason,
            "new_state": self.new_state,
        }


# ---------------------------------------------------------------------------
# MLLP 帧解析 / 拼装
# ---------------------------------------------------------------------------


def encode_mllp(payload: bytes) -> bytes:
    """给 HL7 v2 报文加上 MLLP 帧（VT + payload + FS + CR）。"""

    if not payload.endswith(b"\r"):
        payload = payload + b"\r"
    return VT + payload + FS + CR


def decode_mllp_response(buf: bytes) -> tuple[str | None, str | None]:
    """从接收缓冲区解析 MLLP 响应。

    返回 ``(msa_code, message_id)``。``msa_code`` 是 ``AA/AE/AR`` 之一；
    解析失败返回 ``(None, None)``。
    """

    if not buf:
        return None, None
    # 容错：剥掉前导 VT 与尾随 FS/CR
    start = 0
    if buf[:1] == VT:
        start = 1
    end = len(buf)
    if buf.endswith(CR):
        end -= 1
    if buf[end - 1:end] == FS:
        end -= 1
    body = buf[start:end]
    if not body:
        return None, None

    # 0x06/0x15 单字节是简化 ACK（不少测试桩这么回）；正常 HL7 ACK 是段文本
    if body == ACK_BYTE:
        return "AA", None
    if body == NACK_BYTE:
        return "AE", None

    try:
        text = body.decode("ascii", errors="replace")
    except Exception:  # pragma: no cover
        return None, None
    msa_code = None
    message_id = None
    for line in text.split("\r"):
        if line.startswith("MSA|"):
            parts = line.split("|")
            if len(parts) >= 2:
                msa_code = parts[1].strip() or None
            if len(parts) >= 3:
                message_id = parts[2].strip() or None
            break
    return msa_code, message_id


# ---------------------------------------------------------------------------
# Probe
# ---------------------------------------------------------------------------


class Probe:
    """单次 / 多次探活。``run`` 跑一次，``run_with_retry`` 跑 N 次按阈值升级。"""

    def __init__(
        self,
        config: ProbeConfig | None = None,
        *,
        store=None,
    ) -> None:
        self._config = config or ProbeConfig()
        # store 是 :class:`itops.channel.store.ChannelRepository`；延迟导入避免循环
        self._store = store

    @property
    def config(self) -> ProbeConfig:
        return self._config

    def run(self, channel_id: str) -> ProbeResult:
        """对 ``channel_id`` 跑一次 MLLP 探活。

        * 健康 = 收到 ``AA`` → new_state = ``healthy``；
        * 单次 AE/AR/timeout → new_state = ``degraded``；
        * 连接被拒 = 同 degraded（按业务约定）；
        * 协议错 → degraded（不打 failed，留给重试累计）。
        """

        start = time.perf_counter()
        try:
            with socket.create_connection(
                (self._config.host, self._config.port),
                timeout=self._config.timeout_s,
            ) as sock:
                sock.sendall(encode_mllp(ORM_O01))
                # 等 ACK：4 KB 上限避免被恶意服务撑爆
                buf = b""
                sock.settimeout(self._config.timeout_s)
                while not buf.endswith(FS + CR):
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        # 真实心跳丢失：让 timeout 往上抛，由外层 except
                        # ``(socket.timeout, TimeoutError)`` 归类为 TIMEOUT。
                        # **不要**把 chunk 设为 b"" 跳出循环，那样会走
                        # PROTOCOL 路径并且不累计 ``consecutive_failures``，
                        # 导致「3 次心跳丢失」永远切不到 ``failed``。
                        raise
                    if not chunk:
                        # 服务端主动断连（EOF）— 走 PROTOCOL 路径
                        break
                    buf += chunk
                    if len(buf) > 8192:
                        # 防卡死：协议层任何 >8KB 都不正常
                        buf = buf[:8192]
                        break
            latency_ms = int((time.perf_counter() - start) * 1000)
            msa_code, message_id = decode_mllp_response(buf)
        except ConnectionRefusedError as exc:
            latency_ms = int((time.perf_counter() - start) * 1000)
            return ProbeResult(
                channel_id=channel_id,
                outcome=ProbeOutcome.CONN_REFUSED,
                latency_ms=latency_ms,
                msa_code=None,
                message_id=None,
                reason=f"conn refused: {exc}",
                new_state="degraded",
            )
        except (socket.timeout, TimeoutError) as exc:
            latency_ms = int((time.perf_counter() - start) * 1000)
            return ProbeResult(
                channel_id=channel_id,
                outcome=ProbeOutcome.TIMEOUT,
                latency_ms=latency_ms,
                msa_code=None,
                message_id=None,
                reason=f"timeout after {self._config.timeout_s}s: {exc}",
                new_state="degraded",
            )
        except OSError as exc:
            latency_ms = int((time.perf_counter() - start) * 1000)
            return ProbeResult(
                channel_id=channel_id,
                outcome=ProbeOutcome.PROTOCOL,
                latency_ms=latency_ms,
                msa_code=None,
                message_id=None,
                reason=f"socket error: {exc}",
                new_state="degraded",
            )

        if msa_code == "AA":
            return ProbeResult(
                channel_id=channel_id,
                outcome=ProbeOutcome.HEALTHY,
                latency_ms=latency_ms,
                msa_code=msa_code,
                message_id=message_id,
                reason="AA ack",
                new_state="healthy",
            )
        if msa_code in ("AE", "AR"):
            return ProbeResult(
                channel_id=channel_id,
                outcome=ProbeOutcome(msa_code.lower()),
                latency_ms=latency_ms,
                msa_code=msa_code,
                message_id=message_id,
                reason=f"{msa_code} from upstream",
                new_state="degraded",
            )
        return ProbeResult(
            channel_id=channel_id,
            outcome=ProbeOutcome.PROTOCOL,
            latency_ms=latency_ms,
            msa_code=msa_code,
            message_id=message_id,
            reason=f"unparseable msa_code={msa_code!r}",
            new_state="degraded",
        )

    def run_with_retry(
        self,
        channel_id: str,
        *,
        current_state: str = "healthy",
        consecutive_failures: int = 0,
        force_target: str | None = None,
    ) -> tuple[ProbeResult, int, str, int | None]:
        """跑一次探活并把结果折算成 5 态机目标态。

        返回 ``(probe_result, new_consecutive_failures, target_state, channel_pk)``。

        * ``force_target`` 不为空时跳过折算（CLI 调试用）；
        * ``channel_pk`` 来自 store（无 store 时为 None）；
        * ``new_consecutive_failures`` 由调用方维护持久化（环境变量/文件），
          本函数只在内存中累计。
        """

        result = self.run(channel_id)

        if force_target is not None:
            target = force_target
        else:
            target = self._classify(
                current_state=current_state,
                consecutive_failures=consecutive_failures,
                outcome=result.outcome,
            )

        if result.outcome in (
            ProbeOutcome.HEALTHY,
        ):
            new_failures = 0
        elif result.outcome in (
            ProbeOutcome.AE,
            ProbeOutcome.AR,
            ProbeOutcome.TIMEOUT,
            ProbeOutcome.CONN_REFUSED,
        ):
            new_failures = consecutive_failures + 1
        else:
            new_failures = consecutive_failures  # protocol: 不累计

        if new_failures >= self._config.failure_threshold and target != "failed":
            # 跨阈值 → failed
            if self._classify(
                current_state=current_state,
                consecutive_failures=new_failures,
                outcome=result.outcome,
            ) == "failed":
                target = "failed"

        channel_pk = None
        if self._store is not None:
            row = self._store.get_by_channel_id(channel_id)
            if row is not None:
                channel_pk = row.id
        return result, new_failures, target, channel_pk

    def _classify(
        self,
        *,
        current_state: str,
        consecutive_failures: int,
        outcome: ProbeOutcome,
    ) -> str:
        """把 (current_state, 连续失败次数, outcome) 折算成 5 态目标。"""

        if outcome == ProbeOutcome.HEALTHY:
            if current_state in ("failed", "resuming", "recovered", "degraded"):
                # 单次 AA 不直接回 healthy：先经 recovered，由状态机决定
                return "recovered" if current_state != "healthy" else "healthy"
            return "healthy"
        # 任意失败
        if consecutive_failures + 1 >= self._config.failure_threshold:
            return "failed"
        if current_state == "healthy":
            return "degraded"
        if current_state == "degraded":
            return "degraded"
        if current_state == "recovered":
            return "degraded"
        if current_state == "failed":
            # 探活看到失败也保持 failed（自愈由其他流程触发）
            return "failed"
        if current_state == "resuming":
            return "failed"
        return "degraded"

    # --------------------------------------------------------------- convenience

    def apply_to_store(
        self,
        channel_id: str,
        target_state: str,
        result: ProbeResult,
        actor: str = "probe",
        *,
        consecutive_failures: int | None = None,
    ) -> int | None:
        """把目标态应用到 store：先 upsert 通道元信息，再走状态机迁移 + 留痕。

        ``consecutive_failures`` 是可选的「本次探活累计失败次数」；传进来后
        会通过 :meth:`ChannelRepository.set_consecutive_failures` 直接落库，
        状态机里的 ``update_state`` 不背这个字段（它只管 ``status`` /
        ``last_success_ts`` 等「业务可见态」）。失败注入测试需要这个字段
        跨过 3 次后能读回来，验证 ``failed`` 升级路径的语义闭环。
        """

        if self._store is None:
            return None
        row = self._store.get_by_channel_id(channel_id)
        if row is None:
            # 通道还没注册过：自动 upsert（探活就是注册入口之一）
            row = self._store.upsert(channel_id, status=target_state)
        # 走状态机
        try:
            self._store.update_state(
                channel_id=channel_id,
                new_state=target_state,
                last_ack_message_id=result.message_id,
                actor=actor,
                reason=f"probe outcome={result.outcome.value} msa={result.msa_code}",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("channel state update failed: %s", exc)
        # 落 consecutive_failures（探活专用字段，独立于状态机）
        if consecutive_failures is not None:
            try:
                self._store.set_consecutive_failures(
                    channel_id=channel_id,
                    consecutive_failures=int(consecutive_failures),
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("set consecutive_failures failed: %s", exc)
        # 写心跳 JSONL
        self._store.write_heartbeat(
            channel_id=channel_id,
            status=target_state,
            outcome=result.outcome.value,
            latency_ms=result.latency_ms,
            message_id=result.message_id,
            reason=result.reason,
            actor=actor,
        )
        return row.id


__all__ = [
    "Probe",
    "ProbeConfig",
    "ProbeOutcome",
    "ProbeResult",
    "encode_mllp",
    "decode_mllp_response",
]
