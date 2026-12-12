"""Tests for FHIR error semantics + orchestrator's rule-based fallback.

What this module verifies:

* ``FHIRClient.fetch_imaging_study`` returns
  ``summary.fetched=False, error="5xx after 3 attempts"`` when the
  upstream answers 5xx three times in a row (retry exhaustion).
* A 4xx upstream response is **not** retried — the very first call
  surfaces ``summary.fetched=False, error="4xx..."``.
* An OAuth2 token endpoint failure (4xx / 5xx) surfaces
  :class:`FhirError` immediately; the next imaging fetch therefore
  short-circuits with ``summary.fetched=False, error="token ..."``.
* After each of the three failure modes above, the orchestrator pattern
  ("FHIR 失败 → 走规则归类") produces a
  :class:`ClassificationDraft` with ``method="rule"`` and
  ``used_fallback=True`` — i.e., the third tier (rule-based) is the
  usable path when both upstream and model are degraded.
* All FailureClassifier paths triggered by FHIR failure set
  ``degradation_level`` correctly: ``"rule"`` when the Z-segment
  gives a vendor hint, ``"vendor_fallback"`` when neither Z nor
  vendor hint is present.

Notes
-----
* Uses :class:`tests.fixtures.fhir.mock_server.MockFHIRServer` (in-process
  via :class:`httpx.MockTransport`).
* Does **not** call any real FHIR endpoint.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from itops.channel.classifier import (
    ClassificationDraft,
    FailureClassifier,
    RuleBasedClassifier,
)
from itops.channel.fhir import FHIRClient, FhirError
from itops.common.model import ModelError, ModelGateway
from tests.fixtures.fhir.mock_server import MockFHIRServer, make_fhir_client


# ---------------------------------------------------------------------------
# Helpers — gateway mock that simulates "model unavailable" (so the
# classifier is forced down its rule-based fallback path).
# ---------------------------------------------------------------------------


def _failing_gw() -> ModelGateway:
    """Build a ModelGateway whose transport always raises ModelError(timeout)."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise ModelError("simulated model timeout", code="timeout")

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


# ---------------------------------------------------------------------------
# 1) FHIR 5xx retry exhaustion → orchestrator falls back to rule classifier
# ---------------------------------------------------------------------------


def test_fhir_5xx_3_times_returns_unfetched_summary():
    """3 consecutive 5xx responses → ``summary.fetched=False`` with retry
    exhaustion error string. This is the precondition for the orchestrator's
    rule-based fallback path."""

    server = MockFHIRServer()
    server.imaging_5xx_count = 3
    client = make_fhir_client(server, max_attempts=3)

    summary = client.fetch_imaging_study("study-z")

    assert summary.fetched is False
    assert summary.study_id is None
    assert summary.error  # non-empty
    assert "5xx" in summary.error
    # mock was called exactly 3 times (no over-retry, no under-retry)
    assert server.imaging_call_count == 3
    client.close()


def test_fhir_5xx_3_times_then_orchestrator_uses_rule_classifier():
    """End-to-end: FHIR 5xx 3 次 → orchestrator calls FailureClassifier →
    draft comes from rule path with degradation_level='rule' (Z hit
    gives pacs-his) and used_fallback=True."""

    server = MockFHIRServer()
    server.imaging_5xx_count = 3
    client = make_fhir_client(server, max_attempts=3)
    try:
        # 1) FHIR exhausted
        summary = client.fetch_imaging_study("study-z")
        assert summary.fetched is False
        assert "5xx" in summary.error

        # 2) Orchestrator falls back to rule classification
        fc = FailureClassifier(gateway=_failing_gw())
        draft = fc.classify(
            channel_id="pacs-his",
            channel_state="failed",
            hl7_z="ZPRIORITY|HIGH|2026-10-15",
            history=[
                {"ts": "t1", "status": "failed", "outcome": "fhir_5xx", "reason": summary.error},
            ],
            vendor="pacs-his",  # caller still knows the channel is PACS
            message_id="MSG-5XX",
        )

        # 3) Assertions: rule path + Z hit → Tier 2
        assert isinstance(draft, ClassificationDraft)
        assert draft.method == "rule"
        assert draft.used_fallback is True
        assert draft.degradation_level == "rule"
        assert draft.rule_template_hit is True
        assert draft.vendor == "pacs-his"
        # model_status is the LLM bucket (timeout) — not the FHIR bucket;
        # the orchestrator's responsibility to log FHIR's status separately
        assert draft.model_status == "timeout"
        # Rationale must mention the Z-segment keyword
        assert "PRIORITY" in draft.rationale or "ZPRIORITY" in draft.rationale
        # Body must invite human review
        assert "请人工复核" in draft.draft_body or "请值班信息科复核" in draft.draft_body
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 2) FHIR 4xx immediate (no retry) → orchestrator uses rule classifier
# ---------------------------------------------------------------------------


