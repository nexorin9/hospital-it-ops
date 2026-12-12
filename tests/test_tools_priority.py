"""Tests for PriorityScorer (Task 4, Task 17).

The priority tool's contract: the label NEVER comes from the LLM.
The LLM is only allowed to enrich the rationale. These tests guard
that contract explicitly. Task 17 additionally verifies that the
rationale is persisted to ``model_calls`` and that the human override
path writes both ``state_log`` and ``model_calls`` rows.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlmodel import Session, select

from itops.common.db import ModelCall, StateLog, Ticket, get_engine, init_db
from itops.common.model import ModelError
from itops.ticket.cli import main as cli_main
from itops.ticket.ingest import normalize_intake
from itops.ticket.store import TicketRepository
from itops.ticket.tools.base import ToolMetadata
from itops.ticket.tools.priority import PriorityScorer


class _FakeGateway:
    def __init__(self, responses=None, *, raise_with: Exception | None = None,
                 api_key: str = "sk-fake") -> None:
        self.responses = list(responses or [])
        self.raise_with = raise_with
        self.calls: list[dict] = []
        self.api_key = api_key
        self.model = "fake-model"

    def chat(self, messages, *, response_format=None, tools=None,
             temperature=None, intent=None, ref_id=None):
        self.calls.append({"messages": list(messages),
                           "response_format": response_format,
                           "intent": intent})
        if self.raise_with is not None:
            raise self.raise_with
        return self.responses.pop(0)


def _intake(body: str):
    return normalize_intake(raw=body, source="cli")


def test_priority_name_and_requires_llm():
    t = PriorityScorer()
    assert t.name == "priority"
    assert t.requires_llm is True


def test_priority_no_gateway_returns_rule_only():
    """When MODEL_API_KEY is missing, the tool must return source=rule_only."""

    t = PriorityScorer(gateway=_FakeGateway(api_key=""))
    # We monkey-patch is_enabled-style check via api_key; bypass via direct call.
    # The internal _gateway_reachable() returns False on empty api_key.
    result, meta = t.run(_intake("HIS 价表异常，请协助处理"))
    assert result["source"] == "rule_only"
    assert meta.degraded is True
    assert "priority.rule_based" in meta.fallback_chain


def test_priority_label_never_overridden_by_llm():
    """Even if the LLM returns P0 in the rationale, the label stays P3."""

    payload = {
        "content": json.dumps({"rationale": "立刻处理！！！"}),
        "raw": {},
        "json": {"rationale": "立刻处理！！！", "priority": "P0"},
    }
    t = PriorityScorer(gateway=_FakeGateway(responses=[payload]))
    result, meta = t.run(_intake("想换一下打印机色带"))
    # Rule says this is P3 (low priority, no P0/P1 keywords).
    # The tool must never let the LLM override the label.
    assert result["priority"] == "P3"
    assert result["source"] == "rule_plus_llm"
    assert result["rule_priority"] == "P3"
    # Rationale was clamped to <= 60 chars and may have a trailing ellipsis.
    assert len(result["rationale"]) <= 61


def test_priority_rationale_extracted_from_model():
    payload = {
        "content": json.dumps({"rationale": "急诊叫号屏宕机"}),
        "raw": {},
        "json": {"rationale": "急诊叫号屏宕机"},
    }
    t = PriorityScorer(gateway=_FakeGateway(responses=[payload]))
    result, _meta = t.run(_intake("急诊叫号屏宕机，门诊无法接诊"))
    assert result["rationale"] == "急诊叫号屏宕机"


def test_priority_long_rationale_clamped():
    long_text = "x" * 200
    payload = {
        "content": json.dumps({"rationale": long_text}),
        "raw": {},
        "json": {"rationale": long_text},
    }
    t = PriorityScorer(gateway=_FakeGateway(responses=[payload]))
    result, _meta = t.run(_intake("任何正文"))
    assert result["rationale"].endswith("…")
    assert len(result["rationale"]) == 61  # 60 chars + ellipsis


def test_priority_model_error_falls_back():
    t = PriorityScorer(
        gateway=_FakeGateway(raise_with=ModelError("timeout", code="timeout"))
    )
    result, meta = t.run(_intake("LIS 标本条码打印失败"))
    assert result["source"] == "rule_only"
    assert meta.status == "ok"
    assert meta.degraded is True
    assert "priority.model" in meta.fallback_chain


def test_priority_malformed_json_falls_back():
    payload = {"content": "{}", "raw": {}, "json": {}}
    t = PriorityScorer(gateway=_FakeGateway(responses=[payload]))
    result, _meta = t.run(_intake("服务器磁盘告警"))
    assert result["source"] == "rule_only"
    assert result["rationale"] == ""


def test_priority_rejects_non_intake():
    t = PriorityScorer(gateway=_FakeGateway())
    with pytest.raises(TypeError):
        t.run("not an intake")


# ---------------------------------------------------------------------------
# Task 17 — PriorityScorer rationale persistence + human override feedback
# ---------------------------------------------------------------------------


def test_priority_writes_rationale_to_model_calls():
    """When a repo is supplied and the LLM is reachable, the rationale
    (and the LLM response) are persisted to ``model_calls`` so the
    operator dashboard and weekly audit can show "为什么是 P1"."""

    init_db()
    repo = TicketRepository()
    payload = {
        "content": json.dumps({"rationale": "急诊叫号屏宕机"}),
        "raw": {},
        "json": {"rationale": "急诊叫号屏宕机"},
    }
    t = PriorityScorer(gateway=_FakeGateway(responses=[payload]), repo=repo)
    intake = _intake("急诊叫号屏宕机，门诊无法接诊")
    result, _meta = t.run(intake)

    # The output dict now carries confidence and the rationale.
    assert result["source"] == "rule_plus_llm"
    assert result["rationale"] == "急诊叫号屏宕机"
    assert "confidence" in result
    assert 0.0 <= result["confidence"] <= 1.0

    # Exactly one model_calls row landed for the priority intent, and
    # it carries the rationale verbatim.
    eng = get_engine()
    with Session(eng) as session:
        rows = list(session.exec(
            select(ModelCall).where(ModelCall.intent == "ticket.priority")
        ).all())
    assert len(rows) == 1
    assert rows[0].rationale == "急诊叫号屏宕机"
    assert rows[0].ref_id == intake.intake_uuid
    assert rows[0].status == "ok"


def test_update_priority_writes_audit_and_state_log():
    """``TicketRepository.update_priority`` writes one ``state_log`` row
    and one ``model_calls`` row (intent='ticket.priority.override') so
    the operator override is auditable from the same dashboards as the
    automatic transitions and LLM calls."""

    init_db()
    repo = TicketRepository()
    intake = _intake("LIS 服务器磁盘告警")
    ticket = repo.create(intake, status="classified")
    # Give the ticket a starting priority so the override actually
    # changes something.
    classified = repo.update_classification(
        ticket.id, vendor="lis", module="queue", priority="P3"
    )

    assert classified.priority == "P3"

    updated = repo.update_priority(
        ticket.id,
        "P0",
        actor="zhangyy",
        reason="临床反馈：LIS 已停摆，急诊检验无法出报告",
    )
    assert updated.priority == "P0"
    assert updated.id == ticket.id

    eng = get_engine()
    with Session(eng) as session:
        sl_rows = list(session.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == ticket.id,
            ).order_by(StateLog.id)
        ).all())
        mc_rows = list(session.exec(
            select(ModelCall).where(
                ModelCall.intent == "ticket.priority.override"
            )
        ).all())

    # One new state_log row reflecting the override.
    assert len(sl_rows) == 1
    assert sl_rows[0].from_state == "P3"
    assert sl_rows[0].to_state == "P0"
    assert sl_rows[0].actor == "zhangyy"
    assert "LIS 已停摆" in sl_rows[0].reason

    # One new model_calls audit row carrying the same reason as
    # rationale. This piggybacks on the LLM audit table so the
    # dashboard's existing model_calls query surfaces the override.
    assert len(mc_rows) == 1
    assert mc_rows[0].ref_id == str(ticket.id)
    assert mc_rows[0].rationale == "临床反馈：LIS 已停摆，急诊检验无法出报告"
    assert mc_rows[0].status == "ok"


def test_cli_priority_override_subcommand():
    """``itops ticket priority override <id> --new P1 --reason …`` writes
    the audit rows and returns 0; missing ticket returns 50 (DATABASE)."""

    init_db()
    repo = TicketRepository()
    intake = _intake("PACS 影像调阅慢")
    ticket = repo.create(intake, status="classified")
    repo.update_classification(
        ticket.id, vendor="pacs", module="viewer", priority="P3"
    )

    rc = cli_main([
        "priority", "override", str(ticket.id),
        "--new", "P1",
        "--reason", "门诊反馈调阅慢影响读片",
        "--actor", "wangyl",
    ])
    assert rc == 0

    # Verify DB state.
    eng = get_engine()
    with Session(eng) as session:
        row = session.get(Ticket, ticket.id)
        assert row is not None
        assert row.priority == "P1"
        sl = list(session.exec(
            select(StateLog).where(
                StateLog.entity_type == "ticket",
                StateLog.entity_id == ticket.id,
            )
        ).all())
        mc = list(session.exec(
            select(ModelCall).where(
                ModelCall.intent == "ticket.priority.override"
            )
        ).all())
    assert len(sl) == 1 and sl[0].to_state == "P1"
    assert sl[0].actor == "wangyl"
    assert len(mc) == 1 and mc[0].ref_id == str(ticket.id)
    assert "门诊反馈" in mc[0].rationale

    # Missing ticket should return the DATABASE exit code (50).
    rc2 = cli_main([
        "priority", "override", "99999",
        "--new", "P1", "--reason", "no such ticket",
    ])
    assert rc2 == 50
