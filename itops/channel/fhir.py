"""FHIR R4 客户端（只读，仅用于核对 message_id ↔ channel_id 绑定）。

设计原则（**必读**）：

* 读 FHIR R4 资源 **仅**为 channel self-healing 路径服务：在 P2 收到
  dead_letter 或发现 channel failed 时，按 ``message_id`` 调一次
  ``ImagingStudy.read`` 把 ``study_id / status`` 拉回来做"上游是否
  真正接收过这条消息"的核对，**不**用任何 Patient / 人名 / 身份证
  字段做展示或日志。
* 客户端 **不**把 Patient 字段写入 ``logs/``，**不**写库
  （``fhir_patients`` 之类表本项目根本不存在）。每次 fetch 写一条
  ``logs/channel_fhir_<YYYY-MM-DD>.jsonl`` 事件行，字段走白名单
  :data:`_ALLOWED_LOG_FIELDS` 严格过滤（任何不在白名单的 key 都被丢弃），
  这是"绝不落 Patient 字段"硬护栏的最后一公里。
* 失败时返回 ``None`` 或空摘要，**不**抛 — 调用方按"读不到"分支走
  规则归类即可。
* **OAuth2 client_credentials** 通过 :class:`FHIRClient._request_token`
  获取；token 在内存里缓存 TTL=1h（避免每次都去打 ``/token`` 端点）。
  凭据 ``FHIR_CLIENT_ID`` / ``FHIR_CLIENT_SECRET`` / ``FHIR_AUTH_URL``
  从环境变量读，**不**在代码里写死。
* **重试**走 :func:`_retry_5xx` 装饰器：5xx 最多 3 次指数退避，4xx
  立即抛 :class:`FhirError`，不重试。
* 真实 HTTP 走 ``httpx.Client``，测试里用 ``httpx.MockTransport`` 注入；
  ``tests/fixtures/fhir/mock_server.py`` 是基于 ``MockTransport`` 的
  自描述 mock server，支持 ``/token`` / ``ImagingStudy/{id}`` /
  ``ServiceRequest/{id}`` 端点，并可注入 5xx / 4xx 行为。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import httpx

log = logging.getLogger("itops.channel.fhir")

# 严禁写入 logs/ 的 Patient 字段白名单（key 黑名单的反向）：
# 写入 ``logs/channel_fhir_*.jsonl`` 时只允许这些 key 出现，其他一律
# 丢弃。Patient.name / Patient.identifier / Patient.birthDate / 任何
# 来自 ``raw`` 字典的可识别字段都不能透到磁盘。
_ALLOWED_LOG_FIELDS = frozenset(
    {
        "event",
        "ts",
        "channel",
        "message_id",
        "study_id",
        "status",
        "fetched",
        "error",
        "actor",
        "duration_ms",
    }
)


def _fhir_log_dir() -> Path:
    """FHIR 事件 JSONL 写入目录；默认 ``./logs``，可由 ``IT_OPS_FHIR_LOG_DIR`` 覆盖。"""

    raw = os.environ.get("IT_OPS_FHIR_LOG_DIR") or "logs"
    return Path(raw)


def _write_event(event: str, **fields: Any) -> Path | None:
    """写一条 ``logs/channel_fhir_<YYYY-MM-DD>.jsonl`` 事件行。

    * **只**持久化 :data:`_ALLOWED_LOG_FIELDS` 白名单内的字段，其他参数
      全部丢弃——这是"绝不落 Patient 字段"硬护栏的最后一公里。
    * 失败时只记 logger.warning，**不**抛（磁盘满 / 权限错都不应阻塞主流程）。
    * 返回写入的路径（用于测试断言）；出错返回 ``None``。
    """

    safe: dict[str, Any] = {k: v for k, v in fields.items() if k in _ALLOWED_LOG_FIELDS}
    safe["event"] = event
    safe["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    safe.setdefault("channel", "fhir")
    try:
        log_dir = _fhir_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.localtime())
        path = log_dir / f"channel_fhir_{day}.jsonl"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe, ensure_ascii=False) + "\n")
            fh.flush()
        return path
    except OSError as exc:  # pragma: no cover - 兜底
        log.warning("fhir log write failed: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


class FhirError(Exception):
    """FHIR HTTP 调用失败：4xx / 重试耗尽 / token 端点错误。

    4xx 立即抛；5xx 连续 3 次后抛；token 端点 4xx / 5xx 也抛。
    """


@dataclass
class ImagingStudySummary:
    """只读 FHIR R4 ``ImagingStudy`` 后的最小摘要。

    字段仅含：上游 ``study_id``（FHIR 资源 id）+ 资源 ``status``。
    **不**含 Patient.name / Patient.identifier / subject.display 等
    可识别字段 — 这是为了不把 PHI 写进 ``logs/`` 或内存外发。
    """

    study_id: Optional[str] = None
    status: Optional[str] = None  # registered / available / cancelled / ...
    raw: Mapping[str, Any] = field(default_factory=dict)
    fetched: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id,
            "status": self.status,
            "fetched": self.fetched,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Patient-field guard
# ---------------------------------------------------------------------------


_PATIENT_KEYS = {
    "name",
    "identifier",
    "identifier_list",
    "gender",
    "birthDate",
    "address",
    "telecom",
}


def _is_patient_subtree(item: Mapping[str, Any]) -> bool:
    """判断 dict 是否是 Patient 资源（直接是，或外层 Bundle.entry 包装）。"""

    if item.get("resourceType") == "Patient":
        return True
    inner = item.get("resource")
    if isinstance(inner, Mapping) and inner.get("resourceType") == "Patient":
        return True
    return False


def _scrub_patient_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    """从任意 FHIR resource JSON 树里删掉 Patient-related 字段。

    防御性地走一遍整棵树，遇到 Patient / name / identifier / birthDate
    等 key 直接剔除。返回值是新 dict，**不**修改原对象。
    """

    out: dict[str, Any] = {}
    for k, v in raw.items():
        if k in _PATIENT_KEYS:
            continue
        if k == "resourceType" and isinstance(v, str) and v == "Patient":
            # 整棵子树是 Patient → 不保留
            continue
        if isinstance(v, dict):
            out[k] = _scrub_patient_fields(v)
        elif isinstance(v, list):
            new_list = []
            for item in v:
                if isinstance(item, dict) and _is_patient_subtree(item):
                    # 整个 Patient 条目（常见于 Bundle.entry / entry[].resource）
                    # 直接丢弃，避免把 resourceType=Patient 包装透出去
                    continue
                if isinstance(item, dict):
                    new_list.append(_scrub_patient_fields(item))
                else:
                    new_list.append(item)
            out[k] = new_list
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# 5xx retry helper
# ---------------------------------------------------------------------------


def _retry_5xx(
    fn: Callable[..., httpx.Response],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.01,
) -> httpx.Response:
    """5xx 重试，最多 ``max_attempts`` 次指数退避；4xx 立即抛。

    Parameters
    ----------
    fn:
        调用方传入的 lambda / 函数，**必须**返回 ``httpx.Response``。
        抛 :class:`httpx.HTTPError`（网络层）会按 5xx 等价重试。
    max_attempts:
        最大尝试次数（含首次）。默认 3。
    base_delay:
        第一次重试的 sleep 秒数；后续按 ``base_delay * 2 ** (n-1)`` 退避。
        真实环境可调大（4/8/10s），测试里用 0.01s 跑得快。

    Returns
    -------
    httpx.Response
        2xx 响应（非 2xx 的 5xx 已被重试消化）。

    Raises
    ------
    FhirError
        4xx 立即抛（4xx 一定不是临时故障，不重试）。
        5xx 连续 ``max_attempts`` 次后抛。
    """

    attempt = 0
    last_exc: Exception | None = None
    while attempt < max_attempts:
        attempt += 1
        try:
            resp = fn()
        except httpx.HTTPError as exc:
            # 网络层错误 → 按 5xx 等价重试
            last_exc = exc
            log.info(
                "fhir http error on attempt %d/%d: %s",
                attempt, max_attempts, exc,
            )
            if attempt >= max_attempts:
                raise FhirError(
                    f"network error after {max_attempts} attempts: {exc}"
                ) from exc
            time.sleep(base_delay * (2 ** (attempt - 1)))
            continue

        if 500 <= resp.status_code < 600:
            log.info(
                "fhir 5xx on attempt %d/%d: status=%d",
                attempt, max_attempts, resp.status_code,
            )
            last_exc = FhirError(f"5xx after {max_attempts} attempts: {resp.status_code}")
            if attempt >= max_attempts:
                raise FhirError(
                    f"5xx after {max_attempts} attempts: status={resp.status_code}"
                ) from None
            time.sleep(base_delay * (2 ** (attempt - 1)))
            continue

        if 400 <= resp.status_code < 500:
            # 4xx 立即抛，不重试
            raise FhirError(
                f"4xx: status={resp.status_code} body={resp.text[:200]!r}"
            )

        # 2xx / 3xx：直接返回
        return resp

    # 兜底（理论上不会走到这里）
    raise FhirError(f"retry exhausted: {last_exc}")


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class FHIRClient:
    """最小 FHIR R4 客户端：OAuth2 + 只读 ``ImagingStudy`` / ``ServiceRequest``。

    Parameters
    ----------
    base_url:
        FHIR R4 server 根 URL（如 ``https://fhir.example.com/r4``）。
        从环境变量 ``FHIR_BASE_URL`` 读取，**不**写死。
    auth_url:
        OAuth2 token 端点 URL（``FHIR_AUTH_URL`` 环境变量）；
        缺省时回退到 ``<base_url>/_services/smart-auth/token``。
    client_id / client_secret:
        OAuth2 client_credentials 凭据；从环境变量
        ``FHIR_CLIENT_ID`` / ``FHIR_CLIENT_SECRET`` 读。
    transport:
        可选 :class:`httpx.BaseTransport` 注入（用于 ``MockTransport``）；
        不传则按 ``base_url`` 构造 ``httpx.Client``。
    token_ttl:
        token 缓存 TTL（秒），默认 3600。
    max_attempts:
        5xx 最大重试次数，默认 3。
    timeout:
        HTTP timeout（秒），默认 10.0。
    """

    def __init__(
        self,
        base_url: str | None = None,
        auth_url: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        transport: httpx.BaseTransport | None = None,
        token_ttl: int = 3600,
        max_attempts: int = 3,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("FHIR_BASE_URL") or "").rstrip("/")
        self.auth_url = (
            auth_url
            or os.environ.get("FHIR_AUTH_URL")
            or (self.base_url + "/_services/smart-auth/token" if self.base_url else "")
        )
        self.client_id = client_id or os.environ.get("FHIR_CLIENT_ID") or ""
        self.client_secret = client_secret or os.environ.get("FHIR_CLIENT_SECRET") or ""
        self.token_ttl = token_ttl
        self.max_attempts = max_attempts
        self.timeout = timeout

        # token 缓存（线程安全）：access_token / expires_at
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.Lock()

        self._transport = transport
        self._client: httpx.Client | None = None

    # -------------------------------------------------------------- lifecycle

    def _get_client(self) -> httpx.Client:
        """懒构造 :class:`httpx.Client`，测试中可注入 transport。"""

        if self._client is not None:
            return self._client
        if self._transport is not None:
            self._client = httpx.Client(transport=self._transport, timeout=self.timeout)
        else:
            self._client = httpx.Client(timeout=self.timeout)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def __enter__(self) -> "FHIRClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ OAuth2

    def _get_token(self, force_refresh: bool = False) -> str:
        """获取 access_token；缓存命中直接返回。

        缓存命中条件：未过期（``expires_at > now``）且 ``force_refresh`` 为 False。
        """

        if not self.auth_url:
            raise FhirError("FHIR_AUTH_URL not set")
        if not self.client_id or not self.client_secret:
            raise FhirError("FHIR_CLIENT_ID / FHIR_CLIENT_SECRET not set")

        with self._token_lock:
            now = time.time()
            if (
                not force_refresh
                and self._token is not None
                and self._token_expires_at > now
            ):
                return self._token

            client = self._get_client()
            try:
                resp = client.post(
                    self.auth_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                    headers={"Accept": "application/json"},
                )
            except httpx.HTTPError as exc:
                raise FhirError(f"token endpoint network error: {exc}") from exc

            if 400 <= resp.status_code < 500:
                raise FhirError(
                    f"token endpoint 4xx: status={resp.status_code} body={resp.text[:200]!r}"
                )
            if 500 <= resp.status_code < 600:
                raise FhirError(
                    f"token endpoint 5xx: status={resp.status_code}"
                )

            try:
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise FhirError(f"token endpoint non-JSON: {exc}") from exc

            access_token = payload.get("access_token")
            if not access_token:
                raise FhirError(f"token endpoint missing access_token: {payload!r}")

            expires_in = int(payload.get("expires_in") or self.token_ttl)
            self._token = access_token
            self._token_expires_at = now + min(expires_in, self.token_ttl)
            return self._token

    def invalidate_token(self) -> None:
        """清掉 token 缓存（测试 / 401 恢复用）。"""

        with self._token_lock:
            self._token = None
            self._token_expires_at = 0.0

    # ------------------------------------------------------------------ HTTP

    def _request_json(self, path: str) -> dict[str, Any]:
        """带 OAuth2 + 重试的 JSON GET。

        5xx 最多 ``max_attempts`` 次指数退避；4xx 立即抛 :class:`FhirError`。
        token 端点拿不到也直接抛。
        """

        if not self.base_url:
            raise FhirError("FHIR_BASE_URL not set")

        url = self.base_url.rstrip("/") + "/" + path.lstrip("/")
        client = self._get_client()

        def _do_request() -> httpx.Response:
            token = self._get_token()
            return client.get(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/fhir+json",
                },
            )

        resp = _retry_5xx(_do_request, max_attempts=self.max_attempts)
        try:
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            raise FhirError(f"non-JSON FHIR response: {exc}") from exc

    # ------------------------------------------------------------------ public

    def fetch_imaging_study(self, message_id: str) -> ImagingStudySummary:
        """按 ``message_id`` 拉一次 ``ImagingStudy``，**只**返回摘要。

        * 调用 ``GET <base_url>/ImagingStudy/{message_id}``；
        * 只取 ``.id`` / ``.status``，**不**读 ``.subject`` /
          ``.identifier`` / ``.encounter`` 之类可识别字段；
        * 4xx / 5xx 重试耗尽 → 返回 ``fetched=False`` 的空
          摘要 + ``error`` 描述，**不**抛。
        """

        if not message_id:
            return ImagingStudySummary(fetched=False, error="empty message_id")
        t0 = time.time()
        try:
            payload = self._request_json(f"ImagingStudy/{message_id}")
        except FhirError as exc:
            log.info("fhir ImagingStudy read failed for message_id=%s: %s", message_id, exc)
            _write_event(
                "fhir.imaging_study.failed",
                message_id=message_id,
                fetched=False,
                error=str(exc)[:200],
                duration_ms=int((time.time() - t0) * 1000),
            )
            return ImagingStudySummary(fetched=False, error=str(exc)[:200])

        safe_raw = _scrub_patient_fields(payload) if payload else {}
        summary = ImagingStudySummary(
            study_id=payload.get("id"),
            status=payload.get("status"),
            raw=safe_raw,
            fetched=True,
            error="",
        )
        _write_event(
            "fhir.imaging_study.fetched",
            message_id=message_id,
            study_id=summary.study_id,
            status=summary.status,
            fetched=True,
            duration_ms=int((time.time() - t0) * 1000),
        )
        return summary

    def fetch_service_request(self, message_id: str) -> ImagingStudySummary:
        """按 ``message_id`` 拉一次 ``ServiceRequest``，只取 id + status。

        复用同一个 ``ImagingStudySummary`` dataclass（字段语义一致）。
        """

        if not message_id:
            return ImagingStudySummary(fetched=False, error="empty message_id")
        t0 = time.time()
        try:
            payload = self._request_json(f"ServiceRequest/{message_id}")
        except FhirError as exc:
            log.info("fhir ServiceRequest read failed for message_id=%s: %s", message_id, exc)
            _write_event(
                "fhir.service_request.failed",
                message_id=message_id,
                fetched=False,
                error=str(exc)[:200],
                duration_ms=int((time.time() - t0) * 1000),
            )
            return ImagingStudySummary(fetched=False, error=str(exc)[:200])

        safe_raw = _scrub_patient_fields(payload) if payload else {}
        summary = ImagingStudySummary(
            study_id=payload.get("id"),
            status=payload.get("status"),
            raw=safe_raw,
            fetched=True,
            error="",
        )
        _write_event(
            "fhir.service_request.fetched",
            message_id=message_id,
            study_id=summary.study_id,
            status=summary.status,
            fetched=True,
            duration_ms=int((time.time() - t0) * 1000),
        )
        return summary


__all__ = [
    "FHIRClient",
    "FhirError",
    "ImagingStudySummary",
    "_scrub_patient_fields",
    "_retry_5xx",
    "_write_event",
]
