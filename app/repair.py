"""模块 4：错误分类自恢复（repair_sql）。

SQL 报错后按错误类型定向重写，不是简单重试：
- 语法错误   -> 根据报错信息重写
- 表不存在   -> 模糊匹配真实表名（包含 + 编辑距离）
- 字段不存在 -> 候选字段召回 + 同义词映射（语义层 YAML）
- 歧义列     -> 提示加表别名
- 超时       -> 简化查询 / 加强限制
重写时拼入：原问题 + 错误类型 + 相关 DDL + 上次 SQL。最多 N 次。
"""
import re

from app import schema_retriever
from app.config import settings
from app.llm import chat

REPAIR_PROMPT_TEMPLATE = """你是一名 MySQL 专家，上一条 SQL 执行报错，请修复它。

【原问题】{question}
【错误类型】{error_type}
【错误详情】{error_detail}
【相关表结构】{schema_context}
【上次 SQL】{last_sql}
{fuzzy_hint}

要求：
1. 只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块。
2. 字段名/表名必须与提供的表结构完全一致。
3. 保持原查询意图不变。
"""


def _build_fuzzy_hint(error_type: str, detail: str) -> str:
    """根据错误类型生成模糊匹配候选，帮助 LLM 定向修复。"""
    if error_type == "TABLE_NOT_FOUND":
        # 从报错信息里提取疑似表名
        m = re.search(r"Table '.*?\.(\w+)' doesn't exist", detail)
        if m:
            candidates = schema_retriever.fuzzy_match_table(m.group(1))
            if candidates:
                return f"【候选真实表名】{candidates}，请用这些名字替换"
    if error_type == "COLUMN_NOT_FOUND":
        m = re.search(r"Unknown column '(\w+)'", detail)
        if m:
            bad_col = m.group(1)
            schema = schema_retriever.get_all_schema()
            # 在所有表里找候选列 + 同义词
            cands: list[str] = []
            for table, cols in schema.items():
                for c in cols:
                    if bad_col.lower() in c["name"].lower() or c["name"].lower() in bad_col.lower():
                        cands.append(f"{table}.{c['name']}")
            metrics = schema_retriever.load_metrics()
            synonyms = metrics.get("column_synonyms", {})
            for alias, real in synonyms.items():
                if alias.lower() in (bad_col.lower(),) or bad_col.lower() in alias.lower():
                    cands.append(str(real))
            if cands:
                return f"【候选真实字段】{list(dict.fromkeys(cands))[:10]}，请用这些替换不存在的列"
    if error_type == "AMBIGUOUS_COLUMN":
        return "【修复提示】报错列在多个表中都存在，请为相关表加别名并写成 表别名.列名 的形式"
    if error_type == "TIMEOUT":
        return "【修复提示】查询超时，请简化查询（减少 JOIN、缩小时间范围、避免大范围扫描）"
    if error_type == "BLOCKED_BY_VALIDATOR":
        return "【修复提示】SQL 未通过安全校验（可能语法错误或包含危险操作），请检查语法并只输出单条合法 SELECT"
    return ""


def repair_sql(
    question: str,
    error_type: str,
    error_detail: str,
    schema_context: str,
    last_sql: str,
) -> str:
    """按错误类型定向修复 SQL，返回新 SQL（失败返回空串）。"""
    fuzzy_hint = _build_fuzzy_hint(error_type, error_detail)
    prompt = REPAIR_PROMPT_TEMPLATE.format(
        question=question,
        error_type=error_type,
        error_detail=error_detail[:500],
        schema_context=schema_context,
        last_sql=last_sql,
        fuzzy_hint=fuzzy_hint,
    )
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.1,
                reasoning_effort="low")
    new_sql = (resp.choices[0].message.content or "").strip()
    # 清洗：去掉 Markdown 代码块
    if new_sql.startswith("```"):
        lines = new_sql.splitlines()
        new_sql = "\n".join(lines[1:])
        if new_sql.endswith("```"):
            new_sql = new_sql[:-3]
    return new_sql.strip()


def auto_repair_loop(
    question: str,
    sql: str,
    schema_context: str,
    max_attempts: int | None = None,
) -> tuple[str | None, list[dict]]:
    """执行「执行 -> 失败 -> 定向修复 -> 再执行」循环。

    返回 (最终可执行 SQL 或 None, 修复过程记录)。
    """
    from app import sql_tools

    attempts = max_attempts or settings.max_repair_attempts
    history: list[dict] = []
    current_sql = sql
    for i in range(attempts + 1):  # 首次执行 + attempts 次修复
        result = sql_tools.execute_sql(current_sql)
        if result["ok"]:
            return current_sql, history
        history.append(
            {
                "attempt": i,
                "error_type": result["error_type"],
                "error": (result["error"] or "")[:300],
                "sql": current_sql,
            }
        )
        if i >= attempts:
            return None, history
        current_sql = repair_sql(
            question,
            result["error_type"],
            result["error"] or "",
            schema_context,
            current_sql,
        )
        if not current_sql:
            return None, history
    return None, history
