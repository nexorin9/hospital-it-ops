"""HL7 channel disconnect injector.

Simulates a network partition / HL7 listener crash by closing the mock
MLLP server's listening socket from the inside. The two trigger modes
supported are:

1. ``install_signal_handler(server)`` — installs a SIGUSR1 handler that
   closes the listening socket.  After the test process sends itself
   SIGUSR1, the next ``socket.create_connection((host, port))`` raises
   ``ConnectionRefusedError``.  This is the production-realistic path
   (运维 / K8s liveness probe killing the process).
2. ``kill_server(server)`` — directly calls :meth:`MockMLLPServer.kill`
   (closes server_sock + joins accept thread).  Used by tests that don't
   want to deal with signal delivery on Windows.

Either way the recovery path is the same: :class:`ResumeDaemon` issues
an MLLP heartbeat against the now-dead endpoint → ``MLLPConnectionError``
→ ``outcome="conn_error"`` → backoff row bumped to
``attempt_count=1, backoff_seconds=60``.
"""

from __future__ import annotations

import logging
import signal
import socket
from typing import Optional

from tests.fixtures.mllp.mock_server import MockMLLPServer

log = logging.getLogger("tests.failure_injection.inject_hl7_disconnect")


def install_signal_handler(server: MockMLLPServer) -> None:
    """Install a SIGUSR1 handler that closes the listening socket.

    The handler is intentionally a one-shot — after the first signal the
    socket is closed and subsequent SIGUSR1 are no-ops.  Tests that want
    a second kill cycle should call :func:`kill_server` directly.
    """

    closed = {"done": False}

    def _handler(_signum, _frame):  # noqa: ANN001
        if closed["done"]:
            return
        closed["done"] = True
        try:
            server.server_sock.close()
        except OSError as exc:
            log.warning("server_sock.close failed: %s", exc)
        # wake the accept loop out of its 0.2s select sleep
        try:
            server.stop_event.set()
        except Exception:  # noqa: BLE001
            pass
        log.info("SIGUSR1 received: HL7 listening socket closed")

    try:
        signal.signal(signal.SIGUSR1, _handler)
    except (ValueError, OSError, AttributeError) as exc:
        # Windows / non-main thread — fall back to a noop
        log.warning("SIGUSR1 handler install failed (%s); use kill_server()", exc)


def kill_server(server: MockMLLPServer) -> None:
    """Tear down the mock MLLP server immediately.

    Same effect as SIGUSR1: socket closed, accept thread joined.
    """

    server.kill()


def assert_conn_refused(server: MockMLLPServer, *, timeout: float = 0.5) -> None:
    """Assert that the server's port now refuses connections.

    Raises ``AssertionError`` if a fresh ``connect()`` still succeeds —
    callers should treat that as a signal-handler regression.
    """

    try:
        with socket.create_connection((server.host, server.port), timeout=timeout):
            raise AssertionError(
                f"port {server.host}:{server.port} still accepting after kill"
            )
    except (ConnectionRefusedError, OSError):
        return


def trigger_and_assert(
    server: MockMLLPServer,
    *,
    mode: str = "signal",
) -> Optional[int]:
    """Inject the disconnect in the requested mode and verify it took.

    Returns the previous ``server_sock.fileno()`` if signal mode was
    used (handy for forensic logs), or ``None`` otherwise.
    """

    prev_fd: Optional[int] = None
    if mode == "signal":
        install_signal_handler(server)
        import os as _os

        _os.kill(_os.getpid(), signal.SIGUSR1)
    else:
        kill_server(server)
    assert_conn_refused(server)
    return prev_fd


__all__ = [
    "install_signal_handler",
    "kill_server",
    "assert_conn_refused",
    "trigger_and_assert",
]
