"""Tests for the strict NLU schema gate (Task 15).

The Pydantic layer (:class:`itops.ticket.tools.schemas.NluOutput`) is the
*only* trusted source of vendor / module / priority values coming out of
the LLM. The :class:`NluClassifier` tool funnels every model response
through ``NluOutput.from_payload``; a failure raises
:class:`SchemaValidationError`, which the CLI ingest path translates
into draft mode (ticket stays at ``intake``) and an audit row in
``model_calls`` with ``status='schema_failed'``.

These tests live in their own file so the strict-gate contract is
explicitly versioned, separate from the legacy "NluClassifier unit"
file (``test_tools_nlu.py``) which still covers the happy path and
gateway-error fallback.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlmodel import Session, select

from itops.common.db import ModelCall, get_engine, init_db
from itops.ticket.cli import build_parser, cmd_ingest
from itops.ticket.ingest import normalize_intake
from itops.ticket.tools.nlu import NluClassifier
from itops.ticket.tools.schemas import (
    MODULE_VALUES,
    PRIORITY_VALUES,
    VENDOR_VALUES,
    NluOutput,
    SchemaValidationError,
)


# ---------------------------------------------------------------------------
# Stub gateway + repo: deterministic, in-memory, no httpx
# ---------------------------------------------------------------------------


class _FakeGateway:
    """A minimal stand-in for ``ModelGateway`` returning canned payloads."""

    def __init__(self, response: dict | None = None) -> None:
        self.response = response
        self.api_key = "sk-fake"
        self.model = "fake-model"
        self.base_url = "http://fake"
        self.calls: list[dict] = []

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
        if self.response is None:
            raise RuntimeError("FakeGateway: no response set")
        return self.response


class _StubRepo:
    """In-memory stand-in for :class:`TicketRepository.record_model_call`.

    Records every (intent, ref_id, status) tuple so tests can assert
    that the audit row was written with the correct shape *without*
    having to spin up SQLite. Real CLI tests use the real repo (which
    writes to the isolated ``state.sqlite`` via conftest).
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def record_model_call(
        self,
        *,
        intent: str,
        ref_id: str | None,
        prompt_hash: str,
        response: str = "",
        rationale: str = "",
        latency_ms: int = 0,
        status: str = "ok",
        cost_tokens: int = 0,
    ) -> int:
        self.calls.append(
            {
                "intent": intent,
                "ref_id": ref_id,
                "prompt_hash": prompt_hash,
                "response": response,
                "rationale": rationale,
                "latency_ms": latency_ms,
                "status": status,
                "cost_tokens": cost_tokens,
            }
        )
        return len(self.calls)


def _make_intake(body: str = "HIS 价表异常请协助处理"):
    return normalize_intake(raw=body, source="cli")


# ---------------------------------------------------------------------------
# Pydantic layer: NluOutput + SchemaValidationError
# ---------------------------------------------------------------------------


def test_nlu_output_accepts_canonical_payload():
    out = NluOutput.from_payload(
        {
            "vendor": "his-vendor-a",
            "module": "ipd",
            "priority": "P1",
            "rationale": "价表异常，影响住院结算",
        }
    )
    assert out.vendor == "his-vendor-a"
    assert out.module == "ipd"
    assert out.priority == "P1"
    assert out.rationale == "价表异常，影响住院结算"


def test_nlu_output_accepts_empty_rationale():
    out = NluOutput.from_payload(
        {"vendor": "unknown", "module": "other", "priority": "P3", "rationale": ""}
    )
    assert out.rationale == ""


def test_nlu_output_rejects_non_dict_payload():
    with pytest.raises(SchemaValidationError) as ei:
        NluOutput.from_payload("not-a-dict")
    assert "dict" in str(ei.value)
    assert ei.value.payload == "not-a-dict"


