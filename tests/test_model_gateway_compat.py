"""ModelGateway: protocol compat with OpenAI chat/completions endpoint.

These tests run against an in-process httpx mock transport so no network
is required and no real LLM credentials are needed.
"""

from __future__ import annotations

import json

import httpx
import pytest

from itops.common.model import ModelError, ModelGateway


def _ok_response(content: str = '{"vendor":"acme","module":"PACS-HIS"}') -> dict:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _make_gw(handler, base_url="http://mock.example/v1", model="m") -> ModelGateway:
    """Build a ModelGateway whose underlying httpx client uses the mock transport."""
    gw = ModelGateway(base_url=base_url, api_key="sk-test", model=model, timeout=5)
    transport = httpx.MockTransport(handler)
    gw._client = httpx.Client(
        base_url=gw.base_url,
        headers={"Authorization": f"Bearer {gw.api_key}", "Content-Type": "application/json"},
        timeout=gw.timeout,
        transport=transport,
    )
    return gw


def test_chat_uses_correct_path_and_json_body():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_response())

    gw = _make_gw(handler)

    out = gw.chat([{"role": "user", "content": "ping"}], intent="intake", ref_id="ticket-7")
    # base_url is http://mock.example/v1 and we post to /chat/completions → /v1/chat/completions
    assert captured["path"] == "/v1/chat/completions"
    assert captured["body"]["model"] == "m"
    assert captured["body"]["messages"] == [{"role": "user", "content": "ping"}]
    assert out["json"] == {"vendor": "acme", "module": "PACS-HIS"}


def test_chat_4xx_raises_model_error_immediately():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text='{"error":"bad"}')

    gw = _make_gw(handler)

    with pytest.raises(ModelError) as exc:
        gw.chat([{"role": "user", "content": "x"}])
    assert exc.value.bucket == "http_4xx"


def test_chat_5xx_retries_then_raises():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(502, text="bad gateway")

    gw = _make_gw(handler)

    with pytest.raises(ModelError) as exc:
        gw.chat([{"role": "user", "content": "x"}])
    assert exc.value.bucket == "http_5xx"
    # 3 attempts (initial + 2 retries)
    assert calls["n"] >= 2


def test_chat_timeout_retries_then_raises():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.TimeoutException("simulated")

    gw = _make_gw(handler)

    with pytest.raises(ModelError) as exc:
        gw.chat([{"role": "user", "content": "x"}])
    assert exc.value.bucket == "timeout"
    assert calls["n"] >= 2


def test_chat_schema_failed_when_no_choices():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "x"})  # missing choices

    gw = _make_gw(handler)

    with pytest.raises(ModelError) as exc:
        gw.chat([{"role": "user", "content": "x"}])
    assert exc.value.bucket == "schema_failed"


def test_describe_does_not_leak_api_key():
    gw = ModelGateway(base_url="http://x/v1", api_key="super-secret", model="m", timeout=5)
    d = gw.describe()
    assert "api_key" not in d
    assert d["api_key_set"] is True
    assert d["model"] == "m"


def test_hash_prompt_is_deterministic():
    msgs = [{"role": "user", "content": "hi"}]
    a = ModelGateway.hash_prompt(msgs)
    b = ModelGateway.hash_prompt(list(reversed(msgs)))
    # sort_keys=True means ordering shouldn't matter
    assert a == b
    assert len(a) == 24
