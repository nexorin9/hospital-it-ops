"""Minimal IMAP4 mock for the ``demo.sh`` one-shot demo and ad-hoc probes.

This is **not** a full IMAP implementation. The demo does not use the
IMAP intake path (it uses ``python -m itops ticket ingest "..."`` for
the trigger). The mock exists so the demo's 3 mock servers (IMAP / MLLP
/ FHIR) all show real listening ports on a one-page ``netstat``.

The mock answers the standard :mod:`imaplib` probe commands so the
stdlib client is happy to log in and select a mailbox:

* ``CAPABILITY``  → ``IMAP4rev1 IDLE``
* ``LOGIN``       → ``OK``
* ``SELECT INBOX`` → ``OK``  (5 messages, 0 unseen — purely cosmetic)
* ``EXAMINE``     → same as ``SELECT``
* ``SEARCH``      → ``OK SEARCH 1 2 3 4 5`` (returns 5 UIDs; the demo
                    never calls ``FETCH`` so this never flows further)
* ``FETCH``       → ``OK`` with a synthetic RFC822 sized ``0`` payload
                    so imaplib does not raise on a stray call
* ``NOOP``        → ``OK``
* ``IDLE``        → ack + heartbeat ``+ IDLE`` then ``DONE`` on EOF
* ``LOGOUT``      → ``OK BYE``

The server runs in a daemon thread, bound on ``127.0.0.1:<port>`` and
shuts down cleanly on SIGINT / SIGTERM. stdout carries a one-line
banner so ``demo.sh`` can grep it for the "ready" signal.

CLI usage::

    python -m tests.fixtures.imap.mock_server --port 9999
"""

from __future__ import annotations

import argparse
import re
import socket
import threading
import time
from typing import Tuple


_HOST = "127.0.0.1"


def _tag(line: str) -> str:
    """Return the IMAP client tag at the start of ``line`` (``A001 LOGIN …``)."""

    parts = line.split(maxsplit=1)
    return parts[0] if parts else "*"


# Regex helpers — IMAP4 atoms are a constrained subset (no spaces, no parens).
_TOKEN_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|(\S+)')


def _parse_args(line: str) -> Tuple[str, list[str]]:
    """Strip the tag and return (command_upper, args_list)."""

    parts = line.split(maxsplit=1)
    cmd = (parts[1].split(maxsplit=1)[0] if len(parts) > 1 else "").upper()
    rest = parts[1][len(cmd):] if len(parts) > 1 else ""
    args: list[str] = []
    for m in _TOKEN_RE.finditer(rest):
        args.append(m.group(1) if m.group(1) is not None else m.group(2))
    return cmd, args


def _ok(tag: str, text: str = "OK") -> str:
    return f"{tag} {text} done\r\n"


def _handle(conn: socket.socket) -> None:
    """Serve a single IMAP4 client connection until LOGOUT / EOF."""

    conn.sendall(b"* OK [CAPABILITY IMAP4rev1 IDLE] demo-mock ready\r\n")
    buf = b""
    while True:
        try:
            chunk = conn.recv(4096)
        except (OSError, ConnectionError):
            return
        if not chunk:
            return
        buf += chunk
        while b"\r\n" in buf:
            line_bytes, buf = buf.split(b"\r\n", 1)
            try:
                line = line_bytes.decode("ascii", errors="replace").strip()
            except Exception:
                continue
            if not line:
                continue
            tag = _tag(line)
            cmd, args = _parse_args(line)
            if cmd == "CAPABILITY":
                conn.sendall(b"* CAPABILITY IMAP4rev1 IDLE\r\n")
                conn.sendall(_ok(tag).encode("ascii"))
            elif cmd == "LOGIN":
                # 任意非空 user/pass 都接受；demo 不验证。
                conn.sendall(_ok(tag, "LOGIN"))
            elif cmd in ("SELECT", "EXAMINE"):
                # 返回 5 条 unseen 消息（纯展示用，demo 不会 FETCH）。
                conn.sendall(b"* 5 EXISTS\r\n")
                conn.sendall(b"* 0 RECENT\r\n")
                conn.sendall(b"* FLAGS (\\Seen \\Answered \\Flagged \\Deleted \\Draft)\r\n")
                conn.sendall(b"* OK [PERMANENTFLAGS ()] limited\r\n")
                conn.sendall(b"* OK [UIDVALIDITY 1] UIDs valid\r\n")
                conn.sendall(_ok(tag, "SELECT"))
            elif cmd == "SEARCH":
                # 返回 5 个 UID；demo 不会真正 FETCH。
                conn.sendall(b"* SEARCH 1 2 3 4 5\r\n")
                conn.sendall(_ok(tag, "SEARCH"))
            elif cmd == "FETCH":
                # 0 字节 RFC822 — demo 路径不会真正调用。
                conn.sendall(b"* 1 FETCH (UID 1 BODY[] {0}\r\n)\r\n")
                conn.sendall(_ok(tag, "FETCH"))
            elif cmd == "NOOP":
                conn.sendall(_ok(tag, "NOOP"))
            elif cmd == "IDLE":
                # 接受 IDLE，立刻回 + IDLE，再 hold 直到 client 端发 DONE。
                conn.sendall(b"+ IDLE\r\n")
                idle_buf = b""
                while True:
                    try:
                        idle_chunk = conn.recv(4096)
                    except (OSError, ConnectionError):
                        return
                    if not idle_chunk:
                        return
                    idle_buf += idle_chunk
                    if b"DONE\r\n" in idle_buf or b"DONE\n" in idle_buf:
                        conn.sendall(_ok(tag, "IDLE"))
                        break
            elif cmd == "LOGOUT":
                conn.sendall(b"* BYE demo-mock closing\r\n")
                conn.sendall(_ok(tag, "LOGOUT"))
                return
            elif cmd in ("CLOSE", "UNSELECT"):
                conn.sendall(_ok(tag, cmd))
            elif cmd == "LIST":
                # 返回一个空 INBOX 列表。
                conn.sendall(b'* LIST () "/" "INBOX"\r\n')
                conn.sendall(_ok(tag, "LIST"))
            else:
                conn.sendall(_ok(tag, f"BAD unknown command {cmd}"))


def serve_forever(host: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(8)
    sock.settimeout(0.5)
    print(
        f"[imap-mock] listening on {sock.getsockname()[0]}:{sock.getsockname()[1]} "
        f"(CAPABILITY: IMAP4rev1 IDLE; demo only — see module docstring)",
        flush=True,
    )
    stop = threading.Event()

    def _signal(_signum, _frame):
        stop.set()

    try:
        import signal as _sig

        _sig.signal(_sig.SIGINT, _signal)
        _sig.signal(_sig.SIGTERM, _signal)
    except (ValueError, OSError):
        pass

    try:
        while not stop.is_set():
            try:
                conn, _addr = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            t = threading.Thread(target=_handle, args=(conn,), daemon=True)
            t.start()
    finally:
        try:
            sock.close()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="tests.fixtures.imap.mock_server",
        description="Minimal IMAP4 mock for the demo and ad-hoc probes.",
    )
    parser.add_argument("--host", default=_HOST)
    parser.add_argument("--port", type=int, default=0,
                        help="0 = ephemeral; demo.sh picks 9999")
    args = parser.parse_args(argv)
    serve_forever(args.host, args.port)
    return 0


__all__ = ["main", "serve_forever"]


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    # 给 print 一点时间被 flush。
    time.sleep(0.05)
    raise SystemExit(main())
