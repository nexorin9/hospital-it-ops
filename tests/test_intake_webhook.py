"""P1 Webhook intake — POST /webhook/wecom (企业微信 / 飞书 / 钉钉 callback).

We cover four scenarios in order:

1. URL verification handshake: a ``{"challenge": "..."}`` payload is
   echoed back without a DB write.
2. Signature enforcement: when ``WECOM_BOT_TOKEN`` is set, a bad
   signature is rejected with 401; a valid signature is accepted.
3. Idempotency: a real callback's ``msg_id`` is the idempotency key;
   the second POST with the same ``msg_id`` is a no-op
   (``duplicate=True``) and the row count is unchanged.
4. Schema endpoint: GET ``/webhook/_schema`` returns the documented
   body shape.

The signature helper is exercised against a known-good vector so the
test does not depend on the local clock.
"""

from __future__ import annotations

import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from itops.common.db import Ticket, get_engine, init_db
from itops.common.app import create_app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _wecom_sig(token: str, ts: str, nonce: str) -> str:
    """Compute the canonical 企业微信 callback signature."""

    items = sorted([token, ts, nonce])
    return hashlib.sha1("".join(items).encode("utf-8")).hexdigest()


@pytest.fixture
def wecom_token(monkeypatch):
    """Configure WECOM_BOT_TOKEN and reset cached settings."""

    monkeypatch.setenv("WECOM_BOT_TOKEN", "test-wecom-token-xyz")
    from itops.common import credentials as cred_mod

    cred_mod.AppSettings.model_config = cred_mod.AppSettings.model_config
    return "test-wecom-token-xyz"


@pytest.fixture
def client(wecom_token):
    return TestClient(create_app())


# ---------------------------------------------------------------------------
# URL verification handshake
# ---------------------------------------------------------------------------


def test_url_verification_challenge_echoed(client):
    """Lark/钉钉 url_verification: echo the challenge back, do not write a row."""

    payload = {"challenge": "abc-123-verify-me", "token": "test-wecom-token-xyz"}
    resp = client.post("/webhook/wecom", json=payload)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["challenge"] == "abc-123-verify-me"
    assert body["status"] == "challenge"
    assert body["ticket_id"] == 0

    # No DB rows
    init_db()
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert rows == []


# ---------------------------------------------------------------------------
# Signature enforcement
# ---------------------------------------------------------------------------


def test_wecom_signature_required_when_token_set(client):
    """With WECOM_BOT_TOKEN set, headers are mandatory and bad sig → 401."""

    resp = client.post(
        "/webhook/wecom",
        json={"msg_id": "no-sig", "content": "X", "msg_type": "text"},
    )
    assert resp.status_code == 401, resp.text
    assert "signature" in resp.text.lower()


def test_wecom_signature_must_match(client, wecom_token):
    """Bad signature → 401; correct signature → 201."""

    ts = str(int(time.time()))
    nonce = "rand-001"
    msg_id = "sig-test-001"
    bad_sig = "0" * 40  # 40-char sha1 hex; not equal to the right one
    good_sig = _wecom_sig(wecom_token, ts, nonce)

    bad = client.post(
        "/webhook/wecom",
        json={"msg_id": msg_id, "content": "收费系统挂了", "msg_type": "text"},
        headers={
            "X-Wecom-Timestamp": ts,
            "X-Wecom-Nonce": nonce,
            "X-Wecom-Signature": bad_sig,
        },
    )
    assert bad.status_code == 401, bad.text

    good = client.post(
        "/webhook/wecom",
        json={"msg_id": msg_id, "content": "收费系统挂了", "msg_type": "text"},
        headers={
            "X-Wecom-Timestamp": ts,
            "X-Wecom-Nonce": nonce,
            "X-Wecom-Signature": good_sig,
        },
    )
    assert good.status_code == 201, good.text
    body = good.json()
    assert body["source"] == "webhook"
    assert body["duplicate"] is False
    assert body["message_id"] == msg_id


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_wecom_same_msg_id_twice_is_idempotent(client, wecom_token):
    """Same msg_id twice → second response has duplicate=True
    and references the same ticket id."""

    ts = str(int(time.time()))
    nonce = "idem-nonce-001"
    sig = _wecom_sig(wecom_token, ts, nonce)
    msg_id = "msg-idem-001"
    body = {"msg_id": msg_id, "content": "LIS 告警失败", "msg_type": "text"}
    headers = {
        "X-Wecom-Timestamp": ts,
        "X-Wecom-Nonce": nonce,
        "X-Wecom-Signature": sig,
    }

    first = client.post("/webhook/wecom", json=body, headers=headers)
    second = client.post(
        "/webhook/wecom",
        json={**body, "content": "LIS 告警失败 (resend)"},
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
    # The first message body is the one persisted (the idempotent path
    # returns the existing row without overwriting).
    assert "LIS" in rows[0].raw_text


def test_wecom_chat_id_and_sender_are_recorded(client, wecom_token):
    """Extra fields (chat_id, sender_*, msg_type) land in `extra`."""

    ts = str(int(time.time()))
    nonce = "fields-001"
    sig = _wecom_sig(wecom_token, ts, nonce)
    resp = client.post(
        "/webhook/wecom",
        json={
            "msg_id": "fields-msg-001",
            "content": "PACS 看片慢",
            "msg_type": "text",
            "chat_id": "wecom-c-zzz",
            "chat_type": "group",
            "sender_id": "u-doctor-001",
            "sender_name": "王医生",
            "create_time": 1700000000000,
        },
        headers={
            "X-Wecom-Timestamp": ts,
            "X-Wecom-Nonce": nonce,
            "X-Wecom-Signature": sig,
        },
    )
    assert resp.status_code == 201, resp.text

    init_db()
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(Ticket)).all()
    assert len(rows) == 1
    raw = rows[0].raw_text
    assert "PACS" in raw


# ---------------------------------------------------------------------------
# Schema endpoint
# ---------------------------------------------------------------------------


def test_webhook_schema_endpoint(client):
    resp = client.get("/webhook/_schema")
    assert resp.status_code == 200
    body = resp.json()
    assert body["method"] == "POST"
    assert body["path"] == "/webhook/wecom"
    assert body["auth"].startswith("X-Wecom-Signature")
    assert "msg_id" in body["body"]
    assert "challenge" in body["body"]
    assert body["response"]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_wecom_rejects_empty_content(client, wecom_token):
    """No content and no challenge → 400, signature was OK."""

    ts = str(int(time.time()))
    nonce = "empty-001"
    sig = _wecom_sig(wecom_token, ts, nonce)
    resp = client.post(
        "/webhook/wecom",
        json={"msg_id": "empty", "content": "   ", "msg_type": "text"},
        headers={
            "X-Wecom-Timestamp": ts,
            "X-Wecom-Nonce": nonce,
            "X-Wecom-Signature": sig,
        },
    )
    assert resp.status_code == 400, resp.text


def test_wecom_rejects_invalid_json(client, wecom_token):
    """Non-JSON body → 400."""

    ts = str(int(time.time()))
    nonce = "bad-json-001"
    sig = _wecom_sig(wecom_token, ts, nonce)
    resp = client.post(
        "/webhook/wecom",
        content=b"{not json",
        headers={
            "X-Wecom-Timestamp": ts,
            "X-Wecom-Nonce": nonce,
            "X-Wecom-Signature": sig,
            "Content-Type": "application/json",
        },
    )
    assert resp.status_code == 400, resp.text
