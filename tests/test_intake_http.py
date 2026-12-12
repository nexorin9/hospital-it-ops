"""P1 HTTP intake — POST /intake + /intake/_schema.

Tasks covered:

* Bearer token enforcement (401 / 503 on missing or wrong token).
* Idempotency: a second POST with the same ``X-Request-ID`` returns the
  same ticket row with ``duplicate=True`` rather than creating a new row.
* Response shape matches the documented schema endpoint.

The tests use ``fastapi.testclient.TestClient`` against the production
``create_app()`` factory; only the ``HTTP_INGEST_TOKEN`` env var is
overridden via ``monkeypatch``.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.common.app import create_app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def http_token(monkeypatch):
    """Set HTTP_INGEST_TOKEN and reset the cached settings instance."""

    monkeypatch.setenv("HTTP_INGEST_TOKEN", "test-http-token-abc")
    # Pydantic settings are cached at module import; force a re-read.
    from itops.common import credentials as cred_mod

    cred_mod.AppSettings.model_config = cred_mod.AppSettings.model_config
    return "test-http-token-abc"


@pytest.fixture
def client(http_token):
    """Build a TestClient with bearer token configured."""

    return TestClient(create_app())


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_intake_returns_401_when_no_bearer(client):
    """No Authorization header → 401, never reaches the classifier."""

    resp = client.post(
        "/intake",
        json={"raw_text": "收费系统挂了吗"},
    )
    assert resp.status_code == 401, resp.text
    assert "WWW-Authenticate" in resp.headers
    assert "missing" in resp.text.lower()


def test_intake_returns_401_when_wrong_token(client):
    """Wrong bearer token → 401."""

    resp = client.post(
        "/intake",
        json={"raw_text": "收费系统挂了吗"},
        headers={"Authorization": "Bearer WRONG"},
    )
    assert resp.status_code == 401, resp.text


def test_intake_returns_503_when_token_not_configured(monkeypatch):
    """Server side token empty → 503 (deployment bug, not attacker)."""

    monkeypatch.setenv("HTTP_INGEST_TOKEN", "")
    from itops.common import credentials as cred_mod

    cred_mod.AppSettings.model_config = cred_mod.AppSettings.model_config
    c = TestClient(create_app())
    resp = c.post("/intake", json={"raw_text": "x"})
    assert resp.status_code == 503, resp.text


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_intake_creates_ticket_with_bearer(client):
    """Authorized POST → 201 with canonical ticket row."""

    resp = client.post(
        "/intake",
        json={
            "raw_text": "门诊收费系统挂了吗？多个窗口都报错。",
            "subject": "门诊收费异常",
            "request_id": "req-http-001",
        },
        headers={
            "Authorization": "Bearer test-http-token-abc",
            "X-Request-ID": "req-http-001",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == "http"
    assert body["message_id"] == "req-http-001"
    assert body["duplicate"] is False
    assert body["ticket_id"] > 0
    assert body["status"] == "intake"
    assert body["received_at"]

    # DB-side: exactly one row, with the right source + message_id
    init_db()
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    assert rows[0].source == "http"
    assert rows[0].message_id == "req-http-001"
    # raw_text is the unfiltered report
    assert "门诊收费系统" in rows[0].raw_text


def test_intake_idempotent_on_x_request_id(client):
    """Same X-Request-ID twice → second response has duplicate=True
    and references the same ticket id. No new row is created."""

    headers = {
        "Authorization": "Bearer test-http-token-abc",
        "X-Request-ID": "req-http-idem-001",
    }
    first = client.post(
        "/intake",
        json={"raw_text": "检验 LIS 危急值告警失败", "subject": "LIS 告警"},
        headers=headers,
    )
    second = client.post(
        "/intake",
        json={"raw_text": "检验 LIS 危急值告警失败", "subject": "LIS 告警"},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text

    a, b = first.json(), second.json()
    assert a["duplicate"] is False
    assert b["duplicate"] is True
    assert a["ticket_id"] == b["ticket_id"]

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1


def test_intake_uses_body_request_id_when_no_header(client):
    """Legacy clients that pass ``request_id`` in the body still get
    idempotency. This is the "convenience" path; X-Request-ID wins if
    both are set."""

    headers = {"Authorization": "Bearer test-http-token-abc"}
    first = client.post(
        "/intake",
        json={"raw_text": "医保接口超时", "request_id": "body-req-001"},
        headers=headers,
    )
    second = client.post(
        "/intake",
        json={"raw_text": "医保接口超时", "request_id": "body-req-001"},
        headers=headers,
    )
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["message_id"] == "body-req-001"
    assert second.json()["duplicate"] is True


# ---------------------------------------------------------------------------
# Schema endpoint
# ---------------------------------------------------------------------------


def test_intake_schema_endpoint(client):
    """GET /intake/_schema returns the documented body shape."""

    resp = client.get("/intake/_schema")
    assert resp.status_code == 200
    body = resp.json()
    assert body["method"] == "POST"
    assert body["path"] == "/intake"
    assert "Bearer" in body["auth"]
    assert "raw_text" in body["body"]
    assert "response" in body


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_intake_rejects_empty_raw_text(client):
    """Pydantic-level min_length=1 rejects empty body."""

    resp = client.post(
        "/intake",
        json={"raw_text": ""},
        headers={"Authorization": "Bearer test-http-token-abc"},
    )
    assert resp.status_code == 422