def test_nlu_output_rejects_missing_field():
    """A required field (e.g. ``vendor``) absent must raise."""

    with pytest.raises(SchemaValidationError) as ei:
        # ``vendor`` is the only required field that has no default.
        NluOutput.from_payload(
            {"module": "ipd", "priority": "P1", "rationale": "x"}
        )
    assert ei.value.payload is not None
    # The cause is the original pydantic ValidationError.
    assert ei.value.cause is not None
    # to_dict() surfaces the pydantic errors for audit log consumers.
    audit = ei.value.to_dict()
    assert "pydantic_errors" in audit
    assert any("vendor" in e.get("loc", ()) for e in audit["pydantic_errors"])


def test_nlu_output_rejects_rogue_vendor():
    with pytest.raises(SchemaValidationError) as ei:
        NluOutput.from_payload(
            {
                "vendor": "rogue-vendor",
                "module": "ipd",
                "priority": "P1",
                "rationale": "x",
            }
        )
    msg = str(ei.value)
    assert "vendor" in msg
    assert "rogue-vendor" in msg


def test_nlu_output_rejects_rogue_module():
    with pytest.raises(SchemaValidationError) as ei:
        NluOutput.from_payload(
            {
                "vendor": "his-vendor-a",
                "module": "rogue-module",
                "priority": "P1",
                "rationale": "x",
            }
        )
    assert "module" in str(ei.value)
    assert "rogue-module" in str(ei.value)


def test_nlu_output_rejects_out_of_range_priority():
    with pytest.raises(SchemaValidationError) as ei:
        NluOutput.from_payload(
            {
                "vendor": "his-vendor-a",
                "module": "ipd",
                "priority": "P9",
                "rationale": "x",
            }
        )
    assert "priority" in str(ei.value)
    assert "P9" in str(ei.value)


def test_nlu_output_rejects_extra_field():
    """``extra='forbid'`` ensures a model that adds a new key is rejected."""

    with pytest.raises(SchemaValidationError) as ei:
        NluOutput.from_payload(
            {
                "vendor": "his-vendor-a",
                "module": "ipd",
                "priority": "P1",
                "rationale": "x",
                "category": "ambiguous",  # not in the schema
            }
        )
    assert ei.value.cause is not None
    assert "category" in str(ei.value) or "extra" in str(ei.value).lower()


def test_nlu_output_enum_tuples_match_schema():
    """Sanity: the public enum tuples cover the same values the model accepts."""

    payload = {
        "vendor": VENDOR_VALUES[0],
        "module": MODULE_VALUES[0],
        "priority": PRIORITY_VALUES[0],
        "rationale": "x",
    }
    out = NluOutput.from_payload(payload)
    assert out.vendor in VENDOR_VALUES
    assert out.module in MODULE_VALUES
    assert out.priority in PRIORITY_VALUES


# ---------------------------------------------------------------------------
# NluClassifier: schema-failure path writes a model_calls row
# ---------------------------------------------------------------------------


def test_nlu_classifier_records_schema_failure_on_non_dict():
    """A non-dict payload must raise AND persist an audit row."""

    gw = _FakeGateway(
        response={"content": "not json", "raw": {}, "json": "not-a-dict"}
    )
    repo = _StubRepo()
    t = NluClassifier(gateway=gw, repo=repo)
    with pytest.raises(SchemaValidationError):
        t.run(_make_intake())
    assert len(repo.calls) == 1
    audit = repo.calls[0]
    assert audit["intent"] == "ticket.nlu"
    assert audit["status"] == "schema_failed"
    assert audit["ref_id"]  # the intake_uuid
    assert "not-a-dict" in audit["response"]


def test_nlu_classifier_records_schema_failure_on_rogue_enum():
    gw = _FakeGateway(
        response={
            "content": "{}",
            "raw": {},
            "json": {"vendor": "rogue", "module": "ipd", "priority": "P9", "rationale": "x"},
        }
    )
    repo = _StubRepo()
    t = NluClassifier(gateway=gw, repo=repo)
    with pytest.raises(SchemaValidationError):
        t.run(_make_intake())
    assert len(repo.calls) == 1
    audit = repo.calls[0]
    assert audit["status"] == "schema_failed"
    assert "rogue" in audit["response"]


