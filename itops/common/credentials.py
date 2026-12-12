"""Credentials loader. Fail loudly on missing critical env vars; never default to None silently.

Critical keys for boot are listed in :data:`CRITICAL_KEYS`. The set is
intentionally narrow — only fields without a safe default (the LLM
gateway core + the SQLite path) are checked at startup. Component-level
modules (e.g. :mod:`itops.ticket.intake_imap`, :mod:`itops.channel.fhir`,
:mod:`itops.channel.mailer`) raise their own errors when their feature
is invoked without the required per-channel creds, so a fresh developer
checkout with no real ``.env`` can still pass the test suite.

Re-exports :class:`itops.common.settings.AppSettings` so legacy import
paths (``from itops.common.credentials import AppSettings``) keep
working.
"""

from __future__ import annotations

from typing import Any

from itops.common.settings import AppSettings  # re-exported below


# Keys considered critical for boot. Missing these in strict mode →
# MissingCredentialError. Adding a new key here means it must be set
# before ``python -m itops`` will start.
CRITICAL_KEYS: tuple[str, ...] = (
    "DB_PATH",
    "MODEL_BASE_URL",
    "MODEL_API_KEY",
    "MODEL_NAME",
)


class MissingCredentialError(RuntimeError):
    """Raised when one or more critical environment variables are absent."""


def load_settings() -> AppSettings:
    """Construct a fresh :class:`AppSettings` reading .env + process env.

    Each call re-reads the environment so monkeypatched tests work
    without clearing module-level caches.
    """

    return AppSettings()


def _is_missing(value: Any) -> bool:
    """Return True if the value counts as 'empty' for credential checks.

    A field is missing when it's None, an empty string, or
    whitespace-only. Numeric / bool fields with sensible defaults are
    never considered missing — pydantic-settings supplies those.
    """

    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    return False


def load_credentials(strict: bool = True) -> dict[str, Any]:
    """Return a plain dict of credential values.

    When ``strict=True`` (default) any key in :data:`CRITICAL_KEYS` whose
    value is empty raises :class:`MissingCredentialError` listing *all*
    missing keys (so the operator sees every problem at once).

    When ``strict=False`` the function always returns the dict; the
    FastAPI app's lifespan uses this to probe optional credentials so
    /healthz can serve even when the model gateway is unconfigured.
    """

    settings = load_settings()
    creds = settings.model_dump()

    if not strict:
        return creds

    missing = [k for k in CRITICAL_KEYS if _is_missing(creds.get(k))]

    if missing:
        lines = "\n".join(f"  - {k}" for k in missing)
        raise MissingCredentialError(
            f"Missing critical credentials:\n{lines}\n"
            f"Copy .env.example to .env and fill in the values before "
            f"starting hospital-it-ops."
        )

    return creds


def format_missing_credentials(exc: MissingCredentialError) -> str:
    """Return a human-readable version of the missing-keys message.

    Used by :mod:`itops.__main__` to print the error to stderr before
    exiting with code 2. Kept as a helper so future call-sites
    (e.g. a /healthz-style admin probe) can format the same payload.
    """

    return str(exc)


__all__ = [
    "AppSettings",
    "CRITICAL_KEYS",
    "MissingCredentialError",
    "format_missing_credentials",
    "load_credentials",
    "load_settings",
]
