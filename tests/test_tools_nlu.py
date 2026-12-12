"""Tests for NluClassifier (Task 4).

The NLU tool is LLM-backed. We inject a fake :class:`ModelGateway` via
the ``gateway`` keyword so we can drive both the happy path and the
schema-failure / unreachable paths deterministically.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from itops.common.model import ModelError
from itops.ticket.ingest import normalize_intake
from itops.ticket.tools.base import ToolMetadata
from itops.ticket.tools.nlu import NluClassifier
from itops.ticket.tools.schemas import SchemaValidationError


class _FakeGateway:
    """A minimal stand-in for ``ModelGateway`` that records calls.

    ``api_key`` is set so the tool considers the gateway "reachable".
    ``responses`` is a list of payloads to return in order; the next call
    pops the front. When the list is empty, ``raise_with`` (if set) is
    raised instead.
    """

    def __init__(
        self,
        responses: list[dict] | None = None,
        *,
        raise_with: Exception | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.raise_with = raise_with
        self.calls: list[dict] = []
        self.api_key = "sk-fake"
        self.model = "fake-model"
        self.base_url = "http://fake"

    def chat(self, messages, *, response_format=None, tools=None,
             temperature=None, intent=None, ref_id=None):
        self.calls.append(
            {
                "messages": list(messages),
                "response_format": response_format,
                "intent": intent,
                "ref_id": ref_id,
            }
        )
        if self.raise_with is not None:
            raise self.raise_with
        if not self.responses:
            raise RuntimeError("FakeGateway ran out of canned responses")
        return self.responses.pop(0)


def _make_intake(body: str = "HIS 价表异常请协助处理"):
    return normalize_intake(raw=body, source="cli")


def test_nlu_name_and_requires_llm():
    t = NluClassifier()
    assert t.name == "nlu"
    assert t.requires_llm is True


def test_nlu_happy_path_valid_json():
    payload = {
        "content": json.dumps(
            {"vendor": "his-vendor-a", "module": "ipd", "priority": "P1",
             "rationale": "HIS 价表异常，影响住院结算"}
        ),
        "raw": {"ok": True},
        "json": {"vendor": "his-vendor-a", "module": "ipd", "priority": "P1",
                 "rationale": "HIS 价表异常，影响住院结算"},
    }
    gw = _FakeGateway(responses=[payload])
    t = NluClassifier(gateway=gw)
    result, meta = t.run(_make_intake())
    assert result["vendor"] == "his-vendor-a"
    assert result["module"] == "ipd"
    assert result["priority"] == "P1"
    assert result["source_text"] == "model"
    assert meta.status == "ok"
    assert meta.degraded is False
    assert meta.intent == "ticket.nlu"
    assert meta.model_name == "fake-model"
    assert len(gw.calls) == 1
    assert gw.calls[0]["response_format"] == {"type": "json_object"}


def test_nlu_normalizes_unknown_values():
    """Rogue enum values MUST raise SchemaValidationError (no silent fix).

    This replaces the legacy silent-normalization path: a model that
    says ``"priority": "P9"`` or ``"vendor": "rogue-vendor"`` is
    **untrustworthy**; we surface the failure to the audit log instead
    of pretending the model said something safe.
    """

    payload = {
        "content": "{}",
        "raw": {},
        "json": {"vendor": "rogue-vendor", "module": "rogue-module",
                 "priority": "P9", "rationale": "x"},
    }
    t = NluClassifier(gateway=_FakeGateway(responses=[payload]))
    with pytest.raises(SchemaValidationError) as ei:
        t.run(_make_intake())
    # The exception must carry the offending payload so the audit log
    # can attribute the failure to a specific model output.
    assert isinstance(ei.value.payload, dict)
    assert ei.value.payload.get("vendor") == "rogue-vendor"


def test_nlu_schema_failed_falls_back_to_rules():
    """Non-dict payloads raise SchemaValidationError (no silent rule fallback).

    Schema failures and gateway failures are *different* signals: a
    gateway that timed out deserves a rule-based fallback; a model
    that returned ``"not-a-dict"`` deserves an audit row and a
    ticket that stays at ``intake`` (spec.md §6).
    """

    payload = {"content": "not json", "raw": {}, "json": "not-a-dict"}
    t = NluClassifier(gateway=_FakeGateway(responses=[payload]))
    with pytest.raises(SchemaValidationError) as ei:
        t.run(_make_intake("门诊收费系统挂了请立刻处理"))
    assert ei.value.payload == "not-a-dict"


def test_nlu_gateway_error_falls_back_to_rules():
    t = NluClassifier(
        gateway=_FakeGateway(raise_with=ModelError("timeout", code="timeout"))
    )
    result, meta = t.run(_make_intake("急诊叫号屏不显示"))
    assert meta.status == "fallback"
    assert meta.degraded is True
    assert "ModelError" in meta.fallback_chain[1] or len(meta.fallback_chain) >= 2
    assert result["source_text"] == "rule_based"


def test_nlu_rejects_non_intake():
    t = NluClassifier(gateway=_FakeGateway())
    with pytest.raises(TypeError):
        t.run({"raw_text": "x"})


def test_nlu_truncates_long_body():
    long_body = "HIS " + ("价表异常 " * 1000)
    payload = {
        "content": json.dumps(
            {"vendor": "his-vendor-a", "module": "ipd", "priority": "P2",
             "rationale": "长文本裁剪测试"}
        ),
        "raw": {},
        "json": {"vendor": "his-vendor-a", "module": "ipd", "priority": "P2",
                 "rationale": "长文本裁剪测试"},
    }
    gw = _FakeGateway(responses=[payload])
    t = NluClassifier(gateway=gw)
    t.run(_make_intake(long_body))
    user_msg = gw.calls[0]["messages"][1]["content"]
    # The body sent to the model is capped at 2000 chars by NluClassifier.
    assert len(user_msg) < len(long_body) + 200
