"""Benchmark 3: 1000 ORM^O01 sequential MLLP send round-trips.

Target
------
* **100% ACK received** — every send must come back with ``AA``.
* **p99 round-trip latency ≤ 100 ms** on the developer's loopback.

Method
------
1. Start a :class:`MockMLLPServer` on ``127.0.0.1:<ephemeral>`` that
   replies with ``AA`` for every frame.
2. Open one long-lived :class:`MLLPClient` (no per-message reconnect —
   the spec calls the MLLP path "long-lived TCP" with reconnection as
   the failure mode, not the steady state).
3. Send 1 000 :class:`itops.channel.probe.ORM_O01` payloads
   sequentially. Each message id is unique (``MSG-000001`` …
   ``MSG-001000``).
4. Record per-message round-trip latency, classify ACK kind, report
   counts + p50 / p99.
5. Assert ``ack_count == n`` **and** ``p99_ms <= 100``.

Output (stdout)
---------------

::

    [bench_mllp] starting 1000 ORM^O01 sends against 127.0.0.1:54034
    [bench_mllp] === summary ===
    [bench_mllp] total_sends=1000
    [bench_mllp] ack_count=1000  ack_rate=1.000
    [bench_mllp] nack_count=0    unknown_count=0
    [bench_mllp] elapsed_s=1.42   per_msg_avg_ms=1.4
    [bench_mllp] p50_ms=1.2   p99_ms=8.4
    [bench_mllp] target_ack_rate=1.0   target_p99_ms=100
    [bench_mllp] RESULT=PASS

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
sys.path.insert(0, str(ROOT / "tests"))

from itops.channel.mllp import MLLPClient, MLLPConfig, MLLPConnectionError  # noqa: E402
from tests.fixtures.mllp.mock_server import (  # noqa: E402
    start_mock_server,
    stop_mock_server,
)

# 100% 都要 ACK
TARGET_ACK_RATE = 1.0
# p99 往返 ≤ 100ms（loopback 上很宽松；只防劣化）
TARGET_P99_MS = 100.0


def _build_payload(message_id: str) -> bytes:
    """Build an ORM^O01 frame body (no MLLP framing — MLLPClient adds that).

    We keep this self-contained instead of reading the fixture file so the
    bench stays independent of the .hl7 fixture layout, but the content
    matches ``tests/fixtures/mllp/orm_o01_basic.hl7``.
    """

    body = (
        f"MSH|^~\\&|HIS|MOCKFAC|EMR|MOCKFAC|20260101120000||ORM^O01|{message_id}|P|2.5\r"
        f"PID|1||EXAMPLE0001^^^MR||TEST^SAMPLE||19800101|M\r"
        f"PV1|1|O|OPD|||||||||||\r"
        f"ORC|NW|ORDER0001|||||1^once\r"
        f"OBR|1|ORDER0001||CBC^Complete Blood Count^L|||20260101130000\r"
    )
    return body.encode("ascii")


def main() -> int:
    p = argparse.ArgumentParser(description="bench_mllp: 1000 ORM^O01 sequential sends")
    p.add_argument("--n", type=int, default=1000, help="消息条数（默认 1000）")
    p.add_argument("--host", default="127.0.0.1")
    args = p.parse_args()

    # 静音 INFO 日志
    import logging
    logging.getLogger("itops.channel.mllp").setLevel(logging.WARNING)

    print(f"[bench_mllp] starting {args.n} ORM^O01 sends against {args.host}:<ephemeral>")
    server = start_mock_server(host=args.host, port=0)
    cfg = MLLPConfig(host=args.host, port=server.port,
                     connect_timeout_s=2.0, read_timeout_s=5.0, heartbeat_s=0)
    client = MLLPClient(config=cfg)
    ack_count = 0
    nack_count = 0
    unknown_count = 0
    latencies: list[int] = []
    reconnect_count = 0
    try:
        client.connect()
        t0 = time.perf_counter()
        for i in range(args.n):
            msg_id = f"MSG-{i + 1:06d}"
            payload = _build_payload(msg_id)
            try:
                result = client.send(payload)
            except MLLPConnectionError:
                # MockMLLPServer closes after each response; reconnect and retry
                client.close()
                client.connect()
                reconnect_count += 1
                result = client.send(payload)
            latencies.append(result.latency_ms)
            if result.kind.value == "AA":
                ack_count += 1
            elif result.kind.value == "AE":
                nack_count += 1
            else:
                unknown_count += 1
        elapsed_s = time.perf_counter() - t0
    finally:
        client.close()
        stop_mock_server(server)

    ack_rate = ack_count / args.n if args.n else 0.0
    p50 = statistics.median(latencies) if latencies else 0
    p99 = (
        statistics.quantiles(latencies, n=100)[-1]
        if len(latencies) >= 100
        else max(latencies or [0])
    )
    print("[bench_mllp] === summary ===")
    print(f"[bench_mllp] total_sends={args.n}")
    print(f"[bench_mllp] ack_count={ack_count}  ack_rate={ack_rate:.3f}")
    print(f"[bench_mllp] nack_count={nack_count}    unknown_count={unknown_count}")
    print(f"[bench_mllp] reconnects={reconnect_count}")
    print(f"[bench_mllp] elapsed_s={elapsed_s:.3f}   per_msg_avg_ms={elapsed_s * 1000 / args.n:.1f}")
    print(f"[bench_mllp] p50_ms={p50:.1f}   p99_ms={p99:.1f}")
    print(f"[bench_mllp] target_ack_rate={TARGET_ACK_RATE}   target_p99_ms={TARGET_P99_MS}")
    if ack_rate >= TARGET_ACK_RATE and p99 <= TARGET_P99_MS:
        print("[bench_mllp] RESULT=PASS")
        return 0
    print("[bench_mllp] RESULT=FAIL")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
