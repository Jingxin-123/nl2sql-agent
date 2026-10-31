"""消融评估：A / C / D 三版对比。

- A：裸 Prompt，直接问 LLM 生成 SQL（基线）
- C：A + Schema 检索（把相关表 DDL 喂给 LLM）
- D：C + 完整 Agent（工具编排 + 安全校验 + 错误自恢复）

指标（口径已修正）：
- 可执行率：生成 SQL 能跑通的比例
- 准确率(EX)：结果集与 gold **逐值一致**的比例（顺序无关、数值带容差）
- 旧口径对照：仅比对行数的旧判定，保留下来用于量化口径偏差
- 行数对内容错：行数一致但值不同的条数，这是旧口径虚高的直接来源

为什么必须改口径：
30 条测试集里 17 条 gold 只有 1 行，一条 `SELECT 1` 就能被判对，
旧口径的理论下限是 56.7%，C/D 的「100%」不代表模型准确率。

用法：
  python scripts/evaluate.py                 # 跑全部 30 条、三版
  python scripts/evaluate.py --mode D        # 只跑 D 版
  python scripts/evaluate.py --limit 5       # 只跑前 5 条（快速冒烟）
  python scripts/evaluate.py --out r.json    # 指定报告路径
"""
import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import agent, result_check, schema_retriever, sql_tools  # noqa: E402
from app.config import settings  # noqa: E402

KIND_LABEL = {
    "exact": "✓ 完全一致",
    "column_permuted": "✓ 列序不同内容一致",
    "both_empty": "○ 两边都空",
    "rowcount_only": "✗ 行数对但内容错",
    "mismatch": "✗ 行数/列数不同",
    "pred_failed": "✗ 执行失败",
    "gold_failed": "‼ gold 失败",
}


def load_cases() -> list[dict]:
    with open(ROOT / "tests" / "test_set.json", encoding="utf-8") as f:
        return json.load(f)["cases"]


# ---------- 三种模式的统一返回：(pred_result, sql, latency_ms) ----------

def run_mode_a(question: str) -> tuple[dict | None, str | None, float]:
    """A：裸 Prompt 直接生成 SQL。"""
    t0 = time.time()
    sql = agent.baseline_generate_sql(question, schema_context="")
    latency = (time.time() - t0) * 1000
    if not sql:
        return None, None, latency
    return sql_tools.execute_sql(sql), sql, latency


def run_mode_c(question: str) -> tuple[dict | None, str | None, float]:
    """C：A + Schema 检索。"""
    t0 = time.time()
    ctx = schema_retriever.search_schema(question)
    sql = agent.baseline_generate_sql(question, schema_context=ctx)
    latency = (time.time() - t0) * 1000
    if not sql:
        return None, None, latency
    return sql_tools.execute_sql(sql), sql, latency


def run_mode_d(question: str) -> tuple[dict | None, str | None, float]:
    """D：完整 Agent（含校验 + 错误自恢复）。

    直接取 agent.run 回传的结构化结果，而不是从 steps 里反解 SQL：
    steps 记录的是模型原始入参（可能没补 LIMIT），
    真实执行用的是校验后的 SQL，两者行数可能不同。
    """
    out = agent.run(question)
    r = out.get("result")
    latency = out.get("latency_ms", 0)
    if not r:
        return (
            {"ok": False, "columns": [], "rows": [], "row_count": 0,
             "error_type": "AGENT_NO_RESULT", "error": "Agent 未产出可执行结果"},
            None,
            latency,
        )
    return (
        {"ok": True, "columns": r["columns"], "rows": r["rows"],
         "row_count": r.get("row_count", len(r["rows"])), "error_type": None, "error": None},
        r.get("sql"),
        latency,
    )


RUNNERS = {"A": run_mode_a, "C": run_mode_c, "D": run_mode_d}


# ---------- 汇总 ----------

def _empty_bucket() -> dict:
    return {
        "total": 0,
        "executable": 0,
        "correct": 0,          # 新口径：exact + column_permuted
        "exact": 0,
        "column_permuted": 0,
        "both_empty": 0,
        "rowcount_only": 0,
        "mismatch": 0,
        "pred_failed": 0,
        "gold_failed": 0,
        "legacy_correct": 0,   # 旧口径：行数一致即算对
        "latency": [],
    }


