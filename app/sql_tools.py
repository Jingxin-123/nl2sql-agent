"""模块 3：安全执行（sqlglot AST 白名单）+ 模块 4 配套的错误分类。

安全策略（多层防御，面试可讲）：
1. AST 白名单：只允许 SELECT，拒绝一切写语句
2. 危险函数/子句黑名单：SLEEP、BENCHMARK、INTO OUTFILE 等
3. 禁止多语句拼接
4. 自动补 LIMIT 上限，防全表大结果
5. 只读账号兜底（db.py），即使校验被绕过也无法写库
6. 执行超时保护
"""
import datetime
import time
from decimal import Decimal
from typing import Any

import pymysql
import sqlglot
from sqlglot import exp

from app.config import settings
from app.db import get_readonly_conn

# 危险函数（大小写不敏感）
DANGEROUS_FUNCS = {
    "SLEEP", "BENCHMARK", "LOAD_FILE", "GET_LOCK", "RELEASE_LOCK",
    "IS_FREE_LOCK", "IS_USED_LOCK", "MASTER_POS_WAIT", "GTID_SUBTRACT",
    "UUID", "UUID_SHORT", "RAND",  # 非确定结果，会影响查询一致性
}

# 错误类型常量
SYNTAX_ERROR = "SYNTAX_ERROR"
TABLE_NOT_FOUND = "TABLE_NOT_FOUND"
COLUMN_NOT_FOUND = "COLUMN_NOT_FOUND"
AMBIGUOUS_COLUMN = "AMBIGUOUS_COLUMN"
PERMISSION_DENIED = "PERMISSION_DENIED"
TIMEOUT = "TIMEOUT"
UNKNOWN_ERROR = "UNKNOWN_ERROR"


# ---------- AST 校验 ----------

def _is_aggregate(expr: exp.Select) -> bool:
    """判断 SELECT 是否是聚合/分组查询（含 GROUP BY 或聚合函数）。

    这类查询不自动补 LIMIT：
    - 单值聚合（COUNT/SUM/AVG/MIN/MAX 无 GROUP BY）本就只返回一行，补了无意义；
    - GROUP BY 补 LIMIT 会把分组结果静默截断（如 GROUP BY user_id 有 5852 个分组，
      补 LIMIT 1000 会丢掉 4852 个），截断不该由安全层默默决定。
    分组结果过多时由执行层 fetchmany(max_result_rows) 兜底。
    """
    if expr.args.get("group") is not None:
        return True
    for node in expr.walk():
        if isinstance(node, exp.AggFunc):
            return True
    return False


def validate_sql(sql: str) -> dict:
    """sqlglot AST 白名单校验。返回 {valid, reason, sql}（sql 为自动补 LIMIT 后的版本）。"""
    try:
        expressions = sqlglot.parse(sql, read="mysql")
    except Exception as e:  # 解析失败
        return {"valid": False, "reason": f"SQL 解析失败: {e}", "sql": sql}

    if len(expressions) != 1:
        return {"valid": False, "reason": "禁止多语句，只允许单条 SELECT", "sql": sql}

    expr = expressions[0]
    if not isinstance(expr, exp.Select):
        # 注意：Insert/Update/Delete 等节点没有 sql_name()，用 key 属性
        return {"valid": False, "reason": f"只允许 SELECT 语句，收到: {expr.key}", "sql": sql}

    # 遍历 AST 检查危险节点
    for node in expr.walk():
        # INTO OUTFILE / DUMPFILE
        if isinstance(node, exp.Into):
            return {"valid": False, "reason": "禁止 INTO OUTFILE / DUMPFILE 导出", "sql": sql}
        # 危险函数调用
        if isinstance(node, exp.Func):
            name = node.sql_name().upper()
            if name in DANGEROUS_FUNCS:
                return {"valid": False, "reason": f"禁止危险函数: {name}", "sql": sql}
            # sqlglot 把未内置函数（SLEEP/BENCHMARK/LOAD_FILE 等）解析为 Anonymous 节点，
            # sql_name() 恒为 "ANONYMOUS"，必须从 this.name 取真实函数名
            if isinstance(node, exp.Anonymous):
                anon = (
                    node.this.name.upper()
                    if hasattr(node.this, "name")
                    else str(node.this).upper()
                )
                if anon in DANGEROUS_FUNCS:
                    return {"valid": False, "reason": f"禁止危险函数: {anon}", "sql": sql}
        # 禁止注释内注入的多语句（sqlglot 对注释内分号会在 parse 阶段拆成多语句，已被上面拦截）
        # 窗口函数/子查询等属于正常 SELECT 能力，放行

    # 自动补 LIMIT（无 LIMIT 的明细查询加上限；聚合/分组查询不加，见 _is_aggregate）
    if not _is_aggregate(expr) and expr.args.get("limit") is None:
        expr = expr.limit(settings.max_result_rows)

    return {"valid": True, "reason": "ok", "sql": expr.sql(dialect="mysql")}


