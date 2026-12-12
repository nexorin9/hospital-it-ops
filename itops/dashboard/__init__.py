"""P1 Web 看板 — 三泳道 + SSE 实时推送.

入口：``python -m itops dashboard serve`` 启动 uvicorn（默认 127.0.0.1:8080）。
模块说明：

- :mod:`itops.dashboard.routes` — FastAPI router: ``/`` ``/sse`` ``/api/tickets`` ``/api/tickets/{id}`` ``/api/tickets/{id}/transition``
- :mod:`itops.dashboard.cli`    — ``serve`` / ``transition`` / ``status`` 子命令
- :mod:`itops.dashboard.templates` — Jinja2 + HTMX 三泳道看板模板
- :mod:`itops.dashboard.static`    — CSS（配色 #1f4e79 / #2e7d32 / #c62828）+ SSE/HTMX JS
"""

__all__: list[str] = []
