"""安全审计：状态非法迁移告警聚合。

:class:`AlertsRepository` 是状态机拦截事件的**唯一**写入与读取入口。

为什么独立模块
-------------

1. ``StateGuard`` 在非法迁移时既要写 ``alerts`` 表又要**异步**触发
   ``NOTIFY_WEBHOOK_URL``（如果配置了）。把"写库"和"外发"耦合在
   ``state.py`` 里会让该模块变成跨网络副作用的中心，单元测试难以
   走 ``pytest -k`` 切分。
2. 告警聚合（``count_last_hour`` / ``list_recent``）只读，不该被
   状态机主路径知道——它属于**审计消费**层（CLI / 群机器人 / 飞检
   导出）。单独模块便于以后替换存储（落 Postgres / 落 ES）而不动
   :mod:`state`。
3. 失败模式分层：``alerts`` 写库失败**不**影响状态机拒绝语义
   （不能让"审计层坏了"放行越权迁移）；webhook 失败**不**影响
   状态机拒绝语义（不能让"网络抖动"丢审计行）。两层互不阻塞。

数据契约
--------

- ``insert(...)`` 同步落库；落库失败抛 ``AlertsRepositoryError``，
  调用方（``StateGuard``）记一条 warning 后**继续**抛
  ``StateTransitionError``——审计缺一行不能改变状态机语义。
- ``list_recent(limit)`` 倒序返回最多 ``limit`` 条，**含**已
  归档的（``archive_ym`` 不参与过滤，告警永远不归档）。返回
  ``list[Alert]``，调用方负责序列化。
- ``count_last_hour()`` 仅按 ``ts`` 窗口过滤，**不**按实体——告警
  阈值是「全系统单位时间拦截数」，不分 ticket / channel。

webhook 触发
------------

``notify_webhook_if_threshold(url, threshold=10)`` 是 CLI 用的
便捷封装：先 ``count_last_hour()``，超过阈值才 POST 一条 JSON
提醒（``{"text": "...", "count": N, "threshold": 10}``）。**幂等**
副作用：单次 CLI 调用最多触发一次，重复调用由调用方自己把控
（典型做法：cron 5 分钟一次，每次都重算当前 1 小时窗口）。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from sqlmodel import Session, select

from itops.common.db import Alert, get_engine

log = logging.getLogger("itops.alerts")


# Per-call webhook HTTP timeout. The push is fire-and-forget; we don't
# want a slow webhook to keep the CLI hostage.
_WEBHOOK_TIMEOUT_SEC = 5.0


class AlertsRepositoryError(RuntimeError):
    """Raised when the alerts table is unavailable or rejects a write."""


@dataclass(frozen=True)
class WebhookTriggerResult:
    """Outcome of :func:`notify_webhook_if_threshold`.

    ``sent`` is True only when an HTTP POST actually went out (i.e. the
    threshold was met **and** the webhook responded 2xx). ``count`` /
    ``threshold`` are the inputs that were evaluated; useful for the
    CLI to print a single-line summary.
    """

    sent: bool
    count: int
    threshold: int
    status_code: int | None
    reason: str


class AlertsRepository:
    """Thin repository over the ``alerts`` table.

    The class is intentionally **stateless**; the engine is fetched
    per-call from :func:`itops.common.db.get_engine` so test fixtures
    that swap ``DB_PATH`` (see ``tests/conftest.py``) keep working
    without callers having to know the singleton was reset.
    """

    @staticmethod
    def insert(
        *,
        entity_type: str,
        entity_id: int,
        from_state: str,
        to_state: str,
        actor: str,
        reason: str,
    ) -> int:
        """Append a new alert row. Returns the new row's primary key.

        Failure modes:

        - ``entity_type`` not in ``{ticket, channel}`` → still inserts
          (audit needs to capture even malformed callers); we do
          **not** validate here to keep this layer thin.
        - DB write fails (engine missing, schema not initialized) →
          raises :class:`AlertsRepositoryError`. Callers should log
          and swallow so the underlying state-machine rejection
          still propagates.
        """

        eng = get_engine()
        try:
            with Session(eng) as session:
                row = Alert(
                    entity_type=entity_type,
                    entity_id=entity_id,
                    from_state=from_state,
                    to_state=to_state,
                    actor=actor,
                    reason=(reason or "")[:500],
                )
                session.add(row)
                session.commit()
                session.refresh(row)
                return int(row.id or 0)
        except Exception as exc:  # pragma: no cover - safety net
            log.warning("alerts.insert failed: %s", exc)
            raise AlertsRepositoryError(str(exc)) from exc

    @staticmethod
    def list_recent(limit: int = 100) -> list[Alert]:
        """Return the most recent ``limit`` alert rows, newest first.

        ``limit`` is clamped to ``[1, 1000]`` so an accidentally large
        value can't drag the CLI / dashboard into a multi-second scan.
        """

        bounded = max(1, min(int(limit), 1000))
        eng = get_engine()
        with Session(eng) as session:
            stmt = select(Alert).order_by(Alert.ts.desc()).limit(bounded)
            return list(session.exec(stmt).all())

    @staticmethod
    def count_last_hour(now: datetime | None = None) -> int:
        """Count alerts in the trailing 60 minutes.

        ``now`` is overridable for deterministic tests; default is the
        current UTC instant. The window is ``[now - 1h, now]`` (both
        inclusive at the boundary), which is the simplest definition
        for "hits per hour" without DST headaches (we're in UTC).
        """

        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=1)
        eng = get_engine()
        with Session(eng) as session:
            stmt = select(Alert).where(Alert.ts >= cutoff, Alert.ts <= now)
            return int(len(session.exec(stmt).all()))


# ---------------------------------------------------------------------------
# Webhook trigger
# ---------------------------------------------------------------------------


def notify_webhook_if_threshold(
    url: str | None = None,
    *,
    threshold: int = 10,
    now: datetime | None = None,
    client: httpx.Client | None = None,
) -> WebhookTriggerResult:
    """Push a single notification when last-hour count ≥ ``threshold``.

    The function is a **side-effect boundary** for the alert pipeline:

    - threshold **not** met → return immediately with ``sent=False``
      and no HTTP call (this is the common case during quiet hours).
    - threshold met but ``url`` empty / unset → return ``sent=False``
      with reason explaining "no URL configured" so the CLI can print
      "would have sent" without lying to the operator.
    - threshold met and ``url`` set → POST ``{"text", "count",
      "threshold"}`` as JSON; record status code. Network / timeout
      errors are caught and turned into ``sent=False`` with a reason
      — the threshold is still observable via the function's return
      value, so the caller can decide whether to retry.

    ``client`` is the optional httpx injection point used by tests to
    avoid real network I/O; production paths let ``httpx.Client``
    spin up internally so the call is self-contained.
    """

    if threshold <= 0:
        raise ValueError(f"threshold must be positive, got {threshold}")

    count = AlertsRepository.count_last_hour(now=now)
    target = (url if url is not None else os.environ.get("NOTIFY_WEBHOOK_URL", "")).strip()
    if count < threshold:
        return WebhookTriggerResult(
            sent=False, count=count, threshold=threshold,
            status_code=None, reason="below_threshold",
        )
    if not target:
        return WebhookTriggerResult(
            sent=False, count=count, threshold=threshold,
            status_code=None, reason="webhook_url_not_configured",
        )

    payload: dict[str, Any] = {
        "text": (
            f"[itops] state-machine illegal-transition alert: "
            f"{count} hits in the last hour (threshold {threshold})"
        ),
        "count": count,
        "threshold": threshold,
    }
    body = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/json"}
    owns_client = client is None
    cli = client or httpx.Client(timeout=_WEBHOOK_TIMEOUT_SEC)
    try:
        resp = cli.post(target, content=body, headers=headers)
        ok = 200 <= resp.status_code < 300
        return WebhookTriggerResult(
            sent=ok, count=count, threshold=threshold,
            status_code=int(resp.status_code),
            reason="ok" if ok else f"http_{resp.status_code}",
        )
    except httpx.HTTPError as exc:
        log.warning("alerts webhook POST failed: %s", exc)
        return WebhookTriggerResult(
            sent=False, count=count, threshold=threshold,
            status_code=None, reason=f"network_error: {exc.__class__.__name__}",
        )
    finally:
        if owns_client:
            try:
                cli.close()
            except Exception:  # pragma: no cover - defensive
                pass


__all__ = [
    "AlertsRepository",
    "AlertsRepositoryError",
    "WebhookTriggerResult",
    "notify_webhook_if_threshold",
]
