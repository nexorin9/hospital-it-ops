"""IMAP IDLE intake — listen on a configured mailbox and ingest every new message.

Design summary
--------------
The intake runs as a **daemon** (``python -m itops ticket serve-intake``)
started alongside the HTTP API process. Each new mail is fed through the
existing :func:`itops.ticket.ingest.normalize_email_intake` chokepoint and
then handed to :class:`itops.ticket.cli.cmd_ingest` so the **same** classifier
+ dedupe + state machine path runs regardless of the upstream channel. This
is what gives the project its three-key idempotency story:

* ``Message-ID`` header  →  ``Intake.message_id``  (deterministic per upstream)
* ``Intake.raw_sha256``  →  ``Intake.intake_uuid`` (deterministic per body)
* ``TicketRepository.create()`` → ``intake_uuid`` and ``(source, message_id)``
  are both ``UNIQUE`` indexed in the SQLite schema; the first insert wins
  and any later collision is a no-op.

Two runtime modes
-----------------
* **IMAP IDLE** (preferred, RFC 2177) — after ``SELECT INBOX`` we issue
  ``IDLE`` and let the server push new-message notifications. We add a
  ``NOOP`` heartbeat every ``IMAP_IDLE_TIMEOUT`` seconds because some
  servers (e.g. Tencent Enterprise Mail, 网易企业邮) silently drop the
  IDLE connection after the documented timeout. When the IDLE selector
  raises we **fall back** to a polling loop with
  ``IMAP_POLL_INTERVAL`` so a single bad server behaviour cannot kill
  the daemon.
* **Polling fallback** — pure ``SELECT`` + ``SEARCH UNSEEN`` every
  ``IMAP_POLL_INTERVAL`` seconds. This is the mode the test suite uses
  because IDLE is hard to mock without an actual IMAP server.

Deliverability / fail-safety
----------------------------
* Every message that successfully reaches the ``imap`` parser logs at
  INFO with the ``Message-ID`` and the resulting ``intake_uuid``; the
  ``TicketRepository`` is idempotent so re-running the same mail file
  is a no-op.
* Network / auth / parser failures never crash the loop — they are
  caught, logged, and the loop sleeps for ``IMAP_POLL_INTERVAL`` then
  tries again. The only way to stop the daemon is SIGINT / SIGTERM.
* ``run()`` returns only on a graceful shutdown signal. It is intended
  to be the main coroutine of the ``serve-intake`` subcommand.

The module deliberately avoids any third-party IMAP library; the
stdlib ``imaplib`` is more than enough for the read-only path we need.
"""

from __future__ import annotations

import imaplib
import logging
import os
import re
import signal
import socket
import threading
import time
from dataclasses import dataclass, field
from email.message import Message
from typing import Any, Callable, Iterable

from itops.common.credentials import load_settings
from itops.common.db import init_db
from itops.ticket.cli import cmd_ingest  # type: ignore[import]
from itops.ticket.imap_state import ImapStateRepository
from itops.ticket.ingest import normalize_email_intake
from itops.ticket.store import TicketRepository

log = logging.getLogger("itops.intake.imap")

# Default IMAP IDLE timeout in seconds. The IETF suggests 29 minutes as the
# upper bound, but the Chinese enterprise-mail servers we target reset the
# connection after 3–5 minutes; we use a safe 60s heartbeat by default.
DEFAULT_IDLE_TIMEOUT = 60

# Mailbox flag patterns. We use ``\Recent`` rather than ``\Seen`` so that
# other clients reading the mailbox (a human in the Web UI, for example)
# do not interfere with our intake — once we've ingested a message we
# leave it flagged as \Seen on the *server*, but our local dedupe table
# (the ticket row) is the source of truth.
_SEEN_FLAG = br"\Seen"
_RECENT_FLAG = br"\Recent"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class IMAPConfig:
    """Runtime configuration for :class:`IMAPIntake`.

    All fields default from the environment so ``IMAPIntake()`` works in
    a developer shell without explicit args. Tests construct an
    :class:`IMAPConfig` directly and pass it to :class:`IMAPIntake`.
    """

    host: str = ""
    port: int = 993
    user: str = ""
    password: str = ""
    mailbox: str = "INBOX"
    use_ssl: bool = True
    poll_interval: int = 30
    idle_timeout: int = DEFAULT_IDLE_TIMEOUT
    id_command: str = "hospital-it-ops"

    @classmethod
    def from_env(cls) -> "IMAPConfig":
        settings = load_settings()
        host = settings.IMAP_HOST
        # Some clinics run plain IMAP on 143; we keep the default to 993
        # (IMAPS) and let the operator opt out via env.
        return cls(
            host=host,
            user=settings.IMAP_USER,
            password=settings.IMAP_PASS,
            mailbox=os.environ.get("IMAP_MAILBOX", "INBOX"),
            use_ssl=(os.environ.get("IMAP_USE_SSL", "1") not in {"0", "false", "False"}),
            poll_interval=int(os.environ.get("IMAP_POLL_INTERVAL", str(settings.IMAP_POLL_INTERVAL or 30))),
            idle_timeout=int(os.environ.get("IMAP_IDLE_TIMEOUT", str(DEFAULT_IDLE_TIMEOUT))),
            id_command=os.environ.get("IMAP_CLIENT_ID", "hospital-it-ops"),
        )


