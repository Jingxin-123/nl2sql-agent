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
    """status 的枚举取值要进上下文：口径依赖 status='paid'，模型不能靠猜。"""
    ctx = sr.search_schema("每个类目的销售额")
    assert "paid" in ctx and "refunded" in ctx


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
