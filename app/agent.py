"""模块 2：Function Calling Agent Loop。

LLM 通过 6 个原子工具完成任务：
  list_tables -> describe_table / get_metric / sample_column -> execute_sql -> repair_sql
记录每步工具名、耗时、Token；设置最大步数防死循环。

工具为什么是「原子」的：检索从一次 `search_schema(question)` 拆成了
「看目录 / 描述单表 / 取口径 / 采样取值」四步。工具的入参粒度就是模型能表达的
计划的上限——只能传一句问题，模型就没法表达「先看 refund 有没有 amount 列」
这种中间意图，只能被动接受一段拼好的上下文，漏了表也不知道漏了。

`generate_sql` 工具已移除：它内部又调一次 LLM，等于在主循环里嵌一层子调用，
而「写 SQL」本来就是主模型拿着结构信息该干的事。现在主模型直接把 SQL 交给
execute_sql，少一次嵌套调用、少一轮往返。单表快速路径仍用 `_call_generate_sql`
（那是代码写死的流水线，不属于工具循环）。

两条路径（按检索命中的表数分流）：
- 单表问题走 single-shot：检索 -> 生成 -> 执行 -> 总结，固定 2 次 LLM 调用。
  这类问题里「先调哪个工具」是固定动作，让模型每轮带一份工具定义去决定，
  等于付 3 轮往返买一个代码本来就写死的结果。
- 多表问题走 Agent 循环：JOIN 顺序、要不要补桥接表、结果可疑要不要复查，
  这些真的需要模型判断，交给编排层。
失败时单表路径会回退到 Agent 循环，不牺牲成功率。

execute_sql 内部先做 AST 白名单校验再执行（sql_tools.execute_sql 自带双保险），
所以不再单独暴露 validate_sql：那一步模型只是「看一眼校验结果」，
实际校验在执行时还会再跑一次，等于白付一整轮往返的 token。
"""
import json
import logging
import re
import time
from typing import Any

from app import failure as failure_mod
from app import planner as planner_mod
from app import repair as repair_mod
from app import result_check
from app import schema_retriever, schema_tools, semantics, sql_tools
from app.config import settings
from app.llm import (
    chat,
    count_tokens,
    count_tokens_responses,
    create_prefix_cache,
    extract_turn,
    responses_turn,
)

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是一个「数据分析助手」，帮助业务人员用自然语言查询 MySQL 数据库。

工作方式（按需调用工具，不要死守顺序）：
1. 先弄清楚有哪些表：调 list_tables 看目录；不确定表名时不要猜
2. 用 describe_table 拿到要用的表的完整结构（列名、类型、注释、枚举取值、JOIN 条件）
3. 问题涉及指标（销售额、复购率、客单价、上月等）时，先 get_metric 取口径，公式必须照抄
4. 需要确认某列的真实取值（枚举、时间格式、异常值）时用 sample_column
5. 自己写一条 SELECT，直接调 execute_sql 执行——不要只把 SQL 说出来
6. 执行报错：语法/类型/超时类改 SQL 重试（repair_sql 最多 2 次）；
   表或列不存在、口径不清楚，回到第 1~3 步补检索，而不是硬改。
   工具结果里出现 [失败分类] 时先按它的结论走；出现 [重规划补充检索] 说明
   缺的结构已经补好，直接据此重写 SQL
7. 拿到结果后用自然语言给业务人员总结结论
8. 同一条 SQL 绝不执行第二次；结果已经能回答问题就直接总结，
   不要为了「再确认一下」重跑一遍——每次执行都是一整轮往返

如果上下文里出现 [子查询 …]（计划阶段已经跑过的探路查询）：
- 把它们当作已知事实，不要重复查一遍
- 但**最终答案仍要你自己写一条完整 SQL 算出来**——用户要能复核那条 SQL
- 不要把这些数字硬编码进 SQL：时间边界之类的标量可以当字面量，
  总数/均值这类要用聚合函数重新算

如果上下文里出现【问题解析（服务端语义层产出）】：
- 那是服务端已经解析好的指标口径、维度、过滤条件与时间区间，直接按它写，
  不要再用自己的理解重新挑一遍指标
- 与 describe_table 的真实结构冲突时，以表结构为准，并在结论里说明为什么偏离
- 标了「待确认」的取值（例如 country ≈ 英国）不要直接写进 WHERE：
  先用 sample_column 看一眼真实取值，数据库里存的是英文国名
- 时间区间已经是具体日期，不要再套 NOW() / CURDATE()

写 SQL 的硬性要求：
- 绝不生成 INSERT/UPDATE/DELETE/DROP 等写语句，只能 SELECT
- 表名、列名必须与 describe_table 返回的结构完全一致，禁止臆造
- 涉及指标必须遵守 get_metric 返回的口径
- 需要多张表时，按 describe_table 给出的 JOIN 条件写，不要凭列名相似去猜
- Top-N 类问题（"最多/最高/前 5 个"）必须写 ORDER BY + LIMIT N，"是谁/是哪个"→ LIMIT 1；
  不要写 LIMIT 1000 之类的安全上限——校验层会自动给无 LIMIT 的查询补上限
