"""Threaded TCP MLLP mock server for tests.

用法（pytest fixture）::

    from tests.fixtures.mllp.mock_server import start_mock_server, stop_mock_server

    server = start_mock_server(port=0)        # 端口 0 → 自动选可用端口
    try:
        host, port = server.host, server.port
        # ...用 host:port 触发 Probe ...
    finally:
        stop_mock_server(server)

行为：

* 默认回 AA（``<ACK><FS><CR>``）— 完整 HL7 ACK 段也行，下游解析按 MSA-1 走。
* ``server.fail_with = "ae"`` 把后续响应改成 AE。
* ``server.disconnect_after = N`` 在第 N 次后关闭连接，模拟半开故障。
* ``server.kill()`` 立即关停，触发 ``ConnectionRefusedError``。
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

VT = b"\x0b"
FS = b"\x1c"
CR = b"\x0d"
ACK_BYTE = b"\x06"


def _build_ack(msa: str = "AA", control_id: str = "ORM0001") -> bytes:
    """Return a MLLP-framed HL7 ACK (AA / AE / AR).

    ``control_id`` is echoed as MSH-10 and MSA-2 so the client can correlate
    the response with the message it sent.
    """

    body = (
        f"MSH|^~\\&|TARGET|TARGET|ITOPS|CHANNEL|"
        f"20260101000000||ACK|{control_id}|P|2.5\r"
        f"MSA|{msa}|{control_id}\r"
    ).encode("ascii")
    return VT + body + FS + CR


def _extract_control_id(buf: bytes) -> str:
    """Best-effort MSH-10 extraction from a raw MLLP frame.

    Returns the request's control id, or ``"ORM0001"`` if extraction
    fails — keeps the mock predictable for the silent / malformed cases.
    """

    try:
        text = buf.decode("ascii", errors="replace")
    except Exception:
        return "ORM0001"
    # Strip leading VT if present.
    if text.startswith("\x0b"):
        text = text[1:]
    # Take only the first segment (up to CR or FS+CR).
    head = text.split("\r", 1)[0]
    if not head.startswith("MSH"):
        return "ORM0001"
    parts = head.split("|")
    # parts[0]="MSH", parts[1]=MSH-2 (encoding chars), parts[n]=MSH-(n+1)
    # MSH-10 is at index 9.
    if len(parts) >= 10 and parts[9].strip():
        return parts[9].strip()
    return "ORM0001"


@dataclass
class MockMLLPServer:
    host: str
    port: int
    server_sock: socket.socket = field(repr=False)
    thread: threading.Thread = field(repr=False)
    stop_event: threading.Event = field(repr=False)
    received: list[bytes] = field(default_factory=list)
    fail_with: str = "AA"  # AA / AE / AR / raw_ack / silent / stall
    disconnect_after: Optional[int] = None  # 收到 N 条后断连
    stall_after_read_s: float = 0.0  # silent 模式：读完请求后挂起多少秒再断
    accept_count: int = 0  # 已接受连接数
    request_count: int = 0  # 已收到完整 ORM 数

    def kill(self) -> None:
        self.stop_event.set()
        try:
            self.server_sock.close()
        except OSError:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=2.0)


def _serve(server: MockMLLPServer) -> None:
    server.server_sock.settimeout(0.2)
    while not server.stop_event.is_set():
        try:
            conn, _addr = server.server_sock.accept()
        except socket.timeout:
            continue
        except OSError:
            return
        server.accept_count += 1
        with conn:
            conn.settimeout(2.0)
            buf = b""
            try:
                while not server.stop_event.is_set():
                    try:
                        chunk = conn.recv(4096)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    buf += chunk
                    if buf.endswith(FS + CR):
                        break
                    if len(buf) > 8192:
                        break
            except OSError:
                pass
            if buf:
                server.received.append(buf)
                server.request_count += 1
                if server.disconnect_after and server.request_count >= server.disconnect_after:
                    # 立即关：不回任何字节
                    return
                # Echo the request's MSH-10 so the client can correlate
                # the response with the message it just sent.
                control_id = _extract_control_id(buf)
                fw = (server.fail_with or "").lower()
                if fw == "aa":
                    conn.sendall(_build_ack("AA", control_id))
                elif fw == "ae":
                    conn.sendall(_build_ack("AE", control_id))
                elif fw == "ar":
                    conn.sendall(_build_ack("AR", control_id))
                elif fw == "raw_ack":
                    conn.sendall(VT + ACK_BYTE + FS + CR)
                elif fw == "silent":
                    if server.stall_after_read_s > 0:
                        # 模拟真实心跳丢失：挂起，让客户端的 recv 撞 timeout
                        time.sleep(server.stall_after_read_s)
                    # 收到就断，不回（无 stall 时立即 EOF → 客户端 PROTOCOL）
                elif fw == "stall":
                    # 一直挂起直到 stop_event；客户端的 recv 必然撞 timeout
                    if not server.stop_event.wait(timeout=server.stall_after_read_s or 5.0):
                        pass
                    # 跳出 with conn：close


def start_mock_server(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    fail_with: str = "AA",
    disconnect_after: Optional[int] = None,
    stall_after_read_s: float = 0.0,
) -> MockMLLPServer:
    """Bind on host:port (0 = ephemeral) and start the accept thread."""

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(8)
    real_port = sock.getsockname()[1]

    # 先建一个最小占位线程（MockMLLPServer 必填字段），随后立刻换成真正线程
    placeholder = threading.Thread(target=lambda: None, daemon=True)
    server = MockMLLPServer(
        host=host,
        port=real_port,
        server_sock=sock,
        thread=placeholder,
        stop_event=threading.Event(),
        fail_with=fail_with,
        disconnect_after=disconnect_after,
        stall_after_read_s=stall_after_read_s,
    )
    server.thread = threading.Thread(target=_serve, args=(server,), daemon=True)
    server.thread.start()
    return server


def stop_mock_server(server: MockMLLPServer) -> None:
    server.kill()


# ---------------------------------------------------------------------------
# CLI entry point — for the ``demo.sh`` one-shot demo and for ad-hoc probes
# ---------------------------------------------------------------------------


def _run_forever(host: str, port: int, fail_with: str) -> int:
    """Bind on host:port and serve MLLP until SIGINT / SIGTERM."""

    server = start_mock_server(host=host, port=port, fail_with=fail_with)
    print(
        f"[mllp-mock] listening on {server.host}:{server.port} "
        f"(fail_with={server.fail_with})",
        flush=True,
    )
    try:
        # Block the main thread; the accept loop runs in a daemon thread.
        stop = threading.Event()

        def _signal(_signum, _frame):
            stop.set()

        try:
            import signal as _sig

            _sig.signal(_sig.SIGINT, _signal)
            _sig.signal(_sig.SIGTERM, _signal)
        except (ValueError, OSError):
            # 非主线程或 Windows 子进程无 console 时 signal 不可用，
            # 此时只能靠父进程关闭 socket 触发 accept 抛 OSError。
            pass
        while not stop.is_set():
            stop.wait(timeout=1.0)
    finally:
        stop_mock_server(server)
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="tests.fixtures.mllp.mock_server",
        description="Threaded MLLP over TCP mock for the demo and ad-hoc probes.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0,
                        help="0 = ephemeral; default chosen by the demo.sh")
    parser.add_argument("--fail-with", default="aa",
                        choices=("aa", "ae", "ar", "raw_ack", "silent", "stall"),
                        help="ACK mode for every accepted request")
    args = parser.parse_args(argv)
    return _run_forever(args.host, args.port, args.fail_with)


__all__ = ["MockMLLPServer", "start_mock_server", "stop_mock_server", "main"]


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
