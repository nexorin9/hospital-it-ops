"""Tests for :mod:`itops.channel.fhir` — FHIR R4 read-only client.

What this module verifies:

* ``FHIRClient.fetch_imaging_study`` returns a populated
  :class:`ImagingStudySummary` with ``study_id`` / ``status`` when the
  upstream returns a valid ``ImagingStudy`` resource.
* The summary's ``raw`` field never carries ``Patient``-related keys
  (``name`` / ``identifier`` / ``birthDate`` / ``gender`` / ``address``
  / ``telecom`` / ``resourceType=='Patient'``); those are scrubbed even
  if the upstream response includes them.
* A 404 / network error / missing ``FHIR_BASE_URL`` returns
  ``fetched=False`` + ``error`` set, **without** raising — so the
  caller (classifier) can fall back to rule-based classification.
* ``fetch_service_request`` follows the same contract.
* We **never** call a real FHIR endpoint in tests — a
  :class:`tests.fixtures.fhir.mock_server.MockFHIRServer` is injected
  via :class:`httpx.MockTransport`.
* OAuth2 + 5xx retry behaviour is covered in ``tests/test_fhir_oauth.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from itops.channel.fhir import (
    FHIRClient,
    ImagingStudySummary,
    _scrub_patient_fields,
)
from tests.fixtures.fhir.mock_server import MockFHIRServer, make_fhir_client


# ---------------------------------------------------------------------------
# _scrub_patient_fields
# ---------------------------------------------------------------------------


def test_scrub_strips_patient_keys_at_top_level():
    raw = {
        "resourceType": "ImagingStudy",
        "id": "study-1",
        "status": "available",
        "subject": {
            "reference": "Patient/123",
            "display": "Anonymized",
        },
        "identifier": [{"value": "P-12345"}],  # should be removed
    }
    out = _scrub_patient_fields(raw)

    assert out["resourceType"] == "ImagingStudy"
    assert out["id"] == "study-1"
    assert out["status"] == "available"
    # subject is preserved (it's a reference, not raw PII)
    assert out["subject"] == {"reference": "Patient/123", "display": "Anonymized"}
    # identifier scrubbed
    assert "identifier" not in out


def test_scrub_drops_entire_patient_resource():
    raw = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [
            {"resource": {"resourceType": "ImagingStudy", "id": "s-1"}},
            {
                "resource": {
                    "resourceType": "Patient",
                    "name": [{"text": "张三"}],
                    "identifier": [{"value": "ID-9999"}],
                    "gender": "male",
                    "birthDate": "1970-01-01",
                    "address": [{"text": "某省某市"}],
                    "telecom": [{"system": "phone", "value": "13800000000"}],
                }
            },
        ],
    }
    out = _scrub_patient_fields(raw)
    # Patient entry is dropped entirely
    assert len(out["entry"]) == 1
    assert out["entry"][0]["resource"]["resourceType"] == "ImagingStudy"
    # The dropped subtree did not leak
    blob = json.dumps(out, ensure_ascii=False)
    for k in ("name", "identifier", "gender", "birthDate", "address", "telecom"):
        assert k not in blob


def test_scrub_preserves_non_patient_lists():
    raw = {
        "resourceType": "ImagingStudy",
        "series": [
            {"uid": "1.2.3", "modality": "CT"},
            {"uid": "1.2.4", "modality": "MR"},
        ],
    }
    out = _scrub_patient_fields(raw)
    assert out["series"] == raw["series"]


# ---------------------------------------------------------------------------
# Helpers — MockFHIRServer-based fixtures
# ---------------------------------------------------------------------------


def _make_imaging_payload(*, study_id: str = "study-abc",
                          status: str = "available") -> dict[str, Any]:
    return {
        "resourceType": "ImagingStudy",
        "id": study_id,
        "status": status,
        "subject": {"reference": "Patient/redacted"},
        "identifier": [{"value": "P-12345"}],  # should be scrubbed
    }


def _make_sr_payload(*, sr_id: str = "sr-xyz",
                     status: str = "active") -> dict[str, Any]:
    return {
        "resourceType": "ServiceRequest",
        "id": sr_id,
        "status": status,
        "intent": "order",
        "subject": {"reference": "Patient/redacted"},
    }


# ---------------------------------------------------------------------------
# fetch_imaging_study
# ---------------------------------------------------------------------------


def test_fetch_imaging_study_returns_summary_without_patient_fields():
    server = MockFHIRServer()
    client = make_fhir_client(server)

    summary = client.fetch_imaging_study("study-abc")

    assert isinstance(summary, ImagingStudySummary)
    assert summary.fetched is True
    assert summary.study_id == "study-abc"
    assert summary.status == "available"
    assert summary.error == ""

    # raw is scrubbed
    raw = dict(summary.raw)
    for k in ("name", "identifier", "birthDate", "gender", "address", "telecom"):
        assert k not in raw
    # resourceType stays (so the reader knows what kind of resource it was)
    assert raw.get("resourceType") == "ImagingStudy"
    client.close()


def test_fetch_imaging_study_returns_unfetched_on_5xx():
    """5xx 连续 3 次后 → summary.fetched=False, error 含 '5xx'。"""
    server = MockFHIRServer()
    server.imaging_5xx_count = 3
    client = make_fhir_client(server, max_attempts=3)

    summary = client.fetch_imaging_study("study-zzz")

    assert summary.fetched is False
    assert summary.study_id is None
    assert summary.error  # non-empty
    assert "5xx" in summary.error
    client.close()


def test_fetch_imaging_study_returns_unfetched_on_404():
    server = MockFHIRServer()
    server.imaging_status_code = 404
    client = make_fhir_client(server)

    summary = client.fetch_imaging_study("missing")
    assert summary.fetched is False
    assert "4xx" in summary.error or "404" in summary.error
    client.close()


def test_fetch_imaging_study_rejects_empty_message_id():
    client = FHIRClient(base_url="http://mock.example/r4")
    summary = client.fetch_imaging_study("")
    assert summary.fetched is False
    assert "empty" in summary.error


def test_fetch_imaging_study_without_base_url_returns_error(monkeypatch):
    monkeypatch.delenv("FHIR_BASE_URL", raising=False)
    monkeypatch.delenv("FHIR_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("FHIR_CLIENT_ID", raising=False)
    monkeypatch.delenv("FHIR_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("FHIR_AUTH_URL", raising=False)
    client = FHIRClient()  # no transport, no base_url, no creds
    summary = client.fetch_imaging_study("study-1")
    assert summary.fetched is False
    assert summary.error != ""


# ---------------------------------------------------------------------------
# fetch_service_request
# ---------------------------------------------------------------------------


def test_fetch_service_request_returns_summary():
    server = MockFHIRServer()
    client = make_fhir_client(server)

    summary = client.fetch_service_request("sr-xyz")
    assert summary.fetched is True
    assert summary.study_id == "sr-xyz"
    assert summary.status == "active"
    client.close()


def test_fetch_service_request_rejects_empty_id():
    client = FHIRClient(base_url="http://mock.example/r4")
    summary = client.fetch_service_request("")
    assert summary.fetched is False


# ---------------------------------------------------------------------------
# Privacy invariant — no Patient field ever reaches the caller
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "leak_payload",
    [
        {"name": "李四"},
        {"identifier": "ID-LEAK"},
        {"gender": "female"},
        {"birthDate": "1980-12-31"},
        {"address": "某地"},
        {"telecom": "13800000000"},
    ],
)
def test_scrub_strips_patient_keys_from_raw_payload(leak_payload):
    """``_scrub_patient_fields`` 直接验证：把 PHI 字段塞进原始 raw 后必须被剔除。

    这里测试的是 scrubber 本身，而不是 fhirclient 集成路径 — 后者会
    因为 fhirclient 对 FHIRReference 字段的严格校验而抛错。scrubber
    的职责是"任何含 PHI 字段的 dict"都必须清洗。
    """

    raw = {
        "resourceType": "ImagingStudy",
        "id": "leak-test",
        "status": "available",
        "subject": {
            "reference": "Patient/x",
            "display": "Anonymized",
            **leak_payload,
        },
    }
    out = _scrub_patient_fields(raw)
    blob = json.dumps(out, ensure_ascii=False)
    for k in leak_payload.keys():
        assert k not in blob, f"PHI key {k!r} leaked into scrubbed payload: {out}"


def test_fetch_imaging_study_subject_reference_scrubs_identifier_in_known_field():
    """Integration: subject.reference 里的 ``Patient/redacted`` 保留；``identifier`` 列表里
    的 ``P-12345`` 被 scrubber 剔除。"""

    server = MockFHIRServer()
    client = make_fhir_client(server)
    summary = client.fetch_imaging_study("study-abc")
    raw_blob = json.dumps(summary.raw, ensure_ascii=False)
    # identifier list is dropped by scrubber
    assert "P-12345" not in raw_blob
    # resourceType preserved
    assert summary.raw.get("resourceType") == "ImagingStudy"
    client.close()
