"""Strict Pydantic schemas for LLM-backed tool outputs.

These models are the *gate* between an LLM response and the ticket
state machine. Every LLM tool in ``itops.ticket.tools`` must run its
``content`` through one of these schemas before downstream code can
trust the fields. Validation is intentionally strict: a missing key,
an extra key, or an out-of-enum value raises
:class:`SchemaValidationError` — which the caller translates into
either a "schema_failed" tool-call log row (with the model still
attributable in the audit trail) or a draft-mode fall-back (so the
ticket stays in ``intake`` rather than being misclassified).

Why a dedicated module
----------------------
* The same enum values are reused by ``config/fields.yaml`` and the
  rule-based classifier; this file is the **typed** mirror, so a
  future test can import ``NluOutput.VENDORS`` and assert.
* Putting schemas next to the tools (rather than in ``common/``) keeps
  the data-shaping concern on the ticket side, away from the channel
  subsystem and the model gateway.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError


# ---------------------------------------------------------------------------
# Enums — single source of truth for tool output validation
# ---------------------------------------------------------------------------

# Mirrors ``_validate`` in ``nlu.py`` and the vendor list in
# ``config/fields.yaml#vendor``. Keep this tuple in sync with the system
# prompt at ``itops.ticket.tools.nlu.NluClassifier._build_messages``.
VENDOR_VALUES: tuple[str, ...] = (
    "his-vendor-a",
    "his-vendor-b",
    "emr-vendor-a",
    "pacs-vendor-a",
    "lis-vendor-a",
    "insurance-platform",
    "unknown",
)

MODULE_VALUES: tuple[str, ...] = (
    "tech",
    "opd",
    "ipd",
    "channel",
    "insurance",
    "other",
)

PRIORITY_VALUES: tuple[str, ...] = ("P0", "P1", "P2", "P3")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SchemaValidationError(Exception):
    """Raised when an LLM payload fails strict schema validation.

    Carries the raw payload and the original ``ValidationError`` so
    callers can log the offending model output verbatim and choose a
    safe degradation path (draft mode, rule-based fallback, or hard
    failure). The error is a *tool-layer* signal — it must not leak
    past the tool's public ``run()`` API.
    """

    def __init__(self, message: str, *, payload: Any = None, cause: ValidationError | None = None) -> None:
        super().__init__(message)
        self.payload = payload
        self.cause = cause

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe description of the failure for audit logs."""

        out: dict[str, Any] = {
            "error": type(self).__name__,
            "message": str(self),
        }
        if self.cause is not None:
            out["pydantic_errors"] = self.cause.errors()
        if self.payload is not None:
            # Cap the payload size to keep log rows bounded.
            try:
                import json

                out["payload"] = json.loads(json.dumps(self.payload, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                out["payload"] = repr(self.payload)[:512]
        return out


# ---------------------------------------------------------------------------
# NLU output schema
# ---------------------------------------------------------------------------


class NluOutput(BaseModel):
    """Strict schema for the NLU classifier's JSON response.

    All four fields are *required* and constrained to the spec-defined
    enums. ``extra="forbid"`` ensures we surface drift (e.g. a model
    that starts returning ``"category"`` instead of ``"module"``)
    instead of silently dropping the new key.
    """

    model_config = ConfigDict(extra="forbid", frozen=False, str_strip_whitespace=True)

    vendor: str = Field(..., description="Hospital subsystem vendor; one of VENDOR_VALUES.")
    module: str = Field(..., description="Functional module; one of MODULE_VALUES.")
    priority: str = Field(..., description="Priority band; one of P0..P3.")
    rationale: str = Field(
        default="",
        max_length=2000,
        description="One-sentence Chinese rationale; empty string is allowed.",
    )

    # --- enum checks via pydantic Field constraints --------------------

    @classmethod
    def __init_subclass__(cls, **kwargs: Any) -> None:  # pragma: no cover - boilerplate
        super().__init_subclass__(**kwargs)

    # pydantic v2: declare constraints via ``Field`` annotations in v1-compatible
    # fashion. We attach regex-validated string fields so the resulting
    # ``ValidationError`` is informative.
    from pydantic import field_validator  # local import: keeps module order stable

    @field_validator("vendor")
    @classmethod
    def _vendor_in_enum(cls, v: str) -> str:
        if v not in VENDOR_VALUES:
            raise ValueError(f"vendor={v!r} not in {VENDOR_VALUES}")
        return v

    @field_validator("module")
    @classmethod
    def _module_in_enum(cls, v: str) -> str:
        if v not in MODULE_VALUES:
            raise ValueError(f"module={v!r} not in {MODULE_VALUES}")
        return v

    @field_validator("priority")
    @classmethod
    def _priority_in_enum(cls, v: str) -> str:
        if v not in PRIORITY_VALUES:
            raise ValueError(f"priority={v!r} not in {PRIORITY_VALUES}")
        return v

    # ------------------------------------------------------------------
    # Convenience constructors
    # ------------------------------------------------------------------

    @classmethod
    def from_payload(cls, payload: Any) -> "NluOutput":
        """Parse a raw model payload, translating ``ValidationError``.

        A *non-dict* payload is rejected with a clear message rather
        than the cryptic "dict required" from pydantic.
        """

        if not isinstance(payload, dict):
            raise SchemaValidationError(
                f"nlu payload must be a dict, got {type(payload).__name__}",
                payload=payload,
            )
        try:
            return cls.model_validate(payload)
        except ValidationError as exc:
            raise SchemaValidationError(
                f"nlu payload failed strict schema validation: {exc.errors()[0]['msg']}",
                payload=payload,
                cause=exc,
            ) from exc


__all__ = [
    "MODULE_VALUES",
    "NluOutput",
    "PRIORITY_VALUES",
    "SchemaValidationError",
    "VENDOR_VALUES",
]