- 最终回答：先用一句话给出结论，再附上"执行的 SQL"（如结果为空说明原因）
"""

# ---------- 6 个工具的 Function 定义（OpenAI tools 格式） ----------

TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_tables",
            "description": "列出数据库里的表目录（表名、表注释、行数、列名清单），"
                           "可按关键词过滤。不确定用哪张表时先调它。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "可选。按表名/表注释/列名过滤，如「订单」「退款」；不传则列全部",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_table",
            "description": "取某一张表的完整结构：DDL（列名/类型/注释/枚举取值）、"
                           "可连接的表与 JOIN 条件、基数说明",
            "parameters": {
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "表名，必须来自 list_tables"}
                },
                "required": ["table"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_metric",
            "description": "取业务指标的可执行口径（定义 + 公式 + 同义词 + 依赖表），"
                           "如销售额、复购率、客单价、上月",
            "parameters": {
                "type": "object",
                "properties": {
                    "word": {
                        "type": "string",
                        "description": "指标名或问题里的说法，如「销售额」「客单价」；不传则列全部指标",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sample_column",
            "description": "查看某一列的真实取值分布（不同取值个数 + 出现最多的值），"
                           "用于确认枚举取值、时间格式、异常值",
            "parameters": {
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "表名"},
                    "column": {"type": "string", "description": "列名"},
                    "limit": {"type": "integer", "description": "最多返回几个取值，默认 8，上限 20"},
                },
                "required": ["table", "column"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sql",
            "description": "校验并只读执行 SELECT（AST 白名单 + 自动 LIMIT），返回结果或错误",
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
            "description": "SQL 报错后按错误类型定向修复，返回修复后的新 SQL",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "用户的问题原文"},
                    "error_type": {"type": "string", "description": "错误类型"},
                    "error_detail": {"type": "string", "description": "错误详情"},
                    "last_sql": {"type": "string", "description": "上次执行失败的 SQL"},
                },
                "required": ["question", "error_type", "error_detail", "last_sql"],
            },
        },
    },
]

# 会产出「表结构类上下文」的工具：它们的结果累积起来，供 repair_sql 复用。
# 锚定表（_anchor_tables）由服务端注入，模型既看不到也传不了——它是
# 「上一轮用了哪些表」的运行时事实，不是模型该决定的事。
_SCHEMA_TOOLS = {"list_tables", "describe_table", "get_metric", "sample_column"}

TOOL_IMPL = {
    "list_tables": lambda args: schema_tools.list_tables(args.get("keyword", "")),
    "describe_table": lambda args: schema_tools.describe_table(args["table"]),
    "get_metric": lambda args: schema_tools.get_metric(args.get("word", "")),
    "sample_column": lambda args: schema_tools.sample_column(
        args["table"], args["column"], args.get("limit", schema_tools.DEFAULT_SAMPLE_ROWS)
    ),
    "repair_sql": lambda args: repair_mod.repair_sql(
        args["question"],
        args["error_type"],
        args["error_detail"],
        args["schema_context"],
        args["last_sql"],
    ),
}

# 累积上下文的上限：模型反复 describe 十几张表时，repair_sql 的入参会撑爆窗口。
# 超限只保留最近的（最近描述的表最可能是当前失败 SQL 涉及的）
MAX_SCHEMA_CONTEXT = 24000


def _prev_sql_block(prev_sql: str | None) -> str:
    """上一轮 SQL 的参考块（多轮增量改写用）。

    此前多轮只把历史结论文字塞进 messages，而生成环节是独立起一条 prompt，
    完全看不到那些 messages——模型每轮都从零重写，多轮的价值只剩「看懂指代」。
    现在这段既进 Agent 的 system 消息，也进单表快速路径的生成 prompt。
    """
    if not prev_sql or not prev_sql.strip():
        return ""
    sql_text = prev_sql.strip()
    # SQL 可能很长，但截断会切出语法错误，反而误导模型；只在超长时兜底
    if len(sql_text) > 2000:
        sql_text = sql_text[:2000] + "\n-- (已截断)"
    return f"""
【上一轮 SQL（参考）】
{sql_text}

【本轮与上一轮的关系】
- 若当前问题是在上一轮基础上的**追加或修改**（如「只看英国的」「按月看」「去掉退款」）：
  直接在上一轮 SQL 上做最小修改，保留它的表、JOIN 和已有过滤条件，只改动本轮要求的部分。
- 若当前问题是**另一个全新的查询**：忽略上一轮 SQL，按当前问题重新生成。
"""


def _call_generate_sql(question: str, schema_context: str,
                       prev_sql: str | None = None) -> str:
    """单表快速路径的 SQL 生成（不是工具，也不在工具列表里）。

    Agent 循环里由主模型直接写 SQL 交给 execute_sql；只有「已判定单表 +
    首轮 + 非 debug」的快速路径才走这条独立调用：那里的动作序列是代码写死的，
    再让主模型轮询一遍工具，等于用多轮往返换一个确定的顺序。

    prev_sql：上一轮执行过的 SQL。快速路径不接多轮（有 prev_sql 就直接走
    Agent 循环），保留该参数是为了单测替换签名稳定。
    """
    prev_block = _prev_sql_block(prev_sql)

    prompt = f"""你是 MySQL 专家。根据用户问题和表结构生成一条 SELECT SQL。

【用户问题】{question}
【表结构上下文】{schema_context}{prev_block}

要求：
1. 只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块
2. 字段名、表名必须与表结构完全一致
3. 遵守指标口径定义
4. LIMIT 只用于表达业务语义上的 Top-N（"最多/最高/前 5 个"→ ORDER BY ... LIMIT 5，
   "是谁/是哪个"→ LIMIT 1）。不要写 LIMIT 1000 之类的安全上限——
   校验层会自动给无 LIMIT 的查询补上限，你写上限只会丢掉语义上的 Top-N
