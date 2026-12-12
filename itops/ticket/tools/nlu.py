"""NLU classifier — the LLM-backed classification tool.

This is the *only* tool that is allowed to call an LLM for vendor /
module / priority inference. The model is asked to return a strict JSON
object via ``response_format={"type": "json_object"}``; the response is
then run through :class:`itops.ticket.tools.schemas.NluOutput` for
*strict* Pydantic validation.

Two failure modes are **not** the same and must not collapse together:

* **Gateway error** (timeout, http_4xx, http_5xx, transport) — the
  model never produced a usable payload. Degrade to the rule-based
  classifier (``status="fallback"``); the caller still gets a
  classification.
* **Schema error** (the model returned JSON, but it doesn't match
  ``NluOutput`` — missing field, rogue enum value, etc.) — the model
  produced *something* but it is **not trustworthy**. Per ``spec.md`` §6
  we go into **draft mode**: the tool raises
  :class:`SchemaValidationError`, an audit row is written to
  ``model_calls`` with ``status=schema_failed``, and the caller (the
  ingest CLI) keeps the ticket at ``intake`` and skips the
  ``intake → classified`` transition.

Why a strict gate? A model that says ``"priority": "P9"`` or
``"vendor": "rogue"`` is **worse** than the rule-based classifier: it
silently misroutes the ticket. Silent normalization was a bug, not a
feature. We now surface the failure to the audit log and let a human
(or the rule-based classifier) carry the row forward.

Inputs
------
The tool accepts an :class:`itops.ticket.ingest.Intake`. The body is
truncated to 2000 chars before being sent to the model (to keep the
prompt small and the hash stable).

Outputs
-------
``run()`` returns ``({"vendor", "module", "priority", "rationale",
"raw_text_head", "source_text"}, metadata)``. The "source_text" key
records whether the result came from the model ("model") or the rule-
based fallback ("rule_based").

A ``SchemaValidationError`` propagates *out* of ``run()`` so the CLI can
recognize it (it's a different signal from gateway errors). The
exception's ``payload`` field carries the offending model output for
the audit log.
"""

from __future__ import annotations

import json
from typing import Any

from itops.ticket.ingest import Intake
from itops.ticket.rules import RuleBasedClassifier
from itops.ticket.tools.base import BaseTool, ToolMetadata
from itops.ticket.tools.schemas import NluOutput, SchemaValidationError

# Max raw_text length we forward to the model. Truncation is preserved
# in the audit extras so the trace explains what the model actually saw.
_MAX_BODY_CHARS = 2000

# intent string written to model_calls.intent for NLU rows
_MODEL_CALL_INTENT = "ticket.nlu"


