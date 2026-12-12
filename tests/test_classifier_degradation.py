"""Tests for the three-tier degradation in :class:`FailureClassifier`.

What this module verifies:

* **Tier 1 — llm**: when the model returns a valid JSON conforming to
  the failure_draft schema, the resulting
  :class:`ClassificationDraft` has ``method='llm'``,
  ``degradation_level='llm'``, ``used_fallback=False`` and
  ``model_status='ok'``.
* **Tier 2 — rule**: when the model is unreachable (``timeout``,
  ``http_4xx``, ``http_5xx``, ``schema_failed``) **and** the HL7 Z
  segment contains a keyword from :data:`Z_KEYWORD_RULES` (or the
  caller passes an explicit ``vendor``), the rule-based fallback
  returns a draft with ``degradation_level='rule'``,
  ``rule_template_hit=True``, and ``vendor`` is the one inferred from
  the Z keyword (e.g. ``pacs-his``, ``emr-emr``, ``lis-his``).
* **Tier 3 — vendor_fallback**: when the model is unreachable **and**
  the Z segment is empty (or has no matching keyword) **and** the
  caller did not pass ``vendor``, the rule-based fallback returns
  ``degradation_level='vendor_fallback'``, ``rule_template_hit=False``,
  ``vendor='inhouse'``, and the rationale explicitly explains the
  three-tier rule.

It also exercises the safety net (no PHI / no patient fields in the
draft) and a 5xx retry path that does not loop infinitely.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from itops.channel.classifier import (
    ClassificationDraft,
    DEFAULT_VENDOR_SUPPORT_WINDOWS,
    FailureClassifier,
    RuleBasedClassifier,
    Z_KEYWORD_RULES,
)
from itops.common.model import ModelError, ModelGateway


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_gateway(handler) -> ModelGateway:
    """Build a ModelGateway whose transport dispatches to ``handler``."""
    gw = ModelGateway(
        base_url="http://mock.example/v1",
        api_key="sk-test",
        model="m",
        timeout=5,
    )
    transport = httpx.MockTransport(handler)
    gw._client = httpx.Client(  # noqa: SLF001 - test
        base_url=gw.base_url,
        headers={
            "Authorization": f"Bearer {gw.api_key}",
            "Content-Type": "application/json",
        },
        timeout=gw.timeout,
        transport=transport,
    )
    return gw


def _failing_gw(bucket: str = "timeout") -> ModelGateway:
    """ModelGateway whose transport always raises ModelError(bucket)."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise ModelError("simulated model failure", code=bucket)

    return _build_gateway(handler)


def _ok_gw(payload: dict[str, Any]) -> ModelGateway:
    """ModelGateway whose transport returns ``payload`` (already a JSON dict)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            },
        )

    return _build_gateway(handler)


def _non_json_gw() -> ModelGateway:
    """ModelGateway whose transport returns 200 with non-JSON content."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            json={
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "我不是 JSON 噢"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    return _build_gateway(handler)


# ---------------------------------------------------------------------------
# Tier 1 — LLM happy path
# ---------------------------------------------------------------------------


def test_classifier_llm_success_is_tier1():
    """LLM returns valid JSON → Tier 1 (``degradation_level='llm'``)."""

    payload = {
        "vendor": "pacs-his",
        "contact": "vendor-a@hospital.local",
        "draft_subject": "[pacs-his] 通道异常复核草稿",
        "draft_body": "请人工复核后再发送。",
        "rationale": "Z 段命中 PRIORITY，疑似 PACS 队列阻塞",
    }
    fc = FailureClassifier(gateway=_ok_gw(payload))
    draft = fc.classify(
        channel_id="pacs-his",
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor=None,
        message_id="MSG-OK",
    )
    assert isinstance(draft, ClassificationDraft)
    assert draft.method == "llm"
    assert draft.degradation_level == "llm"
    assert draft.rule_template_hit is False
    assert draft.used_fallback is False
    assert draft.model_status == "ok"
    assert draft.vendor == "pacs-his"
    assert "请人工复核" in draft.draft_body


