"""Intake normalization — turn raw text / file / stdin into a structured ``Intake``.

This is the *first* hop of the P1 pipeline. The output is consumed by
:class:`itops.ticket.rules.RuleBasedClassifier` and persisted by
:class:`itops.ticket.store.TicketRepository`. The function is intentionally
deterministic and side-effect free — no I/O beyond reading the file/stdin
buffer, no LLM calls, no DB writes.
"""

from __future__ import annotations

import email
import email.message
import email.utils
import hashlib
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.policy import default as _email_default_policy
from pathlib import Path
from typing import Iterable

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_VALID_SOURCES: frozenset[str] = frozenset({"cli", "imap", "http", "webhook"})

# Lightweight subject line extractor. Prefers the first non-blank line; if that
# is too long or looks like a paragraph, falls back to a clipped window.
_SUBJECT_SPLIT = re.compile(r"[\r\n]+", re.MULTILINE)
_WHITESPACE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Intake:
    """A normalized representation of an inbound problem report.

    Attributes
    ----------
    intake_uuid:
        Stable UUIDv4; idempotency key for CLI ingest. The same raw text always
        maps to the same UUID (sha256 over ``source + raw_text + subject``).
    source:
        Where the request came from. One of ``cli``, ``imap``, ``http``,
        ``webhook``. CLI ingest defaults to ``cli``; other modules supply their
        own value.
    message_id:
        Upstream identifier (``Message-ID`` header, HTTP ``X-Request-ID``,
        Webhook ``msg_id``). ``None`` for plain CLI calls that did not pass one.
    subject:
        Short title, ≤120 chars. Derived from the first non-blank line of the
        raw text; clipped with ellipsis if longer.
    raw_text:
        Original text body, lightly normalized (CRLF → LF, trailing whitespace
        trimmed). Used by :class:`RuleBasedClassifier` for keyword matching.
    raw_sha256:
        Hex SHA-256 of the *original* (pre-normalized) raw text. Used for
        audit / duplicate detection.
    received_at:
        UTC datetime when the Intake was constructed.
    extra:
        Free-form metadata (e.g. ``{"contact": "张工 ext-1234"}``). Kept
        shallow (str/int/bool) so JSON serialization is predictable.
    """

    intake_uuid: str
    source: str
    message_id: str | None
    subject: str
    raw_text: str
    raw_sha256: str
    received_at: datetime
    extra: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------ helpers

    def fingerprint(self) -> str:
        """Stable fingerprint for cross-channel dedupe.

        Returns the SHA-256 of ``source|raw_sha256``. Two intakes with the same
        fingerprint are considered duplicates regardless of who/what produced
        them. This intentionally ignores timestamps so re-ingest of a buffered
        IMAP queue is still idempotent.
        """

        h = hashlib.sha256()
        h.update(self.source.encode("utf-8"))
        h.update(b"|")
        h.update(self.raw_sha256.encode("utf-8"))
        return h.hexdigest()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def normalize_intake(
    raw: str | bytes | Path | None = None,
    *,
    source: str = "cli",
    message_id: str | None = None,
    extra: dict[str, str] | None = None,
    stdin_chunks: Iterable[bytes] | None = None,
) -> Intake:
    """Construct an :class:`Intake` from raw input.

    The function is the single chokepoint for all inbound material. Callers may
    pass:

    * ``str``  — a literal body
    * ``bytes`` — UTF-8 / GBK encoded body (best-effort decoding)
    * ``Path`` — path to a text file (read with the same encoding fallback)
    * ``None``  — read from stdin until EOF (interactive / piped input)

    ``stdin_chunks`` is for testing — pass an iterable of bytes and ``raw``
    must be ``None``.
    """

    if source not in _VALID_SOURCES:
        raise ValueError(
            f"invalid source {source!r}; expected one of {sorted(_VALID_SOURCES)}"
        )

    if raw is None:
        if stdin_chunks is not None:
            raw_bytes = b"".join(stdin_chunks)
        else:
            raw_bytes = sys.stdin.buffer.read()
    elif isinstance(raw, Path):
        raw_bytes = raw.read_bytes()
    elif isinstance(raw, bytes):
        raw_bytes = raw
    elif isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    else:
        raise TypeError(f"unsupported raw type: {type(raw).__name__}")

    raw_text = _decode_text(raw_bytes)
    raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    intake_uuid = _stable_uuid(source, raw_sha256, message_id)
    subject = _derive_subject(raw_text)
    return Intake(
        intake_uuid=intake_uuid,
        source=source,
        message_id=message_id,
        subject=subject,
        raw_text=raw_text,
        raw_sha256=raw_sha256,
        received_at=datetime.now(timezone.utc),
        extra=dict(extra) if extra else {},
    )


# ---------------------------------------------------------------------------
# IMAP / .eml helper
# ---------------------------------------------------------------------------


