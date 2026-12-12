"""Heartbeat-loss injector.

Starts a mock MLLP server in ``silent`` mode (accepts the connection,
reads the ORM^O01 frame, then closes the socket **without** sending
back any ACK).  The client's :class:`Probe` waits up to ``timeout_s``
(default 30s) for the ACK and classifies the outcome as
``ProbeOutcome.TIMEOUT``.

Used by the failure-injection tests to drive the channel state machine
across the failure threshold (3 consecutive timeouts → ``failed``).
"""

from __future__ import annotations

import logging
from typing import Optional

from tests.fixtures.mllp.mock_server import MockMLLPServer, start_mock_server, stop_mock_server

log = logging.getLogger("tests.failure_injection.inject_heartbeat_loss")


def start_silent_mock_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    stall_after_read_s: float = 5.0,
) -> MockMLLPServer:
    """Start a mock MLLP server that swallows frames and never replies.

    行为：``fail_with="silent"`` 让 :func:`_serve` 读完一帧 ORM 之后
    **挂起** ``stall_after_read_s`` 秒再断；客户端的
    :func:`Probe.run` 在 ``timeout_s`` 内拿不到 ACK，分类为
    ``ProbeOutcome.TIMEOUT``。把 ``stall_after_read_s`` 设为 0 会回退到
    「立即 EOF」语义，分类会变成 ``PROTOCOL``（不是心跳丢失想要的）。

    默认 ``stall_after_read_s=5.0`` 远大于测试里的 ``timeout_s``（≤1s），
    保证连续 3 次 ``run_with_retry`` 都能撞到客户端的 socket timeout。
    """

    return start_mock_server(
        host=host,
        port=port,
        fail_with="silent",
        stall_after_read_s=stall_after_read_s,
    )


def stop_silent_mock_server(server: MockMLLPServer) -> None:
    stop_mock_server(server)


def make_timeout_probe(
    host: str,
    port: int,
    *,
    timeout_s: float = 0.5,
    failure_threshold: int = 3,
):
    """Construct a :class:`itops.channel.probe.Probe` with a short timeout.

    The default ``timeout_s=0.5`` is what the failure-injection tests
    use (the 30s in the spec is the production default; tests need to
    finish in seconds).  ``failure_threshold=3`` matches
    :data:`itops.channel.probe.ProbeConfig.failure_threshold`.
    """

    from itops.channel.probe import Probe, ProbeConfig

    cfg = ProbeConfig(host=host, port=port, timeout_s=timeout_s, failure_threshold=failure_threshold)
    return Probe(config=cfg)


__all__ = [
    "start_silent_mock_server",
    "stop_silent_mock_server",
    "make_timeout_probe",
]