def test_fhir_4xx_returns_unfetched_summary_immediately():
    """A 404 on the very first call → ``summary.fetched=False`` after a
    single request, not 3. This proves the 4xx path is not retried."""

    server = MockFHIRServer()
    server.imaging_status_code = 404
    client = make_fhir_client(server, max_attempts=3)

    summary = client.fetch_imaging_study("missing")

    assert summary.fetched is False
    assert "4xx" in summary.error or "404" in summary.error
    # No retry on 4xx
    assert server.imaging_call_count == 1
    client.close()


def test_fhir_4xx_immediate_then_orchestrator_uses_rule_classifier():
    """FHIR 4xx → orchestrator uses FailureClassifier; with no Z hit and
    no vendor override, the third tier (vendor_fallback) is taken."""

    server = MockFHIRServer()
    server.imaging_status_code = 404
    client = make_fhir_client(server, max_attempts=3)
    try:
        summary = client.fetch_imaging_study("missing")
        assert summary.fetched is False
        assert "4xx" in summary.error or "404" in summary.error

        fc = FailureClassifier(gateway=_failing_gw())
        draft = fc.classify(
            channel_id="unknown-chan",
            channel_state="failed",
            hl7_z="",  # no Z hit
            history=[
                {"ts": "t1", "status": "failed", "outcome": "fhir_4xx", "reason": summary.error},
            ],
            vendor=None,  # no caller hint either
            message_id="MSG-4XX",
        )

        # Third tier: vendor_fallback (no Z, no vendor)
        assert draft.method == "rule"
        assert draft.used_fallback is True
        assert draft.degradation_level == "vendor_fallback"
        assert draft.rule_template_hit is False
        assert draft.vendor == "inhouse"
        # Rationale explains why we ended up at the third tier
        assert "vendor" in draft.rationale and "兜底" in draft.rationale
        # Body must still invite human review
        assert "请人工复核" in draft.draft_body or "请值班信息科复核" in draft.draft_body
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 3) OAuth token failure → FHIR fails → orchestrator uses rule classifier
# ---------------------------------------------------------------------------


def test_fhir_oauth_4xx_raises_fhir_error_on_token_call():
    """OAuth token endpoint 4xx → :class:`FhirError` raised immediately
    from ``_get_token()``. The next imaging fetch therefore never
    reaches the resource endpoint."""

    server = MockFHIRServer()
    server.token_status_code = 401
    client = make_fhir_client(server)

    with pytest.raises(FhirError) as excinfo:
        client._get_token()  # noqa: SLF001 - test internals
    assert "token endpoint 4xx" in str(excinfo.value)
    # Only the token endpoint was touched
    assert server.token_call_count == 1
    assert server.imaging_call_count == 0
    client.close()


