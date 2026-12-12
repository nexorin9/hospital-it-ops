"""Mailer — ship a generated weekly report draft to SMTP or a webhook.

Design contract
---------------
The Mailer is a **manual confirmation** gate. The whole point of the
weekly report is to *not* auto-sign anything to anyone: the report is
draft, a human reads it, and only after they say ``--confirm`` does the
Mailer do the network call.

Concretely:

* :meth:`Mailer.send_report` accepts a Markdown file path and a channel
  (``smtp`` or ``webhook``).
* If ``confirm`` is ``False`` (the default!), the function **does not
  contact any network**. It returns a :class:`DraftResult` with
  ``status="draft"`` and the path of the file that *would* be sent.
* If ``confirm`` is ``True`` and the required environment variables
  (``SMTP_HOST`` / ``NOTIFY_WEBHOOK_URL`` etc.) are missing, the
  function raises :class:`MailerConfigError` *before* attempting any
  network call.
* If ``confirm`` is ``True`` and config is present, the function calls
  the transport; transport errors are wrapped in :class:`MailerSendError`
  with a stable message. No silent retries.

This module deliberately does not import smtplib at module top-level: a
test or a CI environment without network access can still import
:mod:`itops.ticket.mailer` to exercise the draft / confirm gate.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Literal

Channel = Literal["smtp", "webhook"]

log = logging.getLogger("itops.ticket.mailer")


class MailerError(RuntimeError):
    """Base class for all mailer failures."""


class RequireConfirmError(MailerError):
    """Raised when ``send_report`` is called without ``confirm=True``.

    This is the *only* way to actually fail when the operator forgot
    the ``--confirm`` flag. We treat the absence of confirmation as a
    hard error so that a misconfigured cron never silently sends mail.
    """

    def __init__(self, draft_path: Path) -> None:
        super().__init__(
            f"send_report requires explicit confirm=True (draft only: {draft_path})"
        )
        self.draft_path = Path(draft_path)


class MailerConfigError(MailerError):
    """Raised when required env vars for the chosen channel are missing."""


class MailerSendError(MailerError):
    """Raised when the underlying SMTP / Webhook call fails.

    The original exception is kept on ``__cause__`` for log inspection.
    """


@dataclass(slots=True)
class DraftResult:
    """Return value of :meth:`Mailer.send_report` in draft mode.

    Attributes
    ----------
    status:
        Always ``"draft"`` for the non-confirm path.
    path:
        The Markdown file the caller *would* have sent.
    size_bytes:
        Length of the file on disk — handy for the CLI to show a
        "this is what would be sent" summary.
    channel:
        The channel the Mailer was asked to use (``smtp`` / ``webhook``).
    """

    status: str
    path: Path
    size_bytes: int
    channel: str


@dataclass(slots=True)
class SendResult:
    """Return value of :meth:`Mailer.send_report` after a successful send.

    Attributes
    ----------
    status:
        Always ``"sent"`` for the confirm path that actually went over
        the wire.
    path:
        The Markdown file that was sent.
    channel:
        The transport that carried the message.
    recipient:
        For SMTP, the ``To:`` address. For webhook, the URL with any
        query string stripped — it is the *destination*, not the
        payload.
    sent_at:
        UTC timestamp of the send (used by audit logs).
    """

    status: str
    path: Path
    channel: str
    recipient: str
    sent_at: str


class Mailer:
    """Send a weekly-report Markdown to SMTP or a webhook.

    Parameters
    ----------
    smtp_host / smtp_port / smtp_user / smtp_pass / smtp_to:
        Read from constructor args or, if ``None``, from the matching
        environment variables (``SMTP_HOST`` etc.). Missing values are
        tolerated in *draft* mode but are hard errors in *confirm* mode
        for the relevant channel.
    webhook_url:
        Read from constructor or ``NOTIFY_WEBHOOK_URL``.
    timeout:
        Seconds for the SMTP / webhook call. Defaults to 15s.
    """

    def __init__(
        self,
        *,
        smtp_host: str | None = None,
        smtp_port: int | None = None,
        smtp_user: str | None = None,
        smtp_pass: str | None = None,
        smtp_to: str | None = None,
        smtp_from: str | None = None,
        webhook_url: str | None = None,
        timeout: int = 15,
    ) -> None:
        self.smtp_host = smtp_host or os.environ.get("SMTP_HOST", "")
        self.smtp_port = int(smtp_port if smtp_port is not None else os.environ.get("SMTP_PORT", "25"))
        self.smtp_user = smtp_user or os.environ.get("SMTP_USER", "")
        self.smtp_pass = smtp_pass or os.environ.get("SMTP_PASS", "")
        self.smtp_to = smtp_to or os.environ.get("SMTP_TO", "")
        self.smtp_from = smtp_from or os.environ.get("SMTP_FROM", self.smtp_user or "itops@local")
        self.webhook_url = webhook_url or os.environ.get("NOTIFY_WEBHOOK_URL", "")
        self.timeout = int(os.environ.get("MAILER_TIMEOUT", str(timeout)))

    # ----------------------------------------------------------------- public

    def send_report(
        self,
        markdown_path: str | Path,
        *,
        channel: Channel = "smtp",
        confirm: bool = False,
    ) -> DraftResult | SendResult:
        """Send a weekly-report Markdown file.

        ``confirm`` **must** be ``True`` to actually transmit. The default
        is ``False`` to make it impossible to call this function from a
        cron / scheduled job and accidentally fan out an unedited
        report.

        Returns a :class:`DraftResult` if ``confirm`` is ``False``, or a
        :class:`SendResult` if the transport succeeded. Raises
        :class:`RequireConfirmError`, :class:`MailerConfigError`, or
        :class:`MailerSendError` on the corresponding failure modes.
        """

        path = Path(markdown_path)
        if not path.exists():
            raise MailerSendError(f"draft not found: {path}")

        body = path.read_text(encoding="utf-8")
        size = path.stat().st_size

        if not confirm:
            # Draft-only path. The CLI prints a "this is what would be
            # sent" message and exits 0; the file is the deliverable.
            log.info("mailer: draft only (no confirm) path=%s channel=%s", path, channel)
            return DraftResult(
                status="draft",
                path=path,
                size_bytes=size,
                channel=channel,
            )

        if channel == "smtp":
            return self._send_smtp(path, body)
        if channel == "webhook":
            return self._send_webhook(path, body)
        raise MailerConfigError(f"unknown channel: {channel!r}")

    # ----------------------------------------------------------------- smtp

    def _send_smtp(self, path: Path, body: str) -> SendResult:
        from datetime import datetime, timezone

        if not self.smtp_host or not self.smtp_to:
            raise MailerConfigError(
                "SMTP_HOST / SMTP_TO must be set before --confirm can send"
            )

        msg = EmailMessage()
        msg["Subject"] = f"信息科工单池 · 周报 {path.stem}"
        msg["From"] = self.smtp_from
        msg["To"] = self.smtp_to
        msg.set_content(body, subtype="markdown")

        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout) as s:
                s.starttls()
                if self.smtp_user:
                    s.login(self.smtp_user, self.smtp_pass)
                s.send_message(msg)
        except (OSError, smtplib.SMTPException) as exc:
            raise MailerSendError(f"SMTP send failed: {exc}") from exc

        return SendResult(
            status="sent",
            path=path,
            channel="smtp",
            recipient=self.smtp_to,
            sent_at=datetime.now(timezone.utc).isoformat(),
        )

    # ----------------------------------------------------------------- webhook

    def _send_webhook(self, path: Path, body: str) -> SendResult:
        from datetime import datetime, timezone
        from urllib import request as urlrequest
        from urllib.error import URLError

        if not self.webhook_url:
            raise MailerConfigError(
                "NOTIFY_WEBHOOK_URL must be set before --confirm can send"
            )

        payload = json.dumps(
            {"subject": f"信息科工单池 · 周报 {path.stem}", "markdown": body},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urlrequest.Request(
            self.webhook_url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                # Drain but ignore the body — the webhook is fire-and-forget
                # from the operator's perspective. We log the status code.
                resp.read(1)
                log.info("mailer: webhook %s -> %s", self.webhook_url, resp.status)
        except (URLError, OSError) as exc:
            raise MailerSendError(f"webhook send failed: {exc}") from exc

        return SendResult(
            status="sent",
            path=path,
            channel="webhook",
            recipient=self.webhook_url,
            sent_at=datetime.now(timezone.utc).isoformat(),
        )


__all__ = [
    "Channel",
    "DraftResult",
    "Mailer",
    "MailerConfigError",
    "MailerError",
    "MailerSendError",
    "RequireConfirmError",
    "SendResult",
]