# ---------------------------------------------------------------------------
# Tier 2 — LLM unreachable + Z hit (or vendor override) → rule
# ---------------------------------------------------------------------------


def test_classifier_llm_timeout_with_z_hit_is_tier2_rule():
    """LLM raises timeout, Z has PRIORITY → Tier 2 ``degradation_level='rule'``,
    vendor inferred from Z keyword (pacs-his)."""

    fc = FailureClassifier(gateway=_failing_gw("timeout"))
    draft = fc.classify(
        channel_id="pacs-his",
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH|2026-10-15",
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor=None,
        message_id="MSG-T2-TIMEOUT",
    )
    assert draft.method == "rule"
    assert draft.used_fallback is True
    assert draft.degradation_level == "rule"
    assert draft.rule_template_hit is True
    assert draft.vendor == "pacs-his"
    assert draft.model_status == "timeout"
    # rationale or body mentions the Z keyword rationale
    assert ("PRIORITY" in draft.rationale) or ("PACS" in draft.rationale) or ("PACS" in draft.draft_body)


def test_classifier_llm_5xx_with_z_routing_is_tier2_rule():
    """LLM raises http_5xx, Z has ROUTING → Tier 2 with vendor=emr-emr."""

    fc = FailureClassifier(gateway=_failing_gw("http_5xx"))
    draft = fc.classify(
        channel_id="emr-emr",
        channel_state="failed",
        hl7_z="ZROUTING|UNKNOWN",
        history=[{"status": "failed", "outcome": "mllp_reset"}],
        vendor=None,
        message_id="MSG-T2-5XX",
    )
    assert draft.method == "rule"
    assert draft.used_fallback is True
    assert draft.degradation_level == "rule"
    assert draft.rule_template_hit is True
    assert draft.vendor == "emr-emr"
    assert draft.model_status == "http_5xx"


def test_classifier_llm_4xx_with_z_dup_is_tier2_rule():
    """LLM raises http_4xx, Z has DUP → Tier 2 with vendor=lis-his."""

    fc = FailureClassifier(gateway=_failing_gw("http_4xx"))
    draft = fc.classify(
        channel_id="lis-his",
        channel_state="failed",
        hl7_z="ZDUP|DUPLICATE",
        history=[{"status": "failed", "outcome": "mllp_dup"}],
        vendor=None,
        message_id="MSG-T2-4XX",
    )
    assert draft.degradation_level == "rule"
    assert draft.vendor == "lis-his"
    assert draft.model_status == "http_4xx"


def test_classifier_llm_schema_failed_with_z_is_tier2_rule():
    """LLM returns 200 with non-JSON content + Z hit → Tier 2 via RuleBasedClassifier."""

    fc = FailureClassifier(gateway=_non_json_gw())
    draft = fc.classify(
        channel_id="pacs-his",
        channel_state="failed",
        hl7_z="ZPRIORITY|LOW",
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor=None,
        message_id="MSG-T2-SCHEMA",
    )
    assert draft.degradation_level == "rule"
    assert draft.vendor == "pacs-his"
    assert draft.model_status == "schema_failed"
    assert draft.used_fallback is True


def test_classifier_vendor_override_with_no_z_is_tier2_rule():
    """Caller passes explicit ``vendor`` even when Z is empty → still Tier 2
    (vendor override counts as a tier-2 trigger)."""

    fc = FailureClassifier(gateway=_failing_gw("timeout"))
    draft = fc.classify(
        channel_id="x",
        channel_state="failed",
        hl7_z="",
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor="emr-emr",  # explicit override
        message_id="MSG-T2-OVERRIDE",
    )
    assert draft.degradation_level == "rule"
    assert draft.rule_template_hit is True
    assert draft.vendor == "emr-emr"
    assert draft.model_status == "timeout"


# ---------------------------------------------------------------------------
# Tier 3 — LLM unreachable + no Z hit + no vendor → vendor_fallback
# ---------------------------------------------------------------------------


