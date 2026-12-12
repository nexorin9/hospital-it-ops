"""Tests for :mod:`itops.channel.classifier` — failure attribution.

What this module verifies:

* :class:`RuleBasedClassifier.classify` always returns a usable
  :class:`ClassificationDraft`, even with all-empty inputs.
* Z-segment keyword rules map ``PRIORITY`` → pacs-his, ``ROUTING`` →
  emr-emr, ``DUP`` → lis-his, ``TIMEOUT`` / ``AUTH`` → inhouse.
* :class:`FailureClassifier.classify` calls the LLM with the failure
  context and parses the JSON output into a draft.
* When the model is **unreachable** (timeout / 4xx / 5xx /
  schema_failed), :class:`FailureClassifier` falls back to
  :class:`RuleBasedClassifier` and surfaces the right ``model_status``
  bucket.
* The classifier never returns the disallowed words "被告" / "判决" /
  "有罪" / "定罪" — those get scrubbed or the body carries an explicit
  "请人工复核" footer.
* The classifier never logs the HL7 Z segment verbatim — only the
  PII-scrubbed form goes into the prompt.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from itops.channel.classifier import (
    ClassificationDraft,
    DEFAULT_VENDOR_SUPPORT_WINDOWS,
    FailureClassifier,
    RuleBasedClassifier,
    _in_support_window,
    _scrub_pii_for_prompt,
    _vendor_from_z,
)
from itops.common.model import ModelError, ModelGateway


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_gw(handler) -> ModelGateway:
    gw = ModelGateway(
        base_url="http://mock.example/v1",
        api_key="sk-test",
        model="m",
        timeout=5,
    )
    transport = httpx.MockTransport(handler)
    gw._client = httpx.Client(
        base_url=gw.base_url,
        headers={
            "Authorization": f"Bearer {gw.api_key}",
            "Content-Type": "application/json",
        },
        timeout=gw.timeout,
        transport=transport,
    )
    return gw


def _ok_response(content: str) -> dict:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "m",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


# ---------------------------------------------------------------------------
# RuleBasedClassifier
# ---------------------------------------------------------------------------


def test_rule_classifier_returns_draft_with_empty_inputs():
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="", history=[])
    assert isinstance(d, ClassificationDraft)
    assert d.vendor == "inhouse"
    assert d.method == "rule"
    assert d.used_fallback is True
    assert d.model_status == "unreachable"
    assert "请人工复核" in d.draft_body or "请值班信息科复核" in d.draft_body


def test_rule_classifier_maps_priority_z_to_pacs():
    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH|2024-01-01",
        history=[],
        message_id="MSG-1",
    )
    assert d.vendor == "pacs-his"
    assert "ZPRIORITY" in d.rationale or "PRIORITY" in d.rationale
    assert "MSG-1" in d.draft_subject


def test_rule_classifier_maps_routing_z_to_emr():
    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="degraded",
        hl7_z="ZROUTING|UNKNOWN_ENDPOINT",
        history=[],
    )
    assert d.vendor == "emr-emr"


def test_rule_classifier_maps_dup_z_to_lis():
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="ZDUP|DUPLICATE_MESSAGE_ID", history=[])
    assert d.vendor == "lis-his"


def test_rule_classifier_maps_timeout_z_to_inhouse():
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="ZTIMEOUT|READ_ACK", history=[])
    assert d.vendor == "inhouse"


def test_rule_classifier_maps_auth_z_to_inhouse():
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="ZAUTH|TOKEN_EXPIRED", history=[])
    assert d.vendor == "inhouse"


def test_rule_classifier_no_z_hit_falls_back_to_inhouse():
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="ZUNKNOWN|FOO", history=[])
    assert d.vendor == "inhouse"
    assert "无命中" in d.rationale or "inhouse" in d.vendor


def test_rule_classifier_respects_vendor_override():
    """If caller passes vendor= explicitly, that wins over the Z-segment guess."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",  # would map to pacs-his
        history=[],
        vendor="emr-emr",  # but caller says emr-emr
    )
    assert d.vendor == "emr-emr"


