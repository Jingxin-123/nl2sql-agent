"""DDL 知识库的单元测试。

只测纯函数（切片、闭包、diff、指纹），不连数据库：
- join_closure(kb, tables) -> list[str]
- slice_table(meta, tokens, synonyms) -> str
- slice_ddl(kb, tables, tokens) -> str
- diff(old, new) / fingerprint(kb)

运行：python -m pytest tests/test_schema_kb.py -v
"""
import pytest

from app.schema_kb import (
    _should_sample_enum,
    diff,
    fingerprint,
    join_closure,
    slice_ddl,
    slice_table,
)


def _col(name, data_type, key="", nullable=False, comment="", enums=None):
    return {
        "name": name, "type": data_type if "(" in data_type else f"{data_type} unsigned",
        "data_type": data_type.split("(")[0], "nullable": nullable,
        "key": key, "default": None, "comment": comment, "enums": enums,
    }


def _kb() -> dict:
    """三张表的最小图：category <- product <- orders（product 是桥接表）。"""
    tables = {
        "category": {
            "comment": "商品类目表", "row_count": 5, "row_count_estimated": True,
            "columns": [_col("id", "int", "PRI", comment="类目ID"),
                        _col("name", "varchar(64)", comment="类目名称")],
            "indexes": [{"name": "PRIMARY", "unique": True, "columns": ["id"]}],
            "foreign_keys": [],
        },
        "product": {
            "comment": "商品表", "row_count": 50, "row_count_estimated": True,
            "columns": [_col("id", "int", "PRI", comment="商品ID"),
                        _col("name", "varchar(128)", comment="商品名称"),
                        _col("category_id", "int", comment="类目ID"),
                        _col("price", "decimal(10,2)", comment="价格"),
                        _col("on_sale_time", "datetime", comment="上架时间")],
            "indexes": [{"name": "idx_category", "unique": False, "columns": ["category_id"]},
                        {"name": "idx_price", "unique": False, "columns": ["price"]}],
            "foreign_keys": [{"table": "product", "column": "category_id",
                              "ref_table": "category", "ref_column": "id",
                              "constraint": None, "source": "naming"}],
        },
        "orders": {
            "comment": "订单表", "row_count": 500, "row_count_estimated": True,
            "columns": [_col("id", "int", "PRI", comment="订单ID"),
                        _col("user_id", "int", comment="用户ID"),
                        _col("product_id", "int", comment="商品ID"),
                        _col("amount", "decimal(12,2)", comment="订单金额"),
                        _col("status", "varchar(16)", comment="状态", enums=["paid", "refunded"]),
                        _col("order_time", "datetime", comment="下单时间")],
            "indexes": [{"name": "idx_status", "unique": False, "columns": ["status"]},
                        {"name": "PRIMARY", "unique": True, "columns": ["id"]}],
            "foreign_keys": [
                {"table": "orders", "column": "user_id", "ref_table": "user",
                 "ref_column": "id", "constraint": None, "source": "naming"},
                {"table": "orders", "column": "product_id", "ref_table": "product",
                 "ref_column": "id", "constraint": None, "source": "naming"},
            ],
        },
    }
    return {
        "version": 1, "db_name": "demo", "tables": tables, "fingerprint": fingerprint({"tables": tables}),
        "relations": [
            {"table": "product", "column": "category_id", "ref_table": "category",
             "ref_column": "id", "source": "naming"},
            {"table": "orders", "column": "product_id", "ref_table": "product",
             "ref_column": "id", "source": "naming"},
            {"table": "orders", "column": "user_id", "ref_table": "user",
             "ref_column": "id", "source": "naming"},
        ],
    }


# ============================================================
# 1. JOIN 闭包：补桥接表
# ============================================================

def test_join_closure_adds_bridge_table() -> None:
    """category 与 orders 之间隔了 product，必须补进来才写得出 JOIN。"""
    assert join_closure(_kb(), ["category", "orders"]) == ["category", "orders", "product"]


def test_join_closure_single_table_unchanged() -> None:
    assert join_closure(_kb(), ["orders"]) == ["orders"]


def test_join_closure_keeps_origin_order() -> None:
    """原始命中顺序要保留，补进来的放最后，便于日志对照。"""
    out = join_closure(_kb(), ["orders", "category"])
    assert out[:2] == ["orders", "category"]
    assert out[2] == "product"


def test_join_closure_adjacent_tables_no_extra() -> None:
    """product 与 category 直接相连，不该再补别的表。"""
    assert join_closure(_kb(), ["product", "category"]) == ["product", "category"]


def test_join_closure_ignores_unknown_table() -> None:
    assert join_closure(_kb(), ["orders", "not_exist"]) == ["orders"]


# ============================================================
# 2. 列级切片
# ============================================================

