"""Vendor inferrer — local signature + LLM history lookup.

This tool has two cooperating halves:

1. **Local signature scan** (always-on, free). Look for the email
   signature line ``"…<NAME> … <VENDOR_KEY>…ext"`` and pull out the
   vendor token. Cheap, deterministic, no network.
2. **LLM history inference** (only when the gateway is reachable).
   Pass the recent ticket history (last 30 days, top 50 records) and
   the candidate's body; ask the model to either confirm the signature
   vendor or override it when the body looks different.

The tool's output is ``{"vendor": str, "source": "signature"|"history_llm"|"history_rule_based"|"unknown", "confidence": float}``.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from itops.ticket.ingest import Intake
from itops.ticket.rules import VENDOR_KEYWORDS
from itops.ticket.tools.base import BaseTool, ToolMetadata

# Pattern: vendor key, optionally followed by ext. We accept either
# the bare key (e.g. "his-b") or "his-b core" / "his-b 工程师".
# The key token must be word-bounded; we don't want "hi" to match.
# ``VENDOR_KEYWORDS`` is a tuple of (vendor_name, patterns) pairs; we
# only need the names for the local signature scan.
_VENDOR_KEY_PATTERN = re.compile(
    r"(?<![\w-])("
    + "|".join(re.escape(name) for name, _patterns in VENDOR_KEYWORDS)
    + r")(?![\w-])"
)


def _signature_vendor(body: str) -> str | None:
    """Return the first vendor key found anywhere in the body."""

    m = _VENDOR_KEY_PATTERN.search(body or "")
    if not m:
        return None
    return m.group(1)


def _history_vendor(intake: Intake, repo: Any | None) -> str | None:
    """Look up the most common vendor among recent tickets by source.

    Returns ``None`` if the repo is missing, no recent tickets exist, or
    no clear majority vendor emerges.
    """

    if repo is None:
        return None
    try:
        rows = repo.list_recent(limit=50)
    except Exception:  # noqa: BLE001 - repo may be mis-configured
        return None
    counts: Counter[str] = Counter()
    for row in rows:
        if row.source != intake.source:
            continue
        if row.vendor and row.vendor != "unknown":
            counts[row.vendor] += 1
    if not counts:
        return None
    vendor, count = counts.most_common(1)[0]
    if count < 2:
        return None
    return vendor


class VendorInfer(BaseTool):
    """Combine local signature + LLM history into a single vendor label."""

    name = "vendor_infer"
    requires_llm = True

    def __init__(self, *, gateway: Any | None = None, repo: Any | None = None, **kwargs: Any) -> None:
        super().__init__(gateway=gateway, repo=repo, **kwargs)
        from itops.common.model import ModelGateway

        self.gateway = gateway or ModelGateway()
        self.repo = repo

    # ----------------------------------------------------------- public API

    def is_enabled(self, env=None) -> bool:
        import os

        api_key = os.environ.get("MODEL_API_KEY") or ""
        return bool(api_key and api_key != "sk-no-key")

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:  # noqa: A002
        if not isinstance(input, Intake):
            raise TypeError(f"VendorInfer expects Intake, got {type(input).__name__}")

        tool_call_id, start = self._start(intent="ticket.vendor_infer")

        body = (input.raw_text or "")[:2000]
        signature = _signature_vendor(body)
        history = _history_vendor(input, self.repo)

        # When the local signal is confident AND the history agrees (or
        # the history is silent), we never bother the model. The history-
        # rule fallback is recorded as ``status="fallback"`` only when
        # the model is reachable but the LLM path failed.
        if signature and (not history or history == signature):
            return (
                {"vendor": signature, "source": "signature", "confidence": 0.9},
                self._finish(
                    tool_call_id, start,
                    status="ok", degraded=False,
                    fallback_chain=["vendor_infer.signature"],
                    intent="ticket.vendor_infer",
                    extras={"history_vendor": history or ""},
                ),
            )

        # No LLM (or gateway unreachable) — pick the better of signature/history
        if not self._gateway_reachable():
            picked, source, confidence = self._rule_pick(signature, history)
            return (
                {"vendor": picked, "source": source, "confidence": confidence},
                self._finish(
                    tool_call_id, start,
                    status="ok", degraded=True,
                    fallback_chain=["vendor_infer.signature", "vendor_infer.history_rule_based"],
                    intent="ticket.vendor_infer",
                    extras={"signature": signature or "", "history": history or ""},
                ),
            )

        # LLM is reachable — ask the model to arbitrate signature vs history
        messages = self._build_messages(input, body, signature, history)
        prompt_hash = self.hash_prompt(messages)
        try:
            payload = self.gateway.chat(
                messages,
                response_format={"type": "json_object"},
                temperature=0.0,
                intent="ticket.vendor_infer",
                ref_id=input.intake_uuid,
            )
        except Exception as exc:  # noqa: BLE001
            picked, source, confidence = self._rule_pick(signature, history)
            return (
                {"vendor": picked, "source": source, "confidence": confidence},
                self._finish(
                    tool_call_id, start,
                    status="fallback", degraded=True,
                    model_name=self._model_name(),
                    prompt_hash=prompt_hash,
                    fallback_chain=[
                        "vendor_infer.signature", "vendor_infer.model", "vendor_infer.history_rule_based",
                    ],
                    intent="ticket.vendor_infer",
                    extras={"error": f"{type(exc).__name__}: {exc}"},
                ),
            )

        vendor = self._extract_vendor(payload.get("json"))
        if not vendor:
            picked, source, confidence = self._rule_pick(signature, history)
            return (
                {"vendor": picked, "source": source, "confidence": confidence},
                self._finish(
                    tool_call_id, start,
                    status="fallback", degraded=True,
                    model_name=self._model_name(),
                    prompt_hash=prompt_hash,
                    fallback_chain=[
                        "vendor_infer.signature", "vendor_infer.model", "vendor_infer.history_rule_based",
                    ],
                    intent="ticket.vendor_infer",
                    extras={"signature": signature or "", "history": history or ""},
                ),
            )

        return (
            {"vendor": vendor, "source": "history_llm", "confidence": 0.8},
            self._finish(
                tool_call_id, start,
                status="ok", degraded=False,
                model_name=self._model_name(),
                prompt_hash=prompt_hash,
                fallback_chain=["vendor_infer.signature", "vendor_infer.model"],
                intent="ticket.vendor_infer",
                extras={"signature": signature or "", "history": history or ""},
            ),
        )

    # ----------------------------------------------------------- internals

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

    @staticmethod
    def _build_messages(
        intake: Intake,
        body: str,
        signature: str | None,
        history: str | None,
    ) -> list[dict[str, str]]:
        system = (
            "你是医院信息科工单厂商归属判定助手。"
            "候选厂商集合 = {his-vendor-a, his-vendor-b, emr-vendor-a, "
            "pacs-vendor-a, lis-vendor-a, insurance-platform, unknown}。"
            "请只输出严格 JSON：{\"vendor\": \"<候选之一>\"}。"
        )
        user_lines = [
            f"工单来源={intake.source}",
            f"主体={intake.subject}",
            f"正文={body}",
        ]
        if signature:
            user_lines.append(f"本地签名扫描结果={signature}")
        if history:
            user_lines.append(f"同源近 30 天工单的高频厂商={history}")
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(user_lines)},
        ]

    @staticmethod
    def _extract_vendor(parsed: Any) -> str | None:
        if not isinstance(parsed, dict):
            return None
        vendor = str(parsed.get("vendor") or "").strip()
        if vendor not in {
            "his-vendor-a", "his-vendor-b", "emr-vendor-a",
            "pacs-vendor-a", "lis-vendor-a", "insurance-platform", "unknown",
        }:
            return None
        return vendor

    @staticmethod
    def _rule_pick(signature: str | None, history: str | None) -> tuple[str, str, float]:
        if signature:
            return signature, "signature", 0.85
        if history:
            return history, "history_rule_based", 0.6
        return "unknown", "unknown", 0.0


__all__ = ["VendorInfer"]
