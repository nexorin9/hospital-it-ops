"""Cross-cutting: credential gate (Task 28).

The ``.env`` file is the single source of truth for all hospital-it-ops
configuration. Boot-time validation lives in
:func:`itops.common.credentials.load_credentials`; the test below
exercises the full critical-key path and the CLI gate in
:mod:`itops.__main__`.

Tests cover:

* ``AppSettings`` round-trips every field advertised in ``.env.example``.
* ``load_credentials(strict=True)`` raises when any critical key is
  empty and lists *all* missing keys (so the operator can fix them in
  one pass).
* Optional channels (IMAP, SMTP, FHIR) do NOT cause a strict failure
  when empty — they are checked at the per-component boundary instead.
* ``strict=False`` (used by the FastAPI lifespan) never raises.
* ``python -m itops`` returns exit code 2 (CONFIG_MISSING) and prints
  the missing-keys block to stderr when creds are absent.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from itops.common.credentials import (  # noqa: E402
    CRITICAL_KEYS,
    MissingCredentialError,
    load_credentials,
    load_settings,
)
from itops.common.settings import AppSettings  # noqa: E402


# ─── Test data ────────────────────────────────────────────────────────

_COMPLETE_ENV: dict[str, str] = {
    "DB_PATH": "var/state.sqlite",
    "MODEL_BASE_URL": "https://api.openai.com/v1",
    "MODEL_API_KEY": "sk-test-key-12345",
    "MODEL_NAME": "gpt-4o-mini",
}

_ENV_PREFIXES = (
    "DB_", "MODEL_", "IMAP_", "HTTP_", "WECOM_",
    "MLLP_", "FHIR_", "SMTP_", "NOTIFY_", "WATCH_",
    "DASHBOARD_", "WEEKLY_", "RESUME_", "PII_",
)


def _set_env(monkeypatch, mapping: dict[str, str]) -> None:
    for k, v in mapping.items():
        monkeypatch.setenv(k, v)


def _clear_env(monkeypatch) -> None:
    for k in list(os.environ.keys()):
        if k.startswith(_ENV_PREFIXES):
            monkeypatch.delenv(k, raising=False)


# ─── Settings load path ───────────────────────────────────────────────


def test_load_settings_returns_app_settings_instance(monkeypatch):
    """With a complete env, load_settings() returns a populated AppSettings."""

    _set_env(monkeypatch, _COMPLETE_ENV)
    settings = load_settings()
    assert isinstance(settings, AppSettings)
    assert settings.DB_PATH == "var/state.sqlite"
    assert settings.MODEL_API_KEY == "sk-test-key-12345"
    assert settings.MODEL_NAME == "gpt-4o-mini"


def test_load_settings_uses_safe_defaults_when_env_empty(monkeypatch):
    """Without any .env, AppSettings still returns defaults (no exception).

    Critical keys default to empty strings so the credential gate can
    detect "not configured"; numeric / bool / port / host fields keep
    their safe defaults.
    """

    _clear_env(monkeypatch)
    settings = load_settings()
    # Critical keys must be empty so the gate fires on missing creds.
    assert settings.DB_PATH == ""
    assert settings.MODEL_BASE_URL == ""
    assert settings.MODEL_API_KEY == ""
    assert settings.MODEL_NAME == ""
    # Non-credential fields keep their safe defaults.
    assert settings.MLLP_PORT == 9998
    assert settings.IMAP_FOLDER == "INBOX"
    assert settings.SMTP_USE_SSL is True
    assert settings.DASHBOARD_HOST == "127.0.0.1"
    assert settings.PII_HASH_SALT == "change-me-in-production"


def test_load_settings_round_trips_every_env_example_field(monkeypatch):
    """Every field advertised in .env.example round-trips through AppSettings."""

    _set_env(monkeypatch, {
        **_COMPLETE_ENV,
        "IMAP_HOST": "imap.example.com",
        "IMAP_PORT": "143",
        "IMAP_USER": "ops@example.com",
        "IMAP_PASS": "secret",
        "IMAP_POLL_INTERVAL": "60",
        "IMAP_FOLDER": "Tickets",
        "HTTP_INGEST_TOKEN": "tok-http",
        "WECOM_BOT_TOKEN": "tok-wecom",
        "MLLP_HOST": "0.0.0.0",
        "MLLP_PORT": "9999",
        "MLLP_REMOTE_HOST": "his.example.com",
        "MLLP_KEEPALIVE_SEC": "45",
        "MLLP_ACK_TIMEOUT_SEC": "15",
        "FHIR_BASE_URL": "https://fhir.example.com/r4",
        "FHIR_AUTH_URL": "https://fhir.example.com/oauth2/token",
        "FHIR_TOKEN": "tok-fhir",
        "FHIR_OAUTH_CLIENT_ID": "fhir-client",
        "FHIR_OAUTH_CLIENT_SECRET": "fhir-secret",
        "MODEL_TIMEOUT": "60",
        "MODEL_MAX_RETRIES": "3",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_PORT": "587",
        "SMTP_USER": "ops@example.com",
        "SMTP_PASS": "smtp-secret",
        "SMTP_FROM": "ops@example.com",
        "SMTP_USE_SSL": "false",
        "NOTIFY_WEBHOOK_URL": "https://notify.example.com/hook",
        "WATCH_LOG_PATHS": "logs/a.jsonl,logs/b.jsonl",
        "DASHBOARD_HOST": "0.0.0.0",
        "DASHBOARD_PORT": "9090",
        "WEEKLY_REPORT_DAY": "0",
        "WEEKLY_REPORT_HOUR": "8",
        "WEEKLY_REPORT_MINUTE": "30",
        "RESUME_BACKOFF_INITIAL": "10",
        "RESUME_BACKOFF_MAX": "120",
        "RESUME_DAEMON_INTERVAL": "30",
        "PII_HASH_SALT": "unique-salt-2026",
    })
    settings = load_settings()
    assert settings.IMAP_HOST == "imap.example.com"
    assert settings.IMAP_PORT == 143
    assert settings.MLLP_PORT == 9999
    assert settings.MLLP_KEEPALIVE_SEC == 45
    assert settings.FHIR_OAUTH_CLIENT_ID == "fhir-client"
    assert settings.SMTP_USE_SSL is False
    assert settings.DASHBOARD_PORT == 9090
    assert settings.WEEKLY_REPORT_DAY == 0
    assert settings.RESUME_DAEMON_INTERVAL == 30
    assert settings.PII_HASH_SALT == "unique-salt-2026"


# ─── Strict credential gate ───────────────────────────────────────────


def test_load_credentials_strict_passes_with_complete_env(monkeypatch):
    _set_env(monkeypatch, _COMPLETE_ENV)
    creds = load_credentials(strict=True)
    assert creds["DB_PATH"] == "var/state.sqlite"
    assert creds["MODEL_API_KEY"] == "sk-test-key-12345"


def test_load_credentials_strict_raises_on_missing_model_api_key(monkeypatch):
    """Missing MODEL_API_KEY → MissingCredentialError lists it explicitly."""

    _set_env(monkeypatch, {**_COMPLETE_ENV, "MODEL_API_KEY": ""})
    with pytest.raises(MissingCredentialError) as exc_info:
        load_credentials(strict=True)
    msg = str(exc_info.value)
    assert "MODEL_API_KEY" in msg
    assert "Missing critical credentials" in msg


def test_load_credentials_strict_raises_lists_all_missing(monkeypatch):
    """All missing keys are reported in one go, not one-at-a-time."""

    _set_env(monkeypatch, {
        "DB_PATH": "",
        "MODEL_BASE_URL": "",
        "MODEL_API_KEY": "",
        "MODEL_NAME": "gpt-4o-mini",
    })
    with pytest.raises(MissingCredentialError) as exc_info:
        load_credentials(strict=True)
    msg = str(exc_info.value)
    assert "DB_PATH" in msg
    assert "MODEL_BASE_URL" in msg
    assert "MODEL_API_KEY" in msg
    # MODEL_NAME is set, so it must NOT be in the missing list
    assert "MODEL_NAME" not in msg


def test_load_credentials_strict_ignores_optional_keys(monkeypatch):
    """Missing IMAP_USER is fine — IMAP isn't in CRITICAL_KEYS."""

    _set_env(monkeypatch, _COMPLETE_ENV)
    # don't set IMAP_USER; load_credentials should still pass
    creds = load_credentials(strict=True)
    assert creds["IMAP_USER"] == ""