def test_slice_keeps_key_columns() -> None:
    """主键、外键、时间列、带枚举的列必须保留。"""
    meta = dict(_kb()["tables"]["orders"], name="orders")
    ddl = slice_table(meta, tokens={"商品"})
    assert "`id`" in ddl
    assert "`product_id`" in ddl          # 外键
    assert "`status`" in ddl              # 带枚举 → 口径依赖，不能裁
    assert "`order_time`" in ddl          # 时间列 → 通用过滤维度


def test_slice_keeps_measure_columns_in_small_table() -> None:
    """5 表规模下 product 全是键/时间/度量列，切片应当一列都不删。

    早期版本会把 price 裁掉（问的是「类目」，price 名字命不中），
    对「每个类目的商品均价」这类问题就是灾难：模型没有任何价格列可用。
    """
    meta = dict(_kb()["tables"]["product"], name="product")
    ddl = slice_table(meta, tokens={"类目"})
    assert "`price`" in ddl        # 度量列
    assert "`category_id`" in ddl  # 外键保留，否则 JOIN 写不出来
    assert "`on_sale_time`" in ddl
    assert "`name`" not in ddl     # 描述性列仍会被裁，切片能力没有失效


def test_slice_filters_dangling_index() -> None:
    """索引引用了被裁掉的列时必须整条丢弃，否则模型会去用不存在的列。"""
    meta = {
        "name": "big_table", "comment": "宽表", "row_count": 1000, "row_count_estimated": True,
        "columns": [_col("id", "int", "PRI")] + [_col(f"c{i}", "varchar(10)") for i in range(12)]
                   + [_col("target", "int", comment="目标")],
        "indexes": [{"name": "idx_c0", "unique": False, "columns": ["c0"]},
                    {"name": "idx_target", "unique": False, "columns": ["target"]}],
        "foreign_keys": [],
    }
    ddl = slice_table(meta, tokens={"目标"})
    # 索引行只渲染列名（模型不写索引名），所以断言改成看列：
    # target 有索引要留下，c0 被裁了索引也一并消失
    assert "-- 索引列: target" in ddl
    assert "c0" not in ddl


def test_slice_comment_comma_not_swallowed() -> None:
    """回归用例：逗号必须写在注释之前，否则整行 DDL 语法错误。"""
    meta = dict(_kb()["tables"]["category"], name="category")
    ddl = slice_table(meta)
    for line in ddl.splitlines():
        if "--" in line and line.strip().endswith(","):
            pytest.fail(f"逗号被注释吞掉: {line}")
    assert "`id` int unsigned PRIMARY KEY NOT NULL,  -- 类目ID" in ddl


def test_slice_no_tokens_keeps_all() -> None:
    meta = dict(_kb()["tables"]["orders"], name="orders")
    ddl = slice_table(meta, tokens=None)
    assert "已裁剪" not in ddl
    for c in ["id", "user_id", "product_id", "amount", "status", "order_time"]:
        assert f"`{c}`" in ddl


def test_slice_small_table_never_trimmed() -> None:
    """列数本来就少时全留，避免裁剪反而丢了必要信息。"""
    meta = dict(_kb()["tables"]["category"], name="category")
    ddl = slice_table(meta, tokens={"完全不相关的词"})
    assert "`name`" in ddl


def test_slice_enum_values_rendered() -> None:
    """枚举值必须出现在 DDL 里——这是模型猜 status='paid' 的唯一依据。"""
    meta = dict(_kb()["tables"]["orders"], name="orders")
    ddl = slice_table(meta, tokens={"销售额"})
    assert "[取值: paid / refunded]" in ddl


def test_slice_marks_inferred_foreign_key() -> None:
    """命名推断的关系要标明来源，不能当成真实约束卖给模型。"""
    meta = dict(_kb()["tables"]["orders"], name="orders")
    assert "(命名推断)" in slice_table(meta)


# ============================================================
# 3. 多表切片
# ============================================================

def test_slice_ddl_includes_closure() -> None:
    ddl = slice_ddl(_kb(), ["category", "orders"], tokens={"销售额"})
    assert "`category`" in ddl and "`orders`" in ddl and "`product`" in ddl


def test_slice_ddl_without_closure() -> None:
    ddl = slice_ddl(_kb(), ["category", "orders"], with_closure=False)
    assert "`product`" not in ddl


def test_slice_ddl_skips_unknown_table() -> None:
    ddl = slice_ddl(_kb(), ["orders", "ghost"], with_closure=False)
    assert "`orders`" in ddl and "`ghost`" not in ddl


# ============================================================
# 4. 指纹与 diff
# ============================================================

def test_fingerprint_stable_and_sensitive() -> None:
    kb1 = _kb()
    assert fingerprint(kb1) == fingerprint(_kb())
    kb1["tables"]["orders"]["columns"].append(_col("new_col", "int"))
    assert fingerprint(kb1) != fingerprint(_kb())


def test_fingerprint_ignores_comment_change() -> None:
    """注释变动不该触发「结构变了」，否则每次补注释都报警。"""
    kb1, kb2 = _kb(), _kb()
    kb1["tables"]["orders"]["comment"] = "改了注释"
    assert fingerprint(kb1) == fingerprint(kb2)