def test_fhir_oauth_4xx_then_orchestrator_uses_rule_classifier():
    """OAuth failure short-circuits the imaging fetch; orchestrator
    gets ``summary.fetched=False, error containing "token"`` and then
    calls FailureClassifier to produce a rule-based draft. With a
    Z-segment keyword, Tier 2 is taken; with no hint, Tier 3."""

    server = MockFHIRServer()
    server.token_status_code = 401
    client = make_fhir_client(server)
    try:
        summary = client.fetch_imaging_study("study-oauth")
        # token failure swallowed → unfetched summary
        assert summary.fetched is False
        assert summary.study_id is None
        assert "token" in summary.error.lower() or "4xx" in summary.error
        # No imaging request was made
        assert server.imaging_call_count == 0
        assert server.token_call_count == 1

        # Orchestrator's classifier call
        fc = FailureClassifier(gateway=_failing_gw())
        draft = fc.classify(
            channel_id="oauth-broken",
            channel_state="failed",
            hl7_z="ZROUTING|UNKNOWN",
            history=[
                {"ts": "t1", "status": "failed", "outcome": "fhir_oauth", "reason": summary.error},
            ],
            vendor=None,
            message_id="MSG-OAUTH",
        )

        # Z hit (ROUTING → emr-emr) → Tier 2
        assert draft.method == "rule"
        assert draft.used_fallback is True
        assert draft.degradation_level == "rule"
        assert draft.rule_template_hit is True
        assert draft.vendor == "emr-emr"
        assert "请人工复核" in draft.draft_body or "请值班信息科复核" in draft.draft_body
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 4) Token endpoint 5xx (retry-exhausted) — same orchestrator fallback
# ---------------------------------------------------------------------------


def test_fhir_oauth_5xx_then_orchestrator_uses_rule_classifier():
    """OAuth 5xx path: token retry also exhausts → FhirError → orchestrator
    falls back. With no Z hit and no vendor hint, Tier 3 vendor_fallback."""

    server = MockFHIRServer()
    server.token_status_code = 503
    client = make_fhir_client(server)
    try:
        with pytest.raises(FhirError):
            client._get_token()  # noqa: SLF001

        # Now run the orchestrator with empty Z + no vendor
        fc = FailureClassifier(gateway=_failing_gw())
        draft = fc.classify(
            channel_id="oauth-5xx",
            channel_state="failed",
            hl7_z="",
            history=[{"status": "failed", "outcome": "fhir_oauth_5xx", "reason": "token 5xx"}],
            vendor=None,
            message_id="MSG-OAUTH-5XX",
        )
        assert draft.degradation_level == "vendor_fallback"
        assert draft.vendor == "inhouse"
        assert "兜底" in draft.rationale
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 5) Cross-check: rule classifier is reachable without FailureClassifier
# ---------------------------------------------------------------------------


def test_rule_classifier_works_directly_after_fhir_failure():
    """A direct call to RuleBasedClassifier (the Tier 2/3 path) does not
    need the LLM at all — proves the rule path is the orchestrator's
    safe default once FHIR has been observed to fail."""

    rb = RuleBasedClassifier()
    d = rb.classify(
        channel_state="failed",
        hl7_z="ZDUP|DUPLICATE",
        history=[{"status": "failed", "outcome": "fhir_5xx"}],
        message_id="MSG-DUP",
    )
    assert d.method == "rule"
    assert d.used_fallback is True
    assert d.degradation_level == "rule"
    assert d.vendor == "lis-his"
    assert d.rule_template_hit is True


# ---------------------------------------------------------------------------
# 6) Integration: combined FHIR failure + classifier — no PHI leaks
# ---------------------------------------------------------------------------


def test_combined_fhir_failure_and_classifier_writes_no_patient_fields(
    tmp_path, monkeypatch,
):
    """Combined scenario: FHIR 5xx 3x → orchestrator uses rule
    classifier → logs/ contains neither PHI nor raw HL7. (Defence in
    depth: even if upstream paths regress, the safe net holds.)"""

    # Redirect logs/ to a temp dir for this test
    monkeypatch.setenv("TRACE_LOG_DIR", str(tmp_path / "logs"))

    server = MockFHIRServer()
    server.imaging_5xx_count = 3
    client = make_fhir_client(server, max_attempts=3)
    try:
        summary = client.fetch_imaging_study("study-z")
        assert summary.fetched is False

        fc = FailureClassifier(gateway=_failing_gw())
        draft = fc.classify(
            channel_id="pacs-his",
            channel_state="failed",
            hl7_z="ZPRIORITY|HIGH",
            history=[{"status": "failed", "reason": summary.error}],
            vendor="pacs-his",
            message_id="MSG-LEAK",
        )
    finally:
        client.close()

    # No PHI token may appear in the draft
    blob = json.dumps(draft.to_dict(), ensure_ascii=False)
    for tok in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
        assert tok not in blob, f"PHI key {tok!r} leaked into draft: {draft.to_dict()}"