def test_rule_classifier_counts_recent_failures():
    history = [
        {"ts": "t1", "status": "healthy", "outcome": "ack"},
        {"ts": "t2", "status": "failed", "outcome": "not_aa"},
        {"ts": "t3", "status": "degraded", "outcome": "timeout"},
        {"ts": "t4", "status": "failed", "outcome": "conn_error"},
    ]
    rb = RuleBasedClassifier()
    d = rb.classify(channel_state="failed", hl7_z="ZTIMEOUT", history=history)
    assert "3 次" in d.draft_body  # healthy count is 0; failed+degraded = 3


# ---------------------------------------------------------------------------
# _scrub_pii_for_prompt
# ---------------------------------------------------------------------------


def test_scrub_strips_id18():
    text = "PID-3 ID=110101199001011234 gender=M"
    out = _scrub_pii_for_prompt(text)
    assert "110101199001011234" not in out
    assert "<REDACTED:ID18>" in out


def test_scrub_strips_phone():
    text = "telecom=13800001234"
    out = _scrub_pii_for_prompt(text)
    assert "13800001234" not in out
    assert "<REDACTED:PHONE>" in out


def test_scrub_strips_long_numbers():
    text = "acc=12345678901"
    out = _scrub_pii_for_prompt(text)
    assert "12345678901" not in out


def test_scrub_empty():
    assert _scrub_pii_for_prompt("") == ""


def test_scrub_truncates_long_text():
    text = "A" * 1000
    out = _scrub_pii_for_prompt(text)
    assert len(out) <= 480


# ---------------------------------------------------------------------------
# _vendor_from_z and _in_support_window
# ---------------------------------------------------------------------------


def test_vendor_from_z_empty():
    assert _vendor_from_z("") == ("inhouse", "Z 段为空，按本院内部排查")


def test_in_support_window_default_is_24x7():
    assert _in_support_window(vendor="default") is True


def test_in_support_window_explicit_out_of_hours(monkeypatch):
    # Vendor pacs-his is mon-fri 09:00-18:00
    # Force a Sunday morning
    from datetime import datetime, timezone

    when = datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc)  # Sunday
    assert _in_support_window(vendor="pacs-his", when=when) is False


def test_in_support_window_explicit_in_hours():
    from datetime import datetime, timezone

    # Monday 10:00 — in window
    when = datetime(2026, 10, 19, 10, 0, tzinfo=timezone.utc)
    assert _in_support_window(vendor="pacs-his", when=when) is True


# ---------------------------------------------------------------------------
# FailureClassifier — LLM path
# ---------------------------------------------------------------------------


def test_failure_classifier_parses_llm_json_draft():
    """LLM returns valid JSON → FailureClassifier returns method='llm' draft."""

    draft_json = {
        "vendor": "pacs-his",
        "contact": "pacs-team@vendor.com",
        "draft_subject": "[PACS] 通道异常",
        "draft_body": "PACS 队列阻塞，请人工复核后再发送。",
        "rationale": "PACS 侧 PRIORITY 队列阻塞",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_response(json.dumps(draft_json, ensure_ascii=False)))

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)

    d = fc.classify(
        channel_id="pacs-his",
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=[],
        vendor="pacs-his",
        message_id="MSG-1",
    )
    assert d.method == "llm"
    assert d.used_fallback is False
    assert d.model_status == "ok"
    assert d.vendor == "pacs-his"
    assert d.draft_subject == "[PACS] 通道异常"
    assert "请人工复核" in d.draft_body


