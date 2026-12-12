"""Tests for /healthz (liveness) + /readyz (readiness) endpoints.

- /healthz:    DB_PATH exists + SQLite SELECT 1 + last_uid not negative
- /readyz:     MODEL_BASE_URL 探活 + IMAP + SMTP TCP 可达

Test matrix
-----------
- test_healthz_all_ok            全部可达 → 200
- test_healthz_db_missing        DB_PATH 不存在 → 503
- test_healthz_db_unreachable    DB_PATH 指向不可写 → 503
- test_readyz_all_ok             model/imap/smtp mock 全部通过 → 200
- test_readyz_model_unreachable  MODEL_BASE_URL 不可达 → 503
- test_readyz_imap_unreachable   IMAP 不可达 → 503
- test_readyz_smtp_unreachable   SMTP 不可达 → 503
- test_healthz_json_shape        返回 JSON 含 status/checks/ts
- test_probe_tcp_connect         单元：probe_tcp_connect 拒绝/接受
- test_probe_model_gateway       单元：probe_model_gateway 拒绝/接受
"""

from __future__ import annotations

import socket
from contextlib import contextmanager
from threading import Thread
from typing import Iterator

import pytest
from fastapi.testclient import TestClient

from itops.common import db as db_mod
from itops.dashboard.routes import (
    probe_model_gateway,
    probe_tcp_connect,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _MockServer:
    """Tiny TCP echo server: accept, optional reply, close."""

    def __init__(self, *, reply: bytes = b"OK\n", port: int = 0) -> None:
        self.reply = reply
        self.port = port
        self._sock: socket.socket | None = None
        self._thread: Thread | None = None
        self._stopped = False

    def start(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._sock is not None
        self._sock.settimeout(0.2)
        while not self._stopped:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                if self.reply:
                    conn.sendall(self.reply)
            finally:
                conn.close()

    def stop(self) -> None:
        self._stopped = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class _HttpMockServer:
    """HTTP/1.1 mock that replies 200 OK to GET /models and /v1/models."""

    def __init__(self, port: int = 0) -> None:
        self.port = port
        self._sock: socket.socket | None = None
        self._thread: Thread | None = None
        self._stopped = False

    def start(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._thread = Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._sock is not None
        self._sock.settimeout(0.2)
        body = b'{"data":[]}'
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n"
            b"Connection: close\r\n\r\n" + body
        )
        while not self._stopped:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(1.0)
                try:
                    conn.recv(2048)  # drain request
                except Exception:  # noqa: BLE001
                    pass
                conn.sendall(resp)
            finally:
                conn.close()

    def stop(self) -> None:
        self._stopped = True
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)


@contextmanager
def _running(server: _MockServer | _HttpMockServer) -> Iterator[None]:
    server.start()
    try:
        yield
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A FastAPI TestClient with a tmp SQLite path."""

    db_path = tmp_path / "state.sqlite"
    monkeypatch.setenv("DB_PATH", str(db_path))
    # Reset cached engine so a fresh SQLite is created
    db_mod._engine = None
    from itops.common.app import create_app

    app = create_app()
    with TestClient(app) as c:
        yield c
    db_mod._engine = None


# ---------------------------------------------------------------------------
# /healthz
# ---------------------------------------------------------------------------


def test_healthz_all_ok(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["checks"]["db_path"] == "ok"
    assert body["checks"]["sqlite"] == "ok"
    assert body["checks"]["last_uid"] is not None
    assert int(body["checks"]["last_uid"]) >= 0
    assert "ts" in body


def test_healthz_db_missing(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("DB_PATH", "")
    r = client.get("/healthz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["db_path"] == "missing"


def test_healthz_db_path_points_to_missing_file(
    client: TestClient, tmp_path, monkeypatch
) -> None:
    missing = tmp_path / "nope.sqlite"
    monkeypatch.setenv("DB_PATH", str(missing))
    r = client.get("/healthz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["db_path"] == "missing"


def test_healthz_json_shape(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code in (200, 503)
    body = r.json()
    assert set(body.keys()) >= {"status", "ts", "checks"}
    assert "ts" in body
    # ts is ISO 8601
    assert "T" in body["ts"]


# ---------------------------------------------------------------------------
# /readyz
# ---------------------------------------------------------------------------


def test_readyz_all_ok(client: TestClient, monkeypatch) -> None:
    """MODEL + IMAP + SMTP 全部 mock 起来。"""
    import socket as _s
    tcp = _MockServer(reply=b"* OK ready\r\n")
    http = _HttpMockServer()
    with _running(tcp), _running(http):
        monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{http.port}/v1")
        # IMAP 用与 SMTP 同一个 mock 端口也可（皆为 TCP accept 即可）
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("IMAP_PORT", str(tcp.port))
        monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
        monkeypatch.setenv("SMTP_PORT", str(tcp.port))
        r = client.get("/readyz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ok"
    assert body["checks"]["model"]["ok"] is True
    assert body["checks"]["imap"]["ok"] is True
    assert body["checks"]["smtp"]["ok"] is True


def test_readyz_model_unreachable(client: TestClient, monkeypatch) -> None:
    """MODEL 指向已占用但不响应 HTTP 的端口 → 503。"""
    tcp = _MockServer(reply=b"")
    with _running(tcp):
        # model 指向一个不会接受 HTTP 的 raw TCP 端口
        monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{tcp.port}")
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("IMAP_PORT", str(tcp.port))
        monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
        monkeypatch.setenv("SMTP_PORT", str(tcp.port))
        r = client.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["model"]["ok"] is False
    # imap/smtp 应为 True（端口可达）
    assert body["checks"]["imap"]["ok"] is True
    assert body["checks"]["smtp"]["ok"] is True


def test_readyz_imap_unreachable(client: TestClient, monkeypatch) -> None:
    """IMAP 指向未监听端口 → 503。"""
    http = _HttpMockServer()
    with _running(http):
        monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{http.port}/v1")
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        # 选一个高位空闲端口（listen 后立刻 close，避免与正在跑的 server 冲突）
        import socket as _s
        s = _s.socket()
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
        s.close()
        monkeypatch.setenv("IMAP_PORT", str(free_port))
        tcp = _MockServer(reply=b"")
        with _running(tcp):
            monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
            monkeypatch.setenv("SMTP_PORT", str(tcp.port))
            r = client.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["imap"]["ok"] is False
    assert body["checks"]["model"]["ok"] is True
    assert body["checks"]["smtp"]["ok"] is True


def test_readyz_smtp_unreachable(client: TestClient, monkeypatch) -> None:
    """SMTP 不可达 → 503。"""
    http = _HttpMockServer()
    tcp = _MockServer(reply=b"")
    with _running(http), _running(tcp):
        monkeypatch.setenv("MODEL_BASE_URL", f"http://127.0.0.1:{http.port}/v1")
        monkeypatch.setenv("IMAP_HOST", "127.0.0.1")
        monkeypatch.setenv("IMAP_PORT", str(tcp.port))
        # 同样取一个 free port
        import socket as _s
        s = _s.socket()
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
        s.close()
        monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
        monkeypatch.setenv("SMTP_PORT", str(free_port))
        r = client.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    assert body["checks"]["smtp"]["ok"] is False


def test_readyz_missing_env(monkeypatch) -> None:
    """MODEL_BASE_URL / IMAP_HOST / SMTP_HOST 全空 → 503。"""
    db_path = "/tmp/nope-healthz.sqlite"
    monkeypatch.setenv("DB_PATH", db_path)
    monkeypatch.setenv("MODEL_BASE_URL", "")
    monkeypatch.setenv("IMAP_HOST", "")
    monkeypatch.setenv("SMTP_HOST", "")
    db_mod._engine = None
    from itops.common.app import create_app

    app = create_app()
    with TestClient(app) as c:
        r = c.get("/readyz")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down"
    # 三个 checks 都应标记失败
    assert body["checks"]["model"]["ok"] is False
    assert body["checks"]["imap"]["ok"] is False
    assert body["checks"]["smtp"]["ok"] is False
    db_mod._engine = None


# ---------------------------------------------------------------------------
# probe_* 单元测试
# ---------------------------------------------------------------------------


def test_probe_tcp_connect_open_port() -> None:
    tcp = _MockServer(reply=b"")
    with _running(tcp):
        ok, info = probe_tcp_connect("127.0.0.1", tcp.port, timeout=1.0)
    assert ok is True
    assert str(tcp.port) in info


def test_probe_tcp_connect_closed_port() -> None:
    import socket as _s

    s = _s.socket()
    s.bind(("127.0.0.1", 0))
    free_port = s.getsockname()[1]
    s.close()
    ok, info = probe_tcp_connect("127.0.0.1", free_port, timeout=0.5)
    assert ok is False
    assert info  # 非空错误说明


def test_probe_tcp_connect_empty_host() -> None:
    ok, info = probe_tcp_connect("", 993)
    assert ok is False
    assert info == "missing_host_or_port"


def test_probe_model_gateway_ok() -> None:
    http = _HttpMockServer()
    with _running(http):
        ok, info = probe_model_gateway(f"http://127.0.0.1:{http.port}/v1", timeout=2.0)
    assert ok is True
    assert "200" in info


def test_probe_model_gateway_no_http() -> None:
    """原始 TCP 端口（不答 HTTP）应视为不可达。"""
    tcp = _MockServer(reply=b"")
    with _running(tcp):
        ok, info = probe_model_gateway(f"http://127.0.0.1:{tcp.port}", timeout=1.0)
    # 不答 HTTP，httpx 会抛错或拿到非 2xx/4xx 状态
    assert ok is False
    assert info


def test_probe_model_gateway_empty() -> None:
    ok, info = probe_model_gateway("")
    assert ok is False
    assert info == "missing_base_url"
