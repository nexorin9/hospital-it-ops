#!/usr/bin/env bash
# run_all.sh — 串起三个性能基准 + 写 BENCHMARK.md
#
# 三个 bench：
#   bench_probe       100 通道并发探活，target ≥ 50 ch/s
#   bench_dashboard   10k ticket 库 + GET /，target ≤ 500ms
#   bench_mllp        1000 条 ORM^O01，target ACK 100% + p99 ≤ 100ms
#
# 用法：
#   cd hospital-it-ops
#   bash tests/bench/run_all.sh           # 写 BENCHMARK.md 到 tests/bench/
#   BENCHMARK_OUT=/abs/path.md bash ...   # 自定义输出
#
# 退出码：任一 bench FAIL → exit 1

set -u
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
cd "${ROOT_DIR}"

OUT="${BENCHMARK_OUT:-${SCRIPT_DIR}/BENCHMARK.md}"
LOG_DIR="${ROOT_DIR}/logs"
mkdir -p "${LOG_DIR}"

PY="${PYTHON:-python}"

echo "[run_all] starting at $(date '+%Y-%m-%d %H:%M:%S')  cwd=${ROOT_DIR}"

probe_log="${LOG_DIR}/task33-bench-probe.log"
dash_log="${LOG_DIR}/task33-bench-dashboard.log"
mllp_log="${LOG_DIR}/task33-bench-mllp.log"

# 1) probe
echo "[run_all] === bench_probe ==="
"${PY}" tests/bench/bench_probe.py 2>&1 | tee "${probe_log}"
probe_rc=$?

# 2) dashboard
echo "[run_all] === bench_dashboard ==="
rm -rf var/bench && mkdir -p var/bench
"${PY}" tests/bench/bench_dashboard.py 2>&1 | tee "${dash_log}"
dash_rc=$?

# 3) mllp
echo "[run_all] === bench_mllp ==="
"${PY}" tests/bench/bench_mllp.py 2>&1 | tee "${mllp_log}"
mllp_rc=$?

# 解析三组关键数字（用全行匹配防 substring 误中）
probe_tput=$(grep -E '\[bench_probe\] throughput_ch_per_s=' "${probe_log}" | tail -1 | sed -E 's/.*throughput_ch_per_s=//;s/ .*//')
probe_health=$(grep -E '\[bench_probe\] healthy=' "${probe_log}" | tail -1 | sed -E 's/.*healthy=//;s/ .*//')
probe_p50=$(grep -E '\[bench_probe\] p50_ms=' "${probe_log}" | tail -1 | sed -E 's/.*p50_ms=//;s/ .*//')
probe_p99=$(grep -E '\[bench_probe\] p50_ms=' "${probe_log}" | tail -1 | sed -E 's/.*p99_ms=//;s/ .*//')
probe_status="未达标"
[ "${probe_rc}" -eq 0 ] && probe_status="达标"

dash_median=$(grep -E '\[bench_dashboard\] median_ms=' "${dash_log}" | tail -1 | sed -E 's/.*median_ms=//;s/ .*//')
dash_status="未达标"
[ "${dash_rc}" -eq 0 ] && dash_status="达标"

mllp_ack=$(grep -E '\[bench_mllp\] ack_count=' "${mllp_log}" | tail -1 | sed -E 's/.*ack_count=//;s/ .*//')
mllp_rate=$(grep -E 'ack_rate=' "${mllp_log}" | tail -1 | sed -E 's/.*ack_rate=//;s/ .*//')
mllp_p99=$(grep -E '\[bench_mllp\] p50_ms=' "${mllp_log}" | tail -1 | sed -E 's/.*p99_ms=//;s/ .*//')
mllp_status="未达标"
[ "${mllp_rc}" -eq 0 ] && mllp_status="达标"

cat > "${OUT}" <<EOF
# 性能基准报告（task 33）

生成时间：$(date '+%Y-%m-%d %H:%M:%S')
运行环境：$(uname -a) / Python $("${PY}" --version 2>&1 | awk '{print $2}')

## 三项基准

| 基准 | 关键数字 | 目标 | 状态 |
|------|----------|------|------|
| bench_probe（100 通道并发探活） | 吞吐 ${probe_tput} ch/s · healthy=${probe_health} · p50=${probe_p50}ms · p99=${probe_p99}ms | ≥ 50 ch/s | ${probe_status} |
| bench_dashboard（10k ticket 库 + GET /） | median=${dash_median}ms | ≤ 500ms | ${dash_status} |
| bench_mllp（1000 条 ORM^O01 顺序发） | ACK=${mllp_ack} · 率=${mllp_rate} · p99=${mllp_p99}ms | ACK 100% + p99 ≤ 100ms | ${mllp_status} |

## 复现方式

\`\`\`bash
cd hospital-it-ops
bash tests/bench/run_all.sh             # 写 BENCHMARK.md 到 tests/bench/
python tests/bench/bench_probe.py       # 单跑
python tests/bench/bench_dashboard.py
python tests/bench/bench_mllp.py
\`\`\`

## 日志

- bench_probe       → logs/task33-bench-probe.log
- bench_dashboard   → logs/task33-bench-dashboard.log
- bench_mllp        → logs/task33-bench-mllp.log
EOF

echo "[run_all] BENCHMARK.md written to ${OUT}"
echo "[run_all] probe_rc=${probe_rc}  dash_rc=${dash_rc}  mllp_rc=${mllp_rc}"

if [ "${probe_rc}" -ne 0 ] || [ "${dash_rc}" -ne 0 ] || [ "${mllp_rc}" -ne 0 ]; then
    exit 1
fi
exit 0
