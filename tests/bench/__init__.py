"""Performance benchmarks.

Three scripts covering the two production hot paths (probe + MLLP send) and
one end-user render path (dashboard GET /):

* ``bench_probe.py`` — 100 channels concurrent MLLP probe via
  ``asyncio.gather`` + thread pool. Target **≥ 50 channels/second** on
  this machine. Measures wall-clock end-to-end latency and reports
  per-probe outcome breakdown (healthy / degraded / timeout).
* ``bench_dashboard.py`` — seed 10 000 tickets into a temp SQLite, then
  ``GET /`` over FastAPI's ASGI in-process transport, assert render
  completes in **≤ 500 ms** (per spec.md §7).
* ``bench_mllp.py`` — open one long-lived MLLP client, send 1 000
  ``ORM^O01`` messages sequentially, require **100% ACK received** and
  **p99 round-trip latency ≤ 100 ms**.

``run_all.sh`` wraps the three in a single runner and writes
``BENCHMARK.md`` with one row per bench + 达标/未达标 marker.

Notes
-----
* Mocks: the benchmarks stand up a local ``MockMLLPServer`` (single
  process, single port, threaded accept loop) — no real HIS/EMR is
  contacted, in keeping with the "test only against authorised assets"
  boundary in ``CLAUDE.md``.
* Determinism: the runner uses ``--seed`` (default 0) only for
  ticket-payload shuffling, not for the timings.
* All three scripts return non-zero exit status when their assertion
  fails, so ``run_all.sh`` can fail fast.
"""
