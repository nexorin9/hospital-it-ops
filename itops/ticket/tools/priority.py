"""Priority scorer — rule pre-pass + LLM rationale.

The rule pre-pass (always-on) produces a deterministic P0–P3 label from
the body. The LLM pass (when reachable) is asked *only* for a one-sentence
Chinese rationale — it may *not* change the label, because a stray
"立刻处理" is too easy for the model to over-classify as P0 and we don't
want silent over-paging on a draft.

The output is ``{"priority": "P0"|"P1"|"P2"|"P3", "rationale": str,
"confidence": float, "source": "rule_only"|"rule_plus_llm",
"rule_priority": str}``. ``confidence`` is in [0.0, 1.0] — 1.0 when the
rule pre-pass has unambiguous keyword hits, lower when it has to fall
back to the default ``P3`` label, and ``0.0`` for the rule-only path
(no LLM signal was available).

When a ``repo`` (TicketRepository) is supplied and the LLM is reachable,
the rationale is also persisted to the ``model_calls`` table so the
operator dashboard can show "为什么是 P1" alongside the ticket row.
"""

from __future__ import annotations

import os
from typing import Any

from itops.ticket.ingest import Intake
from itops.ticket.rules import RuleBasedClassifier
from itops.ticket.tools.base import BaseTool, ToolMetadata