# ---------- 错误分类 ----------

def classify_error(e: Exception) -> tuple[str, str]:
    """把数据库异常归类为可恢复错误类型。返回 (类型, 详情)。"""
    msg = str(e)
    code = None
    if isinstance(e, pymysql.MySQLError) and e.args:
        code = e.args[0]

    if isinstance(e, pymysql.err.OperationalError) and "timed out" in msg.lower():
        return TIMEOUT, msg

    if code == 1064:
        return SYNTAX_ERROR, msg
    if code == 1146:
        return TABLE_NOT_FOUND, msg
    if code == 1054:
        return COLUMN_NOT_FOUND, msg
    if code == 1052:
        return AMBIGUOUS_COLUMN, msg
    if code in (1044, 1045, 1142, 1143):
        return PERMISSION_DENIED, msg
    if code == 1062:
        return "DUPLICATE_KEY", msg
    if code == 1264 or code == 1690:
        return "OUT_OF_RANGE", msg
    return UNKNOWN_ERROR, msg


# ---------- 执行 ----------

def execute_sql(sql: str) -> dict:
    """校验 + 只读执行。返回 {ok, error_type, error, columns, rows, row_count, latency_ms}。"""
    # 双保险：执行前再做一次 AST 校验
    check = validate_sql(sql)
    if not check["valid"]:
        return {"ok": False, "error_type": "BLOCKED_BY_VALIDATOR",
                "error": check["reason"], "rows": None, "row_count": 0, "latency_ms": 0,
                "sql": check["sql"]}

    conn = get_readonly_conn()
    start = time.time()
    try:
        with conn.cursor() as cur:
            cur.execute(check["sql"])
            rows = cur.fetchmany(settings.max_result_rows)
    except Exception as e:
        err_type, detail = classify_error(e)
        return {"ok": False, "error_type": err_type, "error": detail,
                "rows": None, "row_count": 0,
                "latency_ms": int((time.time() - start) * 1000), "sql": check["sql"]}
    finally:
        conn.close()

    columns = list(rows[0].keys()) if rows else []
    return {
        "ok": True,
        "error_type": None,
        "error": None,
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "latency_ms": int((time.time() - start) * 1000),
        "sql": check["sql"],
    }


def summarize_result(result: dict, max_preview: int = 10) -> str:
    """把执行结果转成适合喂回 LLM 的文本摘要（限制预览行数）。"""
    if not result["ok"]:
        return f"[执行失败] {result['error_type']}: {result['error']}"
    rows = result["rows"] or []
    if not rows:
        return "[执行成功] 结果为空（0 行）"
    preview = rows[:max_preview]
    header = " | ".join(str(k) for k in result["columns"])
    body = [" | ".join(str(r.get(c, "")) for c in result["columns"]) for r in preview]
    total = result["row_count"]
    tail = f"……共 {total} 行，仅展示前 {len(preview)} 行" if total > len(preview) else ""
    return f"[执行成功] {total} 行\n列: {header}\n" + "\n".join(body) + (tail or "")


# ---------- 结果序列化（返回给前端 / 写入缓存） ----------

def _jsonable(value: Any) -> Any:
    """把 MySQL 返回的特殊类型转成可 JSON 序列化的值。"""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime.datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S") if value.time() else value.strftime("%Y-%m-%d")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def to_transport(result: dict | None, max_rows: int = 500) -> dict | None:
    """执行结果 -> 前端可用的结构（类型归一化 + 行数裁剪）。

    必须做类型归一化：DECIMAL 是 Decimal、DATETIME 是 datetime，
    既不能被 FastAPI 正确序列化，也无法写进 Redis（json.dumps 会抛异常）。
    """
    if not result or not result.get("ok"):
        return None
    columns: list[str] = result.get("columns") or []
    rows = (result.get("rows") or [])[:max_rows]
    total = result.get("row_count", len(rows))
    return {
        "columns": columns,
        "rows": [{c: _jsonable(r.get(c)) for c in columns} for r in rows],
        "row_count": total,
        "returned_rows": len(rows),
        "truncated": total > len(rows),
        "latency_ms": result.get("latency_ms", 0),
        "sql": result.get("sql"),
    }
