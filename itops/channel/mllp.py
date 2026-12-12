"""MLLP long-lived client (TCP + HL7 v2 framing).

Spec (matches :mod:`itops.channel.probe` and ``tests/fixtures/mllp/mock_server.py``):

* Frame = ``<VT> payload <FS><CR>`` — VT=0x0B, FS=0x1C (File Separator, the
  MLLP-standard form separator is 0x1C; 0x0C is plain FF and not what
  ``probe``/``mock_server`` use), CR=0x0D.
* Receiver replies with ``<VT> <ACK | NACK | HL7 ACK> <FS><CR>``:
    * ``0x06`` (ACK)  — single-byte simplified ack
    * ``0x15`` (NACK) — single-byte simplified nack
    * or a full HL7 v2 ACK segment whose MSA-1 is ``AA`` / ``AE`` / ``AR``
* TCP keepalive is enabled (so half-open connections are detected by the
  kernel) plus an application-layer heartbeat every ``heartbeat_s`` seconds
  (default 30 s) which re-sends a tiny ping frame to the peer and
  expects either the simplified ACK byte or a real ACK segment.

This module is **only** the wire layer; parsing is :mod:`itops.channel.hl7`,
state and persistence is :mod:`itops.channel.store`, scheduling of the
reconnect / resume is :mod:`itops.channel.resume`.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

log = logging.getLogger("itops.channel.mllp")

# MLLP framing bytes
VT = b"\x0b"
FS = b"\x1c"
CR = b"\x0d"
ACK_BYTE = b"\x06"
NACK_BYTE = b"\x15"

# A tiny application-layer heartbeat payload — uses the same control id
# as ``probe.ORM_O01`` so any well-behaved MLLP server can respond.
HEARTBEAT_PAYLOAD = (
    b"MSH|^~\\&|ITOPS|CHANNEL|TARGET|TARGET|"
    b"20260101000000||ORM^O01|HBT0000|P|2.5\r"
    b"PID|1||HEARTBEAT\r"
)


class MLLPError(Exception):
    """Base error for MLLP client."""


class MLLPConnectionError(MLLPError):
    """TCP-level failure (refused, reset, EOF mid-frame)."""


class MLLPProtocolError(MLLPError):
    """Frame-level failure (no FS/CR, garbage byte after VT, ...)."""


class AckKind(str, Enum):
    """What came back from the peer."""

    ACK = "AA"      # 0x06 byte or HL7 MSA-1=AA
    NACK = "AE"     # 0x15 byte or HL7 MSA-1=AE/AR
    UNKNOWN = "unknown"


@dataclass
class MLLPConfig:
    """Connection / heartbeat knobs."""

    host: str = "127.0.0.1"
    port: int = 2575
    connect_timeout_s: float = 5.0
    read_timeout_s: float = 10.0
    heartbeat_s: float = 30.0
    tcp_keepalive: bool = True
    tcp_keepidle_s: int = 30
    tcp_keepintvl_s: int = 10
    tcp_keepcnt: int = 3
    max_frame_bytes: int = 1 << 20  # 1 MiB — anything bigger is suspect


@dataclass
class AckResult:
    """Result of a single ``send`` or ``heartbeat`` round-trip."""

    kind: AckKind
    message_id: Optional[str] = None
    raw: bytes = b""
    latency_ms: int = 0


@dataclass
class MLLPSendOutcome:
    """Result of a full ``send_with_retry`` call (after all attempts exhausted
    or the first ACK).

    ``dead_letter_id`` and ``final_state`` are populated only when the
    call did **not** succeed: ``dead_letter_id`` is the new (or existing
    idempotent) row in ``dead_letter``; ``final_state`` is the channel
    state after the caller's ``MLLPClient`` asked the 5-state machine to
    transition (e.g. ``failed`` for NACK exhaustion, ``resuming`` for
    timeout exhaustion).
    """

    success: bool
    kind: AckKind
    attempts: int
    channel_id: str
    message_id: Optional[str] = None
    dead_letter_id: Optional[int] = None
    final_state: Optional[str] = None
    error: str = ""


class MLLPClient:
    """Long-lived MLLP client with reconnect + heartbeat.

    Parameters
    ----------
    config:
        Connection + heartbeat configuration. See :class:`MLLPConfig`.
    on_state_change:
        Optional callback ``(state: str, reason: str) -> None`` invoked
        whenever the client transitions between ``disconnected``,
        ``connecting``, ``connected`` and ``heartbeat_failed``. Used by
        the resume daemon to feed back into the 5-state channel machine.
    """

    def __init__(
        self,
        config: MLLPConfig | None = None,
        *,
        on_state_change: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._cfg = config or MLLPConfig()
        self._sock: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self._last_ack_at: float = 0.0
        self._last_message_id: Optional[str] = None
        self._state: str = "disconnected"
        self._hb_thread: Optional[threading.Thread] = None
        self._hb_stop = threading.Event()
        self._on_state_change = on_state_change

    # ------------------------------------------------------------------ public

    @property
    def state(self) -> str:
        return self._state

    @property
    def last_ack_message_id(self) -> Optional[str]:
        return self._last_message_id

    def endpoint(self) -> str:
        return f"{self._cfg.host}:{self._cfg.port}"

    def connect(self) -> None:
        """Open the TCP socket and start the heartbeat thread."""

        with self._lock:
            if self._sock is not None:
                return
            self._set_state("connecting", "open socket")
            try:
                sock = socket.create_connection(
                    (self._cfg.host, self._cfg.port),
                    timeout=self._cfg.connect_timeout_s,
                )
            except OSError as exc:
                self._set_state("disconnected", f"connect failed: {exc}")
                raise MLLPConnectionError(f"connect {self.endpoint()}: {exc}") from exc
            self._apply_tcp_keepalive(sock)
            sock.settimeout(self._cfg.read_timeout_s)
            self._sock = sock
            self._set_state("connected", "tcp open")
            self._start_heartbeat()

    def close(self) -> None:
        """Stop the heartbeat thread and close the socket."""

        self._stop_heartbeat()
        with self._lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        self._set_state("disconnected", "close() called")

    def send(self, payload: bytes) -> AckResult:
        """Send a single HL7 v2 frame and read back the MLLP ACK.

        * Sends ``<VT> payload <FS><CR>``.
        * Reads until the trailing ``<FS><CR>``.
        * Classifies the body as AA / AE / unknown.
        """

        with self._lock:
            sock = self._require_socket()
            frame = self._encode_frame(payload)
            start = time.perf_counter()
            try:
                sock.sendall(frame)
                body = self._read_frame(sock)
            except (OSError, socket.timeout) as exc:
                self._invalidate_locked(f"send/recv failed: {exc}")
                raise MLLPConnectionError(f"send {self.endpoint()}: {exc}") from exc
        return self._classify_response(body, int((time.perf_counter() - start) * 1000))

    def heartbeat(self) -> AckResult:
        """Send a heartbeat frame; return AA / AE / unknown without raising."""

        try:
            return self.send(HEARTBEAT_PAYLOAD)
        except MLLPError as exc:
            log.warning("heartbeat to %s failed: %s", self.endpoint(), exc)
            return AckResult(
                kind=AckKind.UNKNOWN,
                message_id=None,
                raw=b"",
                latency_ms=0,
            )

    def send_with_retry(
        self,
        payload: bytes,
        *,
        channel_id: str,
        message_id: str,
        max_attempts: int = 3,
        min_seconds: float = 4.0,
        max_seconds: float = 10.0,
        repo: Optional["ChannelRepository"] = None,
        timeout_target_state: str = "resuming",
        nack_target_state: str = "failed",
    ) -> MLLPSendOutcome:
        """Send with full ACK / NACK / timeout three-state retry semantics.

        * **ACK (AA)** — return on the first successful round-trip.
        * **NACK (AE / AR / 0x15)** — retry up to ``max_attempts`` times
          with exponential backoff (4 s → 8 s → 10 s, capped at
          ``max_seconds``). On exhaustion: insert a ``dead_letter`` row
          and transition the channel to ``nack_target_state`` (default
          ``failed``). The ``dead_letter`` row's ``retry_count`` reflects
          the number of failed attempts (0 on first insert; existing
          rows for the same ``(channel_id, message_id)`` are bumped by
          one — same idempotent policy as :meth:`send`).
        * **timeout / connection-error** — ``send`` raises
          :class:`MLLPConnectionError` (peer closed mid-frame, read
          timeout, refused port). Same retry loop. On exhaustion: insert
          a ``dead_letter`` row with ``retry_count = 1`` and transition
          the channel to ``timeout_target_state`` (default ``resuming``).
          The transition is skipped silently if the channel's current
          state forbids it (e.g. ``healthy`` has no path to ``resuming``);
          the dead_letter row is still written.

        Exponential backoff sleeps are skipped after the final attempt.
        The MLLPClient's own ``_state`` (``disconnected`` /
        ``connecting`` / ``connected`` / ``heartbeat_failed``) is
        untouched by this method; only the persistent
        ``channels.status`` column and the ``dead_letter`` table are
        written.

        Parameters
        ----------
        payload:
            Raw HL7 v2 message bytes (without MLLP framing; the method
            adds ``<VT> … <FS><CR>``).
        channel_id:
            Business identifier of the channel (e.g. ``pacs-his``); used
            to look up the :class:`itops.common.db.Channel` row for state
            transitions and the ``dead_letter`` row key.
        message_id:
            The HL7 ``MSH-10`` control id; used as the ``dead_letter``
            idempotency key together with ``channel_id``.
        max_attempts:
            Total attempts including the first (so ``max_attempts=3``
            means 1 initial + up to 2 retries).
        min_seconds / max_seconds:
            Exponential backoff window: sleep ``min * 2 ** (n-1)`` after
            attempt ``n`` (n is 1-indexed), capped at ``max_seconds``.
        repo:
            Optional :class:`ChannelRepository`; created on demand if
            not supplied (the ``log_dir`` defaults to ``./logs``).
        timeout_target_state / nack_target_state:
            State-machine targets for the two failure paths; pass an
            explicit string only in tests.
        """

        if repo is None:
            from itops.channel.store import ChannelRepository  # noqa: WPS433

            repo = ChannelRepository()

        attempts = 0
        last_kind = AckKind.UNKNOWN
        last_error = ""

        while attempts < max_attempts:
            attempts += 1
            # Reconnect on demand (e.g. previous attempt invalidated the socket).
            if self._sock is None:
                try:
                    self.connect()
                except MLLPConnectionError as exc:
                    last_error = f"connect failed: {exc}"
                    last_kind = AckKind.UNKNOWN
                    if attempts < max_attempts:
                        self._sleep_backoff(attempts, min_seconds, max_seconds)
                    continue

            try:
                result = self.send(payload)
            except MLLPConnectionError as exc:
                last_error = str(exc)
                last_kind = AckKind.UNKNOWN
                # Socket is already invalidated by ``send``; close cleanly
                # so the next loop iteration can reconnect.
                try:
                    self.close()
                except Exception:  # noqa: BLE001
                    pass
                if attempts < max_attempts:
                    self._sleep_backoff(attempts, min_seconds, max_seconds)
                continue

            if result.kind is AckKind.ACK:
                return MLLPSendOutcome(
                    success=True,
                    kind=AckKind.ACK,
                    attempts=attempts,
                    channel_id=channel_id,
                    message_id=message_id,
                )
            # NACK path — peer (HL7 ACK convention) typically closes the
            # connection after sending the NACK, so the next attempt
            # must reconnect. Drop the socket here; the next loop
            # iteration will see ``self._sock is None`` and reconnect.
            last_kind = AckKind.NACK
            try:
                self.close()
            except Exception:  # noqa: BLE001
                pass
            if attempts < max_attempts:
                self._sleep_backoff(attempts, min_seconds, max_seconds)

        # All attempts exhausted.
        text = payload.decode("utf-8", errors="replace")
        if last_kind is AckKind.NACK:
            dl_id = repo.insert_dead_letter(
                channel_id=channel_id,
                message_id=message_id,
                raw=text,
                error=f"NACK after {attempts} attempts",
            )
            final_state = self._safe_transition(
                repo=repo,
                channel_id=channel_id,
                target_state=nack_target_state,
                reason=f"NACK exhausted after {attempts} attempts (msg={message_id})",
            )
            return MLLPSendOutcome(
                success=False,
                kind=AckKind.NACK,
                attempts=attempts,
                channel_id=channel_id,
                message_id=message_id,
                dead_letter_id=dl_id,
                final_state=final_state or nack_target_state,
                error=f"NACK after {attempts} attempts",
            )
        # Timeout / connection-error path
        dl_id = repo.insert_dead_letter(
            channel_id=channel_id,
            message_id=message_id,
            raw=text,
            error=f"timeout/conn-error after {attempts} attempts: {last_error[:300]}",
            retry_count=1,
        )
        final_state = self._safe_transition(
            repo=repo,
            channel_id=channel_id,
            target_state=timeout_target_state,
            reason=f"reconnect attempt for msg={message_id}: {last_error[:200]}",
        )
        return MLLPSendOutcome(
            success=False,
            kind=AckKind.UNKNOWN,
            attempts=attempts,
            channel_id=channel_id,
            message_id=message_id,
            dead_letter_id=dl_id,
            final_state=final_state or timeout_target_state,
            error=last_error or "timeout",
        )

    @staticmethod
    def _sleep_backoff(attempt: int, min_seconds: float, max_seconds: float) -> None:
        """Sleep ``min * 2 ** (attempt - 1)`` seconds, capped at ``max_seconds``.

        ``attempt`` is the 1-indexed attempt that just completed; the
        wait before attempt ``attempt + 1`` is computed from it. Tests
        pass tiny values (0.001 / 0.002) to keep wall-clock low.
        """
        delay = min(max_seconds, min_seconds * (2 ** (attempt - 1)))
        if delay > 0:
            time.sleep(delay)

    def _safe_transition(
        self,
        *,
        repo: "ChannelRepository",
        channel_id: str,
        target_state: str,
        reason: str,
        actor: str = "mllp",
    ) -> Optional[str]:
        """Transition the channel row to ``target_state`` if allowed by the
        5-state machine. Returns the new state on success, ``None`` on
        missing row or illegal transition (e.g. ``healthy → resuming``).
        """

        row = repo.get_by_channel_id(channel_id)
        if row is None:
            log.debug(
                "mllp send_with_retry: channel %r not found, skip transition",
                channel_id,
            )
            return None
        try:
            repo.update_state(row.id, target_state, actor=actor, reason=reason)
            return target_state
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "mllp send_with_retry: cannot transition %s -> %s: %s",
                row.status,
                target_state,
                exc,
            )
            return None

    # ----------------------------------------------------------------- helpers

    def _require_socket(self) -> socket.socket:
        if self._sock is None:
            raise MLLPConnectionError(f"not connected to {self.endpoint()}")
        return self._sock

    def _invalidate_locked(self, reason: str) -> None:
        """Caller holds ``_lock``; tear down the socket and stop the hb thread."""

        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        self._stop_heartbeat()
        self._set_state("disconnected", reason)

    @staticmethod
    def _encode_frame(payload: bytes) -> bytes:
        if not payload.endswith(b"\r"):
            payload = payload + b"\r"
        return VT + payload + FS + CR

    def _read_frame(self, sock: socket.socket) -> bytes:
        """Read from ``sock`` until ``<FS><CR>`` or timeout. Strip the frame chars."""

        buf = b""
        deadline = time.monotonic() + self._cfg.read_timeout_s
        while not buf.endswith(FS + CR):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MLLPConnectionError("read timeout waiting for FS/CR")
            sock.settimeout(remaining)
            try:
                chunk = sock.recv(4096)
            except socket.timeout as exc:
                raise MLLPConnectionError("read timeout") from exc
            if not chunk:
                raise MLLPConnectionError("peer closed mid-frame")
            buf += chunk
            if len(buf) > self._cfg.max_frame_bytes:
                raise MLLPProtocolError(
                    f"frame exceeded {self._cfg.max_frame_bytes} bytes"
                )
        # strip leading VT + trailing FS/CR
        body = buf
        if body[:1] == VT:
            body = body[1:]
        if body.endswith(CR):
            body = body[:-1]
        if body.endswith(FS):
            body = body[:-1]
        return body

    @staticmethod
    def _classify_response(body: bytes, latency_ms: int) -> AckResult:
        if body == ACK_BYTE:
            return AckResult(kind=AckKind.ACK, message_id=None, raw=body, latency_ms=latency_ms)
        if body == NACK_BYTE:
            return AckResult(kind=AckKind.NACK, message_id=None, raw=body, latency_ms=latency_ms)
        # Full HL7 ACK segment — pull MSA-1 / MSA-2
        try:
            text = body.decode("ascii", errors="replace")
        except Exception:
            return AckResult(
                kind=AckKind.UNKNOWN, message_id=None, raw=body, latency_ms=latency_ms
            )
        msa_code: Optional[str] = None
        message_id: Optional[str] = None
        for line in text.split("\r"):
            if line.startswith("MSA|"):
                parts = line.split("|")
                if len(parts) >= 2:
                    msa_code = parts[1].strip() or None
                if len(parts) >= 3:
                    message_id = parts[2].strip() or None
                break
        if msa_code == "AA":
            kind = AckKind.ACK
        elif msa_code in ("AE", "AR"):
            kind = AckKind.NACK
        else:
            kind = AckKind.UNKNOWN
        return AckResult(kind=kind, message_id=message_id, raw=body, latency_ms=latency_ms)

    # ----------------------------------------------------------- keepalive/heart

    def _apply_tcp_keepalive(self, sock: socket.socket) -> None:
        if not self._cfg.tcp_keepalive:
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            return  # not supported on this platform; app-level heartbeat still runs
        # Linux knobs (best-effort)
        if hasattr(socket, "TCP_KEEPIDLE"):
            try:
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, self._cfg.tcp_keepidle_s
                )
            except OSError:
                pass
        if hasattr(socket, "TCP_KEEPINTVL"):
            try:
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, self._cfg.tcp_keepintvl_s
                )
            except OSError:
                pass
        if hasattr(socket, "TCP_KEEPCNT"):
            try:
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPCNT, self._cfg.tcp_keepcnt
                )
            except OSError:
                pass

    def _start_heartbeat(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        self._hb_stop.clear()
        self._hb_thread = threading.Thread(
            target=self._heartbeat_loop, name=f"mllp-hb-{self._cfg.port}", daemon=True
        )
        self._hb_thread.start()

    def _stop_heartbeat(self) -> None:
        self._hb_stop.set()
        thr = self._hb_thread
        self._hb_thread = None
        if thr is not None and thr.is_alive() and thr is not threading.current_thread():
            thr.join(timeout=2.0)

    def _heartbeat_loop(self) -> None:
        interval = max(0.5, float(self._cfg.heartbeat_s))
        while not self._hb_stop.is_set():
            if self._hb_stop.wait(interval):
                return
            result = self.heartbeat()
            self._last_ack_at = time.time()
            if result.kind is AckKind.ACK:
                if result.message_id is not None:
                    self._last_message_id = result.message_id
                self._set_state("connected", f"hb ok msa={result.message_id}")
            else:
                self._set_state("heartbeat_failed", f"hb not ack: {result.kind}")
                # Best-effort reconnect on next tick (don't busy-loop here)
                try:
                    self.close()
                except Exception:  # noqa: BLE001
                    pass

    def _set_state(self, new_state: str, reason: str) -> None:
        if new_state == self._state:
            return
        old = self._state
        self._state = new_state
        log.info("mllp state %s -> %s (%s) on %s", old, new_state, reason, self.endpoint())
        if self._on_state_change is not None:
            try:
                self._on_state_change(new_state, reason)
            except Exception:  # noqa: BLE001
                log.exception("on_state_change callback raised")


__all__ = [
    "MLLPClient",
    "MLLPConfig",
    "MLLPConnectionError",
    "MLLPProtocolError",
    "MLLPError",
    "AckKind",
    "AckResult",
    "VT",
    "FS",
    "CR",
    "ACK_BYTE",
    "NACK_BYTE",
    "HEARTBEAT_PAYLOAD",
]
