"""Mock FHIR R4 server — starlette mini app for integration tests.

这是一个 **真 HTTP** mock（走 ``127.0.0.1:<port>``），与 ``mock_server.py``
基于 :class:`httpx.MockTransport` 的 in-process mock 是两层：前者跑全栈
HTTP 路径（鉴权头、content-type、URL 拼接、token 缓存），后者只验证
``FHIRClient`` 内部 HTTP 拼装。

路由：

* ``POST /_services/smart-auth/token`` — OAuth2 ``client_credentials``。
  校验 ``grant_type=client_credentials``，并要求 ``client_id`` /
  ``client_secret`` 存在；返回 ``{access_token, expires_in, token_type}``。
* ``GET /ImagingStudy/{study_id}`` — 命中 ``ImagingStudy_001.json..005.json``；
  缺则 404。所有资源均已**脱敏**（无 ``Patient.name`` / ``identifier`` /
  ``birthDate`` / ``gender`` / ``address`` / ``telecom``）。
* ``GET /ServiceRequest/{sr_id}`` — 单条脱敏 ServiceRequest。

安全护栏：所有资源端点要求 ``Authorization: Bearer <token>``，缺则 401。
**只接受 mock token**（与 ``MockFHIRServer.access_token`` 一致），
其他任意 token 一律拒绝，避免测试因凭据漂移而误判。
"""

from __future__ import annotations

import json
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# 仅在 mock 范围内接受此 token；其他 token 一律 401
MOCK_BEARER_TOKEN = "MOCK-SERVER-TOKEN"
# 任意非空 client_id/secret 都可拿 token
_FIXED_PAYLOAD = {
    "resourceType": "ServiceRequest",
    "status": "active",
    "intent": "order",
    "subject": {"reference": "Patient/redacted"},
}


def _load_imaging_studies() -> dict[str, dict]:
    """从当前目录加载 5 条 ``ImagingStudy_NNN.json`` 样例，按 id 索引。"""

    here = Path(__file__).parent
    studies: dict[str, dict] = {}
    for path in sorted(here.glob("ImagingStudy_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        rid = payload.get("id")
        if rid:
            studies[rid] = payload
    return studies


_IMAGING_STUDIES: dict[str, dict] = {}


def _imaging_studies() -> dict[str, dict]:
    """懒加载：避免 import 时强制读盘。"""

    if not _IMAGING_STUDIES:
        _IMAGING_STUDIES.update(_load_imaging_studies())
    return _IMAGING_STUDIES


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


async def token(request: Request) -> JSONResponse:
    """OAuth2 client_credentials token 端点。"""

    form = await request.form()
    grant_type = form.get("grant_type")
    if grant_type != "client_credentials":
        return JSONResponse(
            {"error": "unsupported_grant_type"},
            status_code=400,
        )
    client_id = form.get("client_id")
    client_secret = form.get("client_secret")
    if not client_id or not client_secret:
        return JSONResponse(
            {"error": "invalid_client"},
            status_code=401,
        )
    return JSONResponse(
        {
            "access_token": MOCK_BEARER_TOKEN,
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )


def _require_bearer(request: Request) -> JSONResponse | None:
    """统一鉴权：Bearer 必须存在且值是 mock token。"""

    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return JSONResponse(
            {"resourceType": "OperationOutcome", "issue": [{"code": "forbidden"}]},
            status_code=401,
        )
    token_value = auth[len("Bearer "):].strip()
    if token_value != MOCK_BEARER_TOKEN:
        return JSONResponse(
            {"resourceType": "OperationOutcome", "issue": [{"code": "forbidden"}]},
            status_code=401,
        )
    return None


async def imaging_study(request: Request) -> JSONResponse:
    forbidden = _require_bearer(request)
    if forbidden is not None:
        return forbidden
    study_id = request.path_params["study_id"]
    payload = _imaging_studies().get(study_id)
    if payload is None:
        return JSONResponse(
            {"resourceType": "OperationOutcome", "issue": [{"code": "not-found"}]},
            status_code=404,
        )
    return JSONResponse(payload)


async def service_request(request: Request) -> JSONResponse:
    forbidden = _require_bearer(request)
    if forbidden is not None:
        return forbidden
    sr_id = request.path_params["sr_id"]
    body = dict(_FIXED_PAYLOAD)
    body["id"] = sr_id
    return JSONResponse(body)


async def not_found(request: Request) -> JSONResponse:
    return JSONResponse(
        {"resourceType": "OperationOutcome"},
        status_code=404,
    )


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def make_app() -> Starlette:
    """构造 starlette app，**不**包含启动逻辑（启动由 uvicorn 负责）。"""

    return Starlette(
        debug=False,
        routes=[
            Route("/_services/smart-auth/token", token, methods=["POST"]),
            Route(
                "/ImagingStudy/{study_id}",
                imaging_study,
                methods=["GET"],
            ),
            Route(
                "/ServiceRequest/{sr_id}",
                service_request,
                methods=["GET"],
            ),
        ],
    )


# ---------------------------------------------------------------------------
# CLI entry point — for the ``demo.sh`` one-shot demo and for ad-hoc probes
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run the FHIR mock under uvicorn until SIGINT / SIGTERM."""

    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(
        prog="tests.fixtures.fhir.server",
        description="FHIR R4 mock (starlette + uvicorn) for the demo and probes.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0,
                        help="0 = ephemeral; demo.sh picks 9998")
    args = parser.parse_args(argv)
    config = uvicorn.Config(
        make_app(),
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    print(
        f"[fhir-mock] starting uvicorn on {args.host}:{args.port} "
        f"(token={MOCK_BEARER_TOKEN})",
        flush=True,
    )
    server.run()
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via -m
    raise SystemExit(main())
