"""HL7 v2 message parsing for P2 channel classification.

Scope (deliberately narrow):

* Accept the message kinds we care about: ``ORM^O01``, ``OML^O21``,
  ``ORU^R01`` and ``ACK`` (response). Anything else → :class:`HL7ParseError`.
* Return a small dict ``{message_id, patient_id, order_code, message_type,
  trigger_event, z_segments}`` so the call-site (intake / dashboard /
  resume) doesn't need to know about HL7 internals.
* Capture **custom Z segments** (anything starting with ``Z``) into
  ``z_segments`` as a list of ``{segment_id, fields: [...]}``. HL7
  vendors love to invent Z segments; if parsing one of them throws, we
  surface :class:`ZSegmentError` so the caller can route the message to
  the dead-letter table.

Why not store PHI?  This module returns the parsed fields, but
:mod:`itops.channel.store` is the only place that persists anything, and
it only stores ``message_id`` + ``raw`` in ``dead_letter``. We do **not**
save patient identifiers to long-term storage — the patient_id is
returned for routing decisions only.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Mapping, Optional

log = logging.getLogger("itops.channel.hl7")

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class HL7ParseError(Exception):
    """Top-level parse error (bad structure, missing MSH, ...)."""


class ZSegmentError(HL7ParseError):
    """A custom Z segment could not be parsed. Caller → dead-letter."""


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class ParsedHL7:
    """Successful parse result."""

    message_id: str
    patient_id: Optional[str] = None
    order_code: Optional[str] = None
    message_type: str = ""
    trigger_event: str = ""
    z_segments: List[dict] = field(default_factory=list)
    raw: str = ""

    def to_dict(self) -> dict:
        return {
            "message_id": self.message_id,
            "patient_id": self.patient_id,
            "order_code": self.order_code,
            "message_type": self.message_type,
            "trigger_event": self.trigger_event,
            "z_segments": list(self.z_segments),
        }


# ---------------------------------------------------------------------------
# Supported message kinds
# ---------------------------------------------------------------------------

SUPPORTED_TYPES: tuple[str, ...] = ("ORM", "OML", "ORU", "ACK")
# HL7 v2 allows site-defined Z segment ids of 2+ alphanumerics (ZHL7,
# ZPRIORITY, ZBAD, ...). Match any length, not just 3 chars.
Z_SEGMENT_RE = re.compile(r"^Z[A-Z0-9]+$")


# ---------------------------------------------------------------------------
# Low-level segment splitter (avoid hl7apy strict validation)
# ---------------------------------------------------------------------------


def _split_segments(text: str) -> List[str]:
    """Return raw segments with their trailing CR stripped."""

    if "\r" in text:
        return [seg for seg in text.split("\r") if seg]
    # Some upstream systems send \n or \r\n; tolerate that too
    text = text.replace("\r\n", "\n")
    return [seg for seg in text.split("\n") if seg]


def _split_fields(segment: str) -> List[str]:
    return segment.split("|")


# ---------------------------------------------------------------------------
# hl7apy-backed parser (with safe fallback)
# ---------------------------------------------------------------------------


def _hl7apy_parse(text: str):
    """Best-effort hl7apy parse; return None if hl7apy not installed or rejects."""

    try:
        from hl7apy.parser import parse_message  # type: ignore
    except Exception:  # pragma: no cover - import guard
        return None
    try:
        return parse_message(text, find_groups=False, validation_level=2)
    except Exception:  # noqa: BLE001
        return None


def _parse_with_hl7apy(text: str, segments: List[str]) -> Optional[dict]:
    """Try hl7apy. On success, return the canonical fields. On failure, None."""

    msg = _hl7apy_parse(text)
    if msg is None:
        return None
    try:
        # MSH fields use 1-based indexing in hl7apy
        msh = msg.msh
        message_id = msh.msh_10.value if msh.msh_10.value else None
        message_type = msh.msh_9.value or ""
        trigger = ""
        if "^" in message_type:
            parts = message_type.split("^", 1)
            message_type = parts[0]
            trigger = parts[1]
        patient_id: Optional[str] = None
        if hasattr(msg, "pid"):
            try:
                # hl7apy returns the full CX value (incl. subcomponents like
                # "^^^MR"). For routing we only need CX.1.
                _raw = msg.pid.pid_3.value or ""  # type: ignore[attr-defined]
                patient_id = _raw.split("^", 1)[0] or None
            except Exception:  # noqa: BLE001
                patient_id = None
        order_code: Optional[str] = None
        # OBR / OBR-4 / ORC-1 etc. vary by message kind; take OBR-4 if present.
        for seg_name in ("obr", "oml_o21_order", "oru_r01_order_observation"):
            if hasattr(msg, seg_name):
                try:
                    seg = getattr(msg, seg_name)
                    if hasattr(seg, "obr_4"):
                        # CE/CWE value: "code^text^coding_system" — keep CX/CE.1
                        _raw = seg.obr_4.value or None  # type: ignore[attr-defined]
                        if _raw:
                            order_code = _raw.split("^", 1)[0] or None
                            if order_code:
                                break
                except Exception:  # noqa: BLE001
                    continue
        return {
            "message_id": message_id,
            "patient_id": patient_id,
            "order_code": order_code,
            "message_type": message_type,
            "trigger_event": trigger,
        }
    except Exception as exc:  # noqa: BLE001
        log.warning("hl7apy parse error: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Pure-regex fallback (when hl7apy is unavailable or refuses the input)
# ---------------------------------------------------------------------------


def _parse_with_regex(segments: List[str]) -> dict:
    msh = next((s for s in segments if s.startswith("MSH")), None)
    if msh is None:
        raise HL7ParseError("missing MSH segment")

    # MSH is special: the first field is the field separator ("|"), and
    # field 2 is the encoding chars. The 1-based position varies by
    # counting "|"s. Build the index the canonical way.
    # e.g. MSH|^~\&|SND|FAC|RCV|FAC|...|ORM^O01|CNTLID|P|2.5
    msh_fields = _split_fields(msh)
    # msh_fields[0] = "MSH"
    # msh_fields[1] = "^~\&" (encoding chars)
    # msh_fields[2] = sending app
    # ... the rest are MSH-3 onward. So:
    def msh_at(idx: int) -> str:
        # 1-based MSH-n maps to msh_fields[n-1] for n>=2; MSH-1 is "|"
        if idx == 1:
            return "|"
        return msh_fields[idx - 1] if idx - 1 < len(msh_fields) else ""

    msg_type_field = msh_at(9)
    message_id = msh_at(10).strip() or None
    message_type = ""
    trigger_event = ""
    if msg_type_field:
        if "^" in msg_type_field:
            message_type, trigger_event = msg_type_field.split("^", 1)
        else:
            message_type = msg_type_field

    # PID-3 → patient id (CX.1 — we don't need subcomponents for routing)
    patient_id: Optional[str] = None
    for seg in segments:
        if seg.startswith("PID"):
            f = _split_fields(seg)
            # PID-3 in 1-based = index 3
            if len(f) >= 4 and f[3]:
                # CX.1 = up to the first "^"
                patient_id = f[3].split("^", 1)[0] or None
                if patient_id:
                    break

    # OBR-4 / ORC-1 for order code
    order_code: Optional[str] = None
    for seg in segments:
        if seg.startswith("OBR"):
            f = _split_fields(seg)
            if len(f) >= 5 and f[4]:
                order_code = f[4].split("^", 1)[0] or None
                if order_code:
                    break
        if seg.startswith("ORC") and order_code is None:
            f = _split_fields(seg)
            if len(f) >= 2 and f[1]:
                order_code = f[1].strip() or None
    return {
        "message_id": message_id,
        "patient_id": patient_id,
        "order_code": order_code,
        "message_type": message_type,
        "trigger_event": trigger_event,
    }


# ---------------------------------------------------------------------------
# Z-segment capture
# ---------------------------------------------------------------------------


def _capture_z_segments(segments: List[str]) -> List[dict]:
    """Walk all segments; capture anything starting with ``Z`` as a custom segment.

    Custom Z segments are the single biggest source of "HL7 message
    rejected but I need to keep the bytes for the vendor" — so we *never*
    drop them, but we *do* raise :class:`ZSegmentError` if one is
    structurally invalid (e.g. empty, no fields, all-whitespace).
    """

    captured: List[dict] = []
    for seg in segments:
        # Pull the segment id (everything before the first "|").
        # HL7 v2 Z segments can be 2+ chars (ZHL7, ZPRIORITY, ZBAD...).
        ident = seg.split("|", 1)[0] if "|" in seg else seg
        if not Z_SEGMENT_RE.match(ident):
            continue
        if "|" not in seg:
            raise ZSegmentError(f"Z segment {ident!r} has no fields")
        fields = _split_fields(seg)
        if not fields or not any(f.strip() for f in fields[1:]):
            raise ZSegmentError(f"Z segment {ident!r} is empty")
        captured.append({"segment_id": ident, "fields": fields})
    return captured


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def parse_orm(text: str) -> ParsedHL7:
    """Parse an HL7 v2 ORM^O01 (also OML^O21 / ORU^R01 / ACK) message.

    Raises
    ------
    HL7ParseError
        Structure problems (missing MSH, no MSH-10, etc.).
    ZSegmentError
        A custom Z segment is present but malformed. Caller should
        route the raw message to ``dead_letter`` with the error.
    """

    if not text or not text.strip():
        raise HL7ParseError("empty message body")
    text_norm = text.replace("\r\n", "\r").replace("\n", "\r")
    segments = _split_segments(text_norm)
    if not segments:
        raise HL7ParseError("no segments after split")
    if not any(s.startswith("MSH") for s in segments):
        raise HL7ParseError("missing MSH segment")

    # Z-segment capture first — even if the canonical fields fail, we want
    # to record what the vendor threw at us.
    z_segments = _capture_z_segments(segments)

    # Try hl7apy, fall back to regex
    fields = _parse_with_hl7apy(text_norm, segments) or _parse_with_regex(segments)

    message_id = (fields.get("message_id") or "").strip()
    if not message_id:
        raise HL7ParseError("missing MSH-10 (message control id)")

    message_type = (fields.get("message_type") or "").upper()
    if message_type and message_type not in SUPPORTED_TYPES:
        raise HL7ParseError(
            f"unsupported message type {message_type!r} (supported: {SUPPORTED_TYPES})"
        )

    return ParsedHL7(
        message_id=message_id,
        patient_id=fields.get("patient_id"),
        order_code=fields.get("order_code"),
        message_type=message_type,
        trigger_event=fields.get("trigger_event") or "",
        z_segments=z_segments,
        raw=text,
    )


def safe_parse(text: str) -> tuple[Optional[ParsedHL7], Optional[str]]:
    """Parse ``text`` and never raise — return ``(result, error_message)``.

    Useful in the dead-letter path: log the error, but still get the
    partial parse if we can.
    """

    try:
        return parse_orm(text), None
    except ZSegmentError as exc:
        return None, f"ZSegmentError: {exc}"
    except HL7ParseError as exc:
        return None, f"HL7ParseError: {exc}"
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


__all__ = [
    "HL7ParseError",
    "ZSegmentError",
    "ParsedHL7",
    "SUPPORTED_TYPES",
    "parse_orm",
    "safe_parse",
]
