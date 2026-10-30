"""图表类型判定测试（纯函数，不依赖数据库与前端）。"""
import pytest

from app.chart import build_chart_payload, choose_chart_type, numeric_columns


def _res(columns, rows):
    return {"columns": columns, "rows": rows, "row_count": len(rows)}


# ---------- 图表类型 ----------

def test_empty_result_returns_none() -> None:
    assert choose_chart_type(None) is None
    assert choose_chart_type({"columns": [], "rows": []}) is None
    assert choose_chart_type({"columns": ["cnt"], "rows": []}) is None


def test_single_value_becomes_number_card() -> None:
    assert choose_chart_type(_res(["cnt"], [{"cnt": 100}])) == "number"


def test_time_series_becomes_line() -> None:
    r = _res(["month", "sales"], [{"month": "2025-01", "sales": 100},
                                  {"month": "2025-02", "sales": 200}])
    assert choose_chart_type(r) == "line"


def test_chinese_month_column_becomes_line() -> None:
    r = _res(["月份", "销售额"], [{"月份": "1月", "销售额": 100},
                                  {"月份": "2月", "销售额": 200}])
    assert choose_chart_type(r) == "line"


def test_category_becomes_bar() -> None:
    r = _res(["city", "sales"], [{"city": "北京", "sales": 100},
                                 {"city": "上海", "sales": 200}])
    assert choose_chart_type(r) == "bar"


def test_all_text_becomes_table() -> None:
    r = _res(["name", "city"], [{"name": "张三", "city": "北京"},
                                {"name": "李四", "city": "上海"}])
    assert choose_chart_type(r) == "table"


def test_multi_row_single_column_number_becomes_bar() -> None:
    """多行的单列数字（如每个商品销量）用柱状图比数字卡片合适，x 轴退化为行序号。"""
    r = _res(["cnt"], [{"cnt": 1}, {"cnt": 2}])
    assert choose_chart_type(r) == "bar"
    payload = build_chart_payload(r, "bar")
    assert payload["x"] == ["1", "2"]
    assert payload["series"] == [{"name": "cnt", "data": [1, 2]}]


def test_numeric_columns_skips_null_rows() -> None:
    r = _res(["a", "b"], [{"a": 1, "b": None}, {"a": 2, "b": 3}])
    assert numeric_columns(r) == ["a", "b"]


def test_bool_is_not_treated_as_number() -> None:
    r = _res(["flag"], [{"flag": True}, {"flag": False}])
    assert numeric_columns(r) == []


# ---------- 图表数据 ----------

def test_line_payload_structure() -> None:
    r = _res(["month", "sales"], [{"month": "2025-01", "sales": 100},
                                  {"month": "2025-02", "sales": 200}])
    payload = build_chart_payload(r, choose_chart_type(r))
    assert payload["x"] == ["2025-01", "2025-02"]
    assert payload["x_name"] == "month"
    assert payload["series"] == [{"name": "sales", "data": [100, 200]}]


def test_number_payload() -> None:
    r = _res(["cnt"], [{"cnt": 100}])
    payload = build_chart_payload(r, "number")
    assert payload == {"value": 100, "label": "cnt"}


def test_table_has_no_chart_payload() -> None:
    r = _res(["name"], [{"name": "张三"}])
    assert build_chart_payload(r, "table") is None


def test_multi_series_payload() -> None:
    r = _res(["city", "sales", "orders"],
             [{"city": "北京", "sales": 100, "orders": 5},
              {"city": "上海", "sales": 200, "orders": 8}])
    payload = build_chart_payload(r, "bar")
    assert [s["name"] for s in payload["series"]] == ["sales", "orders"]


@pytest.mark.parametrize("chart_type", ["line", "bar"])
def test_payload_none_when_no_numeric(chart_type) -> None:
    r = _res(["city"], [{"city": "北京"}, {"city": "上海"}])
    assert build_chart_payload(r, chart_type) is None
