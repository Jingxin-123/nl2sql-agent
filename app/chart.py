"""图表类型判定：把查询结果映射成最合适的可视化形式。

只做判定，不做渲染（渲染在前端 ECharts 完成），这样后端保持轻量、
前端可以自由换图表库。

规则（由粗到细）：
1. 空结果 / 无列            -> None（不画图）
2. 单行单列且为数字          -> number（大数字卡片）
3. 首列像时间（年/月/日/date 等）+ 存在数字列 -> line
4. 首列是文本维度 + 存在数字列 -> bar
5. 其余                     -> table（表格）
"""
from typing import Any, Optional

# 首列名包含这些词就认为是时间维度
TIME_HINTS = (
    "月", "年", "日", "周", "季", "时", "date", "month", "year", "day",
    "week", "quarter", "hour", "time", "period",
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def numeric_columns(result: dict) -> list[str]:
    """返回所有「每行都是数字」的列名（兼容 None 行）。"""
    columns = result.get("columns") or []
    rows = result.get("rows") or []
    if not rows:
        return []
    out = []
    for col in columns:
        values = [r.get(col) for r in rows]
        values = [v for v in values if v is not None]
        if values and all(_is_number(v) for v in values):
            out.append(col)
    return out


def _looks_like_time(column_name: str, column_values: list[Any]) -> bool:
    """列名命中时间关键词，或取值形如 2024-05 / 2024-05-01 也算时间轴。"""
    lowered = (column_name or "").lower()
    if any(h in lowered for h in TIME_HINTS):
        return True
    sample = next((v for v in column_values if v is not None), None)
    if isinstance(sample, str) and len(sample) >= 4:
        import re

        return bool(re.match(r"^\d{4}[-/年]?\d{0,2}", sample))
    return False


def choose_chart_type(result: Optional[dict]) -> Optional[str]:
    """返回 "number" / "line" / "bar" / "table" / None。"""
    if not result:
        return None
    columns = result.get("columns") or []
    rows = result.get("rows") or []
    if not columns or not rows:
        return None

    nums = numeric_columns(result)

    # 单行单列的数字：直接做成数字卡片
    if len(rows) == 1 and len(columns) == 1 and nums:
        return "number"

    if not nums:
        return "table"

    # 只有一个数字列、多行：没有维度列，按行序画柱状图（比单列数字表更直观）
    if len(columns) == 1:
        return "bar"

    first = columns[0]
    first_values = [r.get(first) for r in rows]

    # 首列是时间、且有数字列可作为纵轴
    if _looks_like_time(first, first_values) and len(rows) > 1:
        return "line"

    # 首列是维度（文本）且有数字列
    if not all(_is_number(v) for v in first_values if v is not None):
        return "bar"

    return "table"


def build_chart_payload(result: Optional[dict], chart_type: Optional[str]) -> Optional[dict]:
    """把结果裁剪成前端直接可用的图表数据（维度 + 指标序列）。

    - line / bar：x 轴取首列，y 轴取所有数字列
    - number：直接给单值
    - table 或无图：返回 None，前端走表格
    """
    if not result or not chart_type or chart_type == "table":
        return None
    columns = result.get("columns") or []
    rows = result.get("rows") or []
    if not rows:
        return None

    if chart_type == "number":
        return {"value": rows[0].get(columns[0]), "label": columns[0]}

    nums = numeric_columns(result)
    if not nums:
        return None

    # 单列数字：没有维度列可用，x 轴退化为行序号
    if len(columns) == 1:
        return {
            "x": [str(i + 1) for i in range(len(rows))],
            "x_name": "序号",
            "series": [{"name": nums[0], "data": [r.get(nums[0]) for r in rows]}],
        }

    x_col = columns[0]
    return {
        "x": [str(r.get(x_col)) for r in rows],
        "x_name": x_col,
        "series": [
            {"name": col, "data": [r.get(col) for r in rows]}
            for col in nums
        ],
    }
