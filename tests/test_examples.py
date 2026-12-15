"""示例对（metrics.yaml 的 history_sql）的两条硬约束。

示例对是直接拼进 Prompt 的，所以它能同时造成两类事故：
1. SQL 与指标口径矛盾 —— 同一个 Prompt 里出现两套指令
2. 题面与测试集撞题   —— 示例等于答案，准确率变成抄写率

这两类都真实发生过：原示例「每个类目的销售额」既漏了 status='paid'
（与 metrics.yaml 的口径定义冲突），又与测试集 case 15 题面完全相同。
"""
import re

import pytest
import yaml
from pathlib import Path

from app import sql_tools

ROOT = Path(__file__).resolve().parent.parent
METRICS = ROOT / "data" / "metrics.yaml"
TEST_SET = ROOT / "tests" / "test_set.json"


def _examples() -> list[dict]:
    with open(METRICS, encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("history_sql") or []


def _cases() -> list[dict]:
    import json

    with open(TEST_SET, encoding="utf-8") as f:
        return json.load(f)["cases"]


def _norm(question: str) -> str:
    """去掉标点与虚词，只留语义骨架，用来识别「近似同题」。

    只做精确比对挡不住「上月销售额」和「上月销售额是多少？」这种，
    它们字面不同但语义上是同一道题，示例照样等于答案。
    """
    q = re.sub(r"[\s？?。，,、；;：:'\"“”（）()]", "", question or "")
    for filler in ("是多少", "是啥", "有多少", "的"):
        q = q.replace(filler, "")
    return q


def _is_same_question(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    return bool(na) and bool(nb) and (na in nb or nb in na)


@pytest.mark.parametrize("example", _examples(), ids=lambda e: e["question"])
def test_example_question_not_in_test_set(example: dict) -> None:
    """示例题面不得与测试集撞题，否则评估数字是抄来的。"""
    hits = [c["id"] for c in _cases() if _is_same_question(example["question"], c["question"])]
    assert not hits, f"示例「{example['question']}」与测试集 case {hits} 撞题，等于直接给答案"


@pytest.mark.parametrize("example", _examples(), ids=lambda e: e["question"])
def test_example_sql_respects_metric_definition(example: dict) -> None:
    """涉及「销售额」的示例必须带 status='paid'，与 metrics 口径保持一致。"""
    q, sql = example["question"], example["sql"].lower()
    sales_words = ("销售额", "营收", "成交额", "gmv")
    if any(w in q for w in sales_words) and "amount" in sql:
        assert "paid" in sql, f"示例「{q}」的 SQL 没排除退款，与语义层口径矛盾"


@pytest.mark.parametrize("example", _examples(), ids=lambda e: e["question"])
def test_example_sql_executable(example: dict) -> None:
    """示例 SQL 必须能跑通：跑不通的示例就是在教模型写错 SQL。"""
    try:
        result = sql_tools.execute_sql(example["sql"])
    except Exception as exc:  # 库连不上时跳过，不把环境问题算成数据问题
        pytest.skip(f"数据库不可用: {exc}")
    assert result["ok"], f"示例「{example['question']}」执行失败: {result.get('error')}"


# ---------- 测试集 gold 自身也必须遵守口径 ----------

@pytest.mark.parametrize("case", _cases(), ids=lambda c: f"case{c['id']}")
def test_gold_respects_metric_definition(case: dict) -> None:
    """涉及「销售额」的 gold SQL 必须带 status='paid'。

    case 12、15 曾经漏了这个过滤，gold 把退款订单也算了进去：
    模型写对的反被判错（753,122.85 vs 819,757.94），准确率被系统性低估。
    这条用例保证同类错误不会再进测试集。
    """
    q, sql = case["question"], case["gold_sql"].lower()
    sales_words = ("销售额", "营收", "成交额", "gmv")
    if any(w in q for w in sales_words) and "amount" in sql:
        assert "paid" in sql, f"case {case['id']}「{q}」的 gold 没排除退款，与语义层口径矛盾"
