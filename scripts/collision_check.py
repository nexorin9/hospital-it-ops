#!/usr/bin/env python3
"""
撞型自检脚本（与近 8 轮子产品对比）

读 memory/projects.json + 本轮 spec.md → 提取 subsystem/method_family/delivery
三元组 → 比对 → 打印 WARN / OK。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


# ---------- 路径定位 ----------
SCRIPT_DIR = Path(__file__).resolve().parent
# hospital-it-ops/scripts/ → hospital-it-ops/ → round_009/
ROUND_ROOT = SCRIPT_DIR.parent.parent
PROJECT_ROOT = SCRIPT_DIR.parent

MEMORY_FILE = ROUND_ROOT / "memory" / "projects.json"
SPEC_FILE = ROUND_ROOT / "spec.md"

WINDOW = 8  # 与近 8 轮对比


# ---------- 提取 ----------
def extract_this_round_tuples() -> dict:
    """从 spec.md 提取 subsystem / method_family / delivery。

    spec.md 是叙述式文档，不一定有结构化字段。这里采取「显式提取 + 关键
    词归并」两段法：先抓 `## X` 小节里的冒号定义；抓不到再用关键词表兜
    底。"""
    text = SPEC_FILE.read_text(encoding="utf-8")

    # 1) 显式定义：subsystem: / method_family: / delivery:
    def grab(label: str) -> str | None:
        m = re.search(rf"{label}\s*[::]\s*([^\n]+)", text)
        if m:
            return m.group(1).strip()
        return None

    subsystem = grab("subsystem")
    method_family = grab("method_family")
    delivery = grab("delivery")

    # 2) 关键词归并兜底
    if not subsystem:
        if "信息科" in text and "工单" in text:
            subsystem = "信息科岗位流程（IT 运维 / 工单管理）"
        elif "医技系统" in text and "LIS" in text:
            subsystem = "医技系统（LIS/PACS/RIS）"
        elif "数据应用" in text:
            subsystem = "数据应用/指标服务"
        else:
            subsystem = "（未识别）"

    if not method_family:
        tokens = []
        if "多工具协同" in text or "tool_call" in text.lower() or "tool" in text.lower():
            tokens.append("多工具协同")
        if "MLLP" in text:
            tokens.append("HL7 v2 over MLLP 长连接")
        if "FHIR" in text:
            tokens.append("FHIR R4 客户端")
        if "IMAP" in text:
            tokens.append("IMAP IDLE + 邮件入站")
        if "ModelGateway" in text or "OpenAI-compatible" in text:
            tokens.append("OpenAI-compatible ModelGateway（结构化请求/超时/降级/审计）")
        if "状态机" in text or "state_machine" in text or "6 态" in text or "5 态" in text:
            tokens.append("多态机 + 非法迁移告警")
        if "草稿邮件" in text:
            tokens.append("草稿邮件 + 人工确认硬门禁")
        if "周报" in text:
            tokens.append("结构化周报生成")
        if "审计" in text or "audit" in text.lower():
            tokens.append("审计包导出 + 验签")
        if "SSE" in text:
            tokens.append("SSE 实时推送 + 30s 去重 + 断线续传")
        method_family = " + ".join(tokens) if tokens else "（未识别）"

    if not delivery:
        if "FastAPI" in text or "浏览器" in text or "SSE" in text:
            delivery = "常驻 Python FastAPI 服务 + 浏览器一屏实时看板（多泳道）"
        elif "Spring Boot" in text:
            delivery = "常驻 Spring Boot Web 服务 + SSE 实时推送"
        elif "Node" in text or "TypeScript" in text:
            delivery = "常驻 Node 服务 + 浏览器一屏实时看板"
        else:
            delivery = "（未识别）"

    return {
        "subsystem": subsystem,
        "method_family": method_family,
        "delivery": delivery,
    }


def extract_past_tuples(limit: int) -> list[dict]:
    """从 memory/projects.json 取近 N 条已成功项目的三元组。"""
    if not MEMORY_FILE.exists():
        return []
    data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
    items = data.get("projects", [])
    # 取最近 limit 条（按 round_i 倒序）
    items = sorted(items, key=lambda x: x.get("round_i", 0), reverse=True)[:limit]
    out = []
    for it in items:
        # 优先用 fingerprint；没有则从 summary 切前 3 段（粗略）
        fp = it.get("fingerprint") or {}
        subsystem = fp.get("subsystem") or ""
        method_family = fp.get("method_family") or ""
        delivery = fp.get("delivery") or ""
        if not (subsystem and method_family and delivery):
            summary = it.get("summary", "")
            # summary 形如 "...子系统: X\n方法族: Y\n交付形态: Z\n..."
            sub_m = re.search(r"子系统\s*[:：]\s*([^\n]+)", summary)
            met_m = re.search(r"方法族\s*[:：]\s*([^\n]+)", summary)
            dlv_m = re.search(r"交付形态\s*[:：]\s*([^\n]+)", summary)
            subsystem = subsystem or (sub_m.group(1).strip() if sub_m else "（未识别）")
            method_family = method_family or (met_m.group(1).strip() if met_m else "（未识别）")
            delivery = delivery or (dlv_m.group(1).strip() if dlv_m else "（未识别）")
        out.append({
            "project": it.get("project") or it.get("name") or "?",
            "round_i": it.get("round_i"),
            "subsystem": subsystem,
            "method_family": method_family,
            "delivery": delivery,
        })
    return out


# ---------- 比对 ----------
def normalize(s: str) -> str:
    """规整化：去空白、括号内容、全角冒号 → 便于命中。"""
    if not s:
        return ""
    s = s.replace("：", ":")
    s = re.sub(r"（[^）]*）", "", s)
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"[\s/／,，;；]+", "|", s)
    s = s.lower()
    return s


def tokenize(s: str) -> set[str]:
    return {t for t in normalize(s).split("|") if t}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def compare(current: dict, past: list[dict], thresholds=None) -> list[dict]:
    """逐项打分。Jaccard ≥ 阈值视为撞型。"""
    thresholds = thresholds or {
        "subsystem": 0.30,  # 子系统层面小幅重合即可
        "method_family": 0.35,
        "delivery": 0.45,  # 交付形态（常驻服务+浏览器）容易撞，提一档
    }
    cur_sub = tokenize(current["subsystem"])
    cur_met = tokenize(current["method_family"])
    cur_dlv = tokenize(current["delivery"])

    hits = []
    for p in past:
        s = jaccard(cur_sub, tokenize(p["subsystem"]))
        m = jaccard(cur_met, tokenize(p["method_family"]))
        d = jaccard(cur_dlv, tokenize(p["delivery"]))
        if s >= thresholds["subsystem"] and m >= thresholds["method_family"]:
            hits.append({
                "project": p["project"],
                "round_i": p["round_i"],
                "scores": {"subsystem": round(s, 3), "method_family": round(m, 3), "delivery": round(d, 3)},
                "reason": (
                    f"subsystem={s:.2f}(≥{thresholds['subsystem']})"
                    f" & method_family={m:.2f}(≥{thresholds['method_family']})"
                ),
            })
    return hits


# ---------- 主流程 ----------
def main() -> int:
    if not SPEC_FILE.exists():
        print(f"ERROR: spec.md 不存在：{SPEC_FILE}", file=sys.stderr)
        return 2
    if not MEMORY_FILE.exists():
        print(f"WARN: memory/projects.json 不存在：{MEMORY_FILE}（视为无历史）", file=sys.stderr)
        past = []
    else:
        past = extract_past_tuples(WINDOW)

    current = extract_this_round_tuples()

    print("=" * 70)
    print(f"撞型自检 · 本轮 vs 近 {WINDOW} 轮（memory/projects.json）")
    print("=" * 70)
    print(f"本轮 subsystem:    {current['subsystem']}")
    print(f"本轮 method_family:{current['method_family']}")
    print(f"本轮 delivery:     {current['delivery']}")
    print("-" * 70)
    print(f"历史命中: {len(past)} 条（按 round_i 倒序）")
    for p in past:
        print(f"  - round={p['round_i']}  {p['project']}")
        print(f"      subsystem:    {p['subsystem'][:80]}{'...' if len(p['subsystem'])>80 else ''}")
    print("-" * 70)

    hits = compare(current, past)
    if hits:
        print(f"WARN: 与近 {WINDOW} 轮撞型 {len(hits)} 条")
        for h in hits:
            print(f"  - {h['project']} (round {h['round_i']}): {h['reason']}")
            print(f"      scores: {h['scores']}")
        print("=" * 70)
        print(f"RESULT: WARN（撞型 {len(hits)} 条）")
        return 1

    print(f"OK: 与近 {WINDOW} 轮无撞型（0 WARN）")
    print("=" * 70)
    print("RESULT: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
