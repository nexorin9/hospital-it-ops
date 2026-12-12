# 性能基准报告（task 33）

生成时间：2026-10-15 03:27:43
运行环境：MINGW64_NT-10.0-19045 DESKTOP-4VJ7F83 3.6.9-b4195d69.x86_64 2026-06-06 17:49 UTC x86_64 Msys / Python 3.10.11

## 三项基准

| 基准 | 关键数字 | 目标 | 状态 |
|------|----------|------|------|
| bench_probe（100 通道并发探活） | 吞吐 97.3 ch/s · healthy=100 · p50=506.0ms · p99=1014.0ms | ≥ 50 ch/s | 达标 |
| bench_dashboard（10k ticket 库 + GET /） | median=50ms | ≤ 500ms | 达标 |
| bench_mllp（1000 条 ORM^O01 顺序发） | ACK=1000 · 率=1.0 · p99=0.0ms | ACK 100% + p99 ≤ 100ms | 达标 |

## 复现方式

```bash
cd hospital-it-ops
bash tests/bench/run_all.sh             # 写 BENCHMARK.md 到 tests/bench/
python tests/bench/bench_probe.py       # 单跑
python tests/bench/bench_dashboard.py
python tests/bench/bench_mllp.py
```

## 日志

- bench_probe       → logs/task33-bench-probe.log
- bench_dashboard   → logs/task33-bench-dashboard.log
- bench_mllp        → logs/task33-bench-mllp.log
