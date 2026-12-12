"""Mock FHIR R4 server for tests, based on :class:`httpx.MockTransport`.

Endpoints
---------

* ``POST <base>/_services/smart-auth/token``  — OAuth2 client_credentials.
  Body: ``grant_type=client_credentials&client_id=...&client_secret=...``.
  默认回 ``{"access_token": "...", "expires_in": 3600, "token_type": "Bearer"}``。
  ``MockFHIRServer.token_status_code = 500`` 时改成 5xx，
  ``= 401`` 时改成 4xx。

* ``GET <base>/ImagingStudy/{id}`` — 默认回 ``{"resourceType":"ImagingStudy","id":...,"status":"available"}``。
  5xx 注入：``MockFHIRServer.imaging_5xx_count = N`` 让前 N 次回 503。
  4xx 注入：``MockFHIRServer.imaging_status_code = 404`` 永远回 404。

* ``GET <base>/ServiceRequest/{id}`` — 同上，但走 ``MockFHIRServer.service_request_*``。

注入的 :class:`httpx.MockTransport` 通过 ``MockFHIRServer.transport`` 暴露，
传给 :class:`itops.channel.fhir.FHIRClient` 即可。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable

import httpx


@dataclass
class MockFHIRServer:
    """In-process FHIR R4 mock for OAuth2 + ImagingStudy + ServiceRequest."""

    base_url: str = "https://fhir.mock.example/r4"
    auth_url: str = "https://fhir.mock.example/r4/_services/smart-auth/token"

    # ---- token 端点可调
    token_status_code: int = 200
    access_token: str = "MOCK-TOKEN-AAAA"
    expires_in: int = 3600

    # ---- resource 端点 5xx / 4xx 注入
    imaging_5xx_count: int = 0
    imaging_status_code: int | None = None  # 强制 4xx / 5xx
    service_request_5xx_count: int = 0
    service_request_status_code: int | None = None

    # ---- 计数（用于断言调用次数）
    token_call_count: int = 0
    imaging_call_count: int = 0
    service_request_call_count: int = 0
    request_log: list[httpx.Request] = field(default_factory=list)

    # ------------------------------------------------------------------ builder

    def _token_response(self) -> httpx.Response:
        if self.token_status_code != 200:
            return httpx.Response(
                self.token_status_code,
                json={"error": "invalid_client"},
            )
        return httpx.Response(
            200,
            json={
                "access_token": self.access_token,
                "expires_in": self.expires_in,
                "token_type": "Bearer",
            },
        )

    def _imaging_response(self, study_id: str) -> httpx.Response:
        # 5xx 注入
        if self.imaging_5xx_count > 0:
            self.imaging_5xx_count -= 1
            return httpx.Response(503, json={"resourceType": "OperationOutcome"})
        # 强制 status code 注入
        if self.imaging_status_code is not None:
            if 400 <= self.imaging_status_code < 600:
                return httpx.Response(
                    self.imaging_status_code,
                    json={"resourceType": "OperationOutcome"},
                )
        # 默认成功
        return httpx.Response(
            200,
            json={
                "resourceType": "ImagingStudy",
                "id": study_id,
                "status": "available",
                "subject": {"reference": "Patient/redacted"},
                "identifier": [{"value": "P-12345"}],  # 测试 scrubber
            },
        )

    def _service_request_response(self, sr_id: str) -> httpx.Response:
        if self.service_request_5xx_count > 0:
            self.service_request_5xx_count -= 1
            return httpx.Response(503, json={"resourceType": "OperationOutcome"})
        if self.service_request_status_code is not None:
            if 400 <= self.service_request_status_code < 600:
                return httpx.Response(
                    self.service_request_status_code,
                    json={"resourceType": "OperationOutcome"},
                )
        return httpx.Response(
            200,
            json={
                "resourceType": "ServiceRequest",
                "id": sr_id,
                "status": "active",
                "intent": "order",
                "subject": {"reference": "Patient/redacted"},
            },
        )

    def _handler(self, request: httpx.Request) -> httpx.Response:
        self.request_log.append(request)
        url = str(request.url)
        # ---- token 端点
        if request.method == "POST" and url.rstrip("/") == self.auth_url.rstrip("/"):
            self.token_call_count += 1
            return self._token_response()
        # ---- GET ImagingStudy
        if request.method == "GET" and "/ImagingStudy/" in url:
            self.imaging_call_count += 1
            # extract id from path
            study_id = url.rsplit("/ImagingStudy/", 1)[-1].split("?")[0]
            return self._imaging_response(study_id)
        # ---- GET ServiceRequest
        if request.method == "GET" and "/ServiceRequest/" in url:
            self.service_request_call_count += 1
            sr_id = url.rsplit("/ServiceRequest/", 1)[-1].split("?")[0]
            return self._service_request_response(sr_id)
        # 默认 404
        return httpx.Response(404, json={"resourceType": "OperationOutcome"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handler)

    # ------------------------------------------------------------------ helpers

    def reset(self) -> None:
        self.token_call_count = 0
        self.imaging_call_count = 0
        self.service_request_call_count = 0
        self.request_log.clear()
        self.imaging_5xx_count = 0
        self.service_request_5xx_count = 0
        self.imaging_status_code = None
        self.service_request_status_code = None
        self.token_status_code = 200


def make_fhir_client(server: MockFHIRServer, **overrides: object) -> "FHIRClient":
    """便捷构造 :class:`FHIRClient`，已注入 mock transport + 默认凭据。"""

    from itops.channel.fhir import FHIRClient

    return FHIRClient(
        base_url=server.base_url,
        auth_url=server.auth_url,
        client_id="test-client",
        client_secret="test-secret",
        transport=server.transport,
        token_ttl=overrides.pop("token_ttl", 3600),
        max_attempts=overrides.pop("max_attempts", 3),
        timeout=overrides.pop("timeout", 5.0),
        **overrides,
    )