def test_nlu_classifier_no_repo_does_not_crash_on_schema_failure():
    """When no repo is wired, the audit row is best-effort skipped."""

    gw = _FakeGateway(
        response={"content": "{}", "raw": {}, "json": "not-a-dict"}
    )
    t = NluClassifier(gateway=gw, repo=None)
    with pytest.raises(SchemaValidationError):
        t.run(_make_intake())


def test_nlu_classifier_happy_path_does_not_audit_to_model_calls():
    """A valid NLU response produces a ticket; no schema_failed row is written.

    (A successful LLM call is not audited by NluClassifier itself; that
    is the gateway's job. We only assert the negative — that no
    schema_failed row appears.)
    """

    gw = _FakeGateway(
        response={
            "content": json.dumps(
                {"vendor": "his-vendor-a", "module": "ipd",
                 "priority": "P1", "rationale": "ok"}
            ),
            "raw": {},
            "json": {"vendor": "his-vendor-a", "module": "ipd",
                     "priority": "P1", "rationale": "ok"},
        }
    )
    repo = _StubRepo()
    t = NluClassifier(gateway=gw, repo=repo)
    result, meta = t.run(_make_intake())
    assert meta.status == "ok"
    assert result["source_text"] == "model"
    assert repo.calls == []  # no audit row for a successful LLM call


# ---------------------------------------------------------------------------
# CLI ingest: schema-failed NLU keeps the ticket at intake
# ---------------------------------------------------------------------------


def test_cmd_ingest_keeps_intake_when_nlu_schema_fails(monkeypatch, tmp_path, capsys):
    """End-to-end: a bad LLM response must NOT transition to ``classified``.

    We replace the ModelGateway with a fake that returns a non-dict
    payload. The NLU tool raises SchemaValidationError; cmd_ingest
    catches it, prints the draft-mode warning, and leaves the ticket
    at ``intake``. A ``model_calls`` row is written with
    ``status='schema_failed'``.
    """

    init_db()
    # Force the LLM path so the NLU tool actually runs.
    monkeypatch.setenv("MODEL_API_KEY", "sk-test-fake")
    monkeypatch.setenv("ITOOLS_DRAFT_MODE", "0")

    # Replace ModelGateway construction with a deterministic fake that
    # returns a non-dict payload.
    from itops.common import model as model_mod

    class _PatchedGateway(_FakeGateway):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(
                response={"content": "not json", "raw": {}, "json": "not-a-dict"}
            )

    monkeypatch.setattr(model_mod, "ModelGateway", _PatchedGateway)

    args = build_parser().parse_args(
        ["ingest", "HIS 价表异常请协助处理，联系张工 ext-1234"]
    )
    rc = cmd_ingest(args)
    assert rc == 0
    captured = capsys.readouterr()
    assert "已落草稿" in captured.out
    assert "草稿模式" in captured.out  # the second warning after the create

    # Ticket must still be at status=intake — no intake→classified
    # transition fired.
    eng = get_engine()
    with Session(eng) as s:
        rows = s.exec(select(__import__("itops.common.db", fromlist=["Ticket"]).Ticket)).all()
    assert len(rows) == 1
    assert rows[0].status == "intake"
    # The rule-based classification was still stamped (vendor/module/priority).
    assert rows[0].vendor is not None
    assert rows[0].module is not None
    assert rows[0].priority is not None

    # An audit row exists in model_calls with status=schema_failed.
    with Session(eng) as s:
        audits = s.exec(select(ModelCall)).all()
    assert len(audits) == 1
    assert audits[0].status == "schema_failed"
    assert audits[0].intent == "ticket.nlu"
    assert audits[0].ref_id == rows[0].intake_uuid
