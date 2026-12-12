"""FastAPI app factory + lifespan + root SSE placeholder route.

The application is mounted at ``http://127.0.0.1:8080`` by the CLI.
Actual ticket / channel routes get registered in subsequent tasks (P1 / P2).
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI

from itops.common.credentials import load_credentials
from itops.common.db import get_engine, init_db
from itops.common.logging import setup_logging
from itops.common.model import ModelGateway


log = logging.getLogger("itops.app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize three-track JSONL logging + SQLite + ModelGateway probe on boot."""

    # Bind the three rotating JSONL tracks before any other component
    # starts emitting — this guarantees every subsequent ``write_tool_call_log``
    # and ``log.info({...})`` lands in the right file.
    setup_logging("intake")
    setup_logging("channel")
    setup_logging("model")

    init_db()
    creds = load_credentials(strict=False)  # don't fail the web server if MODEL is missing
    gw = ModelGateway()
    try:
        gw.describe()
        log.info("model gateway ready: %s", gw.describe())
    except Exception as exc:  # noqa: BLE001
        log.warning("model gateway describe failed: %s", exc)
    app.state.model = gw
    app.state.creds = creds
    yield
    gw.close()


def create_app() -> FastAPI:
    """Return a FastAPI instance with lifespan wired."""

    logging.basicConfig(
        level=os.environ.get("ITOPS_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = FastAPI(title="hospital-it-ops", version="0.1.0", lifespan=lifespan)

    from fastapi.staticfiles import StaticFiles
    from pathlib import Path

    from itops.common.sse import broadcaster
    from itops.dashboard.routes import router as dashboard_router
    from itops.ticket.intake_http import router as intake_http_router
    from itops.ticket.intake_webhook import router as intake_webhook_router

    # 静态文件（CSS / JS）— 与 Jinja2 模板同源
    _static_dir = Path(__file__).resolve().parent.parent / "dashboard" / "static"
    if _static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

    # P1 多泳道 Web 看板（GET /, /sse, /api/tickets, /api/tickets/{id},
    # /api/tickets/{id}/transition, /api/lane_summary）。注册在
    # intake routers 之后；其内置的 /sse 覆盖上面占位路由。
    app.include_router(dashboard_router)

    # P1 multi-channel intake — HTTP POST /intake (Bearer token)
    # + /webhook/wecom (企业微信 callback). IMAP IDLE is a daemon,
    # not a route — see `python -m itops ticket serve-intake`.
    app.include_router(intake_http_router)
    app.include_router(intake_webhook_router)

    app.state.broadcaster = broadcaster
    return app


__all__ = ["create_app", "lifespan"]
