"""Tests for FHIR OAuth2 + retry behaviour in :mod:`itops.channel.fhir`.

These tests cover task 25:

* OAuth2 client_credentials flow + token cache (TTL 1h, in-memory).
* 5xx → 3 retries with exponential backoff → :class:`FhirError`.
* 4xx → immediate :class:`FhirError`, **no** retry.
* Token endpoint 4xx / 5xx → :class:`FhirError`.
* :func:`_retry_5xx` direct unit tests.
"""

from __future__ import annotations

import time

import httpx
import pytest

from itops.channel.fhir import FHIRClient, FhirError, _retry_5xx
from tests.fixtures.fhir.mock_server import MockFHIRServer, make_fhir_client


# ---------------------------------------------------------------------------
# _retry_5xx direct tests
# ---------------------------------------------------------------------------


def _make_response(status_code: int) -> httpx.Response:
    return httpx.Response(status_code, json={"ok": status_code == 200})


def test_retry_5xx_returns_on_first_success():
    calls = {"n": 0}

    def fn() -> httpx.Response:
        calls["n"] += 1
        return _make_response(200)

    resp = _retry_5xx(fn, max_attempts=3, base_delay=0.001)
    assert resp.status_code == 200
    assert calls["n"] == 1


def test_retry_5xx_retries_then_succeeds():
    calls = {"n": 0}

    def fn() -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return _make_response(503)
        return _make_response(200)

    resp = _retry_5xx(fn, max_attempts=3, base_delay=0.001)
    assert resp.status_code == 200
    assert calls["n"] == 3


def test_retry_5xx_raises_after_max_attempts():
    calls = {"n": 0}

    def fn() -> httpx.Response:
        calls["n"] += 1
        return _make_response(500)

    with pytest.raises(FhirError) as excinfo:
        _retry_5xx(fn, max_attempts=3, base_delay=0.001)
    assert "5xx after 3 attempts" in str(excinfo.value)
    assert calls["n"] == 3


def test_retry_4xx_raises_immediately_no_retry():
    calls = {"n": 0}

    def fn() -> httpx.Response:
        calls["n"] += 1
        return _make_response(404)

    with pytest.raises(FhirError) as excinfo:
        _retry_5xx(fn, max_attempts=3, base_delay=0.001)
    assert "4xx" in str(excinfo.value)
    assert calls["n"] == 1  # not retried


def test_retry_network_error_retries_then_raises():
    calls = {"n": 0}

    def fn() -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused")

    with pytest.raises(FhirError) as excinfo:
        _retry_5xx(fn, max_attempts=3, base_delay=0.001)
    assert "network error" in str(excinfo.value).lower()
    assert calls["n"] == 3


# ---------------------------------------------------------------------------
# Token cache tests
# ---------------------------------------------------------------------------


def test_token_cache_hit_on_second_request():
    server = MockFHIRServer()
    client = make_fhir_client(server)

    s1 = client.fetch_imaging_study("study-1")
    s2 = client.fetch_imaging_study("study-2")

    assert s1.fetched is True
    assert s2.fetched is True
    # /token 端点只被调用一次
    assert server.token_call_count == 1
    # ImagingStudy 被调用两次
    assert server.imaging_call_count == 2
    client.close()


def test_token_cache_expires_after_ttl(monkeypatch):
    server = MockFHIRServer(expires_in=1)
    client = make_fhir_client(server, token_ttl=1)

    # 第一次：取 token
    s1 = client.fetch_imaging_study("study-1")
    assert s1.fetched is True
    assert server.token_call_count == 1

    # 让 token 过期
    time.sleep(1.2)

    s2 = client.fetch_imaging_study("study-2")
    assert s2.fetched is True
    # 第二次必须重新拿 token
    assert server.token_call_count == 2
    client.close()


def test_invalidate_token_forces_refresh():
    server = MockFHIRServer()
    client = make_fhir_client(server)

    s1 = client.fetch_imaging_study("study-1")
    assert s1.fetched is True
    assert server.token_call_count == 1

    client.invalidate_token()
    s2 = client.fetch_imaging_study("study-2")
    assert s2.fetched is True
    assert server.token_call_count == 2
    client.close()


# ---------------------------------------------------------------------------
# 5xx retry via FHIRClient
# ---------------------------------------------------------------------------