def test_failure_classifier_scrubs_disallowed_words_in_draft():
    """LLM tries to write '被告' / '判决' → classifier scrubs them out."""

    draft_json = {
        "vendor": "inhouse",
        "contact": "inhouse@local",
        "draft_subject": "被告方判定",
        "draft_body": "经判定，被告方有罪。",
        "rationale": "x",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_response(json.dumps(draft_json, ensure_ascii=False)))

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)

    d = fc.classify(
        channel_id="c1",
        channel_state="failed",
        hl7_z="",
        history=[],
    )
    for word in ("被告", "有罪", "判决", "定罪"):
        assert word not in d.draft_subject
        assert word not in d.draft_body


def test_failure_classifier_appends_audit_footer_if_missing():
    """If the LLM forgot '请人工复核', the classifier adds it as a safety net."""

    draft_json = {
        "vendor": "inhouse",
        "contact": "x",
        "draft_subject": "subject",
        "draft_body": "正文。",
        "rationale": "r",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_response(json.dumps(draft_json, ensure_ascii=False)))

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(channel_id="c1", channel_state="failed", hl7_z="", history=[])
    assert "请人工复核" in d.draft_body


def test_failure_classifier_prompt_does_not_carry_raw_phone():
    """The actual prompt sent to the LLM must not contain the 11-digit phone."""

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=_ok_response(
                json.dumps(
                    {
                        "vendor": "inhouse",
                        "draft_subject": "x",
                        "draft_body": "y",
                        "rationale": "z",
                    },
                    ensure_ascii=False,
                )
            ),
        )

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    fc.classify(
        channel_id="c1",
        channel_state="failed",
        hl7_z="ZPATIENT|13800001234|张三",
        history=[{"reason": "tel 13800001234", "status": "failed"}],
    )

    prompt_text = json.dumps(captured["body"]["messages"], ensure_ascii=False)
    assert "13800001234" not in prompt_text
    assert "<REDACTED:PHONE>" in prompt_text


# ---------------------------------------------------------------------------
# FailureClassifier — fallback path
# ---------------------------------------------------------------------------


def test_failure_classifier_falls_back_on_timeout():
    """Model returns timeout → rule classifier is used, model_status='timeout'."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("simulated")

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(
        channel_id="c1",
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=[],
        message_id="MSG-X",
    )
    assert d.method == "rule"
    assert d.used_fallback is True
    assert d.model_status == "timeout"
    # Z-segment PRIORITY was still used to guess vendor
    assert d.vendor == "pacs-his"


def test_failure_classifier_falls_back_on_5xx():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(channel_id="c1", channel_state="failed", hl7_z="", history=[])
    assert d.used_fallback is True
    assert d.model_status == "http_5xx"


def test_failure_classifier_falls_back_on_4xx():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text='{"error":"bad"}')

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(channel_id="c1", channel_state="failed", hl7_z="", history=[])
    assert d.used_fallback is True
    assert d.model_status == "http_4xx"


def test_failure_classifier_falls_back_on_schema_failed():
    """LLM returns 200 but no 'choices' → schema_failed bucket."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "x"})  # missing choices

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(channel_id="c1", channel_state="failed", hl7_z="", history=[])
    assert d.used_fallback is True
    assert d.model_status == "schema_failed"


def test_failure_classifier_falls_back_on_non_json_content():
    """LLM returns content that's not JSON-parseable → fallback."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_response("not json {"))

    gw = _make_gw(handler)
    fc = FailureClassifier(gateway=gw)
    d = fc.classify(channel_id="c1", channel_state="failed", hl7_z="", history=[])
    assert d.used_fallback is True
    assert d.model_status == "schema_failed"


# ---------------------------------------------------------------------------
# Determinism: same inputs → same draft content (rule path)
# ---------------------------------------------------------------------------


def test_rule_classifier_deterministic():
    rb = RuleBasedClassifier()
    history = [{"ts": "t1", "status": "failed", "outcome": "not_aa"}]
    a = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=history,
        message_id="MSG-9",
    )
    b = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=history,
        message_id="MSG-9",
    )
    assert a.draft_subject == b.draft_subject
    assert a.draft_body == b.draft_body
    assert a.vendor == b.vendor
