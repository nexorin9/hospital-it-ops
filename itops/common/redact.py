"""PII (Personally Identifiable Information) redaction for audit logs.

Hospital intake events routinely carry patient identifiers (姓名、身份证号、
联系方式、邮箱) that must never land in the rotating JSONL audit trails.
This module is the **single chokepoint** for all redaction — every JSONL
payload emitted by :mod:`itops.common.trace` is run through
:func:`redact_pii` before the line is serialised.

The output uses ``<REDACTED:{hash8}>`` placeholders, where ``{hash8}`` is
the first eight hex digits of SHA-256 over the **raw PII token** (not the
whole payload). This lets reviewers correlate a redaction back to the
token class (same email → same hash8) without exposing the underlying
value, while staying safe to ship into a debug log dump.

Coverage
--------

* FHIR-style patient fields: ``"Patient.name": "value"`` (JSON style),
  ``Patient.name=value`` (key=value), and ``Patient.telecom <chinese>``
  (bare token after the field name).
* Bare ``name=`` / ``identifier=`` / ``telecom=`` attribute forms.
* Email addresses (RFC 5322 simplified).
* Chinese mobile numbers (11 digits starting with 1, with optional
  ``+86`` / 86 prefix or dashes).
* Generic ``tel:`` / ``phone:`` / ``手机:`` / ``电话:`` lines.

The matcher is conservative: anything that does **not** match the regex
library below is left untouched, so analysts can still grep free-form
clinical notes.

The function is **idempotent**: a second pass over an already-redacted
string is a no-op (the ``<REDACTED:…>`` token does not match any of the
patterns), which :func:`redact_pii` asserts in the test suite.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

# A short, deterministic token that survives JSON round-trip without
# being mistaken for a real value (no whitespace, no digits-only).
_REDACT_PREFIX = "<REDACTED:"

# ---------------------------------------------------------------------------
# Matchers — one per shape, in priority order
# ---------------------------------------------------------------------------
#
# The combined pattern in earlier revisions had a label-detection bug:
# when the JSON-style ``"Patient.name": "value"`` matched, group(1) ended
# in a closing quote (not ``=``/``:``), so the replacement dropped the
# leading label and produced a token with no JSON key. Splitting the
# patterns keeps each replacement trivial and audit-traceable.

# JSON-style quoted:  "Patient.name" : "value"  →  "Patient.name": "<REDACTED:hash>"
# The value group excludes ``<`` and ``"`` so an already-redacted
# placeholder (``<REDACTED:xxxxxxxx>``) cannot be matched again — that
# is what makes the function idempotent.
_PATIENT_JSON = re.compile(
    r'("Patient\.(?:name|identifier|telecom)")'
    r'("?\s*[=:]\s*")'
    r'([^"\n<][^"\n]{0,199})'
    r'(")',
    flags=re.IGNORECASE,
)

# Bare field followed by an unquoted token:  Patient.telecom 王五  →  Patient.telecom <REDACTED:hash>
# Same idempotency guard: value must not start with ``<``.
_PATIENT_BARE = re.compile(
    r'\bPatient\.(?:name|identifier|telecom)\b'
    r'(?:\s*[=:]\s*|\s+)'  # either =/colon (no quotes) or whitespace
    r'([^\s,;}\]\n"<][^\s,;}\]\n"]{0,199})',
    flags=re.IGNORECASE,
)

# Generic key=value/colon form:  name=张三  identifier:李四  →  name=<REDACTED:hash>
# Idempotent: a value starting with ``<`` (the placeholder) is skipped.
_KV_FIELD = re.compile(
    r'(\b(?:name|identifier|telecom|patient_name|patient_id|patient_tel)\s*[=:]\s*)'
    r'([^\s,;}\]\n"<][^\s,;}\]\n"]{0,199})',
    flags=re.IGNORECASE,
)

# Dict-key PII detector: when a JSON-style payload has ``Patient.name``
# (or ``Patient.identifier`` / ``Patient.telecom``) as a **key** and a
# raw value alongside it, the value is a PII token. Walked in
# :func:`redact_payload`; the regex itself is only used to flag keys.
_PII_DICT_KEY = re.compile(
    r'^Patient\.(?:name|identifier|telecom)$',
    flags=re.IGNORECASE,
)

# Labelled phone / tel: lines, e.g. ``tel:010-12345678`` or
# ``手机:13800138000`` / ``phone: +86 10 1234 5678``. Capture the label
# so the redaction keeps the structural cue while hiding the value.
_LABELLED_PHONE = re.compile(
    r'(\b(?:tel|phone|手机|电话|联系电话|联系方式)\s*[:：]\s*)'
    r'([+\d][\d\s\-]{6,30}\d)',
    flags=re.IGNORECASE,
)

# Chinese mobile numbers — ``1\d{10}`` core, optional 86 / +86 / 86- prefix
# and optional internal dashes/spaces.
_CN_MOBILE = re.compile(
    r'(?<!\d)'
    r'(?:\+?86[-\s]?)?1[3-9]\d{9}'
    r'(?!\d)',
)

# Simplified RFC 5322: local-part @ domain.tld. Anchored to whitespace or
# start-of-string boundaries to avoid eating trailing punctuation.
_EMAIL = re.compile(
    r'(?<![A-Za-z0-9._%+-])'
    r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}',
)

_PATTERNS: tuple[re.Pattern[str], ...] = (
    _PATIENT_JSON,
    _PATIENT_BARE,
    _KV_FIELD,
    _LABELLED_PHONE,
    _CN_MOBILE,
    _EMAIL,
)


def _hash8(value: str) -> str:
    """Return the first 8 hex digits of SHA-256 over ``value``.

    The function is deliberately short and deterministic; readers
    comparing two redactions only need 8 hex digits to spot the same
    token class.
    """

    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return digest[:8]


def _redact_token(value: str) -> str:
    """Wrap a raw PII token in ``<REDACTED:hash8>``."""

    return f"{_REDACT_PREFIX}{_hash8(value)}>"


# ---------------------------------------------------------------------------
# Per-pattern replacement functions
# ---------------------------------------------------------------------------


def _replace_patient_json(match: re.Match[str]) -> str:
    """``"Patient.name" : "value"`` → ``"Patient.name": "<REDACTED:hash>"``."""

    key = match.group(1)  # "Patient.name"
    sep = match.group(2)  # ":
    value = match.group(3)  # value
    close = match.group(4)  # "
    return f"{key}{sep}{_redact_token(value)}{close}"


def _replace_patient_bare(match: re.Match[str]) -> str:
    """``Patient.telecom 王五`` → ``Patient.telecom <REDACTED:hash>``."""

    full = match.group(0)
    # Split at the first whitespace OR ``=``/``:`` after the field name.
    m = re.search(r"\bPatient\.(?:name|identifier|telecom)\b", full, flags=re.IGNORECASE)
    if not m:
        return full
    prefix = full[: m.end()]
    suffix = full[m.end():]
    # The pattern's separator was consumed implicitly by ``(?:\s*[=:]\s*|\s+)``;
    # rebuild the separator whitespace so the output stays readable.
    sep_match = re.match(r"\s*[=:]\s*|\s+", suffix)
    sep = sep_match.group(0) if sep_match else ""
    value = suffix[len(sep):]
    return f"{prefix}{sep}{_redact_token(value)}"


def _replace_kv_field(match: re.Match[str]) -> str:
    """``name=张三`` → ``name=<REDACTED:hash>`` (label preserved)."""

    label = match.group(1)
    value = match.group(2)
    return f"{label}{_redact_token(value)}"


def _replace_labelled_phone(match: re.Match[str]) -> str:
    """``tel:010-12345678`` → ``tel:<REDACTED:hash>``."""

    label = match.group(1)
    value = match.group(2)
    return f"{label}{_redact_token(value)}"


_REPLACERS = {
    _PATIENT_JSON: _replace_patient_json,
    _PATIENT_BARE: _replace_patient_bare,
    _KV_FIELD: _replace_kv_field,
    _LABELLED_PHONE: _replace_labelled_phone,
}


def redact_pii(text: str) -> str:
    """Return ``text`` with every PII match replaced by ``<REDACTED:hash8>``.

    The function is **idempotent**: a second pass produces an unchanged
    string because ``<REDACTED:xxxxxxxx>`` matches none of the
    patterns. That property is asserted by the test suite.

    Empty input returns ``""`` unchanged so callers can use the function
    inside ``or`` cascades without checking for ``None``.
    """

    if not text:
        return text
    out = text
    for pattern in _PATTERNS:
        repl = _REPLACERS.get(pattern)
        if repl is None:
            # Email and CN mobile have no leading label to preserve.
            out = pattern.sub(lambda m: _redact_token(m.group(0)), out)
        else:
            out = pattern.sub(repl, out)
    return out


def redact_payload(payload: Any) -> Any:
    """Recursively redact every string leaf inside a JSON-friendly payload.

    Dicts and lists are walked top-down so that nested ``args`` /
    ``content`` values inside tool-call records also pass through the
    matcher. Non-string scalars (``int`` / ``float`` / ``bool`` / ``None``)
    are returned unchanged. The original container is **not** mutated; a
    deep copy is produced by virtue of the recursion.

    When a dict key matches a known PII field name (``Patient.name`` /
    ````Patient.identifier`` / ``Patient.telecom``) the corresponding
    value is forced through the redaction even if it is a bare string
    with no adjacent label — this is the common shape produced by
    FHIR-style payloads serialised through ``json.dumps`` and Python
    ``repr``.
    """

    if isinstance(payload, str):
        return redact_pii(payload)
    if isinstance(payload, dict):
        out: dict[Any, Any] = {}
        for k, v in payload.items():
            if isinstance(k, str) and _PII_DICT_KEY.match(k) and isinstance(v, str):
                # Key signals a PII field; force the value through the
                # matcher using a synthesised ``key: value`` shape so a
                # bare token (e.g. ``"李四"``) still hashes against the
                # canonical name rather than the literal string.
                redacted_value = redact_pii(v)
                if redacted_value == v:
                    redacted_value = _redact_token(v)
                out[k] = redacted_value
            else:
                out[k] = redact_payload(v)
        return out
    if isinstance(payload, (list, tuple)):
        redacted = [redact_payload(v) for v in payload]
        return type(payload)(redacted) if isinstance(payload, tuple) else redacted
    return payload


__all__ = ["redact_pii", "redact_payload"]