class NluClassifier(BaseTool):
    """Classify an intake via an LLM (OpenAI-compatible gateway)."""

    name = "nlu"
    requires_llm = True

    def __init__(
        self,
        *,
        gateway: Any | None = None,
        repo: Any | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(gateway=gateway, **kwargs)
        # Lazy import — keep this module importable without a model
        # installed at all (the gateway handles its own dep).
        from itops.common.model import ModelGateway

        self.gateway = gateway or ModelGateway()
        # ``repo`` is an optional TicketRepository (or anything that
        # exposes ``record_model_call``). When present, schema_failed
        # rows are persisted to ``model_calls`` from inside the tool.
        # Tests pass a stub repo; production wires the real one.
        self.repo = repo

    # ----------------------------------------------------------- public API

    def is_enabled(self, env=None) -> bool:
        # Enabled only when the gateway has a real-looking API key. The
        # default gateway always returns True for ``is_enabled`` because
        # tests may inject a custom gateway; the env check here is the
        # heuristic for "should the CLI prefer the LLM path at all".
        import os

        api_key = os.environ.get("MODEL_API_KEY") or ""
        return bool(api_key and api_key != "sk-no-key")

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:  # noqa: A002
        if not isinstance(input, Intake):
            raise TypeError(f"NluClassifier expects Intake, got {type(input).__name__}")

        tool_call_id, start = self._start(intent="ticket.nlu")

        body = (input.raw_text or "")[:_MAX_BODY_CHARS]
        messages = self._build_messages(input, body)
        prompt_hash = self.hash_prompt(messages)

        try:
            payload = self.gateway.chat(
                messages,
                response_format={"type": "json_object"},
                temperature=0.0,
                intent="ticket.nlu",
                ref_id=input.intake_uuid,
            )
        except Exception as exc:  # noqa: BLE001 - degrade never raise from a tool
            return self._fallback(input, tool_call_id, start, prompt_hash, exc)

        parsed = payload.get("json")
        raw_content = payload.get("content", "")

        # ---- strict schema gate ------------------------------------------
        # A non-dict payload or one that fails NluOutput validation is
        # *not* a fallback condition: it is a *schema_failed* condition.
        # We log it to model_calls and re-raise so the CLI can keep the
        # ticket at ``intake`` (draft mode per spec §6).
        try:
            strict = NluOutput.from_payload(parsed)
        except SchemaValidationError as exc:
            self._record_schema_failure(
                intake_uuid=input.intake_uuid,
                prompt_hash=prompt_hash,
                raw_content=raw_content,
                payload=parsed,
                exc=exc,
                latency_ms=self._elapsed_ms(start),
            )
            raise

        return (
            {
                "vendor": strict.vendor,
                "module": strict.module,
                "priority": strict.priority,
                "rationale": strict.rationale,
                "raw_text_head": body[:120],
                "source_text": "model",
            },
            self._finish(
                tool_call_id, start,
                status="ok", degraded=False,
                model_name=self._model_name(),
                prompt_hash=prompt_hash,
                fallback_chain=["nlu.model"],
                intent="ticket.nlu",
                extras={"truncated": len(input.raw_text or "") > _MAX_BODY_CHARS},
            ),
        )

    # ----------------------------------------------------------- internals

    @staticmethod
    def _build_messages(intake: Intake, body: str) -> list[dict[str, str]]:
        system = (
            "你是医院信息科 IT 运维工单分诊助手。"
            "你必须只输出严格 JSON，键固定为 "
            "vendor / module / priority / rationale。"
            "vendor ∈ {his-vendor-a, his-vendor-b, emr-vendor-a, "
            "pacs-vendor-a, lis-vendor-a, insurance-platform, unknown}；"
            "module ∈ {tech, opd, ipd, channel, insurance, other}；"
            "priority ∈ {P0, P1, P2, P3}；"
            "rationale 一句话中文说明依据。"
        )
        user = (
            f"工单来源={intake.source}；"
            f"subject={intake.subject}；"
            f"body={body}"
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    def _record_schema_failure(
        self,
        *,
        intake_uuid: str,
        prompt_hash: str,
        raw_content: str,
        payload: Any,
        exc: SchemaValidationError,
        latency_ms: int,
    ) -> None:
        """Persist a ``model_calls`` row with ``status=schema_failed``.

        Best-effort: any error inside the audit write is swallowed so it
        never masks the original ``SchemaValidationError`` (which is what
        the caller actually needs to act on). The repo is optional so
        unit tests that don't need persistence can pass ``repo=None``.
        """

        if self.repo is None:
            return
        rationale = (str(exc) or "")[:512]
        # Cap the raw payload to keep the audit row bounded.
        try:
            response_text = json.dumps(payload, ensure_ascii=False, default=str)[:2000]
        except (TypeError, ValueError):
            response_text = repr(payload)[:2000]
        # Append the raw ``content`` string (the model's literal text)
        # only if it is small enough to be useful and not redundant with
        # the parsed payload; cap total length to keep DB row sane.
        if raw_content and len(raw_content) <= 2000:
            response_text = f"{response_text}\n---raw---\n{raw_content}"[:2000]
        try:
            self.repo.record_model_call(
                intent=_MODEL_CALL_INTENT,
                ref_id=intake_uuid,
                prompt_hash=prompt_hash or "",
                response=response_text,
                rationale=rationale,
                latency_ms=latency_ms,
                status="schema_failed",
            )
        except Exception:  # pragma: no cover - audit must not mask schema error
            return

    def _fallback(
        self,
        intake: Intake,
        tool_call_id: str,
        start: float,
        prompt_hash: str,
        exc: Exception,
    ) -> tuple[dict[str, Any], ToolMetadata]:
        """Run the rule-based classifier and stamp status=fallback.

        This path is for *gateway* errors (timeout / http_4xx / http_5xx
        / transport). Schema failures do not flow through here; they
        raise :class:`SchemaValidationError` instead.
        """

        rule = RuleBasedClassifier().classify(intake)
        return (
            {
                "vendor": rule.vendor,
                "module": rule.module,
                "priority": rule.priority,
                "rationale": "",
                "raw_text_head": (intake.raw_text or "")[:120],
                "source_text": "rule_based",
            },
            self._finish(
                tool_call_id, start,
                status="fallback", degraded=True,
                model_name=self._model_name(),
                prompt_hash=prompt_hash,
                fallback_chain=["nlu.model", "nlu.rule_based"],
                intent="ticket.nlu",
                extras={"error": f"{type(exc).__name__}: {exc}"},
            ),
        )

    def _model_name(self) -> str:
        try:
            return str(self.gateway.model)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _elapsed_ms(start: float) -> int:
        import time

        return int((time.time() - start) * 1000)


__all__ = ["NluClassifier"]