def test_diff_detects_added_and_removed_column() -> None:
    old = _kb()
    new = _kb()
    new["tables"]["orders"]["columns"].append(_col("coupon_id", "int"))
    new["tables"]["orders"]["columns"] = [
        c for c in new["tables"]["orders"]["columns"] if c["name"] != "order_time"
    ]
    new["fingerprint"] = fingerprint(new)
    d = diff(old, new)
    assert d["fingerprint_changed"] is True
    assert "coupon_id" in d["changed_tables"]["orders"]["added_columns"]
    assert "order_time" in d["changed_tables"]["orders"]["removed_columns"]


def test_diff_no_change() -> None:
    d = diff(_kb(), _kb())
    assert d["fingerprint_changed"] is False


def test_diff_without_old_snapshot() -> None:
    d = diff(None, _kb())
    assert d["fingerprint_changed"] is True
    assert "首次构建" in d["note"]


# ============================================================
# 5. 枚举采样判定：区分「枚举列」和「主数据列」
# ============================================================

@pytest.mark.parametrize(
    ("row_count", "cardinality", "expected"),
    [
        (500, 2, True),    # orders.status：枚举
        (100, 5, True),    # user.city：枚举
        (5, 5, False),     # category.name：主数据清单，不是枚举
        (1000, 50, False), # 高基数自由文本
        (1000, 0, False),  # 全空列
    ],
)
def test_should_sample_enum(row_count: int, cardinality: int, expected: bool) -> None:
    assert _should_sample_enum(row_count, cardinality, max_card=12) is expected


# ---------- 度量列绝不裁剪（真实踩过的坑） ----------

def _order_item_meta() -> dict:
    return {
        "name": "order_item",
        "comment": "订单明细表",
        "row_count": 500,
        "columns": [
            {"name": "id", "type": "int unsigned", "data_type": "int",
             "key": "PRI", "nullable": False, "comment": "明细ID"},
            {"name": "order_id", "type": "int unsigned", "data_type": "int",
             "key": "MUL", "nullable": False, "comment": "订单ID"},
            {"name": "product_id", "type": "int unsigned", "data_type": "int",
             "key": "MUL", "nullable": False, "comment": "商品ID"},
            {"name": "quantity", "type": "int unsigned", "data_type": "int",
             "key": "", "nullable": False, "comment": "数量"},
            {"name": "amount", "type": "decimal(12,2)", "data_type": "decimal",
             "key": "", "nullable": False, "comment": "明细金额"},
        ],
        "indexes": [], "foreign_keys": [],
    }


def test_measure_columns_never_sliced() -> None:
    """问「累计销量」时必须保留 quantity。

    曾经 order_item 被裁到只剩 id / product_id：quantity 的注释是「数量」，
    问题里是「销量」，2-gram 命不中就被删掉，模型看不到任何数量列，
    只能去 orders 数订单条数，产出 COUNT(orders.id)——整条 SQL 语义全错。
    """
    ddl = slice_table(_order_item_meta(), tokens={"累计", "销量", "商品"})
    assert "`quantity`" in ddl
    assert "`amount`" in ddl        # amount 同样是度量列


def test_numeric_columns_kept_even_when_unrelated() -> None:
    """与问题毫无关系的度量列也保留：裁掉它省不了多少 token，却可能毁掉聚合。"""
    ddl = slice_table(_order_item_meta(), tokens={"商品"}, min_cols=1)
    assert "`quantity`" in ddl


def test_slice_cuts_descriptive_columns_on_wide_table() -> None:
    """宽表的描述性文本列仍应被裁：切片能力本身要保留，只是不能碰度量列。"""
    meta = {
        "name": "user_profile", "comment": "用户画像宽表", "row_count": 10000,
        "columns": [
            {"name": "id", "type": "int", "data_type": "int", "key": "PRI",
             "nullable": False, "comment": "ID"},
            {"name": "user_id", "type": "int", "data_type": "int", "key": "MUL",
             "nullable": False, "comment": "用户ID"},
            {"name": "nickname", "type": "varchar(64)", "data_type": "varchar",
             "key": "", "nullable": True, "comment": "昵称"},
            {"name": "address", "type": "varchar(255)", "data_type": "varchar",
             "key": "", "nullable": True, "comment": "收货地址"},
            {"name": "bio", "type": "text", "data_type": "text",
             "key": "", "nullable": True, "comment": "个人简介"},
            {"name": "order_cnt", "type": "int", "data_type": "int",
             "key": "", "nullable": False, "comment": "下单次数"},
        ],
        "indexes": [], "foreign_keys": [],
    }
    ddl = slice_table(meta, tokens={"用户"}, min_cols=2)
    assert "`nickname`" not in ddl      # 描述性列，与「用户」无关 → 裁掉
    assert "`address`" not in ddl
    assert "`bio`" not in ddl
    assert "`order_cnt`" in ddl         # 度量列
    assert "已裁剪" in ddl
