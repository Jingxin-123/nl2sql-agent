"""消融评估：A / C / D 三版对比。

- A：裸 Prompt，直接问 LLM 生成 SQL（基线）
- C：A + Schema 检索（把相关表 DDL 喂给 LLM）
- D：C + 完整 Agent（工具编排 + 安全校验 + 错误自恢复）

指标：
- SQL 可执行率（执行不报错的比例）
- 准确率（与 gold SQL 结果行数一致的占比，简化口径）
- 平均响应耗时

用法：
  python scripts/evaluate.py            # 跑全部 30 条、三版
  python scripts/evaluate.py --mode D   # 只跑 D 版
  python scripts/evaluate.py --limit 5  # 只跑前 5 条（快速冒烟）
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import agent, schema_retriever, sql_tools  # noqa: E402
from app.config import settings  # noqa: E402


def load_cases() -> list[dict]:
    with open(ROOT / "tests" / "test_set.json", encoding="utf-8") as f:
        return json.load(f)["cases"]


def run_mode_a(question: str) -> tuple[str | None, float]:
    """A：裸 Prompt 直接生成 SQL。"""
    t0 = time.time()
    sql = agent.baseline_generate_sql(question, schema_context="")
    if not sql:
        return None, (time.time() - t0) * 1000
    result = sql_tools.execute_sql(sql)
    ok_sql = sql if result["ok"] else None
    return ok_sql, (time.time() - t0) * 1000


def run_mode_c(question: str) -> tuple[str | None, float]:
    """C：A + Schema 检索。"""
    t0 = time.time()
    ctx = schema_retriever.search_schema(question)
    sql = agent.baseline_generate_sql(question, schema_context=ctx)
    if not sql:
        return None, (time.time() - t0) * 1000
    result = sql_tools.execute_sql(sql)
    ok_sql = sql if result["ok"] else None
    return ok_sql, (time.time() - t0) * 1000


def run_mode_d(question: str) -> tuple[str | None, float]:
    """D：完整 Agent（含校验 + 错误自恢复）。"""
    t0 = time.time()
    out = agent.run(question)
    ok_sql = None
    for s in reversed(out["steps"]):
        if s["tool"] == "execute_sql":
            # 仅当执行成功（result_preview 以 [执行成功] 开头）才算可执行，
            # 否则 LLM 只是调用了 execute_sql 工具，实际执行失败了
            if s["result_preview"].startswith("[执行成功]"):
                ok_sql = s["arguments"].get("sql")
            break
    return ok_sql, out["latency_ms"]


def row_count_of(sql: str) -> int | None:
    """执行 SQL 并返回结果行数（用于与 gold 结果行数比对）。"""
    result = sql_tools.execute_sql(sql)
    return result["row_count"] if result["ok"] else None


def gold_row_count(gold_sql: str) -> int | None:
    return row_count_of(gold_sql)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["A", "C", "D"], default=None)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    if not settings.llm_api_key:
        print("❌ 请先在 .env 中配置 LLM_API_KEY")
        return

    cases = load_cases()
    if args.limit:
        cases = cases[: args.limit]

    modes = ["A", "C", "D"] if not args.mode else [args.mode]
    summary = {m: {"executable": 0, "correct": 0, "total": 0, "latency": []} for m in modes}

    for case in cases:
        gold_rows = gold_row_count(case["gold_sql"])
        print(f"\n[{case['id']}] ({case['category']}) {case['question']}")
        for m in modes:
            runner = {"A": run_mode_a, "C": run_mode_c, "D": run_mode_d}[m]
            ok_sql, latency = runner(case["question"])
            summary[m]["total"] += 1
            summary[m]["latency"].append(latency)
            if ok_sql:
                summary[m]["executable"] += 1
                rows = row_count_of(ok_sql)
                # 简化口径：结果行数与 gold 一致即判对（可扩展为逐值比对）
                if gold_rows is not None and rows == gold_rows:
                    summary[m]["correct"] += 1
                    verdict = "✓"
                else:
                    verdict = "~"
                print(f"  {m}: 可执行 ✓  行数 {rows} (gold {gold_rows}) {verdict}  {latency:.0f}ms")
            else:
                print(f"  {m}: 执行失败 ✗  {latency:.0f}ms")

    print("\n" + "=" * 60)
    print("评估结果汇总")
    print("=" * 60)
    report = {}
    for m, s in summary.items():
        exec_rate = s["executable"] / s["total"] * 100
        acc = s["correct"] / s["total"] * 100
        avg_latency = sum(s["latency"]) / len(s["latency"]) if s["latency"] else 0
        report[m] = {
            "可执行率": round(exec_rate, 1),
            "准确率(行数一致)": round(acc, 1),
            "平均耗时ms": round(avg_latency, 0),
        }
        print(f"  版本 {m}: 可执行率 {exec_rate:.1f}% | 准确率 {acc:.1f}% | 平均耗时 {avg_latency:.0f}ms")

    out_path = ROOT / "evaluation_report.json"
    out_path.write_text(
        json.dumps({"modes": report, "case_count": len(cases)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\n报告已保存: {out_path}")


if __name__ == "__main__":
    main()
