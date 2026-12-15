"""检索 + 语义层接线的单元测试。

两条线分开测：
- 纯函数（formula 解析）不连库，随时可跑
- 依赖库的（同义词索引、检索结果）用 requires_db 跳过，不拖累纯函数环境

这里锁的都是真实踩过的坑，不是凑覆盖率：
「销售额」命不中 orders 表、列同义词反把事实表顶上来、切片把 amount 裁掉。
"""
import pytest

from app import schema_retriever as sr


def _db_ok() -> bool:
    """库连不上时跳过依赖库的用例：纯函数用例不该被环境拖死。"""
    try:
        sr.get_all_schema()
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_ok(), reason="需要可连接的 MySQL 才能构建同义词索引")


# ---------- formula 解析（纯函数） ----------

def test_columns_in_qualified_name() -> None:
    """带表限定的列名要能取出列，且表名本身不能混入列集合。"""
    cols = sr._columns_in("SUM(orders.amount) WHERE orders.status = 'paid'", {"orders"})
    assert cols == {"amount", "status"}


def test_columns_in_bare_name() -> None:
    """裸列名（函数参数里不带表前缀）同样要认出来。"""
    cols = sr._columns_in("SUM(amount) / COUNT(DISTINCT user_id)", {"orders", "user"})
    assert cols == {"amount", "user_id"}


def test_columns_in_strips_string_literal() -> None:
    """'paid' 是取值不是列名，不能当列命中（否则每张表都被它加分）。"""
    cols = sr._columns_in("orders.status = 'refunded'", {"orders"})
    assert cols == {"status"}
    assert "refunded" not in cols


def test_columns_in_skips_keywords() -> None:
    """SQL 关键字和函数名不是列名。"""
    cols = sr._columns_in("DATE_FORMAT(DATE_SUB(CURDATE(), INTERVAL 1 MONTH), '%Y-%m')", set())
    assert cols == set()


# ---------- 同义词索引（需要库，用来区分表名/列名） ----------

@requires_db
def test_metric_synonym_maps_to_both_table_and_column() -> None:
    """「销售额」既要知道用 orders 表，也要知道用 amount 列。"""
    tables, columns = sr.synonym_targets("每个类目的销售额")
    assert "orders" in tables
    assert {"amount", "status"} <= columns


@requires_db
def test_column_synonym_does_not_vote_for_table() -> None:
    """列同义词只能约束列，不能当选表依据。

    回归用例：`类目 -> category_id` 曾经按表加分，结果所有**持有该外键**的
    表（orders、order_item）都涨分，真正该选的 category 被挤出 top-3，
    漏表从 2/30 涨到 4/30。
    """
    tables, columns = sr.synonym_targets("有哪些商品类目？")
    assert tables == set()
    assert "category_id" in columns


@requires_db
def test_synonym_bonus_only_lifts_named_table() -> None:
    """指标命中的表拿到固定加成，其余表分数不变。"""
    cols = sr.get_all_schema()["orders"]
    base = sr.score_table({"sales"}, "orders", cols)
    boosted = sr.score_table({"sales"}, "orders", cols, {"orders"})
    assert boosted - base == sr.SYNONYM_TABLE_BONUS


# ---------- 检索产出（需要库） ----------

@requires_db
def test_sales_question_gets_amount_column() -> None:
    """「销售额」的上下文里必须有 amount，否则 SQL 只能写 SUM(不存在的列)。"""
    ctx = sr.search_schema("每个类目的销售额")
    assert "`amount`" in ctx
    assert "`orders`" in ctx


@requires_db
def test_enum_values_reach_prompt() -> None:
    """status 的枚举取值要进上下文：口径依赖 status='paid'，模型不能靠猜。

    新库（nl2sql_shop）orders.status 只有 paid —— 退款在独立的 refund 表里，
    'refunded' 这个取值一条都没有。所以这里反过来断言它不出现：
    出现即说明枚举采样又读回了旧库，而带着它生成的 SQL 会永久返回空集。
    """
    ctx = sr.search_schema("每个类目的销售额")
    assert "paid" in ctx
    assert "refunded" not in ctx
    assert "refund" in sr.search_schema("退款金额最高的商品")


@requires_db
def test_bridge_table_added_by_closure() -> None:
    """category 与 orders 之间隔着 product，闭包要把它补进来。"""
    kb = sr.get_schema_kb()
    from app.schema_kb import join_closure

    assert "product" in join_closure(kb, ["category", "orders"])


@requires_db
def test_format_schema_for_prompt_covers_all_tables() -> None:
    """C 版基线看到的是全量表结构，一张都不能少。"""
    text = sr.format_schema_for_prompt()
    for table in sr.get_all_schema():
        assert f"`{table}`" in text


@requires_db
def test_kb_snapshot_matches_live_schema() -> None:
    """快照与实时库表集合必须一致，否则渲染会给出不存在的表。"""
    kb = sr.get_schema_kb()
    assert set(kb["tables"]) == set(sr.get_all_schema())


# ---------- 上下文按需裁剪（体积即成本，全是实测踩过的浪费） ----------

@requires_db
def test_metrics_only_when_asked() -> None:
    """没提到任何指标的问题，不该背上 6 条口径。"""
    assert sr.relevant_metrics("一共有多少个用户？") == {}
    ctx = sr.search_schema("一共有多少个用户？")
    assert "指标口径" not in ctx
    assert "复购率" not in ctx


@requires_db
def test_metrics_picked_by_synonym() -> None:
    """提到「销售额」就只给销售额这一条，别的口径不跟着进上下文。"""
    hit = sr.relevant_metrics("每个类目的销售额")
    assert "销售额" in hit
    assert "复购率" not in hit
    ctx = sr.search_schema("每个类目的销售额")
    assert "status = 'paid'" in ctx


@requires_db
def test_join_only_between_selected_tables() -> None:
    """JOIN 条件只出现两端都被选中的表，没选中的表不能蹭进来。"""
    ctx = sr.search_schema("一共有多少个用户？")
    selected = {t for t in sr.get_all_schema() if f"CREATE TABLE `{t}`" in ctx}
    for line in ctx.splitlines():
        if "=" in line and "." in line and line.startswith("- "):
            left = line.split("=")[0].strip()[2:].split(".")[0]
            right = line.split("=")[1].strip().split(".")[0]
            assert left in selected and right in selected, line


@requires_db
def test_history_sql_at_most_one() -> None:
    """示例只取一条：两条全量注入时多数问题与示例毫无交集。"""
    assert len(sr.relevant_history_sql("每个类目的销售额")) <= 1
    assert len(sr.relevant_history_sql("今天天气怎么样")) == 0


@requires_db
def test_month_question_keeps_format_hint() -> None:
    """按月分组要带 %Y-%m：它原本只藏在「上月」口径里，过滤后不能丢。"""
    assert "%Y-%m" in sr.search_schema("按月统计销售额")
    assert "%Y-%m" not in sr.search_schema("一共有多少个用户？")


@requires_db
def test_context_stays_small() -> None:
    """最简单的问题不该有任何固定开销。

    基线（nl2sql_shop，12 表真实库）：单表问题约 1.3k 字符，
    全库 DDL 全量注入是 5.2k 字符。阈值 1.8k 留出「检索多给一张表」的余量，
    但仍能拦住把 12 张表全塞进去的回归。
    （原阈值 900 是 5 表自造库 nl2sql_demo 时代定的，切库后不再适用。）
    """
    for q in ["一共有多少个用户？", "按月统计销售额"]:
        size = len(sr.search_schema(q))
        assert size < 1800, (q, size)