def _finalize(bucket: dict) -> dict:
    total = bucket["total"] or 1
    lat = bucket["latency"]
    return {
        "样本数": bucket["total"],
        "可执行率": round(bucket["executable"] / total * 100, 1),
        "准确率_EX": round(bucket["correct"] / total * 100, 1),
        "准确率_旧口径_仅比行数": round(bucket["legacy_correct"] / total * 100, 1),
        "口径虚高_百分点": round((bucket["legacy_correct"] - bucket["correct"]) / total * 100, 1),
        "明细": {
            "完全一致": bucket["exact"],
            "列序不同内容一致": bucket["column_permuted"],
            "两边都空": bucket["both_empty"],
            "行数对但内容错": bucket["rowcount_only"],
            "行数或列数不同": bucket["mismatch"],
            "执行失败": bucket["pred_failed"],
            "gold执行失败": bucket["gold_failed"],
        },
        "平均耗时ms": round(sum(lat) / len(lat), 0) if lat else 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["A", "C", "D"], default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", default=None, help="报告路径，默认 evaluation_report.json")
    args = parser.parse_args()

    if not settings.llm_api_key:
        print("❌ 请先在 .env 中配置 LLM_API_KEY")
        return

    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]

    modes = ["A", "C", "D"] if not args.mode else [args.mode]
    buckets = {m: _empty_bucket() for m in modes}
    details: list[dict] = []

    for case in cases:
        gold = sql_tools.execute_sql(case["gold_sql"])
        if not gold["ok"]:
            print(f"‼ [{case['id']}] gold SQL 执行失败：{gold['error_type']} {gold['error']}")
        print(f"\n[{case['id']}] ({case['category']}) {case['question']}")
        case_rec = {"id": case["id"], "category": case["category"],
                    "question": case["question"], "gold_sql": case["gold_sql"], "modes": {}}

        for m in modes:
            pred, sql, latency = RUNNERS[m](case["question"])
            bucket = buckets[m]
            bucket["total"] += 1
            bucket["latency"].append(latency)

            cmp = result_check.compare_results(pred, gold)
            kind = cmp["kind"]
            # 可执行率只看 pred 自己跑没跑通；gold 失败属于测试集问题，不该计入
            bucket["executable"] += 0 if kind == "pred_failed" else 1
            bucket["correct"] += 1 if result_check.is_correct(cmp) else 0
            if kind in bucket:
                bucket[kind] += 1
            # 旧口径：只要行数相等就算对（不看内容）
            if kind not in ("pred_failed", "gold_failed") and \
                    cmp["pred_row_count"] == cmp["gold_row_count"]:
                bucket["legacy_correct"] += 1

            print(f"  {m}: {KIND_LABEL.get(kind, kind)}  "
                  f"行数 {cmp['pred_row_count']}/{cmp['gold_row_count']}  {latency:.0f}ms")
            case_rec["modes"][m] = {
                "kind": kind, "match": cmp["match"], "reason": cmp["reason"],
                "pred_row_count": cmp["pred_row_count"],
                "gold_row_count": cmp["gold_row_count"],
                "sql": sql, "latency_ms": round(latency),
                "pred_rows": (pred or {}).get("rows"),
            }
        details.append(case_rec)

    summary = {m: _finalize(b) for m, b in buckets.items()}

    print("\n" + "=" * 64)
    print("评估结果汇总（口径：结果集逐值比对）")
    print("=" * 64)
    for m, s in summary.items():
        print(f"  版本 {m}: 可执行 {s['可执行率']}% | 准确率(EX) {s['准确率_EX']}% "
              f"| 旧口径 {s['准确率_旧口径_仅比行数']}% "
              f"（虚高 {s['口径虚高_百分点']}pt）| 平均耗时 {s['平均耗时ms']:.0f}ms")
        d = s["明细"]
        print(f"         完全一致 {d['完全一致']} | 列序不同 {d['列序不同内容一致']} "
              f"| 行数对内容错 {d['行数对但内容错']} | 行/列不同 {d['行数或列数不同']} "
              f"| 执行失败 {d['执行失败']}")

    print("\n  错误类型分布（所有版本合计）:")
    dist = Counter()
    for rec in details:
        for mm in rec["modes"].values():
            dist[mm["kind"]] += 1
    for kind, cnt in dist.most_common():
        print(f"    {kind}: {cnt}")

    out_path = Path(args.out) if args.out else ROOT / "evaluation_report.json"
    payload = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "model": settings.llm_model,
            "case_count": len(cases),
            "modes": modes,
            "metric": "execution accuracy (row-set compare, order-insensitive, tol=1e-6)",
        },
        "modes": summary,
        "cases": details,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已保存: {out_path}")


if __name__ == "__main__":
    main()
