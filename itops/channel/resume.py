"""Channel self-healing / resume daemon.

Responsibilities:

* Every ``probe_interval_s`` seconds, scan ``channels`` for any row whose
  ``status`` is ``failed``.
* For each ``failed`` row, attempt to bring it back to a healthy state:

  1. Open a fresh :class:`itops.channel.mllp.MLLPClient` against the
     configured ``host:port`` (looked up via the ``addresses`` registry —
     we keep one address per channel in a small ``addresses`` mapping
     loaded from env / config).
  2. Send a heartbeat frame.
  3. If AA → transition ``failed → resuming → recovered`` and remember
     the latest ``message_id`` as the new ``last_ack_message_id`` (this
     is the resume point — anything after this id is what the upstream
     has confirmed receipt of).
  4. If AE/timeout → stay in ``failed``; the next loop will try again.

The daemon is **only** invoked from ``python -m itops channel resume
[--once]`` (one-shot) or scheduled via the operations runbook; it is
*not* part of the FastAPI app. This keeps P2's failure path outside
the user-facing intake path.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from itops.channel.machine import ChannelStateMachine
from itops.channel.mllp import MLLPClient, MLLPConfig, MLLPConnectionError
from itops.channel.probe import Probe, ProbeConfig, ProbeOutcome
from itops.channel.store import ChannelRepository

log = logging.getLogger("itops.channel.resume")

DEFAULT_PROBE_INTERVAL_S = 60.0
DEFAULT_CONNECT_TIMEOUT_S = 3.0
DEFAULT_HEARTBEAT_S = 30.0

# 退避阶梯：连续恢复失败按 60s → 120s → 300s 升级；再次成功重置为 60s。
# 来源：`config/channels.yaml` 的 `channel_resume_state` 描述字段。
RESUME_BACKOFF_STEPS_S: tuple[int, ...] = (60, 120, 300)
RESUME_BACKOFF_DEFAULT_S: int = RESUME_BACKOFF_STEPS_S[0]


def load_addresses(env_var: str = "ITOPS_CHANNEL_ADDRESSES") -> dict[str, str]:
    """Load ``channel_id -> host:port`` mapping from a JSON env var.

    Format::

        ITOPS_CHANNEL_ADDRESSES='{"pacs-his":"10.1.2.3:2575","emr-emr":"10.1.2.4:2575"}'

    Returns an empty dict if the env var is unset / unparseable.
    """

    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("%s is not valid JSON; ignoring", env_var)
        return {}
    if not isinstance(parsed, dict):
        log.warning("%s must be a JSON object", env_var)
        return {}
    cleaned: dict[str, str] = {}
    for k, v in parsed.items():
        if isinstance(k, str) and isinstance(v, str) and ":" in v:
            cleaned[k] = v
    return cleaned


def _parse_hostport(addr: str, default_port: int = 2575) -> tuple[str, int]:
    if ":" not in addr:
        return addr, default_port
    host, _, port = addr.rpartition(":")
    try:
        return host, int(port)
    except ValueError:
        return host, default_port


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class ResumeResult:
    """Per-channel summary of one resume tick."""

    channel_id: str
    from_state: str
    to_state: str
    last_ack_message_id: Optional[str] = None
    outcome: str = "unknown"
    elapsed_ms: int = 0
    error: str = ""


@dataclass
class ResumeReport:
    """Aggregate over one ``run_once`` / full ``run`` cycle."""

    started_at: float
    finished_at: float
    results: list[ResumeResult] = field(default_factory=list)

    @property
    def recovered(self) -> int:
        return sum(1 for r in self.results if r.to_state == "recovered")

    @property
    def still_failed(self) -> int:
        return sum(1 for r in self.results if r.to_state == "failed")


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


class ResumeDaemon:
    """Watch ``channels`` and try to recover ``failed`` ones.

    Parameters
    ----------
    addresses:
        ``channel_id -> host:port`` mapping. From env (``ITOPS_CHANNEL_ADDRESSES``)
        by default.
    store:
        Optional :class:`ChannelRepository` override.
    machine:
        Optional :class:`ChannelStateMachine` override.
    probe_interval_s:
        Loop period.
    on_result:
        Optional callback ``(ResumeResult) -> None`` for testability.
    """

    def __init__(
        self,
        addresses: Mapping[str, str] | None = None,
        *,
        store: ChannelRepository | None = None,
        machine: ChannelStateMachine | None = None,
        probe_interval_s: float = DEFAULT_PROBE_INTERVAL_S,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        on_result: Optional[Callable[[ResumeResult], None]] = None,
    ) -> None:
        self._addresses: dict[str, str] = dict(addresses) if addresses else load_addresses()
        self._store = store or ChannelRepository()
        self._machine = machine or ChannelStateMachine()
        self._interval = max(1.0, float(probe_interval_s))
        self._connect_timeout = float(connect_timeout_s)
        self._heartbeat = float(heartbeat_s)
        self._stop_event = threading.Event()
        self._on_result = on_result

    # ------------------------------------------------------------------ public

    def stop(self) -> None:
        self._stop_event.set()

    def run_once(self) -> ResumeReport:
        """Run a single tick over all ``failed`` channels. Returns a report.

        Per-channel backoff semantics:

        * If ``channel_resume_state`` row exists and ``next_attempt_at`` is
          still in the future, skip the channel (outcome ``backoff_skip``).
          Keeps the table row untouched.
        * Otherwise proceed to the heartbeat probe. On ``AA``/recovery →
          clear the row. On failure → escalate ``backoff_seconds`` per
          :data:`RESUME_BACKOFF_STEPS_S` and bump ``attempt_count``.
        """

        started = time.time()
        results: list[ResumeResult] = []
        rows = self._store.list_by_status("failed")
        if not rows:
            return ResumeReport(started_at=started, finished_at=time.time(), results=results)
        now = datetime.now(timezone.utc)
        for row in rows:
            channel_id = row.channel_id
            state = self._store.get_resume_state(channel_id)
            if state is not None and state.next_attempt_at is not None:
                if state.next_attempt_at > now:
                    results.append(
                        ResumeResult(
                            channel_id=channel_id,
                            from_state=row.status or "failed",
                            to_state=row.status or "failed",
                            outcome="backoff_skip",
                            error=(
                                f"next_attempt_at={state.next_attempt_at.isoformat()} "
                                f"backoff_seconds={state.backoff_seconds}"
                            ),
                        )
                    )
                    continue
            results.append(self._handle_failed_channel(row))
        return ResumeReport(started_at=started, finished_at=time.time(), results=results)

    def run(self) -> None:
        """Loop forever until :meth:`stop` is called or SIGINT is received."""

        log.info(
            "ResumeDaemon starting (interval=%.1fs, channels=%d)",
            self._interval,
            len(self._addresses),
        )
        try:
            signal.signal(signal.SIGINT, lambda *_: self.stop())
        except (ValueError, OSError):
            pass  # not main thread / Windows

        while not self._stop_event.is_set():
            tick_started = time.time()
            try:
                report = self.run_once()
            except Exception as exc:  # noqa: BLE001
                log.exception("resume tick crashed: %s", exc)
                report = ResumeReport(started_at=tick_started, finished_at=time.time())
            if report.results:
                log.info(
                    "resume tick: recovered=%d still_failed=%d in %.0fms",
                    report.recovered,
                    report.still_failed,
                    (report.finished_at - report.started_at) * 1000,
                )
            # sleep with responsive shutdown
            remaining = self._interval - (time.time() - tick_started)
            if remaining > 0:
                self._stop_event.wait(remaining)

    async def arun(self, max_ticks: int | None = None) -> list[ResumeReport]:
        """Async main loop — ``asyncio.sleep(60s)`` between ticks.

        区别于同步的 :meth:`run`：

        * 间隔用 ``asyncio.sleep``，不阻塞事件循环，便于未来和 IMAP /
          webhook 等其他 asyncio 任务共存；
        * ``max_ticks`` 为 ``None`` 时与 ``run`` 一样**永续运行**，
          通过 :attr:`_stop_event` 停；非空时跑满 N 轮后返回每轮的
          :class:`ResumeReport`（便于测试与单轮调度）。
        """

        log.info(
            "ResumeDaemon.arun starting (interval=%.1fs, max_ticks=%s)",
            self._interval,
            max_ticks,
        )
        reports: list[ResumeReport] = []
        ticks = 0
        while not self._stop_event.is_set():
            tick_started = time.time()
            try:
                report = await asyncio.to_thread(self.run_once)
            except Exception as exc:  # noqa: BLE001
                log.exception("resume tick crashed: %s", exc)
                report = ResumeReport(started_at=tick_started, finished_at=time.time())
            reports.append(report)
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            # 间隔 = max(probe_interval, 1s)，用 asyncio.sleep 让出事件循环
            remaining = self._interval - (time.time() - tick_started)
            if remaining > 0:
                # 显式支持可被打断：每隔 1s 醒一次
                slept = 0.0
                while slept < remaining and not self._stop_event.is_set():
                    step = min(1.0, remaining - slept)
                    await asyncio.sleep(step)
                    slept += step
        return reports

    # ------------------------------------------------------ backoff helpers

    @staticmethod
    def next_backoff_seconds(attempt_count: int) -> int:
        """根据失败次数返回下一档退避秒数（60 → 120 → 300，>3 保持 300）。

        ``attempt_count`` 是**当前累计的失败次数**（即将被本次失败 +1
        之前的值）。失败次数 0 → 60s；1 → 120s；2+ → 300s。索引越界保护
        用 ``min(attempt_count, len-1)``。
        """

        if attempt_count < 0:
            attempt_count = 0
        idx = min(int(attempt_count), len(RESUME_BACKOFF_STEPS_S) - 1)
        return RESUME_BACKOFF_STEPS_S[idx]

    def _record_resume_attempt(
        self,
        channel_id: str,
        *,
        success: bool,
    ) -> None:
        """写入 ``channel_resume_state``：成功清零，失败按 attempt_count 升档。

        失败时 ``next_attempt_at = now + backoff_seconds``，下一次
        :meth:`run_once` 会在 ``next_attempt_at > now`` 时跳过该通道。
        """

        if success:
            self._store.clear_resume_state(channel_id)
            return
        prev = self._store.get_resume_state(channel_id)
        prev_attempts = (prev.attempt_count or 0) if prev is not None else 0
        new_attempts = prev_attempts + 1
        backoff = self.next_backoff_seconds(prev_attempts)
        now = datetime.now(timezone.utc)
        next_at = now + timedelta(seconds=int(backoff))
        self._store.upsert_resume_state(
            channel_id,
            attempt_count=new_attempts,
            backoff_seconds=int(backoff),
            last_attempt_at=now,
            next_attempt_at=next_at,
        )
        log.info(
            "resume backoff %s: attempt_count=%d -> %d, backoff=%ds, next_attempt_at=%s",
            channel_id,
            prev_attempts,
            new_attempts,
            int(backoff),
            next_at.isoformat(),
        )

    # ----------------------------------------------------------------- helpers

    def _handle_failed_channel(self, row) -> ResumeResult:
        from itops.common.db import Channel  # noqa: WPS433

        assert isinstance(row, Channel)
        channel_id = row.channel_id
        from_state = row.status or "failed"
        address = self._addresses.get(channel_id)
        if not address:
            # 没地址也算一次「失败」：让退避表记一次，下一档拉长到 60s 后再试
            self._record_resume_attempt(channel_id, success=False)
            return self._emit(
                ResumeResult(
                    channel_id=channel_id,
                    from_state=from_state,
                    to_state="failed",
                    outcome="no_address",
                    error=f"no address for {channel_id!r} in ITOPS_CHANNEL_ADDRESSES",
                )
            )
        host, port = _parse_hostport(address)

        # 1) Try a quick MLLP heartbeat. If that fails, we don't even try
        #    the state-machine transition.
        cfg = MLLPConfig(
            host=host,
            port=port,
            connect_timeout_s=self._connect_timeout,
            heartbeat_s=self._heartbeat,
        )
        client = MLLPClient(config=cfg)
        start = time.perf_counter()
        ack = None
        last_ack_id: Optional[str] = None
        try:
            client.connect()
            ack = client.heartbeat()
        except MLLPConnectionError as exc:
            elapsed = int((time.perf_counter() - start) * 1000)
            self._record_resume_attempt(channel_id, success=False)
            return self._emit(
                ResumeResult(
                    channel_id=channel_id,
                    from_state=from_state,
                    to_state="failed",
                    outcome="conn_error",
                    elapsed_ms=elapsed,
                    error=str(exc),
                )
            )
        finally:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

        elapsed = int((time.perf_counter() - start) * 1000)
        if ack is None or ack.kind.value != "AA":
            self._record_resume_attempt(channel_id, success=False)
            return self._emit(
                ResumeResult(
                    channel_id=channel_id,
                    from_state=from_state,
                    to_state="failed",
                    outcome="not_aa",
                    elapsed_ms=elapsed,
                    error=f"hb result={ack.kind.value if ack else 'none'}",
                )
            )

        # 2) Heartbeat OK — walk failed → resuming → recovered (two-step
        #    per the 5-state channel machine). update_state re-reads the
        #    row, so the second call sees status="resuming" and accepts
        #    resuming → recovered.
        last_ack_id = ack.message_id or row.last_ack_message_id
        try:
            self._store.update_state(
                channel_id=row.id,
                new_state="resuming",
                last_ack_message_id=last_ack_id,
                actor="resume",
                reason=f"hb ok after {elapsed}ms; ack_id={last_ack_id}",
            )
            self._store.update_state(
                channel_id=row.id,
                new_state="recovered",
                last_ack_message_id=last_ack_id,
                actor="resume",
                reason=f"resumed; ack_id={last_ack_id}",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "state transition failed for %s: %s",
                channel_id,
                exc,
            )
            self._record_resume_attempt(channel_id, success=False)
            return self._emit(
                ResumeResult(
                    channel_id=channel_id,
                    from_state=from_state,
                    to_state="failed",
                    outcome="state_error",
                    last_ack_message_id=last_ack_id,
                    elapsed_ms=elapsed,
                    error=str(exc),
                )
            )
        # 3) 成功恢复：清空退避状态（attempt_count=0, 下一轮失败重新从 60s 起算）
        self._record_resume_attempt(channel_id, success=True)
        return self._emit(
            ResumeResult(
                channel_id=channel_id,
                from_state=from_state,
                to_state="recovered",
                last_ack_message_id=last_ack_id,
                outcome="recovered",
                elapsed_ms=elapsed,
            )
        )

    def _emit(self, result: ResumeResult) -> ResumeResult:
        if self._on_result is not None:
            try:
                self._on_result(result)
            except Exception:  # noqa: BLE001
                log.exception("on_result callback raised")
        log.info(
            "resume %s: %s -> %s (%s) ack=%s",
            result.channel_id,
            result.from_state,
            result.to_state,
            result.outcome,
            result.last_ack_message_id,
        )
        return result


# ---------------------------------------------------------------------------
# CLI shim — ``python -m itops channel resume [--once] [--interval S]``
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="itops channel resume",
        description="Watch channels table; try to recover failed channels.",
    )
    parser.add_argument("--once", action="store_true", help="run a single tick and exit")
    parser.add_argument("--interval", type=float, default=DEFAULT_PROBE_INTERVAL_S)
    parser.add_argument("--connect-timeout", type=float, default=DEFAULT_CONNECT_TIMEOUT_S)
    parser.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_S)
    args = parser.parse_args(argv)

    from itops.common.db import init_db  # noqa: WPS433

    init_db()
    daemon = ResumeDaemon(
        probe_interval_s=args.interval,
        connect_timeout_s=args.connect_timeout,
        heartbeat_s=args.heartbeat,
    )
    if args.once:
        report = daemon.run_once()
        print(
            json.dumps(
                {
                    "recovered": report.recovered,
                    "still_failed": report.still_failed,
                    "elapsed_s": round(report.finished_at - report.started_at, 3),
                    "results": [
                        {
                            "channel_id": r.channel_id,
                            "from_state": r.from_state,
                            "to_state": r.to_state,
                            "last_ack_message_id": r.last_ack_message_id,
                            "outcome": r.outcome,
                            "elapsed_ms": r.elapsed_ms,
                            "error": r.error,
                        }
                        for r in report.results
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    daemon.run()
    return 0


__all__ = [
    "ResumeDaemon",
    "ResumeReport",
    "ResumeResult",
    "load_addresses",
    "DEFAULT_PROBE_INTERVAL_S",
    "DEFAULT_CONNECT_TIMEOUT_S",
    "DEFAULT_HEARTBEAT_S",
    "RESUME_BACKOFF_STEPS_S",
    "RESUME_BACKOFF_DEFAULT_S",
]


# ---------------------------------------------------------------------------
# Helper for tests: build a MLLP-backed probe to drive a channel from
# "failed" back to "recovered" without going through the live daemon.
# ---------------------------------------------------------------------------


def make_quick_probe(host: str, port: int) -> Probe:
    """Construct a :class:`Probe` for ad-hoc testing of the resume path."""

    cfg = ProbeConfig(host=host, port=port, timeout_s=2.0, failure_threshold=3)
    return Probe(config=cfg)
