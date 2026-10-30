"""模块 2：Function Calling Agent Loop。

LLM 不直接写 SQL，而是通过 5 个工具完成任务：
  search_schema -> generate_sql -> validate_sql -> execute_sql -> repair_sql
记录每步工具名、耗时、Token；设置最大步数防死循环。

工具内部实现：
- search_schema / validate_sql / execute_sql / repair_sql 在本地真实执行
- generate_sql 是「LLM 生成 SQL」的封装（作为工具让主模型调用，输出 SQL 字符串）
"""
import json
import time
from typing import Any

from app import repair as repair_mod
from app import schema_retriever, sql_tools
from app.config import settings
from app.llm import chat, count_tokens

SYSTEM_PROMPT = """你是一个「数据分析助手」，帮助业务人员用自然语言查询 MySQL 数据库。

工作流程（按顺序调用工具）：
1. 调用 search_schema 检索与问题相关的表结构、指标口径和历史 SQL 示例
2. 调用 generate_sql 基于检索到的上下文生成 SQL
3. 调用 validate_sql 校验 SQL（只允许 SELECT，自动补 LIMIT）
4. 调用 execute_sql 执行（返回结果或错误信息）
5. 若执行失败，调用 repair_sql 修复（最多修复 2 次），修复后重新 validate + execute
6. 拿到结果后，用自然语言给业务人员总结结论

硬性要求：
- 绝不生成 INSERT/UPDATE/DELETE/DROP 等写语句，只能 SELECT
- 字段名、表名必须与 search_schema 返回的结构一致，禁止臆造
- 涉及指标（销售额、复购率、上月等）必须遵守指标口径定义
- Top-N 类问题（"最多/最高/前 5 个"）必须写 ORDER BY + LIMIT N，不要用 LIMIT 1000 代替
- 最终回答：先用一句话给出结论，再附上"执行的 SQL"（如结果为空说明原因）
"""

# ---------- 5 个工具的 Function 定义（OpenAI tools 格式） ----------

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "search_schema",
            "description": "检索与用户问题相关的数据库表结构（DDL）、指标口径、表关系和历史 SQL 示例",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "用户的问题原文"}
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_sql",
            "description": "基于用户问题和检索到的表结构上下文，生成一条 SELECT SQL",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "用户的问题原文"},
                    "schema_context": {
                        "type": "string",
                        "description": "search_schema 返回的表结构、指标口径等上下文",
                    },
                },
                "required": ["question", "schema_context"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "validate_sql",
            "description": "用 sqlglot AST 白名单校验 SQL（只允许 SELECT、自动补 LIMIT），返回校验结果",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string", "description": "待校验的 SQL"}},
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "安全执行 SELECT（只读账号、超时保护），返回查询结果或错误信息",
            "parameters": {
                "type": "object",
                "properties": {"sql": {"type": "string", "description": "要执行的 SQL"}},
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repair_sql",
            "description": "SQL 执行报错后按错误类型定向修复，返回修复后的新 SQL",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "用户的问题原文"},
                    "error_type": {"type": "string", "description": "错误类型"},
                    "error_detail": {"type": "string", "description": "错误详情"},
                    "schema_context": {
                        "type": "string",
                        "description": "相关的表结构上下文",
                    },
                    "last_sql": {"type": "string", "description": "上次执行失败的 SQL"},
                },
                "required": ["question", "error_type", "error_detail", "schema_context", "last_sql"],
            },
        },
    },
]

# 工具名 -> 本地实现（execute_sql 单独处理：需要保留原始结果给前端画图）
TOOL_IMPL = {
    "search_schema": lambda args: schema_retriever.search_schema(args["question"]),
    "validate_sql": lambda args: str(sql_tools.validate_sql(args["sql"])),
    "repair_sql": lambda args: repair_mod.repair_sql(
        args["question"],
        args["error_type"],
        args["error_detail"],
        args["schema_context"],
        args["last_sql"],
    ),
}


def _call_generate_sql(question: str, schema_context: str) -> str:
    """generate_sql 工具实现：调 LLM 生成 SQL 字符串。"""
    prompt = f"""你是 MySQL 专家。根据用户问题和表结构生成一条 SELECT SQL。

【用户问题】{question}
【表结构上下文】{schema_context}

要求：
1. 只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块
2. 字段名、表名必须与表结构完全一致
3. 遵守指标口径定义
4. LIMIT 只用于表达业务语义上的 Top-N（"最多/最高/前 5 个"→ ORDER BY ... LIMIT 5，
   "是谁/是哪个"→ LIMIT 1）。不要写 LIMIT 1000 之类的安全上限——
   校验层会自动给无 LIMIT 的查询补上限，你写上限只会丢掉语义上的 Top-N
"""
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.1)
    sql = (resp.choices[0].message.content or "").strip()
    if sql.startswith("```"):
        lines = sql.splitlines()
        sql = "\n".join(lines[1:])
        if sql.endswith("```"):
            sql = sql[:-3]
    return sql.strip()