"""
    # low：把问题+表结构拼成一条 SELECT 属于检索与拼装，不是推理任务。
    # 默认档在这里会白烧 3,000+ 输出 token（实测），且生成的 SQL 与 low 档一致
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.1,
                reasoning_effort="low")
    sql = (resp.choices[0].message.content or "").strip()
    if sql.startswith("```"):
        lines = sql.splitlines()
        sql = "\n".join(lines[1:])
        if sql.endswith("```"):
            sql = sql[:-3]
    return sql.strip()


# ---------- 失败分类与重规划（S3） ----------

def _seen_tables(steps: list[dict]) -> list[str]:
    """从已有 trace 里取出「已经描述过的表」，重规划时不要重复查。

    trace 是唯一的事实来源：模型自己查过什么、计划替它查过什么，都记在这里。
    """
    seen: list[str] = []
    for s in steps:
        if s.get("tool") != "describe_table":
            continue
        t = (s.get("arguments") or {}).get("table")
        if t and str(t) not in seen:
            seen.append(str(t))
    return seen


def _replan_after_failure(question: str, failure: "failure_mod.Failure",
                          prev_sql: str | None, seen: list[str],
                          schema_context: str, anchors: list[str]
                          ) -> tuple[str, list[dict], dict, str]:
    """信息类失败后补检索：按失败原因重新规划「还该看什么」并执行。

    与 S2 的计划路径共用 parse / validate / execution_order——重规划产出的
    同样是一份只含检索工具的计划，区别只在输入多了「失败原因」和「已看过什么」。
    写 SQL 仍留给主模型：重规划只负责把缺的信息补进上下文。

    返回 (补充上下文, 步骤记录, usage, 错误原因)。全程不抛异常：
    重规划是一次补救，补救不成还有 repair 和「如实告诉用户」两条路。
    """
    prompt = planner_mod.build_replan_prompt(
        question,
        code=failure.code,
        reason=failure.reason,
        detail=failure.detail,
        seen_tables=seen,
        context=schema_context,
        max_steps=settings.planner_max_steps,
    )
    try:
        resp = chat(messages=[{"role": "user", "content": prompt}],
                    temperature=0.1, reasoning_effort="high")
    except Exception as e:
        return "", [], {}, f"重规划调用失败: {e}"

    usage = count_tokens(resp)
    # max_queries=0：重规划只补「没看过的结构」，不在这里跑探路查询。
    # 失败后最缺的是表结构，而查数据本身也可能失败——那会让补救路径多一个出错点；
    # 真要摸取值，工具循环里的 sample_column 更直接
    plan, err = planner_mod.parse(resp.choices[0].message.content or "",
                                  settings.planner_max_steps, max_queries=0)
    if plan is None:
        return "", [], usage, err

    steps, context = _execute_plan(plan, question, prev_sql, anchors)
    for s in steps:
        # 和首次计划的 planned 区分开：调「重规划有没有救回来」时，
        # 要能一眼看出这几步是失败之后补的，而不是一开始就计划的
        s["replanned"] = True
    return context, steps, usage, ""


def _dispatch(name: str, arguments: dict,
              schema_context: str = "",
              prev_sql: str | None = None,
              anchors: list[str] | None = None) -> tuple[str, float, dict | None]:
    """执行一个工具调用，返回 (结果文本, 耗时ms, 原始执行结果)。

    schema_context：本次 run 里 list_tables / describe_table / get_metric
    已经产出的上下文，由服务端直接注入给 repair_sql，不再让模型把它当参数
    复述一遍——那笔 completion 很贵，而且参数会留在 messages 里每轮重发。

    prev_sql：上一轮执行过的 SQL。它的参考块由 `_run_agent` 注入 messages；
    这里只用它推锚定表（追问字面里没有表名，检索需要它兜底）。

    anchors：已算好的锚定表（`_run_agent` 统一算一次，避免每个工具重算）。
    模型既看不到也传不了这个参数。

    原始执行结果只在 execute_sql 成功时非空，用于把结构化数据回传给前端
    （图表/表格渲染需要 rows，而不是 200 字的文本预览）。

    LLM 可能漏传参数，这里兜底：异常作为工具结果返回，让 LLM 自行修正，
    而不是让整个 Agent 流程崩溃。
    """
    start = time.time()
    raw: dict | None = None
    if anchors is None:
        anchors = schema_retriever.tables_in_sql(prev_sql) if prev_sql else []
    try:
        if name == "execute_sql":
            raw = sql_tools.execute_sql(arguments["sql"])
            out = sql_tools.summarize_result(raw)
        elif name == "repair_sql":
            # 同样由服务端补齐 schema，模型只负责报错误类型和失败的 SQL
            out = TOOL_IMPL[name]({**arguments, "schema_context": schema_context})
        else:
            out = TOOL_IMPL[name]({**arguments, "_anchor_tables": anchors})
    except KeyError as e:
        out = f"[工具参数缺失] {name} 缺少参数: {e}，请补全参数后重试"
    except Exception as e:
        out = f"[工具执行异常] {name}: {e}"
    return str(out), (time.time() - start) * 1000, raw


def _apply_critique(question: str, sql: str, raw: dict, out: str) -> tuple[str, dict | None]:
    """执行成功后追加一次结果自检，可疑就把提示拼进工具返回值。

    这是 Agent 3.0 与 2.0 的分界线：repair 只处理「SQL 报错」，
    管不到「SQL 跑通了但答案是错的」——空结果、漏 GROUP BY、Top-N 丢失、
    聚合退化成单值。这类错误不抛异常，模型会拿着错数字继续写结论。

    只提示不拦截：规则是启发式的，强行重写可能把对的改错；
    模型能看到问题和口径，让它自己复查更稳。

    sql 传模型写的原始 SQL（不是校验后的）：校验层会给无 LIMIT 的查询补
    LIMIT 1000，拿补过的 SQL 判断，Top-N 丢失这条规则就永远不触发。
    """
    if not raw or not raw.get("ok"):
        return out, None
    crit = result_check.critique(
        question,
        sql or raw.get("sql") or "",
        raw.get("columns") or [],
        raw.get("rows") or [],
    )
    if not crit["suspicious"]:
        return out, None
    return out + "\n\n" + crit["hint"], crit


def _norm_sql(sql: str) -> str:
    """把 SQL 归一成去重用的键：只忽略大小写、空白与首尾分号。

    刻意不做语义等价判断（那要过 AST）。去重只处理「一模一样的重跑」这一种
    浪费；把「加了 LIMIT 的同一句」也算重复，会误杀真正的修正。
    """
    return " ".join(str(sql or "").strip().rstrip(";").lower().split())


# ---------- 单表快速路径 ----------

# 这些词说明问题本身要跨表/多步，即使只命中一张表也交给 Agent 判断
_COMPLEX_HINTS = ("对比", "环比", "同比", "关联", "join", "窗口")


def _single_table_context(question: str, spec=None) -> str | None:
    """只命中一张表时返回检索上下文；多表返回 None（走 Agent）。

    用「选中了几张表」判断，而不是猜问题里的词：表数量就是「要不要
    JOIN」的直接证据。检索是本地运算，不花 token，先做不亏。

    spec 里已经解析出的指标依赖表和维度表会作为锚点传进去——语义层认出了
    「客单价」，就不该出现「检索没选到 orders」这种低级漏表。
    """
    if any(h in question.lower() for h in _COMPLEX_HINTS):
        return None
    if spec is not None:
        ctx = schema_retriever.search_schema(
            question, anchor_tables=sorted(semantics.spec_tables(spec)) or None)
    else:
        ctx = schema_retriever.search_schema(question)
    if len(re.findall(r"CREATE TABLE `\w+`", ctx)) != 1:
        return None
    return ctx


def _run_single_shot(question: str, schema_context: str, spec=None) -> dict | None:
    """单表快速路径：检索 -> 生成 -> 执行 -> 总结，固定 2 次 LLM 调用。

    Agent 路径下同样的活要 5 次：三轮回合只为了「决定调哪个工具」，
    而那三个动作的顺序是写死的。这里由代码直接走完，模型只负责
    生成 SQL 和写结论。

    返回 None 表示执行失败：调用方会回退到 Agent 循环，让多轮编排
    和 repair 上限那套机制接手，成功率不打折。
    """
    start = time.time()
    steps: list[dict] = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                   "cached_tokens": 0}

    # 检索由上一层的 _single_table_context 做完，结果直接复用，
    # 模型不必再"决定"要不要检索。
    # 注意这里记录的 tool 名是「阶段名」，不是工具名：快速路径不经过工具循环，
    # search_schema / generate_sql 已经从工具列表里移除，trace 里再挂旧名会误导排障
    steps.append({
        "tool": "retrieve",
        "arguments": {"question": question},
        "result_preview": schema_context[:200],
        "latency_ms": 0.0,
    })

    def _execute(sql_: str) -> tuple[dict, str, dict | None]:
        """执行 + 结果自检，返回 (原始结果, 文本摘要, 自检命中)。"""
        t = time.time()
        r = sql_tools.execute_sql(sql_)
        o = sql_tools.summarize_result(r)
        c = None
        if r.get("ok"):
            o, c = _apply_critique(question, sql_, r, o)
        step = {
            "tool": "execute_sql",
            "arguments": {"sql": sql_},
            "result_preview": o[:200],
            "latency_ms": round((time.time() - t) * 1000, 1),
        }
        if c:
            step["critique"] = {
                "suspicious": True,
                "codes": [f["code"] for f in c["findings"]],
            }
        steps.append(step)
        return r, o, c

    t0 = time.time()
    # 语义层解析结果放在结构之前：先告诉模型「这句话要算客单价、按国家分组」，
    # 再给 DDL。反过来模型会先按列名自由发挥，解析结果变成事后的一条提醒
    spec_block = semantics.render(spec)
    gen_context = f"{spec_block}\n\n{schema_context}" if spec_block else schema_context
    sql = _call_generate_sql(question, gen_context)
    steps.append({
        "tool": "write_sql",
        "arguments": {"question": question},
        "result_preview": sql[:200],
        "latency_ms": round((time.time() - t0) * 1000, 1),
    })

    raw, out, crit = _execute(sql)

    if not raw.get("ok"):
        # 单表路径的上下文是「选中那张表的完整 DDL」，所以列不存在只是列名猜错，
        # repair 带着候选字段能修；只有表不存在才说明检索选错了表——那条路这里补不了，
        # 直接交回 Agent（那边有重规划），省掉一次注定无用的修复调用
        if raw.get("error_type") == "TABLE_NOT_FOUND":
            return None
        # 单表问题的报错基本是列名/表名写错，定向修复一次足够；
        # 还不行就交回 Agent，那里有多轮和修复上限兜底
        t0 = time.time()
        fixed = repair_mod.repair_sql(
            question,
            raw.get("error_type") or "",
            str(raw.get("error") or ""),
            schema_context,
            sql,
        )
        steps.append({
            "tool": "repair_sql",
            "arguments": {"last_sql": sql},
            "result_preview": fixed[:200],
            "latency_ms": round((time.time() - t0) * 1000, 1),
        })
        if not fixed:
            return None
        sql = fixed
        raw, out, crit = _execute(sql)
        if not raw.get("ok"):
            return None

    # 自检提示（若有）已经拼在 out 末尾，模型写结论时能看到
    prompt = f"""用户问题：{question}