def test_classifier_no_z_no_vendor_after_timeout_is_tier3_vendor_fallback():
    """LLM raises timeout, Z is empty, vendor=None → Tier 3 ``vendor_fallback``
    with vendor='inhouse' and explicit rationale rewrite."""

    fc = FailureClassifier(gateway=_failing_gw("timeout"))
    draft = fc.classify(
        channel_id="unknown-chan",
        channel_state="failed",
        hl7_z="",
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor=None,
        message_id="MSG-T3-TIMEOUT",
    )
    assert draft.method == "rule"
    assert draft.used_fallback is True
    assert draft.degradation_level == "vendor_fallback"
    assert draft.rule_template_hit is False
    assert draft.vendor == "inhouse"
    # Rationale rewritten to "vendor 字段兜底"
    assert "兜底" in draft.rationale
    # Body must still invite human review
    assert "请人工复核" in draft.draft_body or "请值班信息科复核" in draft.draft_body


def test_classifier_no_z_no_vendor_after_schema_failed_is_tier3_vendor_fallback():
    """LLM returns non-JSON, Z empty → Tier 3 with model_status='schema_failed'."""

    fc = FailureClassifier(gateway=_non_json_gw())
    draft = fc.classify(
        channel_id="x",
        channel_state="failed",
        hl7_z="",
        history=[{"status": "failed"}],
        vendor=None,
        message_id="MSG-T3-SCHEMA",
    )
    assert draft.degradation_level == "vendor_fallback"
    assert draft.vendor == "inhouse"
    assert draft.model_status == "schema_failed"
    assert "兜底" in draft.rationale


def test_classifier_z_with_no_matching_keyword_is_tier3_vendor_fallback():
    """Z has text but no Z_KEYWORD_RULES hit → still Tier 3."""

    fc = FailureClassifier(gateway=_failing_gw("http_5xx"))
    draft = fc.classify(
        channel_id="x",
        channel_state="failed",
        hl7_z="ZUNKNOWN|FOO",  # no rule match
        history=[{"status": "failed"}],
        vendor=None,
        message_id="MSG-T3-NOMATCH",
    )
    # Z hit returns False (no regex matches ZUNKNOWN|FOO) → Tier 3
    assert draft.degradation_level == "vendor_fallback"
    assert draft.vendor == "inhouse"
    assert "兜底" in draft.rationale


# ---------------------------------------------------------------------------
# Direct RuleBasedClassifier coverage (defence-in-depth: even if
# FailureClassifier is monkey-patched, the rule path still works).
# ---------------------------------------------------------------------------


def test_rule_classifier_tier2_with_z_hit():
    """Direct RuleBasedClassifier with Z hit → Tier 2 (rule_template_hit=True)."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=[{"status": "failed"}],
        message_id="MSG-RB-2",
    )
    assert d.method == "rule"
    assert d.used_fallback is True
    assert d.degradation_level == "rule"
    assert d.rule_template_hit is True
    assert d.vendor == "pacs-his"
    # Body must invite human review
    assert "请人工复核" in d.draft_body or "请值班信息科复核" in d.draft_body


def test_rule_classifier_tier3_without_z_and_vendor():
    """Direct RuleBasedClassifier with no Z and no vendor → Tier 3."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="",
        history=[{"status": "failed"}],
        vendor=None,
        message_id="MSG-RB-3",
    )
    assert d.degradation_level == "vendor_fallback"
    assert d.rule_template_hit is False
    assert d.vendor == "inhouse"
    assert "兜底" in d.rationale


