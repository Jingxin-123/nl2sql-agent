"""结果判定与自检的单元测试。

只测纯函数，不连数据库、不调 LLM：
- compare_results(pred, gold) -> {"match": bool, "kind": str, ...}
- critique(question, sql, columns, rows) -> {"suspicious": bool, "findings": [...]}

运行：python -m pytest tests/test_result_check.py -v
"""
from datetime import date, datetime
from decimal import Decimal

import pytest

from app.result_check import compare_results, critique, is_correct, is_correct_loose


def _res(columns: list[str], rows: list[dict], ok: bool = True) -> dict:
    """构造一个 execute_sql 形态的结果。"""
    return {
        "ok": ok,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "error_type": None if ok else "SYNTAX_ERROR",
        "error": None if ok else "boom",
    }


# ============================================================
# 1. 一致性判定：哪些情况算「对」
# ============================================================

def test_exact_match() -> None:
    a = _res(["cnt"], [{"cnt": 100}])
    b = _res(["cnt"], [{"cnt": 100}])
    c = compare_results(a, b)
    assert c["match"] is True
    assert c["kind"] == "exact"
    assert is_correct(c) is True


def test_row_order_irrelevant() -> None:
    """结果集是多重集，行序不同不应判错。"""
    a = _res(["name"], [{"name": "A"}, {"name": "B"}])
    b = _res(["name"], [{"name": "B"}, {"name": "A"}])
    c = compare_results(a, b)
    assert c["match"] is True
    assert c["kind"] == "exact"


def test_column_order_permuted() -> None:
    """列顺序不同但内容一致：语义正确，单独标记为 column_permuted。"""
    a = _res(["city", "sales"], [{"city": "北京", "sales": 100}])
    b = _res(["sales", "city"], [{"sales": 100, "city": "北京"}])
    c = compare_results(a, b)
    assert c["match"] is True
    assert c["kind"] == "column_permuted"
    assert is_correct(c) is True


def test_numeric_tolerance() -> None:
    """浮点/DECIMAL 末位误差不应判错，但量级差异必须判错。"""
    a = _res(["total"], [{"total": Decimal("1234.5600001")}])
    b = _res(["total"], [{"total": 1234.56}])
    assert compare_results(a, b)["match"] is True

    c = _res(["total"], [{"total": 1234.57}])
    assert compare_results(c, b)["match"] is False


def test_round_precision_tolerance() -> None:
    """档位 A：模型用 ROUND(x,2) 而 gold 未四舍五入，属精度处理差异，应判对。

    对应实测第 44 题：gold 是 AVG(price)=6.307156，模型是 ROUND(AVG(price),2)=6.31。
    两者四舍五入到 2 位后相等，是「精度处理」而非「算错」。
    """
    a = _res(["avg_price"], [{"avg_price": 6.307156}])
    b = _res(["avg_price"], [{"avg_price": 6.31}])
    assert compare_results(a, b)["match"] is True

    # 但差距 >0.005 的真错仍要判错（如 SUM 算错）
    c = _res(["avg_price"], [{"avg_price": 6.40}])
    assert compare_results(c, b)["match"] is False


def test_type_sensitive() -> None:
    """字符串 "1" 与数字 1 不应视为相等（编号 vs 数量含义不同）。"""
    a = _res(["x"], [{"x": "1"}])
    b = _res(["x"], [{"x": 1}])
    assert compare_results(a, b)["match"] is False


def test_datetime_normalized() -> None:
    a = _res(["t"], [{"t": datetime(2026, 10, 1, 0, 0)}])
    b = _res(["t"], [{"t": datetime(2026, 10, 1, 0, 0)}])
    assert compare_results(a, b)["match"] is True

    c = _res(["t"], [{"t": date(2026, 10, 1)}])
    assert compare_results(a, c)["match"] is True


# ============================================================
# 2. 判定盲区：旧口径（只比行数）会误判为正确的场景
# ============================================================

def test_rowcount_only_is_not_correct() -> None:
    """核心用例：行数一致但内容错，旧口径判对，新口径必须判错。"""
    pred = _res(["cnt"], [{"cnt": 1}])          # 例如退化的 SELECT 1
    gold = _res(["cnt"], [{"cnt": 1146}])
    c = compare_results(pred, gold)
    assert c["match"] is False
    assert c["kind"] == "rowcount_only"
    assert c["pred_row_count"] == c["gold_row_count"] == 1
    assert is_correct(c) is False


