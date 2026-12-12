"""BaseTool — the contract every P1 tool implements.

Contract
--------
``run(input)`` returns a 2-tuple ``(result_dict, metadata_dict)``:

* ``result_dict`` carries the tool's actual finding — must be JSON-
  serializable. Empty dict is allowed when the tool degrades to "no
  signal" (e.g. OCR with no image).
* ``metadata_dict`` carries call-site observability data. The expected
  keys are:

  - ``tool_call_id``  — short ULID-shaped id (caller may override)
  - ``latency_ms``    — wall-clock latency in milliseconds
  - ``model_name``    — the model used (or ``""`` for non-LLM tools)
  - ``prompt_hash``   — the prompt hash (or ``""`` for non-LLM tools)
  - ``status``        — ``"ok" | "degraded" | "fallback" | "error"``
  - ``degraded``      — boolean; ``True`` when the tool ran on a
    substitute (e.g. mock OCR, rule-based fallback for NLU)
  - ``fallback_chain``— list of tool names tried, in order
  - ``intent``        — short string for trace correlation
  - ``ts``            — ISO 8601 UTC timestamp

The tuple contract is what ``tools.yaml#subsets`` and the audit log
(``itops.common.db.ToolCall`` + ``itops.common.trace.write_tool_call_log``)
both expect. Tools MUST NOT raise on degradation; they MUST set
``status="degraded"`` and continue. The only acceptable raise is for
"programmer error" (e.g. wrong input type) — and even then the CLI
catches it before commit.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(slots=True)
class ToolMetadata:
    """Lightweight value object for the metadata side of the tuple.

    The keys here are the same ones the audit log writer expects, so
    tools that produce a :class:`ToolMetadata` get free log + DB
    integration via :meth:`as_dict`.
    """

    tool_call_id: str = ""
    latency_ms: int = 0
    model_name: str = ""
    prompt_hash: str = ""
    status: str = "ok"
    degraded: bool = False
    fallback_chain: list[str] = field(default_factory=list)
    intent: str = "ticket.ingest"
    ts: str = ""
    extras: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dict, including any ``extras``."""

        base: dict[str, Any] = {
            "tool_call_id": self.tool_call_id,
            "latency_ms": self.latency_ms,
            "model_name": self.model_name,
            "prompt_hash": self.prompt_hash,
            "status": self.status,
            "degraded": self.degraded,
            "fallback_chain": list(self.fallback_chain),
            "intent": self.intent,
            "ts": self.ts,
        }
        base.update(self.extras)
        return base


def _new_tool_call_id() -> str:
    """Return a short unique id (timestamp + 8 hex chars)."""

    ts = time.time_ns()
    rand = uuid.uuid4().hex[:8]
    return f"tc_{ts:x}_{rand}"


def _iso_now() -> str:
    """ISO 8601 UTC timestamp with second precision."""

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class BaseTool:
    """Abstract base for every P1 tool.

    Subclasses override :meth:`run` and may also override
    :meth:`is_enabled` if their availability depends on environment
    (e.g. OCR needs ``pytesseract`` installed).
    """

    #: Short name used by ``config/tools.yaml``. Must be unique.
    name: str = "base"

    #: True when this tool needs an LLM. Used by ``get_tools`` to decide
    #: whether the gateway is required.
    requires_llm: bool = False

    def __init__(self, **kwargs: Any) -> None:  # noqa: D401 - simple init
        """Subclasses may accept ``gateway`` / ``repo`` / etc.

        The base class itself accepts and ignores any kwargs so
        ``get_tools`` can call every subclass with the same
        ``cls(...)`` signature.
        """
        self._kwargs = dict(kwargs)

    # ------------------------------------------------------------------ API

    def is_enabled(self, env: Mapping[str, str] | None = None) -> bool:
        """Return ``True`` if the tool can run in the current environment.

        The default implementation always returns True. Subclasses that
        need extra deps (OCR, image libs) should override this.
        """

        return True

    def run(self, input: Any) -> tuple[dict[str, Any], ToolMetadata]:  # noqa: A002 - spec
        """Run the tool. Must return ``(result, metadata)``.

        Must not raise for *operational* failures (model unreachable,
        missing dependency, malformed input). Programmer errors
        (wrong type) are allowed to propagate.
        """

        raise NotImplementedError

    # ------------------------------------------------------------ helpers

    def _start(self, intent: str = "ticket.ingest") -> tuple[str, float]:
        """Helper: build a fresh tool_call_id + monotonic start time."""

        return _new_tool_call_id(), time.time()

    def _finish(
        self,
        tool_call_id: str,
        start: float,
        *,
        status: str = "ok",
        degraded: bool = False,
        model_name: str = "",
        prompt_hash: str = "",
        fallback_chain: list[str] | None = None,
        intent: str = "ticket.ingest",
        extras: dict[str, Any] | None = None,
    ) -> ToolMetadata:
        """Helper: assemble a :class:`ToolMetadata` from a start time."""

        return ToolMetadata(
            tool_call_id=tool_call_id,
            latency_ms=int((time.time() - start) * 1000),
            model_name=model_name,
            prompt_hash=prompt_hash,
            status=status,
            degraded=degraded,
            fallback_chain=list(fallback_chain or []),
            intent=intent,
            ts=_iso_now(),
            extras=dict(extras or {}),
        )

    @staticmethod
    def hash_prompt(messages: list[Mapping[str, str]] | str) -> str:
        """Stable 24-char hash of a prompt payload (mirrors ModelGateway)."""

        if isinstance(messages, str):
            canonical = messages
        else:
            import json

            canonical = json.dumps(
                list(messages), sort_keys=True, ensure_ascii=False, default=str
            )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


__all__ = ["BaseTool", "ToolMetadata"]
