"""OpenAI-compatible HTTP gateway. Single chokepoint for all LLM calls.

Spec reference
--------------
* Endpoints: ``POST /v1/chat/completions`` (the base URL is expected to include /v1)
* Required env: ``MODEL_BASE_URL``, ``MODEL_API_KEY``, ``MODEL_NAME``,
  ``MODEL_TIMEOUT``
* Failures (each yields :class:`ModelError` + ``model_calls.status``) :

  - ``timeout``     → retry twice then ``ModelError``
  - ``http_4xx``    → no retry; immediate ``ModelError``
  - ``http_5xx``    → retry twice then ``ModelError``
  - ``schema_failed`` → response could not JSON-parse or Pydantic schema refused it
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from typing import Any, Mapping

import httpx

from sqlmodel import Session

from itops.common.db import ModelCall, get_engine
from itops.common.retry import MaxRetriesExceeded, retry


DEFAULT_TIMEOUT = 30


class ModelError(RuntimeError):
    """Wraps model-endpoint failures with a normalised status code."""

    def __init__(self, message: str, code: str = "model_error") -> None:
        super().__init__(message)
        self.code = code
        self.bucket = code  # alias used by tests + audit; explicit code wins


class ModelGateway:
    """Stateless wrapper around an OpenAI-compatible endpoint."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: int | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("MODEL_BASE_URL") or "http://localhost:11434/v1").rstrip("/")
        self.api_key = api_key or os.environ.get("MODEL_API_KEY") or ""
        self.model = model or os.environ.get("MODEL_NAME") or "gpt-4o-mini"
        self.timeout = timeout or int(os.environ.get("MODEL_TIMEOUT") or DEFAULT_TIMEOUT)
        self._client: httpx.Client | None = None

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # -------------------- helpers --------------------

    @staticmethod
    def hash_prompt(messages: list[Mapping[str, str]]) -> str:
        canonical = json.dumps(messages, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    # -------------------- public API --------------------

    def chat(
        self,
        messages: list[Mapping[str, str]],
        *,
        response_format: Mapping[str, Any] | None = None,
        tools: list[Mapping[str, Any]] | None = None,
        temperature: float = 0.0,
        intent: str = "intake",
        ref_id: str | None = None,
    ) -> dict[str, Any]:
        """Synchronous chat completion. Returns parsed dict on success.

        On retryable failure (timeout / 5xx), retries up to 3 attempts then
        raises :class:`ModelError` with bucket ``timeout`` or ``http_5xx``.
        On 4xx, raises immediately with bucket ``http_4xx``.
        On schema failure, raises immediately with bucket ``schema_failed``.
        """

        prompt_hash = self.hash_prompt(messages)
        body: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": temperature,
        }
        if response_format is not None:
            body["response_format"] = response_format
        if tools is not None:
            body["tools"] = tools

        start = time.time()
        try:
            payload = self._do_request_with_retry(body)
        except ModelError as exc:
            self._record(
                prompt_hash, "",
                latency_ms=int((time.time() - start) * 1000),
                status=exc.bucket, intent=intent, ref_id=ref_id, cost_tokens=0,
            )
            raise
        except MaxRetriesExceeded as exc:
            # Inspect original exception class to pick bucket
            last = exc.last_exception if hasattr(exc, "last_exception") else None
            text = str(exc)
            if isinstance(last, httpx.TimeoutException):
                bucket = "timeout"
            elif isinstance(last, httpx.HTTPStatusError):
                bucket = "http_5xx"
            elif isinstance(last, httpx.HTTPError):
                bucket = "http_error"
            else:
                bucket = "model_error"
            self._record(
                prompt_hash, "",
                latency_ms=int((time.time() - start) * 1000),
                status=bucket, intent=intent, ref_id=ref_id, cost_tokens=0,
            )
            raise ModelError(text, code=bucket) from exc
        else:
            self._record(
                prompt_hash,
                json.dumps(payload, ensure_ascii=False)[:480],
                latency_ms=int((time.time() - start) * 1000),
                status="ok",
                intent=intent,
                ref_id=ref_id,
                cost_tokens=int(payload.get("raw", {}).get("usage", {}).get("total_tokens", 0)) if isinstance(payload, dict) else 0,
            )
            return payload

    @retry(attempts=3, min_seconds=1, max_seconds=4, exceptions=(httpx.TimeoutException, httpx.HTTPError))
    def _do_request_with_retry(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._do_request(body)

    def _do_request(self, body: Mapping[str, Any]) -> dict[str, Any]:
        # Let httpx.TimeoutException and httpx.HTTPError propagate so the
        # @retry decorator on _do_request_with_retry can catch and retry them.
        r = self.client.post("/chat/completions", json=body)

        # 5xx → raise as httpx.HTTPStatusError so retry decorator catches it; after exhaustion
        # chat() above catches MaxRetriesExceeded and converts to ModelError(http_5xx).
        if 500 <= r.status_code < 600:
            raise httpx.HTTPStatusError(
                f"http_5xx: {r.status_code}", request=r.request, response=r,
            )

        # 4xx → non-retryable, raise ModelError directly
        if 400 <= r.status_code < 500:
            raise ModelError(f"http_4xx: {r.status_code} {r.text[:200]}", code="http_4xx")

        # Schema checks
        try:
            data = r.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise ModelError(f"schema_failed: invalid JSON {exc}", code="schema_failed") from exc

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"schema_failed: {exc}", code="schema_failed") from exc

        return {"content": content, "raw": data, "json": self._try_json(content)}

    @staticmethod
    def _try_json(content: str) -> Any:
        try:
            return json.loads(content)
        except (json.JSONDecodeError, ValueError):
            return None

    # -------------------- audit --------------------

    def _record(
        self,
        prompt_hash: str,
        response: str,
        *,
        latency_ms: int,
        status: str,
        intent: str,
        ref_id: str | None,
        cost_tokens: int,
    ) -> None:
        try:
            with Session(get_engine()) as session:
                session.add(
                    ModelCall(
                        intent=intent,
                        ref_id=ref_id,
                        prompt_hash=prompt_hash,
                        response=response[:480],
                        latency_ms=latency_ms,
                        status=status,
                        cost_tokens=cost_tokens,
                    )
                )
                session.commit()
        except Exception:  # noqa: BLE001 - audit must not break callers
            pass

    # -------------------- introspection --------------------

    def describe(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "model": self.model,
            "timeout": self.timeout,
            "api_key_set": bool(self.api_key and self.api_key != "sk-no-key"),
        }


__all__ = ["ModelError", "ModelGateway", "DEFAULT_TIMEOUT"]


# ---------------------------------------------------------------------------
# Async convenience
# ---------------------------------------------------------------------------


async def achat(
    gateway: ModelGateway,
    messages: list[Mapping[str, str]],
    **kwargs: Any,
) -> dict[str, Any]:
    return await asyncio.to_thread(gateway.chat, messages, **kwargs)