class PriorityScorer(BaseTool):
    """Score priority; LLM only enriches the rationale, never the label."""

    name = "priority"
    requires_llm = True

    def __init__(self, *, gateway: Any | None = None, repo: Any | None = None, **kwargs: Any) -> None:
        super().__init__(gateway=gateway, repo=repo, **kwargs)
        from itops.common.model import ModelGateway

        self.gateway = gateway or ModelGateway()
        self.repo = repo  # Optional TicketRepository; used to persist rationale to model_calls.

    # ----------------------------------------------------------- public API

    def is_enabled(self, env=None) -> bool:
        api_key = os.environ.get("MODEL_API_KEY") or ""
        return bool(api_key and api_key != "sk-no-key")

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:  # noqa: A002
        if not isinstance(input, Intake):
            raise TypeError(f"PriorityScorer expects Intake, got {type(input).__name__}")

        tool_call_id, start = self._start(intent="ticket.priority")

        # Rule pre-pass — the label NEVER comes from the LLM.
        rule = RuleBasedClassifier().classify(input)
        label = rule.priority
        body = (input.raw_text or "")[:1500]
        confidence = self._confidence_from_rule(rule)

        if not self._gateway_reachable():
            return self._finish_rule_only(
                input, label, rule, tool_call_id, start, body,
                confidence=confidence,
                fallback_chain=["priority.rule_based"],
            )

        # LLM reachable — ask for a one-sentence rationale.
        messages = self._build_messages(input, body, label)
        prompt_hash = self.hash_prompt(messages)
        latency_ms = 0
        try:
            payload = self.gateway.chat(
                messages,
                response_format={"type": "json_object"},
                temperature=0.0,
                intent="ticket.priority",
                ref_id=input.intake_uuid,
            )
            latency_ms = int((__import__("time").time() - start) * 1000)
        except Exception as exc:  # noqa: BLE001
            return self._finish_rule_only(
                input, label, rule, tool_call_id, start, body,
                confidence=confidence,
                fallback_chain=["priority.rule_based", "priority.model"],
                extras={"error": f"{type(exc).__name__}: {exc}"},
            )

        rationale = self._extract_rationale(payload.get("json"))
        if not rationale:
            return self._finish_rule_only(
                input, label, rule, tool_call_id, start, body,
                confidence=confidence,
                fallback_chain=["priority.rule_based", "priority.model"],
            )

        # Persist the rationale to model_calls so the dashboard and audit
        # trail can show "为什么是 P1" alongside the ticket. Failure to
        # write is non-fatal: the rule-only path is still the safe answer.
        if self.repo is not None:
            try:
                self.repo.record_model_call(
                    intent="ticket.priority",
                    ref_id=input.intake_uuid,
                    prompt_hash=prompt_hash,
                    response=str(payload.get("content") or "")[:480],
                    rationale=rationale,
                    latency_ms=latency_ms,
                    status="ok",
                )
            except Exception as exc:  # noqa: BLE001
                # Audit must not break the ingest path.
                import logging
                logging.getLogger("itops.ticket.tools.priority").warning(
                    "model_calls insert failed for priority rationale: %s", exc,
                )

        return (
            {
                "priority": label,
                "rationale": rationale,
                "confidence": confidence,
                "source": "rule_plus_llm",
                "rule_priority": label,
            },
            self._finish(
                tool_call_id, start,
                status="ok", degraded=False,
                model_name=self._model_name(),
                prompt_hash=prompt_hash,
                fallback_chain=["priority.rule_based", "priority.model"],
                intent="ticket.priority",
                extras={
                    "rule_hits": list((rule.hits or {}).get("priority", []) or []),
                    "confidence": confidence,
                },
            ),
        )

    # ----------------------------------------------------------- helpers

    def _gateway_reachable(self) -> bool:
        try:
            return bool(self.gateway.api_key and self.gateway.api_key != "sk-no-key")
        except Exception:  # noqa: BLE001
            return False

    def _model_name(self) -> str:
        try:
            return str(self.gateway.model)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            return ""

    def _finish_rule_only(
        self,
        intake: Intake,
        label: str,
        rule: Any,
        tool_call_id: str,
        start: float,
        body: str,
        *,
        confidence: float = 0.0,
        fallback_chain: list[str] | None = None,
        extras: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], ToolMetadata]:
        merged_extras: dict[str, Any] = {
            "rule_hits": list((rule.hits or {}).get("priority", []) or []),
            "confidence": confidence,
        }
        if extras:
            merged_extras.update(extras)
        return (
            {
                "priority": label,
                "rationale": "",
                "confidence": confidence,
                "source": "rule_only",
                "rule_priority": label,
            },
            self._finish(
                tool_call_id, start,
                status="ok", degraded=True,
                fallback_chain=fallback_chain or ["priority.rule_based"],
                intent="ticket.priority",
                extras=merged_extras,
            ),
        )

    @staticmethod
    def _confidence_from_rule(rule: Any) -> float:
        """Map the rule pre-pass to a [0.0, 1.0] confidence.

        1.0 — the rule hit on a strong P0/P1 keyword (e.g. "宕机", "全院",
              "黑屏"). The label is unambiguous, LLM rationale is mostly
              decorative.
        0.6 — the rule hit on a softer P2 keyword (e.g. "报错", "打印
              失败").
        0.3 — the rule fell back to the default P3 label with no hits.
              Operator should review.
        0.0 — the tool returned before any rule hit was computed
              (defensive; not used in practice).
        """

        hits = list((rule.hits or {}).get("priority", []) or [])
        if not hits:
            return 0.3 if rule.priority == "P3" else 0.0
        # Strong-priority keywords are always at the top of the list and
        # carry an explicit severity tag in the rules layer; a non-empty
        # list with a P0/P1 label is treated as high confidence.
        if rule.priority in {"P0", "P1"}:
            return 1.0
        if rule.priority == "P2":
            return 0.6
        return 0.3

    @staticmethod
    def _build_messages(intake: Intake, body: str, label: str) -> list[dict[str, str]]:
        system = (
            "你是医院信息科工单分诊助手。"
            f"工单已被规则系统判为 {label}，请只输出一句中文依据（不超过 40 字）。"
            "严格 JSON 格式：{\"rationale\": \"<一句话>\"}。"
        )
        user = f"主体={intake.subject}；正文={body}"
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    @staticmethod
    def _extract_rationale(parsed: Any) -> str:
        if not isinstance(parsed, dict):
            return ""
        text = str(parsed.get("rationale") or "").strip()
        # clamp to 60 chars to keep the rationale short and human
        if len(text) > 60:
            text = text[:60].rstrip() + "…"
        return text


__all__ = ["PriorityScorer"]