def test_load_credentials_non_strict_returns_dict_even_when_missing(monkeypatch):
    """strict=False is what the FastAPI lifespan uses — must never raise."""

    _clear_env(monkeypatch)
    creds = load_credentials(strict=False)
    assert isinstance(creds, dict)
    assert "DB_PATH" in creds
    assert "MODEL_BASE_URL" in creds


def test_load_credentials_strict_treats_whitespace_as_missing(monkeypatch):
    """Whitespace-only values are still considered missing."""

    _set_env(monkeypatch, {**_COMPLETE_ENV, "MODEL_API_KEY": "   "})
    with pytest.raises(MissingCredentialError) as exc_info:
        load_credentials(strict=True)
    assert "MODEL_API_KEY" in str(exc_info.value)


# ─── CLI gate (__main__.main) ─────────────────────────────────────────


def test_main_returns_2_with_missing_critical_creds(monkeypatch, capsys):
    """`python -m itops` with missing MODEL_API_KEY exits 2 + lists items."""

    _set_env(monkeypatch, {
        "DB_PATH": "var/state.sqlite",
        "MODEL_BASE_URL": "https://api.openai.com/v1",
        # MODEL_API_KEY intentionally missing
        "MODEL_NAME": "gpt-4o-mini",
    })
    from itops.__main__ import main
    rc = main(["ticket", "ingest", "test payload"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "MODEL_API_KEY" in err
    assert "Missing critical credentials" in err


def test_main_returns_2_with_completely_empty_env(monkeypatch, capsys):
    """No env at all → exit 2 + at least DB_PATH, MODEL_API_KEY listed."""

    _clear_env(monkeypatch)
    from itops.__main__ import main
    rc = main(["ticket", "ingest", "test payload"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "DB_PATH" in err
    assert "MODEL_API_KEY" in err


def test_main_gate_passes_with_complete_env(monkeypatch, capsys):
    """When all critical creds are set, the gate passes and dispatch proceeds."""

    _set_env(monkeypatch, _COMPLETE_ENV)
    from itops.__main__ import main
    # Unknown subcommand — returns BAD_USAGE (3) when gate passes;
    # returns CONFIG_MISSING (2) when gate fires.
    rc = main(["definitely-not-a-real-subcommand"])
    err = capsys.readouterr().err
    assert "Missing critical credentials" not in err
    assert rc == 3


# ─── Sanity: CRITICAL_KEYS is the documented set ─────────────────────


def test_critical_keys_is_a_documented_tuple():
    """CRITICAL_KEYS must remain a tuple and contain the documented keys."""

    assert isinstance(CRITICAL_KEYS, tuple)
    for k in ("DB_PATH", "MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_NAME"):
        assert k in CRITICAL_KEYS, f"CRITICAL_KEYS missing documented key: {k}"
