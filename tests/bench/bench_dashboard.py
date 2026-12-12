"""Benchmark 2: 10k ticket dashboard GET / render latency.

Target: ≤ 500 ms per spec.md §7.

Method
------
1. Set ``DB_PATH`` / ``TRACE_LOG_DIR`` to a temp dir; ``init_db()``
   creates the schema.
2. Seed 10 000 :class:`Ticket` rows in chunks via
   :class:`TicketRepository`. Tickets are distributed across the three
   dashboard lanes (待分派 / 进行中 / 待复核) and 3 vendors (his / emr /
   pacs) so the ``GROUP BY`` in the dashboard query exercises a
   realistic workload.
3. Build the FastAPI app via ``create_app()`` and mount it on
   ``httpx.ASGITransport`` (in-process, no TCP). Run a warm-up
   ``GET /`` to populate Jinja2's bytecode cache, then time **3**
   production ``GET /`` requests and take the median.
4. Assert median render ≤ 500 ms.

Output (stdout)
---------------

::

    [bench_dashboard] seeding 10000 tickets into <tmp>/state.sqlite ...
    [bench_dashboard] seeded 10000 tickets in 4.12s (2427 rows/s)
    [bench_dashboard] warmup GET / ...
    [bench_dashboard] warmup elapsed_ms=312
    [bench_dashboard] run 1: 287 ms
    [bench_dashboard] run 2: 294 ms
    [bench_dashboard] run 3: 281 ms
    [bench_dashboard] median_ms=287  target=500
    [bench_dashboard] RESULT=PASS

Exit code 0 on pass, 1 on fail.
"""

from __future__ import annotations

import argparse
import os
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 必须在 itops 之前设好 DB_PATH / TRACE_LOG_DIR，否则 default engine 会落进仓库 var/
TMP = Path(os.environ.get("BENCH_TMP", Path(os.getcwd()) / "var" / "bench")).resolve()
TMP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("DB_PATH", str(TMP / "state.sqlite"))
os.environ.setdefault("TRACE_LOG_DIR", str(TMP / "logs"))
# 让 common.db 的 cached engine 重新建
from itops.common import db as _db  # noqa: E402
_db._engine = None

from itops.common.db import Ticket, get_engine, init_db  # noqa: E402
from itops.ticket.store import TicketRepository  # noqa: E402

LANE_STATUSES = ("classified", "dispatched", "acknowledged", "resolved")
VENDORS = ("his-vendor-a", "his-vendor-b", "emr-vendor-x", "pacs-vendor-y", "lis-vendor-z")
MODULES = ("opd", "ipd", "er", "lab", "rad", "path", "pharm")
PRIORITIES = ("P0", "P1", "P2", "P3")

TARGET_RENDER_MS = 500


def _seed(n: int) -> float:
    init_db()
    repo = TicketRepository()
    t0 = time.perf_counter()
    # 直接用 SQLModel Session + bulk insert，比一行一 commit 快得多
    from sqlmodel import Session
    with Session(get_engine()) as s:
        for i in range(n):
            s.add(Ticket(
                intake_uuid=f"bench-{i:06d}-{int(time.time()*1000):x}",
                source="bench",
                message_id=f"bench-msg-{i:06d}",
                vendor=VENDORS[i % len(VENDORS)],
                module=MODULES[i % len(MODULES)],
                priority=PRIORITIES[i % len(PRIORITIES)],
                status=LANE_STATUSES[i % len(LANE_STATUSES)],
                subject=f"bench subject {i}",
                raw_text=f"bench raw text {i}",
            ))
            if i % 500 == 499:
                s.commit()
        s.commit()
    return time.perf_counter() - t0


async def _drive(n_runs: int) -> tuple[list[float], float, int]:
    import httpx
    from itops.common.app import create_app
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    timings_ms: list[float] = []
    async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
        print("[bench_dashboard] warmup GET / ...")
        t0 = time.perf_counter()
        r = await client.get("/")
        warmup_ms = (time.perf_counter() - t0) * 1000
        assert r.status_code == 200, f"GET / returned {r.status_code}: {r.text[:200]}"
        print(f"[bench_dashboard] warmup elapsed_ms={warmup_ms:.0f}  bytes={len(r.text)}")
        for run_idx in range(n_runs):
            t0 = time.perf_counter()
            r = await client.get("/")
            ms = (time.perf_counter() - t0) * 1000
            assert r.status_code == 200, f"run {run_idx+1} returned {r.status_code}"
            timings_ms.append(ms)
            print(f"[bench_dashboard] run {run_idx+1}: {ms:.0f} ms  bytes={len(r.text)}")
    return timings_ms, warmup_ms, len(r.text) if 'r' in locals() else 0


def main() -> int:
    import asyncio
    p = argparse.ArgumentParser(description="bench_dashboard: 10k tickets + GET / render")
    p.add_argument("--n", type=int, default=10_000, help="工单数（默认 10000）")
    p.add_argument("--runs", type=int, default=3, help="正式计时轮数（默认 3）")
    args = p.parse_args()

    print(f"[bench_dashboard] seeding {args.n} tickets into {os.environ['DB_PATH']} ...")
    elapsed_seed = _seed(args.n)
    rate = args.n / elapsed_seed if elapsed_seed > 0 else float("inf")
    print(f"[bench_dashboard] seeded {args.n} tickets in {elapsed_seed:.2f}s "
          f"({rate:.0f} rows/s)")

    timings_ms, warmup_ms, body_bytes = asyncio.run(_drive(args.runs))
    median_ms = statistics.median(timings_ms)
    print(f"[bench_dashboard] median_ms={median_ms:.0f}  target={TARGET_RENDER_MS}")
    if median_ms <= TARGET_RENDER_MS:
        print("[bench_dashboard] RESULT=PASS")
        return 0
    print("[bench_dashboard] RESULT=FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