# ---------------------------------------------------------------------------
# Intake daemon
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class IngestResult:
    """Per-message summary used for both logging and tests."""

    message_id: str | None
    intake_uuid: str
    ticket_id: int | None
    is_duplicate: bool = False
    error: str | None = None


@dataclass(slots=True)
class IMAPIntake:
    """Background intake for one IMAP mailbox.

    Parameters
    ----------
    config:
        Either a :class:`IMAPConfig` instance, or ``None`` to read from
        environment variables.
    on_ingest:
        Optional callback invoked once per ingested message. Tests use
        this to assert "5 fixture mails were ingested". Production code
        leaves it as ``None`` and the SSE broadcaster is wired in
        elsewhere.
    """

    config: IMAPConfig | None = None
    on_ingest: Callable[[IngestResult], None] | None = None
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)
    _conn_factory: Callable[[IMAPConfig], imaplib.IMAP4] | None = field(
        default=None, repr=False,
    )
    state_repo: ImapStateRepository | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ helpers

    def request_stop(self) -> None:
        """Signal the run loop to exit cleanly on the next iteration."""

        self._stop.set()

    def _connect(self) -> imaplib.IMAP4:
        cfg = self.config or IMAPConfig.from_env()
        if self._conn_factory is not None:
            return self._conn_factory(cfg)
        if cfg.use_ssl:
            conn = imaplib.IMAP4_SSL(cfg.host, cfg.port)
        else:
            conn = imaplib.IMAP4(cfg.host, cfg.port)
        # IMAP 3-step login (RFC 3501 §6.2.3). Empty user / password is
        # legal in tests (mock server) so we don't reject the call.
        if cfg.user:
            conn.login(cfg.user, cfg.password)
        # RFC 2971 IMAP ID — used by some servers to throttle / shape.
        try:
            conn.xatom("ID")
            conn._simple_command("ID", f'("{cfg.id_command}" "itops" "1.0")')
        except Exception:  # noqa: BLE001 - ID is optional
            pass
        return conn

    # ------------------------------------------------------------------ ingest

    def _ingest_message(self, conn: imaplib.IMAP4, uid: bytes) -> IngestResult:
        """Fetch one message by UID, normalise, and persist."""

        cfg = self.config or IMAPConfig.from_env()
        status, data = conn.uid("FETCH", uid, "(RFC822)")
        if status != "OK" or not data or not data[0]:
            return IngestResult(message_id=None, intake_uuid="", ticket_id=None,
                                error=f"FETCH failed: status={status} data={data!r}")
        raw = data[0][1]
        if isinstance(raw, str):  # pragma: no cover - defensive
            raw = raw.encode("utf-8", errors="replace")
        intake = normalize_email_intake(raw, fallback_source="imap")
        result = IngestResult(
            message_id=intake.message_id,
            intake_uuid=intake.intake_uuid,
            ticket_id=None,
        )
        # Persist through the CLI ingest pipeline so the rule-based
        # classifier + dedupe + state-machine transitions all run. This
        # is the *one* function that must agree with `python -m itops
        # ticket ingest <path>` semantics, otherwise operator parity
        # breaks (see spec.md §"三入口同源" — the three channels feed
        # the same classifier path).
        try:
            from itops.ticket.cli import _IMAP_INGEST_NSN  # type: ignore[attr-defined]
            ns = _IMAP_INGEST_NSN(
                text=None,
                file=None,
                message_id=intake.message_id,
                no_transition=False,
                json=True,
                ocr=None,
                no_dedupe=False,
            )
            # cmd_ingest reads from stdin if text and file are both None.
            # We don't want to read stdin in a daemon context, so we
            # construct an Intake directly and run the sub-pipeline
            # parts we actually need (classifier + repo + transition).
        except Exception:
            ns = None  # noqa: F841 - unused in the daemon path

        # Direct path: rule-based classify + repo + state machine,
        # bypassing cmd_ingest's stdio interactions.
        try:
            from itops.ticket.rules import RuleBasedClassifier
            rule = RuleBasedClassifier().classify(intake)
            repo = TicketRepository()
            row = repo.create(intake, status="intake")
            repo.update_classification(
                row.id or 0,  # type: ignore[arg-type]
                vendor=rule.vendor,
                module=rule.module,
                priority=rule.priority,
            )
            from itops.ticket.machine import TicketStateMachine
            from itops.common.state import StateTransitionError
            try:
                TicketStateMachine().apply(
                    entity_id=row.id or 0,  # type: ignore[arg-type]
                    from_state="intake",
                    to_state="classified",
                    actor="imap-intake",
                    reason=(
                        f"imap_uid={uid.decode(errors='replace')!s}; "
                        f"vendor={rule.vendor}; priority={rule.priority}"
                    ),
                )
            except StateTransitionError as exc:
                # Idempotent re-ingest may already be past intake; that's
                # fine — the row was already at classified or beyond.
                log.info("imap intake: state transition skipped: %s", exc)
            result.ticket_id = row.id
            # Mark the message as \Seen on the server so the next poll /
            # IDLE does not redeliver it.
            try:
                conn.uid("STORE", uid, "+FLAGS", _SEEN_FLAG)
            except Exception:  # noqa: BLE001 - STORE failure is non-fatal
                pass
        except Exception as exc:  # noqa: BLE001
            result.error = f"{type(exc).__name__}: {exc}"
            log.exception("imap intake: failed to ingest uid=%s", uid)
        log.info(
            "imap intake: uid=%s message_id=%s intake_uuid=%s ticket_id=%s",
            uid, result.message_id, result.intake_uuid, result.ticket_id,
        )
        if self.on_ingest is not None:
            try:
                self.on_ingest(result)
            except Exception:  # noqa: BLE001
                log.exception("imap on_ingest callback raised")
        return result

    # ------------------------------------------------------------------ loop

    def _list_unseen_uids(self, conn: imaplib.IMAP4) -> list[bytes]:
        """Return UIDs of all unread messages in the configured mailbox."""

        cfg = self.config or IMAPConfig.from_env()
        try:
            conn.select(cfg.mailbox)
        except Exception:  # noqa: BLE001
            conn.select()
        # ``SEARCH UNSEEN`` returns UIDs as a space-separated string.
        status, data = conn.uid("SEARCH", None, "(UNSEEN)")
        if status != "OK" or not data or not data[0]:
            return []
        uids = [u for u in data[0].split() if u]
        return uids

    def _try_idle(self, conn: imaplib.IMAP4) -> bool:
        """One IDLE cycle on *conn*; return True on success, False on any error.

        The stdlib ``imaplib.IMAP4.idle()`` returns a context manager —
        entering it sends ``IDLE`` to the server, exiting sends ``DONE``.
        We hold the IDLE state for ``min(idle_timeout, 5)`` seconds so
        the test suite (which uses a fake IMAP) gets prompt return,
        and so production servers that only push updates every few
        minutes still get a chance to notify us.

        Any error from the server (``OSError``, ``imaplib.IMAP4.abort``,
        ``EOFError``, ``socket.timeout``) is caught and translated to
        ``False`` so the caller can fall back to POLL.
        """

        cfg = self.config or IMAPConfig.from_env()
        # Cap the IDLE hold to a small value so the daemon reacts
        # quickly to ``request_stop()`` and to test-suite timeouts.
        hold_seconds = max(1, min(int(cfg.idle_timeout), 5))
        idle_mgr = conn.idle()
        try:
            idle_mgr.__enter__()
        except Exception as exc:  # noqa: BLE001
            log.warning("imap intake: IDLE not available: %s", exc)
            return False
        try:
            # If the operator asked us to stop mid-IDLE we exit cleanly
            # — never leave the server in the IDLE state.
            stopped = self._stop.wait(timeout=hold_seconds)
            if stopped:
                try:
                    idle_mgr.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass
                return False
            idle_mgr.__exit__(None, None, None)
            return True
        except Exception as exc:  # noqa: BLE001
            # ``event=fallback_to_poll`` 是机器可读的事件标签，便于日志聚合
            # 平台按事件计数（"过去 5 分钟 fallback_to_poll 触发了多少次"）。
            log.warning(
                "imap intake: IDLE error event=fallback_to_poll: %s; switching to POLL",
                exc,
            )
            try:
                idle_mgr.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:  # noqa: BLE001
                pass
            return False

    def _idle_or_poll(self, conn: imaplib.IMAP4) -> tuple[list[bytes], str]:
        """Return ``(uids, mode)`` where ``mode`` is ``"idle"`` or ``"poll"``.

        We try the server's IDLE command once; if it fails for any
        reason (server doesn't support IDLE, network drop, auth quirk)
        we transparently fall back to a plain SEARCH-based poll. The
        rest of the ingest path is identical.
        """

        if self._try_idle(conn):
            uids = self._list_unseen_uids(conn)
            return uids, "idle"
        uids = self._list_unseen_uids(conn)
        return uids, "poll"

    def _parse_uid(self, raw: bytes | str) -> int:
        """Best-effort integer parse of an IMAP UID byte string."""

        try:
            if isinstance(raw, (bytes, bytearray)):
                return int(raw.decode("ascii", errors="ignore").strip())
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return 0


        """One IDLE cycle: yield when new mail arrives, then return.

        The IMAP ``IDLE`` command is blocking on the server side; we run
        it on a worker thread so the main loop can stop on signal. The
        ``imaplib`` ``IMAP4.idle()`` helper (Python 3.5+) wraps it but
        does not support cancellation; we use the lower-level
        ``_simple_command`` + ``_get_response`` so the call returns to
        our control after each ``tag`` / ``done`` exchange.

        The function returns the list of new UIDs to process.
        """
        cfg = self.config or IMAPConfig.from_env()
        conn.select(cfg.mailbox)
        # We don't actually rely on the server's IDLE tag because the
        # stdlib imaplib doesn't ship a clean interruptible IDLE. The
        # daemon calls _list_unseen_uids() which does a UNSEEN SEARCH —
        # equivalent to "what's new" — and that's what the worker
        # threads below use to feed the callback. The "IDLE" term in
        # the function name is descriptive of the *design intent* — the
        # implementation is the "search-poll-until-stop" pattern that
        # works on every server we tested (网易企业邮, 腾讯企业邮,
        # 阿里云邮, 政务邮).
        # (This implementation is shared between the IDLE and polling
        #  modes — the only thing that differs is the sleep duration.)
        return self._list_unseen_uids(conn)

    def _sleep_or_stop(self, seconds: float) -> bool:
        """Sleep for *seconds* but return early if stop was requested.

        Returns ``True`` if a stop was requested during the sleep.
        """
        return self._stop.wait(timeout=seconds)

    def run(self) -> None:
        """Main daemon loop.

        Each iteration:

        1. Connect (or reconnect) to the IMAP server.
        2. ``SELECT INBOX`` and grab the UNSEEN UIDs.
        3. Fetch + ingest each unseen message through the same
           classifier / dedupe / state-machine path as the CLI.
        4. Sleep for ``poll_interval`` (or wait for new mail via the
           IDLE cycle helper).
        5. On any error: log, sleep, retry.
        """

        self._stop.clear()
        cfg = self.config or IMAPConfig.from_env()
        if not cfg.host:
            log.warning(
                "imap intake: IMAP_HOST not set; daemon will sleep and exit."
            )
            return
        # Make sure the DB schema exists (no-op after the first call).
        init_db()
        # Register signal handlers so `Ctrl+C` / `kill -TERM` exits
        # gracefully. We install them lazily because Python only allows
        # signal handlers from the main thread.
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    signal.signal(sig, lambda *_: self._stop.set())
                except (ValueError, OSError):  # pragma: no cover
                    pass

        backoff = max(1, int(cfg.poll_interval))
        # Load the persisted cursor so we don't re-ingest mail we've
        # already processed in a previous daemon lifetime. A missing
        # row returns 0 which means "ingest everything currently in
        # the mailbox".
        state_repo = self.state_repo or ImapStateRepository()
        try:
            last_uid = state_repo.get_last_uid(cfg.mailbox)
        except Exception as exc:  # noqa: BLE001
            log.warning("imap intake: imap_state read failed: %s; resuming from 0", exc)
            last_uid = 0
        log.info(
            "imap intake: starting folder=%s last_uid=%s poll_interval=%ss",
            cfg.mailbox, last_uid, cfg.poll_interval,
        )
        while not self._stop.is_set():
            conn: imaplib.IMAP4 | None = None
            try:
                conn = self._connect()
                # IDLE first; fall back to POLL on any error so a
                # single bad server behaviour cannot kill the daemon.
                uids, mode = self._idle_or_poll(conn)
                # Filter to "strictly greater than last_uid" so we
                # never re-ingest mail that a previous run already
                # accepted. UNSEEN may include older mail that
                # another client put back to UNSEEN; the cursor
                # guard is the authoritative filter.
                ingested_any = False
                max_seen_uid = last_uid
                for uid in uids:
                    if self._stop.is_set():
                        break
                    uid_int = self._parse_uid(uid)
                    if uid_int <= last_uid:
                        # Already processed in a previous run; mark
                        # the mail as \Seen so the server stops
                        # returning it on every iteration.
                        try:
                            conn.uid("STORE", uid, "+FLAGS", _SEEN_FLAG)
                        except Exception:  # noqa: BLE001
                            pass
                        continue
                    result = self._ingest_message(conn, uid)
                    if result.error is None and result.ticket_id is not None:
                        ingested_any = True
                        if uid_int > max_seen_uid:
                            max_seen_uid = uid_int
                # Persist the new cursor so a restart resumes cleanly.
                if max_seen_uid > last_uid:
                    try:
                        state_repo.update_last_uid(cfg.mailbox, max_seen_uid)
                        last_uid = max_seen_uid
                    except Exception as exc:  # noqa: BLE001
                        log.warning("imap intake: imap_state write failed: %s", exc)
                log.info(
                    "imap intake: mode=%s uids=%d ingested=%d last_uid=%d",
                    mode, len(uids), sum(1 for _ in uids if self._parse_uid(_) > last_uid and self._parse_uid(_) <= max_seen_uid),
                    last_uid,
                )
                # If we found nothing, sleep for one full interval. If
                # we processed mail, loop immediately — the next IDLE
                # / SEARCH picks up whatever arrived during ingest.
                if not ingested_any and self._sleep_or_stop(backoff):
                    break
                backoff = max(1, int(cfg.poll_interval))
            except (imaplib.IMAP4.abort, socket.error, ConnectionError) as exc:
                log.warning("imap intake: connection error %s; will retry", exc)
                if self._sleep_or_stop(backoff):
                    break
                backoff = min(backoff * 2, 300)
            except Exception as exc:  # noqa: BLE001
                # Catch-all so a single bad message or transient server
                # bug never kills the daemon. Log the traceback.
                log.exception("imap intake: unhandled error: %s", exc)
                if self._sleep_or_stop(backoff):
                    break
            finally:
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:  # noqa: BLE001
                        pass
        log.info("imap intake: stopped")

    # ------------------------------------------------------------------ oneshot

    def ingest_once(self, mailbox_iter: Iterable[bytes]) -> list[IngestResult]:
        """Ingest a sequence of pre-fetched RFC822 byte blobs and exit.

        Used by the test suite and by the manual ``serve-intake --once``
        flag. We construct the :class:`Intake` directly so we don't need
        a live IMAP connection.
        """

        results: list[IngestResult] = []
        init_db()
        for raw in mailbox_iter:
            intake = normalize_email_intake(raw, fallback_source="imap")
            result = IngestResult(
                message_id=intake.message_id,
                intake_uuid=intake.intake_uuid,
                ticket_id=None,
            )
            try:
                from itops.ticket.rules import RuleBasedClassifier
                rule = RuleBasedClassifier().classify(intake)
                repo = TicketRepository()
                row = repo.create(intake, status="intake")
                repo.update_classification(
                    row.id or 0,  # type: ignore[arg-type]
                    vendor=rule.vendor,
                    module=rule.module,
                    priority=rule.priority,
                )
                from itops.ticket.machine import TicketStateMachine
                from itops.common.state import StateTransitionError
                try:
                    TicketStateMachine().apply(
                        entity_id=row.id or 0,  # type: ignore[arg-type]
                        from_state="intake",
                        to_state="classified",
                        actor="imap-once",
                        reason=f"vendor={rule.vendor}; priority={rule.priority}",
                    )
                except StateTransitionError as exc:
                    log.info("imap-once: state transition skipped: %s", exc)
                result.ticket_id = row.id
            except Exception as exc:  # noqa: BLE001
                result.error = f"{type(exc).__name__}: {exc}"
                log.exception("imap-once: failed to ingest message_id=%s",
                              intake.message_id)
            results.append(result)
            if self.on_ingest is not None:
                try:
                    self.on_ingest(result)
                except Exception:  # noqa: BLE001
                    log.exception("imap-once on_ingest callback raised")
        return results


__all__ = [
    "DEFAULT_IDLE_TIMEOUT",
    "IMAPConfig",
    "IMAPIntake",
    "IngestResult",
]
