"""失败分类（S3）单测：错误类型 -> 处置动作的映射。

这一层是纯字符串映射，没有模型参与，所以可以逐条锁死：
哪个失败该改 SQL、哪个该回检索层、哪个必须直接止损。
分错方向的代价不对称——把执行类误判成信息类只是多花一次重规划，
反过来则是白修两轮 SQL 还是错的。

运行：python -m pytest tests/test_failure.py -v
"""
import pytest

from app import failure



# ---------- 执行错误类型 ----------

def test_table_not_found_goes_to_replan() -> None:
    f = failure.from_error("TABLE_NOT_FOUND", "Table 'db.orderz' doesn't exist")
    assert f.family == failure.INFORMATION
    assert f.action == failure.REPLAN
    assert f.code == "TABLE_NOT_FOUND"


def test_column_not_found_goes_to_replan() -> None:
    """列不存在可能是「表选错了」，补检索比猜列名靠谱。"""
    f = failure.from_error("COLUMN_NOT_FOUND", "Unknown column 'amount'")
    assert f.action == failure.REPLAN


def test_syntax_and_timeout_stay_with_repair() -> None:
    for code in ("SYNTAX_ERROR", "TIMEOUT", "BLOCKED_BY_VALIDATOR", "AMBIGUOUS_COLUMN"):
        f = failure.from_error(code, "boom")
        assert f.family == failure.EXECUTION, code
        assert f.action == failure.REPAIR, code


def test_permission_denied_is_terminal() -> None:
    """权限问题改 SQL 和补检索都无解，必须止损，否则白烧两轮 repair。"""
    f = failure.from_error("PERMISSION_DENIED", "SELECT command denied")
    assert f.family == failure.NONE
    assert f.action == failure.STOP


def test_unknown_error_defaults_to_repair() -> None:
    """未知类型归执行类：repair 比重规划便宜，先试便宜的。"""
    f = failure.from_error(None, "")
    assert f.code == "UNKNOWN_ERROR"
    assert f.action == failure.REPAIR


def test_lowercase_error_type_is_normalized() -> None:
    f = failure.from_error(" table_not_found ")
    assert f.action == failure.REPLAN


def test_detail_is_truncated() -> None:
    f = failure.from_error("SYNTAX_ERROR", "x" * 5000)
    assert len(f.detail) == 500


# ---------- 结果自检 code ----------

def test_critique_empty_result_goes_to_replan() -> None:
    f = failure.from_critique([{"code": "EMPTY_RESULT", "message": "结果为空",
                                "severity": "error"}])
    assert f.action == failure.REPLAN
    assert "结果为空" in f.detail


def test_critique_prefers_information_over_execution() -> None:
    """同时命中「空结果」和「缺 Top-N」时先补信息：先改写法，结果还是空。"""
    f = failure.from_critique([
        {"code": "MISSING_TOP_N", "message": "缺 LIMIT", "severity": "error"},
        {"code": "EMPTY_RESULT", "message": "结果为空", "severity": "error"},
    ])
    assert f.code == "EMPTY_RESULT"
    assert f.action == failure.REPLAN


def test_critique_execution_only() -> None:
    f = failure.from_critique([{"code": "MISSING_GROUP_BY", "message": "缺分组"}])
    assert f.action == failure.REPAIR


def test_critique_unknown_code_defaults_to_repair() -> None:
    f = failure.from_critique([{"code": "SOMETHING_NEW", "message": "?"}])
    assert f.family == failure.EXECUTION
    assert f.action == failure.REPAIR


def test_critique_empty_findings_returns_none() -> None:
    assert failure.from_critique([]) is None


# ---------- 给模型的指令 ----------

def test_hint_for_repair_names_the_tool() -> None:
    text = failure.hint(failure.from_error("SYNTAX_ERROR"))
    assert "[失败分类] execution / SYNTAX_ERROR" in text
    assert "repair_sql" in text


def test_hint_for_replan_says_do_not_guess_columns() -> None:
    text = failure.hint(failure.from_error("TABLE_NOT_FOUND"))
    assert "不要硬改" in text
    # 服务端已补检索时指令必须变成「据此重写」，否则模型会把刚拿到的结构再查一遍
    supplemented = failure.hint(failure.from_error("TABLE_NOT_FOUND"), supplemented=True)
    assert "已自动补充检索" in supplemented
    assert "不要硬改" not in supplemented


def test_hint_for_stop_tells_model_to_explain() -> None:
    text = failure.hint(failure.from_error("PERMISSION_DENIED"))
    assert "不要再重试" in text


def test_as_dict_is_trace_friendly() -> None:
    d = failure.from_error("TIMEOUT").as_dict()
    assert set(d) == {"family", "action", "code", "reason"}
    assert d["code"] == "TIMEOUT"
