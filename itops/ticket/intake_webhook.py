"""企业微信群机器人回调 → 工单入站。

The route is mounted at ``POST /webhook/wecom`` and accepts the
callback payload that 腾讯企业微信 / 飞书 (Lark) / 钉钉 pushes when
someone @-mentions the bot in a group chat. The body is JSON with a
``msg_type`` (typically ``text`` or ``markdown``) and a ``msg_id``
that we use as the idempotency key.

We **do not** attempt to verify the platform's outbound signature here
— the bot token is shared with the dashboard's "send to group" button
and is treated as a shared secret between hospital WeChat Work and
this service. A reverse-proxy ACL or a network-zone allowlist is the
intended enforcement boundary (see spec.md §"Webhook 受信面").
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from itops.common.credentials import load_settings
from itops.common.db import init_db
from itops.ticket.ingest import normalize_intake
from itops.ticket.store import TicketRepository

log = logging.getLogger("itops.intake.webhook")

router = APIRouter(prefix="", tags=["webhook"])


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class WebhookChatMessage(BaseModel):
    """``chat`` (group) message payload.

    We support both the "named" shape that 飞书/Lark uses and the
    "raw" shape that 企业微信 uses. Either way we end up with
    ``content`` (the message text) and ``sender_id`` / ``sender_name``.
    """

    chat_id: str | None = None
    chat_type: str | None = None
    sender_id: str | None = None
    sender_name: str | None = None
    content: str | None = None
    msg_id: str | None = None
    msg_type: str | None = None
    create_time: int | None = None


class WebhookRequest(BaseModel):
    """Top-level Webhook payload.

    Mirrors the shape of :class:`WebhookChatMessage` but with a
    nested ``message`` object so we accept both flat and nested forms
    (different platforms disagree on this).
    """

    msg_type: str | None = None
    msg_id: str | None = None
    content: str | None = None
    sender_id: str | None = None
    sender_name: str | None = None
    chat_id: str | None = None
    chat_type: str | None = None
    create_time: int | None = None
    # Optional: some platforms (Lark "url_verification") challenge us
    # with a one-shot token. We mirror it back so the platform trusts
    # the callback URL.
    challenge: str | None = None
    token: str | None = None
    # Nested form
    message: WebhookChatMessage | None = None


class WebhookResponse(BaseModel):
    ticket_id: int
    intake_uuid: str
    status: str
    source: str
    message_id: str | None
    duplicate: bool
    received_at: str
    # Echoed back when the platform challenges us (url_verification).
    challenge: str | None = None


# ---------------------------------------------------------------------------
# Auth helper
# ---------------------------------------------------------------------------


def _check_wecom_signature(
    *,
    body_bytes: bytes,
    timestamp: str | None,
    nonce: str | None,
    signature: str | None,
) -> None:
    """Validate the 企业微信 outbound signature.

    Signature = sha1(sort([WECOM_BOT_TOKEN, timestamp, nonce]).join(""))
    See https://developer.work.weixin.qq.com/document/path/91770 for
    the canonical algorithm. We *only* enforce this when the operator
    has set :class:`Settings.WECOM_BOT_TOKEN`; an empty token (dev
    mode) means we accept all incoming payloads and log a warning.
    """

    settings = load_settings()
    token = settings.WECOM_BOT_TOKEN or ""
    if not token:
        log.warning(
            "wecom webhook: WECOM_BOT_TOKEN not configured; "
            "all callbacks are accepted (dev mode)"
        )
        return
    if not (timestamp and nonce and signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing signature headers",
        )
    items = sorted([token, timestamp, nonce])
    expected = hashlib.sha1("".join(items).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="bad signature",
        )


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _extract_message(req: WebhookRequest) -> tuple[str | None, str, str | None, str | None, str | None]:
    """Normalise both flat and nested webhook shapes to a 5-tuple.

    Returns ``(msg_id, content, sender_id, sender_name, chat_id)`` so
    the route body stays trivial.
    """

    if req.message is not None and (req.message.content or req.message.msg_id):
        return (
            req.message.msg_id or req.msg_id,
            req.message.content or req.content or "",
            req.message.sender_id or req.sender_id,
            req.message.sender_name or req.sender_name,
            req.message.chat_id or req.chat_id,
        )
    return (
        req.msg_id,
        req.content or "",
        req.sender_id,
        req.sender_name,
        req.chat_id,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post(
    "/webhook/wecom",
    response_model=WebhookResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_wecom(
    request: Request,
    x_wecom_timestamp: str | None = Header(default=None, alias="X-Wecom-Timestamp"),
    x_wecom_nonce: str | None = Header(default=None, alias="X-Wecom-Nonce"),
    x_wecom_signature: str | None = Header(default=None, alias="X-Wecom-Signature"),
) -> WebhookResponse:
    """企业微信 / 飞书 / 钉钉 回调入站。

    1. URL verification (``challenge`` in the body) → echo back, no DB write.
    2. Real message → parse, normalise via the same chokepoint, persist
       through :class:`TicketRepository.create` (idempotent on the
       platform's ``msg_id``).
    3. Optional signature check via :func:`_check_wecom_signature`
       when :class:`Settings.WECOM_BOT_TOKEN` is configured.
    """

    started = time.monotonic()
    raw = (await request.body()) or b""
    try:
        payload: dict[str, Any] = json.loads(raw or b"{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid JSON: {exc.msg}",
        ) from exc

    try:
        req = WebhookRequest.model_validate(payload)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"bad webhook payload: {exc}",
        ) from exc

    # URL verification handshake (Lark / 钉钉 / 企业微信) — the platform
    # sends a one-shot challenge **before** any signature is in play.
    # We must echo it back unauthenticated, otherwise the platform
    # never marks the callback URL as verified and never delivers
    # real messages.
    if req.challenge and not (req.content or req.message):
        return WebhookResponse(
            ticket_id=0,
            intake_uuid="",
            status="challenge",
            source="webhook",
            message_id=None,
            duplicate=False,
            received_at="",
            challenge=req.challenge,
        )

    # Signature check (only after the URL verification handshake) so
    # the platform's pre-auth challenge isn't blocked by 401.
    _check_wecom_signature(
        body_bytes=raw,
        timestamp=x_wecom_timestamp,
        nonce=x_wecom_nonce,
        signature=x_wecom_signature,
    )

    msg_id, content, sender_id, sender_name, chat_id = _extract_message(req)
    if not content or not content.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="empty content",
        )

    init_db()
    extra: dict[str, str] = {
        "chat_id": str(chat_id or ""),
        "sender_id": str(sender_id or ""),
        "sender_name": str(sender_name or ""),
        "msg_type": str(req.msg_type or (req.message.msg_type if req.message else "") or ""),
        "platform": "wecom",
    }
    if req.create_time:
        extra["create_time"] = str(req.create_time)

    intake = normalize_intake(
        raw=content,
        source="webhook",
        message_id=msg_id,
        extra=extra,
    )

    repo = TicketRepository()
    existing = None
    if intake.message_id:
        existing = repo.get_by_message_id("webhook", intake.message_id)
    if existing is None:
        existing = repo.get_by_intake_uuid(intake.intake_uuid)
    duplicate = existing is not None
    if existing is None:
        row = repo.create(intake, status="intake")
    else:
        row = existing

    try:
        broadcaster = getattr(request.app.state, "broadcaster", None)
        if broadcaster is not None and hasattr(broadcaster, "publish"):
            broadcaster.publish(
                {
                    "type": "ticket.upserted",
                    "ticket_id": row.id or 0,
                    "intake_uuid": intake.intake_uuid,
                    "source": "webhook",
                    "duplicate": duplicate,
                }
            )
    except Exception:  # noqa: BLE001
        log.debug("sse publish failed (ignored)", exc_info=True)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "webhook intake: %s ticket_id=%s msg_id=%s chat=%s sender=%s elapsed_ms=%d",
        "duplicate" if duplicate else "created",
        row.id, msg_id, chat_id, sender_name, elapsed_ms,
    )

    return WebhookResponse(
        ticket_id=row.id or 0,
        intake_uuid=intake.intake_uuid,
        status=row.status,
        source="webhook",
        message_id=intake.message_id,
        duplicate=duplicate,
        received_at=intake.received_at.isoformat(),
    )


@router.get("/webhook/_schema")
def webhook_schema() -> dict[str, Any]:
    """Schema endpoint, mirrors :func:`itops.ticket.intake_http.intake_schema`."""

    return {
        "method": "POST",
        "path": "/webhook/wecom",
        "content_type": "application/json",
        "auth": "X-Wecom-Signature (sha1 over sorted [token, timestamp, nonce])",
        "idempotency": "msg_id field in the body",
        "body": {
            "msg_type": "string, 'text' or 'markdown'",
            "msg_id": "string, idempotency key",
            "content": "string, the message body (markdown allowed)",
            "sender_id": "string, optional",
            "sender_name": "string, optional",
            "chat_id": "string, optional",
            "chat_type": "string, 'group' / 'single'",
            "create_time": "int (epoch ms), optional",
            "challenge": "string, url-verification token (echoed back)",
        },
        "response": WebhookResponse.model_json_schema(),
    }


__all__ = [
    "router",
    "WebhookRequest",
    "WebhookResponse",
    "_check_wecom_signature",
    "_extract_message",
]
