"""Benchmark 1: 100 channels concurrent MLLP probe throughput.

Target: ≥ 50 channels/second on the developer's machine (i7-class laptop
on Win10 / Python 3.11 / loopback, no warm-up). We do not chase the
absolute number — we just need to verify the probe path scales when many
channels are flapping at once.

Method
------
1. Start one :class:`MockMLLPServer` on ``127.0.0.1:<ephemeral>`` that
   replies with ``AA`` to every frame.
2. Spin up a ``ThreadPoolExecutor(max_workers=100)``.
3. Schedule 100 ``Probe(channel_id=...).run()`` calls — one per channel
   — via ``asyncio.gather`` + ``loop.run_in_executor`` (the probe is
   sync, the benchmark uses async glue to fan out).
4. Record wall-clock start/end, count outcomes, compute throughput.

Output (stdout, one line per channel + summary)
-----------------------------------------------

::

    [bench_probe] starting 100 concurrent probes against 127.0.0.1:54021
    [bench_probe] channel ch-0001  outcome=healthy       latency_ms=4
    ...
    [bench_probe] === summary ===
    [bench_probe] total_probes=100
    [bench_probe] elapsed_s=1.83
    [bench_probe] throughput_ch_per_s=54.6
    [bench_probe] healthy=98  degraded=2  timeout=0  conn_refused=0
    [bench_probe] target=50.0 ch/s
    [bench_probe] RESULT=PASS

Exit code 0 on pass, 1 on fail.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# 让 ``from tests.fixtures.mllp.mock_server import ...`` 在 pytest 之外也能跑
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from itops.channel.probe import (  # noqa: E402
    Probe,
    ProbeConfig,
    ProbeOutcome,
)
from tests.fixtures.mllp.mock_server import (  # noqa: E402
    start_mock_server,
    stop_mock_server,
)

TARGET_CH_PER_S = 50.0


async def _one_probe(loop: asyncio.AbstractEventLoop, pool: ThreadPoolExecutor,
                    probe: Probe, channel_id: str) -> tuple[str, str, int]:
    """Run one ``probe.run`` in a worker thread; return (channel_id, outcome, latency_ms)."""

    result = await loop.run_in_executor(pool, probe.run, channel_id)
    return channel_id, result.outcome.value, result.latency_ms


async def _run_all(n: int, host: str, port: int) -> dict:
    server = start_mock_server(host=host, port=port)
    try:
        cfg = ProbeConfig(host=host, port=server.port, timeout_s=2.0)
        probe = Probe(config=cfg)
        loop = asyncio.get_event_loop()
        # 100 worker threads = 100 concurrent connections accepted
        with ThreadPoolExecutor(max_workers=max(n, 32)) as pool:
            t0 = time.perf_counter()
            coros = [
                _one_probe(loop, pool, probe, f"ch-{i:04d}")
                for i in range(n)
            ]
            results = await asyncio.gather(*coros, return_exceptions=False)
            elapsed_s = time.perf_counter() - t0
    finally:
        stop_mock_server(server)

    # 汇总
    counts: dict[str, int] = {o.value: 0 for o in ProbeOutcome}
    latencies: list[int] = []
    for _cid, outcome, latency in results:
        counts[outcome] = counts.get(outcome, 0) + 1
        latencies.append(latency)
    throughput = n / elapsed_s if elapsed_s > 0 else float("inf")
    return {
        "n": n,
        "host": host,
        "port": server.port,
        "elapsed_s": elapsed_s,
        "throughput_ch_per_s": throughput,
        "counts": counts,
        "p50_ms": statistics.median(latencies) if latencies else 0,
        "p99_ms": (
            statistics.quantiles(latencies, n=100)[-1] if len(latencies) >= 100
            else max(latencies or [0])
        ),
        "results": results,
    }


def main() -> int:
    p = argparse.ArgumentParser(description="bench_probe: 100 ch concurrent probe throughput")
    p.add_argument("--n", type=int, default=100, help="并发通道数（默认 100）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0, help="0 = 临时端口")
    args = p.parse_args()

    # 静音 probe 模块的 INFO 日志，避免 stdout 与本脚本的统计行混在一起
    import logging
    logging.getLogger("itops.channel.probe").setLevel(logging.WARNING)

    print(f"[bench_probe] starting {args.n} concurrent probes against {args.host}:<ephemeral>")
    summary = asyncio.run(_run_all(args.n, args.host, args.port))
    print(
        f"[bench_probe] mock server bound at {summary['host']}:{summary['port']}, "
        f"stopped in summary"
    )
    for cid, outcome, latency in summary["results"]:
        print(f"[bench_probe] channel {cid}  outcome={outcome:<12}  latency_ms={latency}")
    print("[bench_probe] === summary ===")
    print(f"[bench_probe] total_probes={summary['n']}")
    print(f"[bench_probe] elapsed_s={summary['elapsed_s']:.3f}")
    print(f"[bench_probe] throughput_ch_per_s={summary['throughput_ch_per_s']:.1f}")
    cs = summary["counts"]
    print(
        f"[bench_probe] healthy={cs.get('healthy', 0)}  "
        f"degraded={cs.get('ae', 0) + cs.get('ar', 0)}  "
        f"timeout={cs.get('timeout', 0)}  "
        f"conn_refused={cs.get('conn_refused', 0)}"
    )
    print(f"[bench_probe] p50_ms={summary['p50_ms']:.1f}  p99_ms={summary['p99_ms']:.1f}")
    print(f"[bench_probe] target={TARGET_CH_PER_S} ch/s")
    if summary["throughput_ch_per_s"] >= TARGET_CH_PER_S:
        print("[bench_probe] RESULT=PASS")
        return 0
    print("[bench_probe] RESULT=FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