def test_mismatch_row_count() -> None:
    a = _res(["cnt"], [{"cnt": 1}, {"cnt": 2}])
    b = _res(["cnt"], [{"cnt": 1}])
    c = compare_results(a, b)
    assert c["kind"] == "mismatch"
    assert "行数不同" in c["reason"]


def test_mismatch_column_count() -> None:
    """列数不同且取值对不上 -> mismatch。

    注意：列数不同本身不再是判错的理由。取值能对齐时归入 column_subset /
    column_superset 两档单独统计（见第 4 节），否则「模型多给一个 id」
    会把这类口径问题算成算错，60 条实测里会压低 26.7pt。
    """
    a = _res(["a"], [{"a": 1}])
    b = _res(["a", "b"], [{"a": 1, "b": 2}])
    c = compare_results(a, b)
    assert c["kind"] == "column_subset"      # 取值对得上，只是少给了 b
    assert is_correct(c) is False

    d = compare_results(_res(["a"], [{"a": 9}]), b)
    assert d["kind"] == "mismatch"           # 取值对不上，真错
    assert "列数不同" in d["reason"]


def test_both_empty_marked_separately() -> None:
    """两边都空：判对但单独标记，避免空结果虚高准确率。"""
    a = _res(["cnt"], [])
    b = _res(["cnt"], [])
    c = compare_results(a, b)
    assert c["kind"] == "both_empty"
    assert c["match"] is True
    assert is_correct(c) is False  # 主口径不计入


def test_pred_failed() -> None:
    c = compare_results(_res(["cnt"], [], ok=False), _res(["cnt"], [{"cnt": 1}]))
    assert c["match"] is False
    assert c["kind"] == "pred_failed"


def test_gold_failed_must_surface() -> None:
    """gold SQL 自己跑不通是测试集的 bug，必须区别于模型答错。"""
    c = compare_results(_res(["cnt"], [{"cnt": 1}]), _res(["cnt"], [], ok=False))
    assert c["match"] is False
    assert c["kind"] == "gold_failed"


# ============================================================
# 3. 运行时自检：critique 的规则命中
# ============================================================

def test_critique_empty_result() -> None:
    out = critique("各城市的销售额是多少", "SELECT city, SUM(amount) FROM orders GROUP BY city", ["city", "s"], [])
    codes = [f["code"] for f in out["findings"]]
    assert "EMPTY_RESULT" in codes
    assert out["suspicious"] is True
    assert "[结果自检]" in out["hint"]


def test_critique_missing_top_n() -> None:
    out = critique("销售额最高的前 5 个商品", "SELECT product_id, SUM(amount) s FROM orders GROUP BY product_id",
                   ["product_id", "s"], [{"product_id": 1, "s": 100}, {"product_id": 2, "s": 90}])
    codes = [f["code"] for f in out["findings"]]
    assert "MISSING_TOP_N" in codes


def test_critique_degenerate_single() -> None:
    """问「每个类目」却只返回一个数，是典型的聚合层级错误。"""
    out = critique("每个类目的销售额", "SELECT SUM(amount) FROM orders", ["s"], [{"s": 999}])
    codes = [f["code"] for f in out["findings"]]
    assert "DEGENERATE_SINGLE" in codes
    assert out["suspicious"] is True


def test_critique_all_zero() -> None:
    out = critique("上月的销售额", "SELECT SUM(amount) AS s FROM orders WHERE status='paid'",
                   ["s"], [{"s": 0}])
    codes = [f["code"] for f in out["findings"]]
    assert "ALL_ZERO" in codes


def test_critique_ratio_out_of_range() -> None:
    """复购率不应超过 1.5，超出说明分子分母口径不一致。"""
    out = critique("复购率是多少", "SELECT COUNT(*) AS 复购率 FROM orders", ["复购率"], [{"复购率": 47}])
    codes = [f["code"] for f in out["findings"]]
    assert "RATIO_OUT_OF_RANGE" in codes


