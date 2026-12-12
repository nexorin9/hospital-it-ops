"""Integration tests for the starlette-backed mock FHIR R4 server.

What this module verifies:

* The starlette mini app in :mod:`tests.fixtures.fhir.server` answers
  ``POST /_services/smart-auth/token`` with a mock bearer token.
* ``GET /ImagingStudy/{id}`` returns the corresponding
  ``ImagingStudy_NNN.json`` file (5 desensitized samples covering
  ``available`` / ``cancelled`` / ``entered-in-error`` / ``unknown``).
* ``FHIRClient.fetch_imaging_study`` and ``fetch_service_request`` can
  drive the real HTTP path end-to-end (token → bearer → resource read).
* Each fetch writes one ``logs/channel_fhir_<date>.jsonl`` event whose
  field set is **exactly** the safe whitelist — no Patient.name /
  identifier / birthDate / address / telecom ever reaches disk.
* No PII is written to any ``logs/`` file (root of PHI safety).

Note: runs against a real ``uvicorn`` server in a background thread on
``127.0.0.1:<random-free-port>``. We **do not** spin up
:class:`tests.fixtures.fhir.mock_server.MockFHIRServer` (that is the
in-process MockTransport variant for unit tests).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from itops.channel.fhir import FHIRClient
from tests.fixtures.fhir.server import make_app


# ---------------------------------------------------------------------------
# Server fixture
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    """Let the OS pick an unused TCP port. Avoids clashes in parallel runs."""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _UvicornThread:
    """Run a uvicorn server in a background thread; ``stop()`` shuts it down."""

    def __init__(self, app, host: str, port: int) -> None:
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            loop="asyncio",
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run,
            name="uvicorn-mock-fhir",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()
        # 等待 server 真正就绪（uvicorn ``started`` 标志）
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if self._server.started:
                return
            time.sleep(0.02)
        raise RuntimeError("uvicorn mock server failed to start within 5s")

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


@pytest.fixture
def mock_fhir_server(tmp_path, monkeypatch):
    """启动 starlette mock；设好所有 FHIR 客户端所需环境变量。"""

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    auth_url = f"{base_url}/_services/smart-auth/token"

    monkeypatch.setenv("FHIR_BASE_URL", base_url)
    monkeypatch.setenv("FHIR_AUTH_URL", auth_url)
    monkeypatch.setenv("FHIR_CLIENT_ID", "test-client")
    monkeypatch.setenv("FHIR_CLIENT_SECRET", "test-secret")
    # 把 FHIR 事件 JSONL 重定向到 tmp_path，不污染 round 的 logs/
    monkeypatch.setenv("IT_OPS_FHIR_LOG_DIR", str(tmp_path / "fhir_logs"))

    server = _UvicornThread(make_app(), host="127.0.0.1", port=port)
    server.start()
    try:
        yield {
            "base_url": base_url,
            "auth_url": auth_url,
            "port": port,
            "log_dir": tmp_path / "fhir_logs",
        }
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 5-条脱敏资源 smoke test
# ---------------------------------------------------------------------------


# FHIR R4 ImagingStudy.status 合法值
_EXPECTED_STATUS = {
    "study-001": "available",
    "study-002": "available",
    "study-003": "cancelled",
    "study-004": "entered-in-error",
    "study-005": "unknown",
}


def test_mock_server_lists_5_imaging_studies_on_disk():
    """磁盘上必须**正好**有 5 条 ``ImagingStudy_NNN.json``，且 PHI 字段为空。"""

    here = Path(__file__).parent / "fixtures" / "fhir"
    files = sorted(here.glob("ImagingStudy_*.json"))
    assert len(files) == 5, f"expected 5 ImagingStudy_NNN.json, got {len(files)}"

    # 每条都不含任何 PHI key
    for fp in files:
        payload = json.loads(fp.read_text(encoding="utf-8"))
        blob = json.dumps(payload, ensure_ascii=False)
        for k in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
            assert k not in blob, f"PHI key {k!r} in {fp.name}"

    # 覆盖 success / failed / unknown 三大类
    statuses = {json.loads(fp.read_text(encoding="utf-8")).get("status") for fp in files}
    assert "available" in statuses       # success
    assert "cancelled" in statuses       # failed
    assert "entered-in-error" in statuses  # failed
    assert "unknown" in statuses         # unknown


def test_mock_server_token_endpoint_returns_mock_bearer(mock_fhir_server):
    base = mock_fhir_server["base_url"]

    resp = httpx.post(
        f"{base}/_services/smart-auth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "test-client",
            "client_secret": "test-secret",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["token_type"] == "Bearer"
    assert body["access_token"]  # non-empty
    assert body["expires_in"] == 3600


def test_mock_server_rejects_missing_bearer(mock_fhir_server):
    base = mock_fhir_server["base_url"]
    resp = httpx.get(f"{base}/ImagingStudy/study-001")
    assert resp.status_code == 401


def test_mock_server_rejects_wrong_bearer(mock_fhir_server):
    base = mock_fhir_server["base_url"]
    resp = httpx.get(
        f"{base}/ImagingStudy/study-001",
        headers={"Authorization": "Bearer WRONG-TOKEN"},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 端到端：FHIRClient → 真 HTTP → mock server
# ---------------------------------------------------------------------------


def test_fhir_client_pulls_all_5_imaging_studies(mock_fhir_server):
    client = FHIRClient()  # 走环境变量

    summaries = {sid: client.fetch_imaging_study(sid) for sid in _EXPECTED_STATUS}

    # 5 条全部 fetched
    for sid, summary in summaries.items():
        assert summary.fetched is True, f"{sid} not fetched: {summary.error!r}"
        assert summary.study_id == sid
        assert summary.status == _EXPECTED_STATUS[sid]

    # 摘要只含 id/status/fetched/error/raw；raw 经过 scrubber
    for sid, summary in summaries.items():
        assert isinstance(summary.raw, dict)
        blob = json.dumps(summary.raw, ensure_ascii=False)
        for k in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
            assert k not in blob, f"PHI key {k!r} leaked into {sid} raw"

    client.close()


def test_fhir_client_service_request_path(mock_fhir_server):
    client = FHIRClient()
    summary = client.fetch_service_request("sr-001")
    assert summary.fetched is True
    assert summary.study_id == "sr-001"
    assert summary.status == "active"
    # ServiceRequest 也走 scrubber
    blob = json.dumps(summary.raw, ensure_ascii=False)
    for k in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
        assert k not in blob
    client.close()


def test_fhir_client_404_returns_unfetched(mock_fhir_server):
    client = FHIRClient()
    summary = client.fetch_imaging_study("study-does-not-exist")
    assert summary.fetched is False
    assert "4xx" in summary.error or "404" in summary.error
    client.close()


# ---------------------------------------------------------------------------
# 隐私硬护栏：logs/channel_fhir_*.jsonl 不含任何 Patient 字段
# ---------------------------------------------------------------------------


def test_fhir_logs_contain_no_patient_fields(mock_fhir_server):
    """``logs/channel_fhir_*.jsonl`` 每行字段必须严格落在白名单内。"""

    log_dir = mock_fhir_server["log_dir"]

    client = FHIRClient()
    try:
        for sid in _EXPECTED_STATUS:
            client.fetch_imaging_study(sid)
        # 再跑一次 ServiceRequest，验证两个端点都进白名单
        client.fetch_service_request("sr-001")
        # 跑一次失败路径，验证 .failed 事件也只写白名单字段
        client.fetch_imaging_study("study-404")
    finally:
        client.close()

    # 找当天的 JSONL
    files = sorted(log_dir.glob("channel_fhir_*.jsonl"))
    assert files, f"no channel_fhir_*.jsonl written to {log_dir}"

    # 白名单：来源 = ``_ALLOWED_LOG_FIELDS``
    allowed = {
        "event", "ts", "channel", "message_id", "study_id",
        "status", "fetched", "error", "actor", "duration_ms",
    }

    # FHIR 资源可能含的 PHI 关键词（黑名单）：任何 key 出现在行里都判失败
    phi_tokens = ("name", "identifier", "birthDate", "gender",
                  "address", "telecom", "subject")

    seen_events: list[str] = []
    for fp in files:
        for line in fp.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            seen_events.append(row.get("event", "?"))
            # 1) key 严格落在白名单
            extra = set(row.keys()) - allowed
            assert not extra, f"{fp.name} extra keys {extra} in {row}"
            # 2) 任何 PHI token 都不出现在 value 文本里
            blob = json.dumps(row, ensure_ascii=False).lower()
            for tok in phi_tokens:
                assert tok not in blob, f"PHI token {tok!r} in {fp.name}: {row}"

    # 5 个 fetched + 1 个 ServiceRequest fetched + 1 个 failed = 7
    fetched = [e for e in seen_events if e.endswith(".fetched")]
    failed = [e for e in seen_events if e.endswith(".failed")]
    assert len(fetched) == 6, f"expected 6 fetched events, got {len(fetched)}: {seen_events}"
    assert len(failed) == 1, f"expected 1 failed event, got {len(failed)}: {seen_events}"


def test_fhir_logs_are_written_under_whitelisted_path(mock_fhir_server):
    """每条事件都写到 ``IT_OPS_FHIR_LOG_DIR`` 之下，不污染 round 的 logs/。"""

    log_dir = mock_fhir_server["log_dir"]
    client = FHIRClient()
    try:
        client.fetch_imaging_study("study-001")
    finally:
        client.close()

    files = sorted(log_dir.glob("channel_fhir_*.jsonl"))
    assert files
    # 至少有一行
    lines = [
        ln.strip()
        for ln in files[0].read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert lines
    row = json.loads(lines[-1])
    assert row["channel"] == "fhir"
    assert row["study_id"] == "study-001"
    assert row["status"] == "available"
    assert row["fetched"] is True
