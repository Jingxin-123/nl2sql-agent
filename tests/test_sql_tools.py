"""sqlglot AST 安全校验与 MySQL 错误分类的单元测试。

只测纯函数，不连数据库：
- validate_sql(sql) -> {"valid": bool, "reason": str, "sql": str}
- classify_error(exc) -> (错误类型, 错误详情)

运行：python -m pytest tests/test_sql_tools.py -v
"""
import pymysql
import pytest

from app.config import settings
from app.sql_tools import (
    AMBIGUOUS_COLUMN,
    COLUMN_NOT_FOUND,
    PERMISSION_DENIED,
    SYNTAX_ERROR,
    TABLE_NOT_FOUND,
    TIMEOUT,
    UNKNOWN_ERROR,
    classify_error,
    validate_sql,
)


# ============================================================
# 1. 合法 SELECT 应当放行
# ============================================================

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) AS cnt FROM `user`",
        "SELECT * FROM orders WHERE status = 'paid'",
        "SELECT u.city, SUM(o.amount) AS sales FROM orders o "
        "JOIN `user` u ON o.user_id = u.id GROUP BY u.city",
        "SELECT * FROM (SELECT user_id FROM orders GROUP BY user_id HAVING COUNT(*) >= 2) t",
        "SELECT DATE_FORMAT(order_time, '%Y-%m') AS month, SUM(amount) FROM orders GROUP BY month",
    ],
)
def test_valid_select_passes(sql: str) -> None:
    result = validate_sql(sql)
    assert result["valid"] is True, f"合法 SQL 被误拦: {result['reason']}"
    assert result["reason"] == "ok"


# ============================================================
# 2. 写操作与多语句必须拦截（AST 白名单）
# ============================================================

@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE orders",
        "DELETE FROM orders",
        "UPDATE orders SET amount = 0",
        "INSERT INTO orders (amount) VALUES (1)",
        "ALTER TABLE orders ADD COLUMN x INT",
        "TRUNCATE TABLE orders",
        "CREATE TABLE evil (id INT)",
    ],
)
def test_write_statements_blocked(sql: str) -> None:
    result = validate_sql(sql)
    assert result["valid"] is False, f"写语句未被拦截: {sql}"
    assert "只允许 SELECT" in result["reason"] or "解析失败" in result["reason"]


def test_multi_statement_blocked() -> None:
    """分号拼接多语句：sqlglot 会解析出多个表达式，应被拒。"""
    result = validate_sql("SELECT 1; DROP TABLE orders")
    assert result["valid"] is False
    assert "多语句" in result["reason"]


def test_comment_injection_blocked() -> None:
    """注释包裹的写操作不应被当成单条 SELECT 放行。"""
    result = validate_sql("SELECT 1 /* x */; DELETE FROM orders")
    assert result["valid"] is False


# ============================================================
# 3. 危险函数必须拦截
# ============================================================

@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SLEEP(5)",
        "SELECT BENCHMARK(10000000, MD5('a'))",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT GET_LOCK('x', 10)",
        "SELECT RAND()",
    ],
)
def test_dangerous_functions_blocked(sql: str) -> None:
    result = validate_sql(sql)
    assert result["valid"] is False, f"危险函数未被拦截: {sql}"
    assert "禁止" in result["reason"]


def test_into_outfile_blocked() -> None:
    """INTO OUTFILE 导出：sqlglot 在 mysql 方言下直接解析失败，同样应判为不合法。"""
    result = validate_sql("SELECT * FROM orders INTO OUTFILE '/tmp/a.txt'")
    assert result["valid"] is False
    assert result["reason"]


# ============================================================
# 4. 自动补 LIMIT
# ============================================================

def test_auto_limit_added_when_missing() -> None:
    result = validate_sql("SELECT * FROM orders")
    assert result["valid"] is True
    assert f"LIMIT {settings.max_result_rows}" in result["sql"].upper().replace("\n", " ")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders",
        "SELECT MAX(amount) FROM orders",
        "SELECT country, COUNT(*) FROM orders GROUP BY country",
    ],
)
def test_aggregate_not_auto_limited(sql: str) -> None:
    """聚合/分组查询不自动补 LIMIT：单值聚合本就一行，GROUP BY 补了会截断分组。"""
    result = validate_sql(sql)
    assert result["valid"] is True
    assert "LIMIT" not in result["sql"].upper()


def test_existing_limit_preserved() -> None:
    """已显式写了 LIMIT 时不覆盖（行数上限另有 fetchmany 兜底）。"""
    result = validate_sql("SELECT * FROM orders LIMIT 10")
    assert result["valid"] is True
    assert "LIMIT 10" in result["sql"].upper()


def test_validation_is_idempotent() -> None:
    """补完 LIMIT 的 SQL 再校验一次，不应重复叠加 LIMIT。"""
    once = validate_sql("SELECT * FROM orders")["sql"]
    twice = validate_sql(once)["sql"]
    assert once.count("LIMIT") == twice.count("LIMIT") == 1


# ============================================================
# 5. 错误分类（用构造的 pymysql 异常，不连库）
# ============================================================

@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (pymysql.err.ProgrammingError(1064, "You have an error in your SQL syntax"), SYNTAX_ERROR),
        (pymysql.err.ProgrammingError(1146, "Table 'db.foo' doesn't exist"), TABLE_NOT_FOUND),
        (pymysql.err.OperationalError(1054, "Unknown column 'x' in 'field list'"), COLUMN_NOT_FOUND),
        (pymysql.err.OperationalError(1052, "Column 'id' in field list is ambiguous"), AMBIGUOUS_COLUMN),
        (pymysql.err.OperationalError(1045, "Access denied for user"), PERMISSION_DENIED),
        (pymysql.err.OperationalError(1142, "SELECT command denied"), PERMISSION_DENIED),
        (pymysql.err.OperationalError(2013, "Lost connection (read timed out)"), TIMEOUT),
        (pymysql.err.OperationalError(9999, "something unexpected"), UNKNOWN_ERROR),
    ],
)
def test_classify_error(exc: Exception, expected: str) -> None:
    err_type, detail = classify_error(exc)
    assert err_type == expected
    assert detail  # 详情不能为空，repair 依赖它


def test_classify_non_mysql_exception() -> None:
    err_type, _ = classify_error(ValueError("boom"))
    assert err_type == UNKNOWN_ERROR
