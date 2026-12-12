"""Pydantic settings: every .env-backed configuration for hospital-it-ops.

The :class:`AppSettings` model is the single source of truth for all
runtime configuration. Fields mirror ``.env.example`` one-to-one so the
two files can be diffed visually. Defaults are chosen so a fresh
checkout with no ``.env`` can still pass the test suite — every test
sets ``DB_PATH`` via conftest and the few keys it needs via monkeypatch,
and component-level modules (e.g. :mod:`itops.ticket.intake_imap`)
raise their own errors when their specific creds are absent.

Boot-time enforcement of *required* credentials lives in
:func:`itops.common.credentials.load_credentials` (separate concern
from the field schema) and is invoked at the top of
:func:`itops.__main__.main`. The FastAPI app's lifespan intentionally
calls ``load_credentials(strict=False)`` so /healthz can serve even
when the model gateway is unconfigured.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """All .env-backed settings for hospital-it-ops.

    Field order mirrors ``.env.example`` so the two files can be diffed
    visually. Numeric / boolean fields have safe defaults; empty string
    defaults mark credentials that must be supplied before the relevant
    component starts.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ─── IMAP IDLE intake (P1) ────────────────────────────────────────
    IMAP_HOST: str = ""
    IMAP_PORT: int = 993
    IMAP_USER: str = ""
    IMAP_PASS: str = ""
    IMAP_POLL_INTERVAL: int = 30
    IMAP_FOLDER: str = "INBOX"

    # ─── HTTP intake (P1) ─────────────────────────────────────────────
    HTTP_INGEST_TOKEN: str = ""

    # ─── Webhook intake (P1) ──────────────────────────────────────────
    WECOM_BOT_TOKEN: str = ""

    # ─── MLLP channel (P2) ────────────────────────────────────────────
    MLLP_HOST: str = "127.0.0.1"
    MLLP_PORT: int = 9998
    MLLP_REMOTE_HOST: str = ""
    MLLP_KEEPALIVE_SEC: int = 30
    MLLP_ACK_TIMEOUT_SEC: int = 10

    # ─── FHIR R4 client (P2) ──────────────────────────────────────────
    FHIR_BASE_URL: str = ""
    FHIR_AUTH_URL: str = ""
    FHIR_TOKEN: str = ""
    FHIR_OAUTH_CLIENT_ID: str = ""
    FHIR_OAUTH_CLIENT_SECRET: str = ""

    # ─── Model gateway (OpenAI-compatible) ───────────────────────────
    # Critical: defaults are empty so the credential gate in
    # :mod:`itops.common.credentials` can detect "not configured" and
    # refuse to boot. Set via .env or process env.
    MODEL_BASE_URL: str = ""
    MODEL_API_KEY: str = ""
    MODEL_NAME: str = ""
    MODEL_TIMEOUT: int = 30
    MODEL_MAX_RETRIES: int = 2

    # ─── SMTP outbound (mailer drafts) ────────────────────────────────
    SMTP_HOST: str = ""
    SMTP_PORT: int = 465
    SMTP_USER: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM: str = ""
    SMTP_USE_SSL: bool = True

    # ─── Outbound notify / watch ──────────────────────────────────────
    NOTIFY_WEBHOOK_URL: str = ""
    WATCH_LOG_PATHS: str = ""

    # ─── Storage ──────────────────────────────────────────────────────
    # Critical: empty default so the credential gate refuses to boot
    # when no DB_PATH has been configured. Tests set this via conftest.
    DB_PATH: str = ""

    # ─── Dashboard / service port ─────────────────────────────────────
    DASHBOARD_HOST: str = "127.0.0.1"
    DASHBOARD_PORT: int = 8080

    # ─── Weekly report cron ──────────────────────────────────────────
    WEEKLY_REPORT_DAY: int = 4
    WEEKLY_REPORT_HOUR: int = 17
    WEEKLY_REPORT_MINUTE: int = 0

    # ─── Channel self-heal parameters ────────────────────────────────
    RESUME_BACKOFF_INITIAL: int = 60
    RESUME_BACKOFF_MAX: int = 300
    RESUME_DAEMON_INTERVAL: int = 60

    # ─── Security / PII ───────────────────────────────────────────────
    PII_HASH_SALT: str = "change-me-in-production"


__all__ = ["AppSettings"]