def test_imaging_5xx_3_times_raises_fhir_error():
    server = MockFHIRServer()
    # 前 2 次 5xx，第 3 次仍 5xx → 重试耗尽 → 抛 FhirError
    server.imaging_5xx_count = 3

    client = make_fhir_client(server, max_attempts=3)

    with pytest.raises(FhirError) as excinfo:
        client._request_json("ImagingStudy/study-1")  # noqa: SLF001 - test
    assert "5xx after 3 attempts" in str(excinfo.value)
    # ImagingStudy 被调 3 次
    assert server.imaging_call_count == 3
    # token 只取 1 次（缓存）
    assert server.token_call_count == 1
    client.close()


def test_imaging_5xx_2_times_then_success():
    server = MockFHIRServer()
    server.imaging_5xx_count = 2  # 前 2 次 5xx，第 3 次成功

    client = make_fhir_client(server, max_attempts=3)

    summary = client.fetch_imaging_study("study-1")
    assert summary.fetched is True
    assert summary.study_id == "study-1"
    assert server.imaging_call_count == 3
    assert server.token_call_count == 1
    client.close()


def test_imaging_4xx_returns_unfetched_summary_no_retry():
    server = MockFHIRServer()
    server.imaging_status_code = 404

    client = make_fhir_client(server, max_attempts=3)
    summary = client.fetch_imaging_study("missing")

    # 4xx → 立即抛 FhirError → fetch_imaging_study 吞掉 → 返回 unfetched
    assert summary.fetched is False
    assert summary.study_id is None
    assert "4xx" in summary.error
    # 只调 1 次（4xx 不重试）
    assert server.imaging_call_count == 1
    client.close()


# ---------------------------------------------------------------------------
# ServiceRequest path
# ---------------------------------------------------------------------------


def test_service_request_5xx_3_times_raises():
    server = MockFHIRServer()
    server.service_request_5xx_count = 3

    client = make_fhir_client(server, max_attempts=3)

    with pytest.raises(FhirError) as excinfo:
        client._request_json("ServiceRequest/sr-1")  # noqa: SLF001
    assert "5xx after 3 attempts" in str(excinfo.value)
    assert server.service_request_call_count == 3
    client.close()


def test_service_request_4xx_returns_unfetched():
    server = MockFHIRServer()
    server.service_request_status_code = 401

    client = make_fhir_client(server)
    summary = client.fetch_service_request("sr-1")
    assert summary.fetched is False
    assert server.service_request_call_count == 1
    client.close()


# ---------------------------------------------------------------------------
# Token endpoint error paths
# ---------------------------------------------------------------------------


def test_token_endpoint_4xx_raises_fhir_error():
    server = MockFHIRServer()
    server.token_status_code = 401

    client = make_fhir_client(server)
    with pytest.raises(FhirError) as excinfo:
        client._get_token()
    assert "token endpoint 4xx" in str(excinfo.value)
    client.close()


def test_token_endpoint_5xx_raises_fhir_error():
    server = MockFHIRServer()
    server.token_status_code = 503

    client = make_fhir_client(server)
    with pytest.raises(FhirError) as excinfo:
        client._get_token()
    assert "token endpoint 5xx" in str(excinfo.value)
    client.close()


def test_token_endpoint_missing_credentials_raises():
    server = MockFHIRServer()
    # 不传 client_id / client_secret
    from itops.channel.fhir import FHIRClient

    client = FHIRClient(
        base_url=server.base_url,
        auth_url=server.auth_url,
        client_id="",
        client_secret="",
        transport=server.transport,
    )
    with pytest.raises(FhirError) as excinfo:
        client._get_token()  # noqa: SLF001
    assert "FHIR_CLIENT_ID" in str(excinfo.value)
    client.close()


# ---------------------------------------------------------------------------
# PII guard still applies through OAuth2 path
# ---------------------------------------------------------------------------


def test_oauth_path_still_scrubs_patient_fields():
    server = MockFHIRServer()
    client = make_fhir_client(server)
    summary = client.fetch_imaging_study("study-1")
    assert summary.fetched is True
    # identifier / patient fields must be scrubbed
    blob = repr(summary.raw)
    assert "P-12345" not in blob
    assert "Patient/redacted" in blob  # subject.reference is preserved
    client.close()
