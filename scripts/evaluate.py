"""消融评估：A / C / D / P 四版对比。

- A：裸 Prompt，直接问 LLM 生成 SQL（基线）
- C：A + Schema 检索（把相关表 DDL 喂给 LLM）
- D：C + 完整 Agent（工具编排 + 安全校验 + 错误自恢复）
- P：D + 显式计划（先产出可校验的检索计划，再进工具循环写 SQL）

指标（口径已修正）：
- 可执行率：生成 SQL 能跑通的比例
- 准确率(EX)：结果集与 gold **逐值一致**的比例（顺序无关、数值带容差）
- 旧口径对照：仅比对行数的旧判定，保留下来用于量化口径偏差
- 行数对内容错：行数一致但值不同的条数，这是旧口径虚高的直接来源
- 计划质量（仅 P）：计划合法率 + 平均执行步数

为什么必须改口径：
60 条测试集里 24 条 gold 只有 1 行（无 GROUP BY 的聚合），一条 `SELECT 1` 就能被判对，
旧口径的理论下限是 40.0%，只看行数得到的「96.7%」不代表模型准确率。

用法：
  python scripts/evaluate.py                 # 跑全部 60 条、三版
  python scripts/evaluate.py --mode D        # 只跑 D 版
  python scripts/evaluate.py --mode P        # 只跑计划版（对比 D 的收益）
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


def run_mode_f(question: str) -> tuple[dict | None, str | None, float]:
    """F：全量 Schema（12 张表整份塞入），与 C 只差「全量 vs 检索」一个变量。

    用 format_schema_for_prompt() 渲染：与 C 同样走知识库渲染（表注释、行数、
    枚举取值都带），保证两者表结构信息质量一致，差异只来自「塞多少张表」。
    """
    t0 = time.time()
    ctx = schema_retriever.format_schema_for_prompt()
    sql = agent.baseline_generate_sql(question, schema_context=ctx)
    latency = (time.time() - t0) * 1000
    if not sql:
        return None, None, latency
    return sql_tools.execute_sql(sql), sql, latency


def _agent_result(out: dict) -> tuple[dict | None, str | None, float]:
    """把 agent.run 的返回值转成评估用的 (结果, SQL, 耗时)。

    直接取结构化结果，而不是从 steps 里反解 SQL：steps 记录的是模型原始入参
    （可能没补 LIMIT），真实执行用的是校验后的 SQL，两者行数可能不同。
    """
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


def run_mode_d(question: str) -> tuple[dict | None, str | None, float]:
    """D：完整 Agent（含校验 + 错误自恢复）。

    fast_path=False：线上对单表问题会走 single-shot 快速路径，
    但消融要隔离「有没有 Agent 编排」这一个变量，D 组必须真的走编排。
    use_planner=False：D 组固定为「无计划」的循环，计划是 P 组的变量。
    """
    return _agent_result(agent.run(question, fast_path=False, use_planner=False))


# 计划质量统计：可执行率/准确率看不出「计划本身合不合理」，这几项能
# queries / queries_failed 是 S4 加的：多步能力到底在帮忙还是在制造噪音，
# 只能靠「探路查询跑了几次、其中几次失败」回答
PLAN_STATS = {"planned": 0, "fallback": 0, "steps": [],
              "queries": 0, "queries_failed": 0}


def run_mode_p(question: str) -> tuple[dict | None, str | None, float]:
    """P：D + 显式计划（先产出检索计划，按依赖执行，再进工具循环写 SQL）。

    计划只覆盖「看什么 / 先摸清什么」，写 SQL 仍由模型看到 DDL 之后完成——所以
    P 与 D 的差异只来自「结构上下文是不是按一份可审计的计划备好的」，不掺别的变量。
    """
    out = agent.run(question, fast_path=False, use_planner=True)
    if out.get("planner"):
        plan = out.get("plan") or {}
        PLAN_STATS["planned"] += 1
        PLAN_STATS["steps"].append(plan.get("executed", 0))
        PLAN_STATS["queries"] += plan.get("queries", 0)
        PLAN_STATS["queries_failed"] += plan.get("queries_failed", 0)
    else:
        PLAN_STATS["fallback"] += 1
    return _agent_result(out)


RUNNERS = {"A": run_mode_a, "C": run_mode_c, "F": run_mode_f, "D": run_mode_d, "P": run_mode_p}


# ---------- 汇总 ----------

def _empty_bucket() -> dict:
    return {
        "total": 0,
        "executable": 0,
        "correct": 0,          # 新口径：exact + column_permuted
        "loose_correct": 0,    # 宽松口径：再加「列多给/少给但取值全对」
        "exact": 0,
        "column_permuted": 0,
        "column_superset": 0,
        "column_subset": 0,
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
        "准确率_EX_宽松": round(bucket["loose_correct"] / total * 100, 1),
        "准确率_旧口径_仅比行数": round(bucket["legacy_correct"] / total * 100, 1),
        "口径虚高_百分点": round((bucket["legacy_correct"] - bucket["correct"]) / total * 100, 1),
        "明细": {
            "完全一致": bucket["exact"],
            "列序不同内容一致": bucket["column_permuted"],
            "多给列取值全对": bucket["column_superset"],
            "少给列取值全对": bucket["column_subset"],
            "两边都空": bucket["both_empty"],
            "行数对但内容错": bucket["rowcount_only"],
            "行数或列数不同": bucket["mismatch"],
            "执行失败": bucket["pred_failed"],
            "gold执行失败": bucket["gold_failed"],
        },
        "平均耗时ms": round(sum(lat) / len(lat), 0) if lat else 0,
    }


def _payload(cases: list[dict], modes: list[str], buckets: dict, details: list[dict],
             tier_buckets: dict | None = None) -> dict:
    payload = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "model": settings.llm_model,
            "case_count": len(cases),
            "modes": modes,
            "metric": "execution accuracy (row-set compare, order-insensitive, tol=1e-6)",
        },
        "modes": {m: _finalize(b) for m, b in buckets.items()},
        "cases": details,
    }
    if tier_buckets:
        payload["tiers"] = {
            m: {t: _finalize(b) for t, b in tier_buckets[m].items()}
            for m in modes
        }
    return payload


def _save(path: Path, payload: dict) -> None:
    """写报告。default=str 兜住 Decimal/datetime。

    rows 里只要有一条带时间戳的记录，json.dumps 就会抛 TypeError，
    整份报告写不出来——真实踩过，跑了一小时的数据全丢。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["A", "C", "F", "D", "P"], default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--offset", type=int, default=0, help="跳过前 N 条（默认 0），用于补跑剩余样本")
    parser.add_argument("--out", default=None, help="报告路径，默认 evaluation_report.json")
    args = parser.parse_args()

    if not settings.llm_api_key:
        print("❌ 请先在 .env 中配置 LLM_API_KEY")
        return

    cases = load_cases()
    if args.offset:
        cases = cases[args.offset:]
    if args.limit:
        cases = cases[: args.limit]

    modes = ["A", "C", "D"] if not args.mode else [args.mode]
    buckets = {m: _empty_bucket() for m in modes}
    # 分层 bucket：{mode: {difficulty: bucket}}，用于按 easy/medium/hard 分别报准确率
    tier_buckets = {m: {} for m in modes}
    details: list[dict] = []
    out_path = Path(args.out) if args.out else ROOT / "evaluation_report.json"

    for case in cases:
        gold = sql_tools.execute_sql(case["gold_sql"])
        if not gold["ok"]:
            print(f"‼ [{case['id']}] gold SQL 执行失败：{gold['error_type']} {gold['error']}")
        diff = case.get("difficulty", "unknown")
        print(f"\n[{case['id']}] ({case['category']}/{diff}) {case['question']}")
        case_rec = {"id": case["id"], "category": case["category"],
                    "difficulty": diff,
                    "question": case["question"], "gold_sql": case["gold_sql"], "modes": {}}

        for m in modes:
            pred, sql, latency = RUNNERS[m](case["question"])
            bucket = buckets[m]
            tbucket = tier_buckets[m].setdefault(diff, _empty_bucket())
            bucket["total"] += 1
            bucket["latency"].append(latency)
            tbucket["total"] += 1
            tbucket["latency"].append(latency)

            cmp = result_check.compare_results(pred, gold)
            kind = cmp["kind"]
            # 可执行率只看 pred 自己跑没跑通；gold 失败属于测试集问题，不该计入
            bucket["executable"] += 0 if kind == "pred_failed" else 1
            bucket["correct"] += 1 if result_check.is_correct(cmp) else 0
            bucket["loose_correct"] += 1 if result_check.is_correct_loose(cmp) else 0
            tbucket["executable"] += 0 if kind == "pred_failed" else 1
            tbucket["correct"] += 1 if result_check.is_correct(cmp) else 0
            tbucket["loose_correct"] += 1 if result_check.is_correct_loose(cmp) else 0
            if kind in bucket:
                bucket[kind] += 1
            if kind in tbucket:
                tbucket[kind] += 1
            # 旧口径：只要行数相等就算对（不看内容）
            if kind not in ("pred_failed", "gold_failed") and \
                    cmp["pred_row_count"] == cmp["gold_row_count"]:
                bucket["legacy_correct"] += 1
                tbucket["legacy_correct"] += 1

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
        # 增量落盘：全量一轮要一小时以上，中途崩溃或超时不该把已有结果全丢掉
        _save(out_path, _payload(cases, modes, buckets, details, tier_buckets))

    out_path = Path(args.out) if args.out else ROOT / "evaluation_report.json"

    summary = {m: _finalize(b) for m, b in buckets.items()}

    print("\n" + "=" * 64)
    print("评估结果汇总（口径：结果集逐值比对）")
    print("=" * 64)
    for m, s in summary.items():
        print(f"  版本 {m}: 可执行 {s['可执行率']}% | 准确率(EX) {s['准确率_EX']}% "
              f"| 宽松 EX {s['准确率_EX_宽松']}% "
              f"| 旧口径 {s['准确率_旧口径_仅比行数']}% "
              f"（虚高 {s['口径虚高_百分点']}pt）| 平均耗时 {s['平均耗时ms']:.0f}ms")
        d = s["明细"]
        print(f"         完全一致 {d['完全一致']} | 列序不同 {d['列序不同内容一致']} "
              f"| 多给列 {d['多给列取值全对']} | 少给列 {d['少给列取值全对']} "
              f"| 行数对内容错 {d['行数对但内容错']} | 行/列不同 {d['行数或列数不同']} "
              f"| 执行失败 {d['执行失败']}")

    # 分层准确率：按 difficulty 分别报，样本量小的时候单看总数没意义
    print("\n" + "-" * 64)
    print("分层准确率（按 difficulty，口径同主口径：结果集逐值一致）")
    print("-" * 64)
    tier_order = ["easy", "medium", "hard"]
    for m in modes:
        print(f"  版本 {m}:")
        for t in tier_order:
            tb = tier_buckets[m].get(t)
            if not tb:
                continue
            s = _finalize(tb)
            print(f"    {t:6s} 样本 {s['样本数']:2d} | 准确率(EX) {s['准确率_EX']:5.1f}% "
                  f"| 宽松 {s['准确率_EX_宽松']:5.1f}% | 可执行 {s['可执行率']:5.1f}% "
                  f"| 平均耗时 {s['平均耗时ms']:.0f}ms")

    # 计划质量：可执行率/准确率都看不出「计划本身合不合理」，单独报一行
    if "P" in modes and (PLAN_STATS["planned"] or PLAN_STATS["fallback"]):
        n = PLAN_STATS["planned"] + PLAN_STATS["fallback"]
        rate = PLAN_STATS["planned"] / n * 100 if n else 0
        steps = PLAN_STATS["steps"]
        avg = sum(steps) / len(steps) if steps else 0
        print(f"\n  计划质量（P）: 合法率 {rate:.1f}%（{PLAN_STATS['planned']}/{n}）"
              f" | 回退 {PLAN_STATS['fallback']} 条 | 平均执行 {avg:.1f} 步"
              f" | 探路查询 {PLAN_STATS['queries']} 次"
              f"（失败 {PLAN_STATS['queries_failed']} 次）")

    print("\n  错误类型分布（所有版本合计）:")
    dist = Counter()
    for rec in details:
        for mm in rec["modes"].values():
            dist[mm["kind"]] += 1
    for kind, cnt in dist.most_common():
        print(f"    {kind}: {cnt}")

    out_path = Path(args.out) if args.out else ROOT / "evaluation_report.json"
    _save(out_path, _payload(cases, modes, buckets, details, tier_buckets))
    print(f"\n报告已保存: {out_path}")


if __name__ == "__main__":
    main()
