"""原子检索工具单测：list_tables / describe_table / get_metric / sample_column。

不打真实库：知识库和指标口径都用假件替换，采样用假 cursor。
这四个工具的约定很具体，值得锁住的是三条：
1. 目录必须「便宜且能扫完」——列名截断，但表一定要全；
2. 表/列不存在时返回「错误 + 候选」，而不是抛异常（模型要能自己纠错）；
3. get_metric 除了口径，还要给依赖表——否则模型知道怎么算、不知道该查哪张表。

运行：python -m pytest tests/test_schema_tools.py -v
"""
import pytest

from app import schema_retriever, schema_tools


def _col(name, type_="int", key="", comment="", data_type=None, enums=None):
    return {
        "name": name, "type": type_, "data_type": data_type or type_.split()[0],
        "nullable": False, "key": key, "default": None,
        "comment": comment, "enums": enums,
    }


FAKE_KB = {
    "db_name": "nl2sql_shop",
    "tables": {
        "orders": {
            "comment": "订单表",
            "row_count": 36720,
            "row_count_estimated": True,
            "columns": [
                _col("id", "int unsigned", "PRI", "订单ID"),
                _col("user_id", "int unsigned", "", "用户ID"),
                _col("amount", "decimal(10,2)", "", "订单金额", data_type="decimal"),
                _col("status", "varchar(20)", "", "订单状态", data_type="varchar",
                     enums=["paid", "refunded"]),
                _col("order_time", "datetime", "", "下单时间", data_type="datetime"),
            ],
            "indexes": [],
            "foreign_keys": [
                {"table": "orders", "column": "user_id", "ref_table": "user",
                 "ref_column": "id", "constraint": None, "source": "naming"}
            ],
        },
        "user": {
            "comment": "用户表",
            "row_count": 100,
            "row_count_estimated": False,
            "columns": [
                _col("id", "int unsigned", "PRI", "用户ID"),
                _col("name", "varchar(50)", "", "用户姓名", data_type="varchar"),
            ],
            "indexes": [],
            "foreign_keys": [],
        },
    },
    "relations": [
        {"table": "orders", "column": "user_id", "ref_table": "user",
         "ref_column": "id", "constraint": None, "source": "naming"}
    ],
}

FAKE_METRICS = {
    "metrics": {
        "销售额": {
            "definition": "已支付订单的金额合计",
            "formula": "SUM(orders.amount)",
            "synonyms": ["GMV", "营业额"],
        },
        "客单价 ARPU": {
            "definition": "销售额 / 下单用户数",
            "formula": "SUM(amount)/COUNT(DISTINCT user_id)",
            "synonyms": ["arpu"],
        },
    },
    "schema_tips": ["user.id 与 orders.user_id 关联（一个用户多笔订单）"],
}


@pytest.fixture()
def fake_kb(monkeypatch):
    monkeypatch.setattr(schema_tools, "_kb", lambda: FAKE_KB)
    monkeypatch.setattr(schema_retriever, "load_metrics", lambda: FAKE_METRICS)
    return FAKE_KB


# ---------- list_tables ----------

def test_list_tables_returns_all(fake_kb) -> None:
    out = schema_tools.list_tables()
    assert "共 2 张表" in out
    assert "orders" in out and "user" in out
    # 目录只给「判断该不该点进去」的信息：注释 + 行数 + 列名
    assert "订单表" in out
    assert "36720" in out
    assert "amount" in out


def test_list_tables_filters_by_keyword(fake_kb) -> None:
    out2 = schema_tools.list_tables("订单")
    assert "- orders（订单表" in out2
    # user 表没被关键词命中（orders 的 user_id 列名里虽然有 user，但那是列表内内容）
    assert "- user（用户表" not in out2
    # 无匹配时不能只回一句「没找到」，要告诉模型库里有什么
    out = schema_tools.list_tables("退款")
    assert "[未找到]" in out
    assert "orders" in out


# ---------- describe_table ----------

def test_describe_table_gives_ddl_and_join(fake_kb) -> None:
    out = schema_tools.describe_table("`orders`")   # 模型常带反引号
    assert "CREATE TABLE `orders`" in out
    # JOIN 条件写成可直接抄进 ON 的形式
    assert "orders.user_id = user.id" in out
    # 关联表提示：下一步该 describe 谁
    assert "关联表：user" in out
    assert "一个用户多笔订单" in out


def test_describe_table_unknown_returns_candidates(fake_kb, monkeypatch) -> None:
    monkeypatch.setattr(schema_retriever, "fuzzy_match_table", lambda n: ["orders"])
    out = schema_tools.describe_table("order")
    assert "[表不存在]" in out
    assert "orders" in out


# ---------- get_metric ----------

def test_get_metric_hit_includes_formula_and_tables(fake_kb) -> None:
    out = schema_tools.get_metric("销售额")
    assert "SUM(orders.amount)" in out
    assert "依赖表：orders" in out
    assert "GMV" in out


def test_get_metric_hit_by_synonym(fake_kb) -> None:
    out = schema_tools.get_metric("客单价")
    assert "COUNT(DISTINCT user_id)" in out


def test_get_metric_miss_lists_available(fake_kb) -> None:
    out = schema_tools.get_metric("转化率")
    assert "[未命中指标]" in out
    assert "销售额" in out          # 告诉模型有哪些口径可用
    assert "不要硬套指标" in out      # 同时允许它按普通聚合处理


# ---------- sample_column ----------

class _FakeCursor:
    def __init__(self):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, *args):
        self.sql = sql
        self.calls += 1

    def fetchone(self):
        return {"total": 36720, "distinct_cnt": 2}

    def fetchall(self):
        return [{"v": "paid", "n": 36000}, {"v": "refunded", "n": 720}]


class _FakeConn:
    def __init__(self):
        self._cur = _FakeCursor()

    def cursor(self):
        return self._cur

    def close(self):
        pass


def test_sample_column_returns_distribution(fake_kb, monkeypatch) -> None:
    monkeypatch.setattr(schema_tools, "get_readonly_conn", lambda: _FakeConn())
    out = schema_tools.sample_column("orders", "status", limit=5)
    assert "orders.status" in out
    assert "paid × 36000" in out
    assert "不同取值 2 个" in out
    # 知识库里的枚举对得上，也要一并给出
    assert "paid / refunded" in out


def test_sample_column_rejects_unknown_column(fake_kb, monkeypatch) -> None:
    monkeypatch.setattr(schema_retriever, "fuzzy_match_column", lambda t, c: ["status"])
    out = schema_tools.sample_column("orders", "state")
    assert "[列不存在]" in out
    assert "status" in out