def test_critique_healthy_result_not_flagged() -> None:
    """正确结果不应被误报——否则自检会变成噪声源。"""
    sql = ("SELECT c.name, SUM(o.amount) AS sales FROM category c "
           "JOIN product p ON p.category_id = c.id JOIN orders o ON o.product_id = p.id "
           "GROUP BY c.id, c.name ORDER BY sales DESC")
    rows = [{"name": "电子", "sales": 5000}, {"name": "服饰", "sales": 3000},
            {"name": "食品", "sales": 1200}, {"name": "家居", "sales": 800},
            {"name": "图书", "sales": 300}]
    out = critique("每个类目的销售额", sql, ["name", "sales"], rows)
    assert out["suspicious"] is False
    assert out["findings"] == []
    assert out["hint"] == ""


@pytest.mark.parametrize("question", ["一共有多少个用户？", "有哪些商品类目？"])
def test_critique_simple_queries_not_flagged(question: str) -> None:
    """简单单值/列表查询不应触发 Top-N 或分组误报。"""
    out = critique(question, "SELECT COUNT(*) AS cnt FROM `user`", ["cnt"], [{"cnt": 100}])
    assert out["suspicious"] is False


# ============================================================
# 4. 列集合容差：区分「列给多了/给少了」与「算错了」
# ============================================================

def test_extra_column_with_correct_values_is_superset() -> None:
    """模型多返回一个 id，取值全对 -> column_superset，不算严格 EX。

    60 条实测里这类占 16 条，混进 mismatch 会把准确率压低 26.7pt。
    """
    pred = _res(["id", "name"], [{"id": 1, "name": "手机数码"}, {"id": 2, "name": "家用电器"}])
    gold = _res(["name"], [{"name": "手机数码"}, {"name": "家用电器"}])
    cmp = compare_results(pred, gold)

    assert cmp["kind"] == "column_superset"
    assert cmp["match"] is False       # 严格口径不认
    assert is_correct(cmp) is False
    assert is_correct_loose(cmp) is True


def test_missing_column_with_correct_values_is_subset() -> None:
    """问题问「有哪些类目」，模型只给 name，gold 还要 id -> column_subset。"""
    pred = _res(["name"], [{"name": "手机数码"}, {"name": "家用电器"}])
    gold = _res(["id", "name"], [{"id": 1, "name": "手机数码"}, {"id": 2, "name": "家用电器"}])
    cmp = compare_results(pred, gold)

    assert cmp["kind"] == "column_subset"
    assert is_correct_loose(cmp) is True


def test_extra_column_with_different_alias_still_aligned_by_value() -> None:
    """gold 叫 cnt、pred 叫 order_count，还多给 id：别名不可靠，按取值对齐。"""
    pred = _res(["id", "name", "order_count"],
                [{"id": 32, "name": "用户032", "order_count": 10}])
    gold = _res(["name", "cnt"], [{"name": "用户032", "cnt": 10}])
    cmp = compare_results(pred, gold)

    assert cmp["kind"] == "column_superset"
    assert is_correct_loose(cmp) is True


def test_column_count_diff_but_wrong_values_stays_mismatch() -> None:
    """列给多了但值也算错 -> 仍是 mismatch，容差不能掩盖真错。

    对应实测 case 18「每个商品的累计销量」：gold 是 SUM(order_item.quantity)，
    模型写成 COUNT(orders.id)，两者列数不同且取值对不上。
    """
    pred = _res(["id", "name", "cnt"], [{"id": 1, "name": "手机1", "cnt": 7}])
    gold = _res(["name", "qty"], [{"name": "手机1", "qty": 3}])
    cmp = compare_results(pred, gold)

    assert cmp["kind"] == "mismatch"
    assert is_correct(cmp) is False
    assert is_correct_loose(cmp) is False


def test_row_count_diff_still_mismatch_even_if_columns_align() -> None:
    """行数不同是硬错，不做任何列容差。"""
    pred = _res(["name"], [{"name": "a"}, {"name": "b"}])
    gold = _res(["id", "name"], [{"id": 1, "name": "a"}])
    cmp = compare_results(pred, gold)

    assert cmp["kind"] == "mismatch"
    assert "行数不同" in cmp["reason"]
