"""HTTP intake — ``POST /intake`` exposes the same ingest pipeline to a JSON client.

Why an HTTP route in addition to the CLI?
----------------------------------------
A bedside tablet kiosk, a vendor's vendor portal, or a self-hosted
script on an engineer's machine can ``curl -X POST`` a new ticket
without having to write a file or pipe stdin. The body shape is
deliberately tiny — ``raw_text`` (the report) plus optional
``subject`` and ``attachments_meta`` (filename list) — and the
response is the canonical ticket row.

Auth model
----------
The route is bearer-token protected via :class:`Settings.HTTP_INGEST_TOKEN`.
A missing or wrong token is a hard ``401``; the request never reaches the
classifier. The token comes from the operator's ``.env`` so a real
deployment can rotate it without code changes.

Idempotency
-----------
Clients may send ``X-Request-ID`` (or ``request_id`` in the body); we
copy it into ``Intake.message_id`` and the rest of the pipeline's
``(source, message_id)`` UNIQUE index makes a repeat POST a no-op.
This is what allows mobile clients to safely retry on flaky Wi-Fi.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from itops.common.credentials import load_settings
from itops.common.db import init_db
from itops.common.errors import ExitCode
from itops.ticket.ingest import normalize_intake
from itops.ticket.store import TicketRepository

log = logging.getLogger("itops.intake.http")

router = APIRouter(prefix="", tags=["intake"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class IntakeRequest(BaseModel):
    """JSON body for ``POST /intake``.

    The contract is intentionally minimal so a vendor portal or a kiosk
    can ``curl`` it without an SDK. ``raw_text`` is required; the rest
    are best-effort metadata.
    """

    raw_text: str = Field(..., min_length=1, max_length=32_000)
    subject: str | None = Field(default=None, max_length=200)
    attachments_meta: list[dict[str, Any]] = Field(default_factory=list)
    request_id: str | None = Field(default=None, max_length=200)
    contact: str | None = Field(default=None, max_length=200)
    source_tag: str | None = Field(default=None, max_length=80)


class IntakeResponse(BaseModel):
    """JSON response. ``status`` mirrors :class:`Ticket.status`."""

    ticket_id: int
    intake_uuid: str
    status: str
    source: str
    message_id: str | None
    duplicate: bool
    received_at: str


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------


def _check_bearer(authorization: str | None) -> None:
    """Validate ``Authorization: Bearer <token>`` against ``HTTP_INGEST_TOKEN``.

    Raises :class:`HTTPException` 401 on any mismatch. We compare with
    ``compare_digest`` to avoid timing attacks — even though the threat
    is low (the token is operator-controlled, not user-supplied), the
    principle is cheap to apply.
    """

    import hmac

    settings = load_settings()
    expected = settings.HTTP_INGEST_TOKEN or ""
    if not expected:
        # No token configured → 503, not 401. A "missing token" case is
        # a deployment bug, not an attacker; the operator should see a
        # different code so they can grep their config.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="HTTP_INGEST_TOKEN not configured on server",
        )
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header must be 'Bearer <token>'",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@router.post("/intake", response_model=IntakeResponse, status_code=status.HTTP_201_CREATED)
def post_intake(
    body: IntakeRequest,
    request: Request,
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> IntakeResponse:
    """Ingest one ticket from a JSON client.

    Side-effects (in order):

    1. Authenticate against ``HTTP_INGEST_TOKEN`` — 401 on mismatch.
    2. Build the :class:`Intake` via the shared :func:`normalize_intake`
       chokepoint so ``(source, message_id)`` idempotency holds.
    3. Persist via :class:`TicketRepository.create` (idempotent on
       ``intake_uuid`` *and* ``(source, message_id)``).
    4. Return the canonical ticket row; second POST with the same
       ``X-Request-ID`` returns the original row with ``duplicate=True``
       and ``201`` (not ``409``) so the client's retry logic is
       trivial.

    We deliberately do **not** call the classifier / state machine here.
    The CLI ``python -m itops ticket ingest`` is the place where the
    rule-based classifier runs; the HTTP route is a transport and the
    classifier runs in a separate worker (Task 12). Splitting the
    ingest boundary this way keeps the HTTP path cheap so a vendor
    portal cannot accidentally DoS the LLM gateway.
    """

    started = time.monotonic()
    _check_bearer(authorization)
    init_db()

    # The Message-ID surrogate. Preference order:
    #   1. X-Request-ID header (preferred — operators set it from logs)
    #   2. body.request_id (legacy / convenience)
    message_id = x_request_id or body.request_id

    extra: dict[str, str] = {}
    if body.subject:
        extra["subject_header"] = body.subject
    if body.contact:
        extra["contact"] = body.contact
    if body.source_tag:
        extra["source_tag"] = body.source_tag
    if body.attachments_meta:
        # Keep the field shallow: a comma-separated filename list. We
        # do not save the actual binaries here — that is a Phase 4+
        # file-storage task. The intake just records "what was
        # attached" so the operator can match the binary later.
        try:
            names = [
                str(item.get("name", ""))
                for item in body.attachments_meta
                if isinstance(item, dict)
            ]
            extra["attachments"] = ",".join(n for n in names if n)
        except Exception:  # noqa: BLE001
            extra["attachments"] = ""

    intake = normalize_intake(
        raw=body.raw_text,
        source="http",
        message_id=message_id,
        extra=extra,
    )

    # Check whether a prior POST has already created the row. This is
    # the cheap pre-flight; the repository would no-op anyway, but
    # checking up-front lets us flag ``duplicate=True`` in the response
    # so the client knows "I don't need to retry, the server already
    # has it".
    repo = TicketRepository()
    existing = repo.get_by_intake_uuid(intake.intake_uuid) if message_id is None else None
    if existing is None and intake.message_id:
        existing = repo.get_by_message_id("http", intake.message_id)

    duplicate = existing is not None
    if existing is None:
        row = repo.create(intake, status="intake")
        ticket_id = row.id or 0
        log_status = "created"
    else:
        row = existing
        ticket_id = row.id or 0
        log_status = "duplicate"

    # Optional: publish to SSE so the live dashboard updates without
    # the next poll. This is the *only* place we touch the broadcaster
    # from the HTTP path; if the broadcaster isn't ready (it usually
    # is, but tests may not wire it) the failure is swallowed so a
    # broken dashboard never breaks ingest.
    try:
        broadcaster = getattr(request.app.state, "broadcaster", None)
        if broadcaster is not None and hasattr(broadcaster, "publish"):
            broadcaster.publish(
                {
                    "type": "ticket.upserted",
                    "ticket_id": ticket_id,
                    "intake_uuid": intake.intake_uuid,
                    "source": "http",
                    "duplicate": duplicate,
                }
            )
    except Exception:  # noqa: BLE001
        log.debug("sse publish failed (ignored)", exc_info=True)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "http intake: %s ticket_id=%s message_id=%s elapsed_ms=%d",
        log_status, ticket_id, intake.message_id, elapsed_ms,
    )

    return IntakeResponse(
        ticket_id=ticket_id,
        intake_uuid=intake.intake_uuid,
        status=row.status,
        source="http",
        message_id=intake.message_id,
        duplicate=duplicate,
        received_at=intake.received_at.isoformat(),
    )


@router.get("/intake/_schema")
def intake_schema() -> dict[str, Any]:
    """Lightweight schema endpoint — useful for first-time clients.

    Returns the JSON shape that ``POST /intake`` accepts and the bearer
    auth contract. We don't depend on ``pydantic.json_schema`` here so
    this stays compatible with the rest of the project.
    """

    return {
        "method": "POST",
        "path": "/intake",
        "content_type": "application/json",
        "auth": "Authorization: Bearer <HTTP_INGEST_TOKEN>",
        "idempotency": "X-Request-ID header (preferred) or body.request_id",
        "body": {
            "raw_text": "string, required, ≤ 32 KB",
            "subject": "string, optional",
            "attachments_meta": "array of {name, content_type}, optional",
            "request_id": "string, optional",
            "contact": "string, optional",
            "source_tag": "string, optional",
        },
        "response": IntakeResponse.model_json_schema(),
    }


__all__ = ["router", "IntakeRequest", "IntakeResponse", "_check_bearer"]