执行的 SQL：{sql}
查询结果：{out}

请用中文回答用户问题：先用一句话给出结论，再附上执行的 SQL（用代码块）。
如果结果为空，说明可能的原因。不要编造数据。
"""
    # low：这一步要组织面向人的语言，给一点思考余量；
    # 但它看到的信息已经全在 prompt 里，不需要默认档那套深度推理
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.2,
                reasoning_effort="low")
    usage = count_tokens(resp)
    # .get(k, 0)：测试里 count_tokens 会被替换成只返回三个键的假实现，
    # 直接下标会 KeyError；缺的字段按 0 处理，不影响既有断言
    for k in usage_total:
        usage_total[k] += usage.get(k, 0)
    answer = (resp.choices[0].message.content or "").strip()

    return {
        "question": question,
        "answer": answer,
        "steps": steps,
        "usage": usage_total,
        "latency_ms": int((time.time() - start) * 1000),
        "tool_names": [s["tool"] for s in steps],
        "critique_triggered": 1 if crit else 0,
        # 快速路径没有重规划：信息类失败直接 return None 交回 Agent
        "replans": 0,
        "result": sql_tools.to_transport(raw),
        "fast_path": True,
    }


# ---------- 计划路径（S2：显式计划） ----------

# 这几类意图天然不止一个观察对象，单轮工具循环里最容易「答成半个问题」
_PLAN_INTENTS = ("compare", "trend", "ratio", "distribution")


def _should_plan(question: str, spec=None) -> bool:
    """auto 模式下，判断这个问题值不值得先规划。

    三条依据，都用代码判断，不交给 LLM：
    - 问题里有跨表/多步语义（对比、环比、同比、占比…）：循环里最容易漏表；
    - 语义层判出的意图是对比/趋势/占比/分布：这类问题结构上就有多个观察对象；
    - 本地检索选不出单表：说明这是多表题。

    为什么不问模型：路由错了后面全错，而路由本身是廉价的确定性判断。
    等积累了误分类样本，再考虑是否换成模型判断。
    """
    if any(h in question.lower() for h in _COMPLEX_HINTS):
        return True
    if spec is not None and getattr(spec, "intent", "") in _PLAN_INTENTS:
        return True
    return _single_table_context(question, spec) is None


def _resolve_planner(flag: bool | None, question: str, spec=None) -> bool:
    """决定这次要不要走计划路径。

    flag 显式给值优先（评估脚本用）；否则看 settings.planner_mode：
    off / auto / always。默认 off —— 计划路径的收益还没被评估数据证明，
    先保证线上行为不变，等 evaluate --mode P 出数字再改默认值。
    """
    if flag is not None:
        return flag
    mode = (settings.planner_mode or "off").strip().lower()
    if mode == "always":
        return True
    if mode == "auto":
        return _should_plan(question, spec)
    return False


def _make_plan(question: str, prev_sql: str | None = None, spec=None
               ) -> tuple[planner_mod.Plan | None, float, dict, str]:
    """一次 LLM 调用产出结构化计划，返回 (计划, 耗时ms, usage, 错误原因)。

    这里与执行步用不同的思考档：执行步只是「选个工具」，low 就够；
    规划要判断「这个问题需要看哪几张表、要不要先探一下数据」，是整个链路里
    唯一真正需要推理的地方，所以单独放开到 high（这也是 S2 相对 S1 唯一改变的
    模型侧参数）。S4 加了 query_sql 之后这一步的推理负担更重了，但档位不变：
    多步任务丢在同一个调用里判断，比拆成多次调用便宜。

    spec：语义层解析结果。规划器拿到指标/维度/时间之后，才谈得上「按什么拆」；
    只给一句问话时，它能计划的只有「看哪几张表」。
    """
    start = time.time()
    prompt = planner_mod.build_prompt(
        question, max_steps=settings.planner_max_steps,
        max_queries=settings.planner_max_queries, prev_sql=prev_sql, spec=spec,
    )
    try:
        resp = chat(messages=[{"role": "user", "content": prompt}],
                    temperature=0.1, reasoning_effort="high")
    except Exception as e:  # 规划失败不该让请求失败，回退到工具循环即可
        return None, (time.time() - start) * 1000, {}, f"planner 调用失败: {e}"
    usage = count_tokens(resp)
    raw = resp.choices[0].message.content or ""
    plan, err = planner_mod.parse(
        raw, max_steps=settings.planner_max_steps,
        max_queries=settings.planner_max_queries,
    )
    return plan, (time.time() - start) * 1000, usage, err


def _subquery_fact(sid: str, sql: str, raw: dict | None,
                   preview_rows: int = 5) -> str:
    """把计划里的探路查询结果压成一段「事实」，注入上下文。

    为什么不直接塞 rows：
    1. 中间结果动辄上千行，塞进 prompt 会挤掉 DDL，而模型真正需要的往往只是
       「这张表有 3.6 万行」「status 只有 paid 一种」这类判断依据；
    2. 原始 rows 会诱导模型把它们当常量硬编码进最终 SQL，那样答案就无法复核了；
    3. 失败的结果必须**明确标成不可用**——SQL 跑挂的返回值和「查出 0 行」
       在文本上很像，混在一起模型会把「查不了」当成「库里没有」。

    标量单独点名，是因为「时间边界」这类单值在最终 SQL 里确实可以作为字面量用；
    但聚合类的单值（总数、均值）仍然要求重算，理由同上：硬编码的答案不可复核。
    """
    sql_show = " ".join((sql or "").split())
    if len(sql_show) > 300:
        sql_show = sql_show[:300] + " …"

    if raw is None:
        return f"[子查询 {sid}] {sql_show}\n结果: 未能执行（工具层异常），这条不是事实，不要引用"

    if not raw.get("ok"):
        return (
            f"[子查询 {sid}] {sql_show}\n"
            f"结果: 执行失败 {raw.get('error_type')}: {raw.get('error')}\n"
            "（这条不是事实，不要引用它的任何数据；需要的话先补检索再判断）"
        )

    rows = raw.get("rows") or []
    columns = raw.get("columns") or []
    if not rows:
        # 0 行本身就是一条有价值的事实：说明这个过滤条件在库里没有匹配数据
        return (f"[子查询 {sid}] {sql_show}\n"
                "结果: 0 行（该条件下库里没有数据，这本身就是结论的一部分）")

    body = "\n".join(
        " | ".join(str(r.get(c, "")) for c in columns) for r in rows[:preview_rows]
    )
    total = int(raw.get("row_count") or len(rows))

    if total == 1 and len(columns) == 1:
        return (
            f"[子查询 {sid}] {sql_show}\n"
            f"结果: 单个值 {body}"
            "（标量：时间边界之类可以作字面量；总数/均值这类必须用聚合函数重算，不要硬编码）"
        )

    head = " | ".join(str(c) for c in columns)
    tail = "" if total <= preview_rows else f"\n……共 {total} 行，仅展示前 {preview_rows} 行"
    return f"[子查询 {sid}] {sql_show}\n结果: {total} 行\n列: {head}\n{body}{tail}"


def _execute_plan(plan: planner_mod.Plan, question: str, prev_sql: str | None,
                  anchors: list[str]) -> tuple[list[dict], str]:
    """按依赖顺序执行计划里的步骤，返回 (步骤记录, 累积上下文)。

    步骤记录带 planned=True：trace 里要能区分「计划要求的检索」和
    「模型自己临时补的检索」，否则调计划质量时看不出差别。
    query_sql 步骤额外带 query=True / sql / row_count，评估时能单独统计。

    两条必须守住的线：
    1. 中间查询的原始结果**不进 last_result**——否则前端会把探路查询的数字
       当成最终答案画成图。这里只把它压成文本事实，最终结果仍由后面的
       execute_sql 产生。
    2. query_sql 失败不中断计划。失败的那一步只是没拿到事实，其它检索步骤
       仍然有效；直接把整个计划判死，等于让一次探路失败废掉已经付费的检索。
    """
    steps: list[dict] = []
    context = ""
    for st in planner_mod.execution_order(plan):
        if st.tool == "query_sql":
            sql = str(st.args.get("sql") or "")
            # 复用 execute_sql 通道：AST 白名单、只读账号、超时、自动 LIMIT 全都在里面，
            # 计划里的查询没有理由绕开这些
            _out, latency, raw = _dispatch(
                "execute_sql", {"sql": sql}, schema_context=context,
                prev_sql=prev_sql, anchors=anchors,
            )
            fact = _subquery_fact(st.id, sql, raw, settings.subquery_preview_rows)
            context = (context + "\n\n" + fact).strip()[-MAX_SCHEMA_CONTEXT:]
            steps.append({
                "tool": "query_sql",
                "arguments": st.args,
                "result_preview": fact[:200],
                "latency_ms": round(latency, 1),
                "planned": True,
                "goal": st.goal,
                "query": True,
                "sql": sql,
                "row_count": int((raw or {}).get("row_count") or 0),
                "ok": bool((raw or {}).get("ok")),
            })
            continue

        out, latency, _raw = _dispatch(
            st.tool, st.args, schema_context=context, prev_sql=prev_sql, anchors=anchors
        )
        context = (context + "\n\n" + out).strip()[-MAX_SCHEMA_CONTEXT:]
        steps.append({
            "tool": st.tool,
            "arguments": st.args,
            "result_preview": out[:200],
            "latency_ms": round(latency, 1),
            "planned": True,
            "goal": st.goal,
        })
    return steps, context


def _run_planned(question: str, history: list[dict] | None = None,
                 prev_sql: str | None = None, spec=None) -> dict:
    """计划路径：规划 -> 校验 -> 执行（检索 + 可选探路查询）-> 预热进工具循环。

    计划只是把「要看什么、先摸清什么」提前定下来并把上下文备好；写最终 SQL、
    执行、修复仍在工具循环里（S1 之后那是主模型的活）。所以计划漏了表，模型还能
    自己补；计划完全不可用时直接回退，只是一次多余的规划调用，不是单点故障。
    """
    start = time.time()
    anchors = schema_retriever.tables_in_sql(prev_sql) if prev_sql else []
    if spec is not None:
        anchors = sorted(set(anchors) | semantics.spec_tables(spec))
    plan, plan_ms, plan_usage, err = _make_plan(question, prev_sql, spec)

    if plan is None:
        out = _run_agent(question, history, prev_sql, spec=spec)
        # 计划合法率 = 1 - plan_error 占比，评估 --mode P 直接读这两个键
        out["planner"] = False
        out["plan_error"] = err
        return out

    steps, context = _execute_plan(plan, question, prev_sql, anchors)
    plan_step = {
        "tool": "plan",
        "arguments": {"steps": [s.model_dump() for s in plan.steps]},
        "result_preview": planner_mod.summarize(plan),
        "latency_ms": round(plan_ms, 1),
    }
    out = _run_agent(
        question, history, prev_sql,
        seeded_context=context,
        seeded_steps=[plan_step] + steps,
        seeded_usage=plan_usage,
        seeded_start=start,
        spec=spec,
    )
    out["planner"] = True
    queries = [s for s in steps if s.get("query")]
    out["plan"] = {
        "steps": [s.model_dump() for s in plan.steps],
        "executed": len(steps),
        "queries": len(queries),
        # 探路查询失败是常态（猜错列名就会挂），单独统计出来，
        # 才知道「多步能力」到底是在帮忙还是在制造噪音
        "queries_failed": sum(1 for s in queries if not s.get("ok")),
        "latency_ms": round(plan_ms, 1),
    }
    out["subqueries"] = len(queries)
    # S4 的真实副作用：「探路」太顺手，模型可能直接拿子查询的数字当答案，
    # 不再写最终 SQL。结果就是用户拿到一段没有 SQL 可供复核的结论。
    # 不在这里强制重跑（那是二次付费），但必须可观测——否则这个退化会静默发生
    if queries and out.get("result") is None:
        out["no_final_sql"] = True
    return out


def run(question: str, debug: bool = False,
        history: list[dict] | None = None,
        fast_path: bool = True,
        prev_sql: str | None = None,
        use_planner: bool | None = None,
        spec=None) -> dict:
    """入口：按问题复杂度分流。

    fast_path=False 强制走 Agent 循环，评估脚本用——消融实验要隔离
    「有没有 Agent 编排」这一个变量，不能让单表题偷偷走另一条路径，
    否则 A/C/D 三组之间的差异就不再是同一个原因。
    debug=True 也走 Agent：调试面板要看完整的工具链路。

    use_planner：是否先产出显式计划。None 时看 settings.planner_mode
    （默认 off），True/False 供评估脚本固定变量。计划路径失败会自动回退。

    prev_sql：上一轮执行过的 SQL（多轮）。Agent 路径下以一条 system 消息
    注入，让主模型知道「上一轮是怎么查的」；单表快速路径不接它——有 prev_sql
    就一定不是首轮，直接走 Agent 循环。

    spec：语义层解析出的事实（指标/维度/过滤/时间）。传进来之后它会同时作用于
    三条路径——检索选表（指标依赖表作锚点）、生成提示（口径不必模型自己认）、
    规划提示（计划要围绕这些要素展开）。为 None 时行为与之前完全一致。

    单表快速路径失败时会回退到 Agent 循环，不牺牲成功率。
    """
    if fast_path and not debug and not history and not prev_sql:
        ctx = _single_table_context(question, spec)
        if ctx is not None:
            out = _run_single_shot(question, ctx, spec)
            if out is not None:
                if spec is not None:
                    out["spec"] = spec.model_dump()
                return out
    if _resolve_planner(use_planner, question, spec):
        return _run_planned(question, history, prev_sql, spec)
    return _run_agent(question, history, prev_sql, spec=spec)


# ---------------------------------------------------------------- 轮次执行器
#
# 主循环只关心「这一步模型要调哪个工具」，不关心消息怎么序列化。
# 两种 API 的差异全部收敛到这里：
#   _ChatRunner      —— Chat API，自己往 messages 里追加 assistant/tool 消息
#   _ResponsesRunner —— Responses API，链式引用上一轮，历史交给服务端
#
# Responses 分支用链式 previous_response_id 的直接原因就是 token：每轮指回
# 同一条前缀时，客户端必须把累积的历史全量重发，第 6 轮要把前 5 轮再传一遍。
# 链式之后每轮只发增量，历史由服务端接。代价是历史不能再裁剪——这个取舍
# 在 _ResponsesRunner 的 docstring 里写明了。

_prefix_cache_id: str | None = None
_prefix_cache_failed = False


def _reset_prefix_cache() -> None:
    """缓存失效时清标记，下次请求重建。"""
    global _prefix_cache_id, _prefix_cache_failed
    _prefix_cache_id = None
    _prefix_cache_failed = False


def _get_prefix_cache() -> str | None:
    """懒创建前缀缓存，进程内复用。

    失败只记一次标记：之后所有查询直接走 Chat，不再每次多付一次失败往返。
    缓存真过期了由 _ResponsesRunner.step 清标记重建。
    """
    global _prefix_cache_id, _prefix_cache_failed
    if _prefix_cache_id:
        return _prefix_cache_id
    if _prefix_cache_failed:
        return None
    _prefix_cache_id = create_prefix_cache(SYSTEM_PROMPT, TOOLS)
    if _prefix_cache_id is None:
        _prefix_cache_failed = True
    return _prefix_cache_id


def _messages_to_items(messages: list[dict], skip_system: bool = False) -> list[dict]:
    """把循环前拼好的 messages 转成 Responses 的 input items。

    只含 system / user / assistant 文本；工具消息由 _ResponsesRunner 追加。

    skip_system：前缀缓存里已经存了 SYSTEM_PROMPT，这里必须跳过第一条，
    否则同一段 1.2k 的系统提示会在每一轮里被重复发送两次。
    """
    items: list[dict] = []
    for idx, m in enumerate(messages):
        content = m.get("content") or ""
        role = m.get("role")
        if skip_system and idx == 0 and role == "system":
            continue
        if content and role in ("system", "user", "assistant"):
            items.append({"role": role, "content": content})
    return items


class _ChatRunner:
    """Chat API：无状态，每轮重发全部 messages。"""

    def __init__(self, messages: list[dict]):
        self.messages = messages

    def step(self) -> tuple[list[dict], str, dict]:
        # low：每轮只是「选一个工具」或「复述结论」，默认档会为选工具
        # 思考上千 token。需要真规划的那一步（S2 planner）单独放开，不在这里调
        resp = chat(messages=self.messages, tools=TOOLS, reasoning_effort="low")
        message = resp.choices[0].message
        calls = [
            {"id": c.id, "name": c.function.name,
             "arguments": c.function.arguments or "{}"}
            for c in (message.tool_calls or [])
        ]
        return calls, (message.content or ""), count_tokens(resp)

    def add_tool_result(self, call_id: str, name: str,
                        arguments: str, output: str) -> None:
        self.messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": arguments}}],
        })
        self.messages.append(
            {"role": "tool", "tool_call_id": call_id, "content": output}
        )


class _ResponsesRunner:
    """前缀缓存 + 链式引用：历史留在服务端，客户端每轮只发增量。

    与旧实现的区别在 previous_response_id 指哪：
    - 旧：每轮都指回同一段固定前缀，于是历史只能由客户端累积在 items 里
      每轮全量重发——第 6 轮要把前 5 轮的工具结果再传一遍，token 随轮数
      近似平方增长（实测 6 次执行 = 34240 tokens）；
    - 新：第 1 轮指前缀，之后每轮指回**上一轮的 response**，服务端自己把
      历史接起来，客户端只发这一轮新增的 function_call / 输出。

    代价是历史交给服务端后不能再裁剪（旧注释担心的「失败 SQL 留在上下文」）。
    这里接受它：失败 SQL 和报错本来就是工具结果的一部分，模型要修它就必须
    看见它；真正要防的是把错的当结论，那由 SYSTEM_PROMPT 的规则和结果自检管。

    任何一次调用失败（缓存过期、链路失效）都就地降级到 _ChatRunner，
    整次查询不会因为「优化项坏了」而失败。
    """

    def __init__(self, prefix_id: str, items: list[dict],
                 messages: list[dict] | None = None):
        self.prefix_id = prefix_id
        # 本轮该指回去的 response id：首轮是前缀，之后是上一轮
        self._prev_id = prefix_id
        # 本轮要发的新增内容；每轮 step 后清空
        self._delta = items
        # 与 ChatRunner 同步维护的一份消息，只在降级时用到
        self.messages = messages if messages is not None else []
        self._last_text = ""
        # call_id -> 上一轮返回的 function_call item。
        # 必须原样回传：没有它，function_call_output 就是孤儿，模型对不上号
        self._pending: dict[str, dict] = {}
        self._chat: _ChatRunner | None = None

    def step(self) -> tuple[list[dict], str, dict]:
        if self._chat is not None:
            return self._chat.step()
        try:
            resp = responses_turn(self._prev_id, self._delta)
        except Exception as e:  # noqa: BLE001 - 降级路径，不区分异常类型
            logger.warning(
                "Responses 链路失败，本次查询余下轮次回落 Chat API"
                "（前缀可能已过期）: %s", e
            )
            _reset_prefix_cache()
            self._chat = _ChatRunner(self.messages)
            return self._chat.step()
        calls, text = extract_turn(resp)
        self._last_text = text
        self._pending = {
            c["id"]: {"type": "function_call", "call_id": c["id"],
                      "name": c["name"], "arguments": c["arguments"]}
            for c in calls
        }
        self._delta = []  # 下一轮只发新增，历史由服务端接
        # 链到本轮：下次 previous_response_id 指它，前缀缓存通过链继承
        self._prev_id = getattr(resp, "id", None) or self._prev_id
        return calls, text, count_tokens_responses(resp)

    def add_tool_result(self, call_id: str, name: str,
                        arguments: str, output: str) -> None:
        if self._chat is not None:
            self._chat.add_tool_result(call_id, name, arguments, output)
            return
        item = self._pending.pop(call_id, None)
        if item is not None:
            # 先补回模型自己发出的 function_call，再跟工具输出，保持成对
            self._delta.append(item)
        self._delta.append(
            {"type": "function_call_output", "call_id": call_id, "output": output}
        )
        # 同步一份 Chat 格式的消息：真降级时能直接接上，不用重放历史
        self.messages.append({
            "role": "assistant",
            "content": self._last_text or None,
            "tool_calls": [{"id": call_id, "type": "function",
                            "function": {"name": name, "arguments": arguments}}],
        })
        self.messages.append(
            {"role": "tool", "tool_call_id": call_id, "content": output}
        )


def _make_runner(messages: list[dict]) -> "_ChatRunner | _ResponsesRunner":
    """按配置与前缀缓存可用性选执行器。缓存建不出来就走 Chat，行为不变。"""
    prefix_id = _get_prefix_cache()
    if prefix_id:
        return _ResponsesRunner(
            prefix_id,
            # 跳过 SYSTEM_PROMPT：它已经在缓存前缀里，不能再随 items 发一遍
            _messages_to_items(messages, skip_system=True),
            messages=messages,
        )
    return _ChatRunner(messages)


def _run_agent(question: str, history: list[dict] | None = None,
               prev_sql: str | None = None,
               seeded_context: str = "",
               seeded_steps: list[dict] | None = None,
               seeded_usage: dict | None = None,
               seeded_start: float | None = None,
               spec=None) -> dict:
    """Agent 主循环。返回完整执行记录。

    history: 多轮对话历史（[{"role": "user"/"assistant", "content": ...}]），
    会被插到 system 之后、当前问题之前，让 Agent 理解追问语境。
    prev_sql: 上一轮执行过的 SQL。generate_sql 工具移除后，它改为以一条
    system 消息注入（见 `_prev_sql_block`）：模型自己写 SQL 时也能看到参考。

    seeded_*：计划路径的预热。计划已经执行过的检索（上下文/步骤/token/起始时间）
    直接灌进来，循环就不会重复检索，trace 里也能看到「计划在前、补步在后」的
    完整顺序。默认全部为空 = 纯循环，行为和加参数前一致。

    spec：语义层解析结果，作为一条 system 消息注入。它和数据历史是两回事——
    history 告诉模型「聊过什么」，spec 告诉它「这一轮到底要算什么」。
    """
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    spec_block = semantics.render(spec)
    if spec_block:
        # 放在 prev_sql 之前：先给「这一轮算的是什么」，再给「上一轮怎么查的」，
        # 模型才不会把上一轮的 SQL 当成这一轮的目标
        messages.append({"role": "system", "content": spec_block})
    prev_block = _prev_sql_block(prev_sql)
    if prev_block:
        # 放在 history 之前：先给「上一轮怎么查的」，再给「上一轮聊了什么」
        messages.append({"role": "system", "content": prev_block.strip()})
    if seeded_context:
        # 计划执行结果必须进 messages，不能只塞给 repair_sql：
        # 模型看不到这段，就会把计划里已经查过的表再查一遍，计划等于白做
        messages.append({"role": "system", "content":
            "【已按计划拿到的上下文与事实】\n" + seeded_context +
            "\n\n（以上结构已经拿到，不要重复调用 describe_table 取同样的表；"
            "发现还缺什么再补检索。"
            "标为 [子查询 …] 的是计划阶段已经跑过的探路结果，可直接作为判断依据；"
            "标为「执行失败」的不是事实，不要引用它的数据。）"})
    if history:
        # 只取最近若干轮，避免历史过长挤占上下文与 token 预算
        messages.extend(history[-4:])
    messages.append({"role": "user", "content": question})
    steps: list[dict] = list(seeded_steps or [])
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                   "cached_tokens": 0}
    if seeded_usage:
        for k in usage_total:
            usage_total[k] = int(seeded_usage.get(k, 0) or 0)
    start = seeded_start or time.time()
    # 编排层硬限制：repair_sql 最多执行 max_repair_attempts 次（默认 2），
    # 达到上限后拒绝继续修复，避免无限重写死循环
    repair_count = 0
    # 结果自检触发了多少次（可疑结果被交还给模型复查的次数）
    critique_count = 0
    # 信息类失败触发了几次重规划（上限 settings.max_replans，默认 1）
    replan_count = 0
    # 最后一次成功执行的结构化结果（给前端渲染表格/图表用）
    last_result: dict | None = None
    # 本次 run 里跑成功过的 SQL（归一化 -> 首次结果文本）。
    # 模型常有「再确认一下」的冲动，把同一条 SQL 重跑一遍，而每一遍都要
    # 多一轮 LLM 往返 + 一次全量上下文重发。命中就直接复用结果，不打数据库
    executed_sql: dict[str, str] = {}
    # execute_sql 的实际调用次数，用于 max_execute_calls 止损
    execute_count = 0
    # 本次 run 里模型自己检索到的结构上下文（list_tables / describe_table /
    # get_metric / sample_column 的产出累积），供 repair_sql 复用，
    # 避免同一段 DDL 在模型参数里被复述、在上下文里被重复携带。
    # 计划路径会先把计划执行结果灌进来，循环里的 repair_sql 直接就能用
    schema_context = seeded_context
    # 锚定表：上一轮 SQL 用过的表 + 语义层解析出的指标依赖表/维度表。
    # 追问字面里没有表名，不锚一定检索不到；而「客单价」这种指标已经解析出来了，
    # 它依赖的 orders 就不该靠关键词打分去碰运气
    anchors = schema_retriever.tables_in_sql(prev_sql) if prev_sql else []
    if spec is not None:
        anchors = sorted(set(anchors) | semantics.spec_tables(spec))

    def _append_context(text: str) -> None:
        nonlocal schema_context
        schema_context = (schema_context + "\n\n" + text).strip()
        # 只保留最近的一段：模型连描述十几张表时，repair_sql 的入参会撑爆窗口；
        # 最近描述的表最可能正是当前失败 SQL 涉及的那几张
        if len(schema_context) > MAX_SCHEMA_CONTEXT:
            schema_context = schema_context[-MAX_SCHEMA_CONTEXT:]

    runner = _make_runner(messages)
    for _ in range(settings.max_agent_steps):
        turn_calls, turn_text, usage = runner.step()
        # 缺字段按 0 处理（测试会把 count_tokens 换成三键假实现）
        for k in usage_total:
            usage_total[k] += usage.get(k, 0)

        if turn_calls:
            for call in turn_calls:
                name = call["name"]
                try:
                    arguments = json.loads(call["arguments"] or "{}")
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
                    crit = None
                    failure = None
                    extra_steps = []
                else:
                    out = ""
                    latency = 0.0
                    raw = None
                    crit = None
                    failure = None
                    extra_steps: list[dict] = []
                    # 同一条 SQL 只落库一次：命中就复用上一次的结果文本，
                    # 既不查数据库，也不让这一轮变成「白跑一次」
                    key = (_norm_sql(str(arguments.get("sql") or ""))
                           if name == "execute_sql" else "")
                    if key and key in executed_sql:
                        out = (
                            "[跳过重复执行] 这条 SQL 本次已经跑过，结果就在上文。"
                            "不要重复执行，直接基于已有结果给出结论。\n\n"
                            + executed_sql[key]
                        )
                    elif (name == "execute_sql"
                          and execute_count >= settings.max_execute_calls):
                        # 止损阀：不是步数上限，而是「真正落库的次数」上限。
                        # 达到后不再执行，但仍让模型自己总结，不静默截断
                        out = (
                            f"[已达到最大执行次数 {settings.max_execute_calls} 次] "
                            "禁止继续调用 execute_sql。请基于已有结果给出结论；"
                            "若确实没拿到可用数据，就如实说明失败原因，"
                            "不要让用户以为查询成功。"
                        )
                    else:
                        # 模型跳过检索直接写 SQL 时，服务端补一次检索：工具声明里
                        # 「先 list/describe」是软约束，这里把它变成硬约束——
                        # 补进来的结构随工具结果一起回喂，模型下一轮就能据它重写
                        auto_ctx = ""
                        if name == "execute_sql" and not schema_context:
                            auto_ctx = schema_retriever.search_schema(
                                question, anchor_tables=anchors
                            )
                            _append_context(auto_ctx)

                        out, latency, raw = _dispatch(
                            name, arguments, schema_context, prev_sql, anchors
                        )
                        if name in _SCHEMA_TOOLS:
                            _append_context(out)  # 供本轮后续的 repair_sql 复用
                        if name == "repair_sql":
                            repair_count += 1
                        if raw and raw.get("ok"):
                            last_result = raw  # 保留最后一次成功执行的完整结果
                        # raw is None 说明工具本身没跑起来（抛异常 / 缺参数），
                        # 那不是 SQL 的失败，分类和重规划都无从谈起：
                        # 此时让「[工具执行异常]」这段文本自己说话，别硬塞一个处置指令
                        if name == "execute_sql" and raw is not None:
                            if auto_ctx:
                                # 补充的结构放在结果之后：结果/报错必须留在最前面，
                                # 否则 result_preview 里只看得到 DDL，排障时反而找不到错
                                out = (
                                    f"{out}\n\n[服务端补充检索] 本次执行前没有调用 describe_table，"
                                    "相关表结构已自动补检索如下。若上面的报错指向表/列不存在，"
                                    "请按下面的结构重写 SQL 后重新 execute_sql。\n"
                                    + auto_ctx
                                )
                            if not raw.get("ok"):
                                # 失败先分类：执行类交给 repair，信息类回检索层补
                                failure = failure_mod.from_error(
                                    raw.get("error_type"), str(raw.get("error") or "")
                                )
                            else:
                                # 结果自检：SQL 跑通不代表答案对，可疑时把提示交还给模型
                                out, crit = _apply_critique(
                                    question, arguments.get("sql", ""), raw, out
                                )
                                critique_count += 1 if crit else 0
                                if crit:
                                    failure = failure_mod.from_critique(crit["findings"])

                            # 信息类失败：在错的计划上改 SQL 只会越修越偏（漏表正是这类），
                            # 先回去把缺的结构/取值/口径补上，模型下一轮才有依据重写。
                            # 只做一次：重规划是多一次 high 档调用，救不回来就该止损，
                            # 不能让「补检索」变成新的死循环
                            if (failure and failure.action == failure_mod.REPLAN
                                    and replan_count < settings.max_replans):
                                extra_ctx, extra_steps, plan_usage, rerr = _replan_after_failure(
                                    question, failure, prev_sql, _seen_tables(steps),
                                    schema_context, anchors,
                                )
                                replan_count += 1
                                for k in usage_total:
                                    usage_total[k] += plan_usage.get(k, 0)
                                if extra_ctx:
                                    # 补进 schema_context：后续 repair 和下一次 execute
                                    # 都能用上，不会因为「没有 auto_ctx」再判一次无上下文
                                    _append_context(extra_ctx)
                                    out = (
                                        f"{out}\n\n"
                                        f"{failure_mod.hint(failure, supplemented=True)}"
                                        f"\n\n[重规划补充检索]\n{extra_ctx}"
                                    )
                                else:
                                    out = (
                                        f"{out}\n\n{failure_mod.hint(failure)}"
                                        f"\n（自动重规划没产出可用计划：{rerr}）"
                                    )
                            elif failure:
                                out = f"{out}\n\n{failure_mod.hint(failure)}"

                        if name == "execute_sql":
                            execute_count += 1
                            if key and raw is not None and raw.get("ok"):
                                executed_sql[key] = out

                step = {
                    "tool": name,
                    "arguments": arguments,
                    "result_preview": out[:200],
                    "latency_ms": round(latency, 1),
                }
                if crit:
                    # 触发记录留在 steps 里，评估/演示时能看到自检到底有没有起作用
                    step["critique"] = {
                        "suspicious": True,
                        "codes": [f["code"] for f in crit["findings"]],
                    }
                if failure:
                    # 分类结果落到 trace：出问题时能直接看出「这次为什么修 SQL / 为什么补检索」
                    step["failure"] = failure.as_dict()
                steps.append(step)
                # 重规划的检索步骤记在这次失败之后：时序上它们本来就是「失败之后才补的」
                steps.extend(extra_steps)
                runner.add_tool_result(call["id"], name, call["arguments"], out)
            continue  # 工具调用后继续循环

        # 无工具调用 -> 最终自然语言回答
        answer = turn_text
        latency_ms = int((time.time() - start) * 1000)
        return {
            "question": question,
            "answer": answer,
            "steps": steps,
            "usage": usage_total,
            "latency_ms": latency_ms,
            "tool_names": [s["tool"] for s in steps],
            "critique_triggered": critique_count,
            "replans": replan_count,
            "result": sql_tools.to_transport(last_result),
            "spec": spec.model_dump() if spec is not None else None,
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
        "critique_triggered": critique_count,
        "replans": replan_count,
        "result": sql_tools.to_transport(last_result),
        "spec": spec.model_dump() if spec is not None else None,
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
    # 与 generate_sql 同档：消融要隔离「有没有编排」这一个变量，
    # 思考长度在 A/C/D 三组必须一致，否则比出来的差异不干净
    resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0.1,
                reasoning_effort="low")
    sql = (resp.choices[0].message.content or "").strip()
    if sql.startswith("```"):
        lines = sql.splitlines()
        sql = "\n".join(lines[1:])
        if sql.endswith("```"):
            sql = sql[:-3]
    return sql.strip()