def _dispatch(name: str, arguments: dict) -> tuple[str, float, dict | None]:
    """执行一个工具调用，返回 (结果文本, 耗时ms, 原始执行结果)。

    原始执行结果只在 execute_sql 成功时非空，用于把结构化数据回传给前端
    （图表/表格渲染需要 rows，而不是 200 字的文本预览）。

    LLM 可能漏传参数，这里兜底：异常作为工具结果返回，让 LLM 自行修正，
    而不是让整个 Agent 流程崩溃。
    """
    start = time.time()
    raw: dict | None = None
    try:
        if name == "generate_sql":
            out = _call_generate_sql(arguments["question"], arguments["schema_context"])
        elif name == "execute_sql":
            raw = sql_tools.execute_sql(arguments["sql"])
            out = sql_tools.summarize_result(raw)
        else:
            out = TOOL_IMPL[name](arguments)
    except KeyError as e:
        out = f"[工具参数缺失] {name} 缺少参数: {e}，请补全参数后重试"
    except Exception as e:
        out = f"[工具执行异常] {name}: {e}"
    return str(out), (time.time() - start) * 1000, raw


def run(question: str, debug: bool = False,
        history: list[dict] | None = None) -> dict:
    """Agent 主循环。返回完整执行记录。

    history: 多轮对话历史（[{"role": "user"/"assistant", "content": ...}]），
    会被插到 system 之后、当前问题之前，让 Agent 理解追问语境。
    """
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    if history:
        # 只取最近若干轮，避免历史过长挤占上下文与 token 预算
        messages.extend(history[-4:])
    messages.append({"role": "user", "content": question})
    steps: list[dict] = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    start = time.time()
    # 编排层硬限制：repair_sql 最多执行 max_repair_attempts 次（默认 2），
    # 达到上限后拒绝继续修复，避免无限重写死循环
    repair_count = 0
    # 最后一次成功执行的结构化结果（给前端渲染表格/图表用）
    last_result: dict | None = None

    for _ in range(settings.max_agent_steps):
        resp = chat(messages=messages, tools=TOOLS)
        usage = count_tokens(resp)
        for k in usage_total:
            usage_total[k] += usage[k]

        message = resp.choices[0].message
        if message.tool_calls:
            for call in message.tool_calls:
                fn = call.function
                name = fn.name
                try:
                    arguments = json.loads(fn.arguments or "{}")
                except json.JSONDecodeError:
                    arguments = {}

                if name == "repair_sql" and repair_count >= settings.max_repair_attempts:
                    # 达到修复上限：不执行工具，直接引导 LLM 停止并给出结论
                    out = (
                        f"[已达到最大修复次数 {settings.max_repair_attempts} 次，"
                        "禁止继续调用 repair_sql。若仍无可用结果，请基于已有信息"
                        "直接向用户说明失败原因，或建议换一种问法]"
                    )
                    latency = 0.0
                else:
                    out, latency, raw = _dispatch(name, arguments)
                    if name == "repair_sql":
                        repair_count += 1
                    if raw and raw.get("ok"):
                        last_result = raw  # 保留最后一次成功执行的完整结果

                steps.append(
                    {
                        "tool": name,
                        "arguments": arguments,
                        "result_preview": out[:200],
                        "latency_ms": round(latency, 1),
                    }
                )
                messages.append(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": call.id, "type": "function",
                             "function": {"name": name, "arguments": fn.arguments or "{}"}}
                        ],
                    }
                )
                messages.append(
                    {"role": "tool", "tool_call_id": call.id, "content": out}
                )
            continue  # 工具调用后继续循环

        # 无工具调用 -> 最终自然语言回答
        answer = message.content or ""
        latency_ms = int((time.time() - start) * 1000)
        return {
            "question": question,
            "answer": answer,
            "steps": steps,
            "usage": usage_total,
            "latency_ms": latency_ms,
            "tool_names": [s["tool"] for s in steps],
            "result": sql_tools.to_transport(last_result),
        }

    latency_ms = int((time.time() - start) * 1000)
    return {
        "question": question,
        "answer": "达到最大步数仍未完成，请换个问法。",
        "steps": steps,
        "usage": usage_total,
        "latency_ms": latency_ms,
        "tool_names": [s["tool"] for s in steps],
        "truncated": True,
        "result": sql_tools.to_transport(last_result),
    }


# ---------- 消融实验用的无工具模式（评估脚本复用） ----------

BASELINE_PROMPT = """你是 MySQL 专家，根据问题生成 SELECT SQL。
只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块。

{context_or_schema}

【用户问题】{question}
"""


def baseline_generate_sql(question: str, schema_context: str = "") -> str:
    """消融 A/C 模式：无工具，直接让 LLM 生成 SQL（A 不带 schema，C 带 schema）。"""
    ctx = (
        f"【表结构】\n{schema_context}"
        if schema_context
        else "（无表结构信息，凭常识生成）"
    )
    prompt = BASELINE_PROMPT.format(context_or_schema=ctx, question=question)
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.1)
    sql = (resp.choices[0].message.content or "").strip()
    if sql.startswith("```"):
        lines = sql.splitlines()
        sql = "\n".join(lines[1:])
        if sql.endswith("```"):
            sql = sql[:-3]
    return sql.strip()