def normalize_email_intake(
    eml_bytes: bytes | Path,
    *,
    fallback_source: str = "imap",
) -> Intake:
    """Parse a ``.eml`` byte blob and convert it to an :class:`Intake`.

    The email parser is the standard-library ``email`` package — no extra
    dependencies. It extracts:

    * ``Message-ID`` header → ``Intake.message_id`` (idempotency key for the
      IMAP / mailbox re-delivery path; one upstream email → one ticket);
    * ``Subject`` header → ``Intake.extra["subject_header"]`` (preserved even
      when the body is a different content-type so the dashboard can show the
      original ask);
    * the body (best-effort text/plain; falls back to text/html stripped of
      tags when no plain part is present) → ``Intake.raw_text``;
    * ``From`` / ``To`` / ``Date`` → ``Intake.extra`` (so the audit trail
      records who paged whom, when).

    The function is deterministic: two calls with the same ``eml_bytes``
    produce the same ``Intake`` (the SHA-256 over the *raw* bytes is the
    fingerprint, so re-saving the same mailbox is a no-op).
    """

    if isinstance(eml_bytes, Path):
        raw_bytes = eml_bytes.read_bytes()
    else:
        raw_bytes = bytes(eml_bytes)

    # ``email.policy.default`` decodes RFC 2047 (and bare UTF-8) header
    # bytes into native ``str`` for us; without it, ``msg.get("Subject")``
    # returns a ``email.header.Header`` whose ``__str__`` falls back to
    # latin-1 and mangles Chinese characters. Default policy is the
    # modern, recommended path.
    msg = email.message_from_bytes(raw_bytes, policy=_email_default_policy)

    message_id = (msg.get("Message-ID") or "").strip() or None
    subject_header = _decode_mime_header(msg.get("Subject") or "")
    from_header = _decode_mime_header(msg.get("From") or "")
    to_header = _decode_mime_header(msg.get("To") or "")
    date_header = (msg.get("Date") or "").strip()

    body = _extract_body(msg)
    extra = {
        "subject_header": subject_header,
        "from": from_header,
        "to": to_header,
        "date": date_header,
    }

    return normalize_intake(
        raw=body,
        source=fallback_source,
        message_id=message_id,
        extra=extra,
    )


def _decode_mime_header(value: str) -> str:
    """Decode an RFC 2047 encoded header (``=?utf-8?b?...?=``)."""

    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - malformed header fallback
        return value


def _extract_body(msg: email.message.Message) -> str:
    """Pull the best plain-text representation out of an email ``Message``.

    Preference order: ``text/plain`` parts (joined), then a tag-stripped
    ``text/html``, then a base64 fallback of the first non-multipart
    payload.
    """

    plain_parts: list[str] = []
    html_parts: list[str] = []
    for part in msg.walk():
        ctype = (part.get_content_type() or "").lower()
        disp = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disp:
            continue
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        if ctype == "text/plain":
            try:
                plain_parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
            except LookupError:
                plain_parts.append(payload.decode("utf-8", errors="replace"))
        elif ctype == "text/html":
            try:
                html_parts.append(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
            except LookupError:
                html_parts.append(payload.decode("utf-8", errors="replace"))
    if plain_parts:
        return "\n".join(p.strip() for p in plain_parts if p.strip())
    if html_parts:
        joined = "\n".join(html_parts)
        return _strip_html_tags(joined)
    # multipart/* with no text/* part — return the raw bytes decoded
    fallback = msg.get_payload(decode=True) or b""
    try:
        return fallback.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<script.*?</script>", re.DOTALL | re.IGNORECASE)
_STYLE_RE = re.compile(r"<style.*?</style>", re.DOTALL | re.IGNORECASE)


def _strip_html_tags(html: str) -> str:
    """Very small HTML → text converter, sufficient for hospital text emails."""

    html = _SCRIPT_RE.sub(" ", html)
    html = _STYLE_RE.sub(" ", html)
    # Drop tags
    text = _TAG_RE.sub(" ", html)
    # Decode common entities; the rest are left as-is (Chinese hospital
    # mailers rarely use named entities beyond &nbsp; / &amp;).
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
    )
    # Collapse whitespace
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _decode_text(raw_bytes: bytes) -> str:
    """Decode ``raw_bytes`` to text, preferring UTF-8 and falling back to GBK.

    A 2-byte BOM marks UTF-16/UTF-8-BOM; we strip it. CRLF and stray trailing
    whitespace are normalized so downstream keyword matching is stable.
    """

    text: str
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        text = raw_bytes[3:].decode("utf-8", errors="replace")
    elif raw_bytes.startswith(b"\xff\xfe") or raw_bytes.startswith(b"\xfe\xff"):
        text = raw_bytes.decode("utf-16", errors="replace")
    else:
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("gbk", errors="replace")
    # normalize line endings + collapse trailing whitespace per line
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    return "\n".join(lines).strip("\n")


def _derive_subject(raw_text: str, limit: int = 120) -> str:
    """Pull a short subject out of the raw text.

    Heuristic: first non-blank line, clipped to ``limit`` chars. If the line
    itself is too long or absent, fall back to the first ``limit`` chars of
    the body with an ellipsis.
    """

    if not raw_text:
        return "(空)"
    for chunk in _SUBJECT_SPLIT.split(raw_text):
        cleaned = _WHITESPACE.sub(" ", chunk).strip()
        if cleaned:
            if len(cleaned) <= limit:
                return cleaned
            return cleaned[: limit - 1].rstrip() + "…"
    # body had no newlines
    snippet = _WHITESPACE.sub(" ", raw_text).strip()
    if not snippet:
        return "(空)"
    if len(snippet) <= limit:
        return snippet
    return snippet[: limit - 1].rstrip() + "…"


def _stable_uuid(source: str, raw_sha256: str, message_id: str | None) -> str:
    """Derive a UUIDv4-shaped string from the canonical fields.

    We keep the existing UUIDv4 format so the ``intake_uuid`` column type
    (``VARCHAR(64)``) and downstream tooling stay happy. Two equivalent inputs
    produce the same UUID, giving us idempotent re-ingest.
    """

    h = hashlib.sha256()
    h.update(source.encode("utf-8"))
    h.update(b"|")
    h.update(raw_sha256.encode("utf-8"))
    h.update(b"|")
    h.update((message_id or "").encode("utf-8"))
    digest = h.digest()
    # Format as UUIDv4 (random) — set version + variant bits per RFC 4122 §4.4.
    b = bytearray(digest[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(b)))


__all__ = ["Intake", "normalize_email_intake", "normalize_intake"]