def test_rule_classifier_tier2_with_vendor_override_only():
    """Direct RuleBasedClassifier with vendor override but no Z hit → Tier 2
    (override counts as a tier-2 trigger)."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="",
        history=[{"status": "failed"}],
        vendor="lis-his",
        message_id="MSG-RB-OVERRIDE",
    )
    assert d.degradation_level == "rule"
    assert d.rule_template_hit is True
    assert d.vendor == "lis-his"


# ---------------------------------------------------------------------------
# Safety net: no PHI / no Patient fields in any draft (Tier 1/2/3)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "degradation_setup",
    [
        # Tier 1: ok gw + Z hit
        ("llm", _ok_gw({"vendor": "pacs-his", "draft_subject": "[pacs-his] 草稿",
                         "draft_body": "请人工复核后再发送。", "rationale": "PACS 侧队列阻塞"}),
         "ZPRIORITY|HIGH"),
        # Tier 2: timeout gw + Z hit
        ("rule_timeout", _failing_gw("timeout"), "ZPRIORITY|HIGH"),
        # Tier 3: timeout gw + no Z
        ("vendor_fallback", _failing_gw("timeout"), ""),
    ],
    ids=["tier1_llm", "tier2_rule", "tier3_vendor_fallback"],
)
def test_classifier_no_patient_fields_in_any_tier(degradation_setup):
    """No PHI / Patient fields leak into the draft, regardless of tier."""

    label, gw, z = degradation_setup
    fc = FailureClassifier(gateway=gw)
    draft = fc.classify(
        channel_id="chan-x",
        channel_state="failed",
        hl7_z=z,
        history=[{"status": "failed", "outcome": "mllp_5xx"}],
        vendor=None,
        message_id=f"MSG-LEAK-{label}",
    )
    blob = json.dumps(draft.to_dict(), ensure_ascii=False)
    for tok in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
        assert tok not in blob, f"PHI key {tok!r} leaked at {label}: {draft.to_dict()}"


# ---------------------------------------------------------------------------
# Metadata: ClassificationDraft round-trips through to_dict
# ---------------------------------------------------------------------------


def test_classification_draft_to_dict_contains_three_tier_fields():
    """to_dict() must include the new fields so downstream log writers can
    record the degradation level."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="ZPRIORITY|HIGH",
        history=[{"status": "failed"}],
        message_id="MSG-DICT",
    )
    blob = d.to_dict()
    assert "degradation_level" in blob
    assert "rule_template_hit" in blob
    assert blob["degradation_level"] in ("llm", "rule", "vendor_fallback")
    assert isinstance(blob["rule_template_hit"], bool)


# ---------------------------------------------------------------------------
# Behavioural invariant: model_status values
# ---------------------------------------------------------------------------


def test_classifier_model_status_buckets_are_recorded():
    """All four error buckets (timeout / http_4xx / http_5xx / schema_failed)
    are preserved on the returned draft's model_status."""

    for bucket, gw_factory in [
        ("timeout", lambda: _failing_gw("timeout")),
        ("http_4xx", lambda: _failing_gw("http_4xx")),
        ("http_5xx", lambda: _failing_gw("http_5xx")),
        ("schema_failed", _non_json_gw),
    ]:
        fc = FailureClassifier(gateway=gw_factory())
        draft = fc.classify(
            channel_id="chan",
            channel_state="failed",
            hl7_z="ZPRIORITY|HIGH",  # any keyword → Tier 2 for the bucket assertion
            history=[{"status": "failed"}],
            vendor=None,
            message_id=f"MSG-BUCKET-{bucket}",
        )
        assert draft.model_status == bucket
        assert draft.used_fallback is True
        # with a Z hit, must be Tier 2
        assert draft.degradation_level == "rule"


# ---------------------------------------------------------------------------
# Z_KEYWORD_RULES invariant: every keyword maps to a known vendor key in
# the support window table, so the rule path's window lookup is safe.
# ---------------------------------------------------------------------------


def test_z_keyword_rule_vendors_all_exist_in_support_windows():
    """Every Z rule vendor that names a real vendor must have a window entry.

    ``inhouse`` is the institutional fallback (院内 on-call) and intentionally
    does not appear in :data:`DEFAULT_VENDOR_SUPPORT_WINDOWS` — it always
    falls through to the ``default`` bucket, which represents 院内 7×24
    on-call. So the invariant is: "every non-inhouse vendor is registered".
    """

    for pat, vendor, _reason in Z_KEYWORD_RULES:
        if vendor == "inhouse":
            # institutional fallback, no per-vendor window needed
            continue
        assert vendor in DEFAULT_VENDOR_SUPPORT_WINDOWS, (
            f"Z rule vendor {vendor!r} (for pattern {pat.pattern!r}) is not "
            f"present in DEFAULT_VENDOR_SUPPORT_WINDOWS"
        )
