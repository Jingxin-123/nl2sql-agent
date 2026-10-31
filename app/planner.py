"""模块 2.7：显式计划（planner）。

S1 把检索拆成原子工具之后，模型有能力表达「先看 refund 有没有 amount 列」，
但它仍然是在工具循环里边看边决定：顺序不可审计、步骤无法预校验、计划合理与否
也没有任何指标。这一步把计划从循环里提出来，变成一次调用产出的结构化对象：

    问题 -> Plan(steps=[{id, goal, tool, args, deps}]) -> 校验 -> 按依赖执行 -> 写 SQL

**为什么计划只覆盖「检索」，不含「写最终 SQL」**

写 SQL 需要先看到 DDL，而计划是在看 DDL 之前产出的。让 planner 直接输出 SQL，
等于要求它先猜表结构——猜错的表现是 Unknown column，而不是「计划不合理」。
所以计划只回答一个问题：要正确回答这个问题，我得先看什么、先摸清什么。

**S4 的边界：中间查询是「探路」，不是「数据管道」**

计划里新增了 `query_sql`，但它的用途被刻意压得很窄：只用来摸清数据形状
（表有多大、某列有哪些取值、时间范围是多少），**不用来算最终答案**。
原因不是保守，是运行时约束决定的：

- 只读账号不能用 `CREATE TEMPORARY TABLE`，中间结果无法落成临时表再 join 回去；
- 结果要给用户看，产物必须是**一条**可展示、可复核的 SQL；
- 真需要多段聚合时，正确做法是让主模型把子查询合成 CTE 写进那一条 SQL，
  而不是让编排层拼数据。

所以中间结果只以「事实」的形式进上下文，供主模型判断，不参与数据传递。
这条约束不写清楚，后面一定会有人拿中间结果去拼第二段 SQL，然后卡在权限上。

**三条设计约束**

1. 只接受 JSON + Pydantic，不接受自由文本。自由文本计划没法做「计划校验」，
   而校验才是显式计划相对隐式循环的硬收益：未知工具、缺参数、依赖环、超步数
   都能在跑之前拦下，不用等一次工具调用失败。
2. 校验只拦结构性问题。表名不存在**不拦**——那是事实错误，工具层会返回候选，
   模型自己能纠正；在计划层硬拦，反而把一个可恢复的幻觉变成一次直接失败。
3. 计划执行是「预热」而不是「替代」：执行完仍回到工具循环写 SQL。
   计划漏了表，模型还能自己补；计划就是错的，也只是一次多余调用，不是单点故障。
"""
import json
import re
from typing import Iterable

from pydantic import BaseModel, Field, ValidationError

from app import schema_retriever, schema_tools, semantics

# 计划里允许出现的工具。检索类（前四个）+ 一个受限的探路查询。
# 写最终 SQL / 执行最终 SQL / 修复都不进计划：它们是「执行阶段」的事，
# 混进计划会让校验失去意义（最终 SQL 的内容本来就无法预校验）。
ALLOWED_TOOLS: tuple[str, ...] = (
    "list_tables",
    "describe_table",
    "get_metric",
    "sample_column",
    "query_sql",
)

# 每个工具的必填参数：校验用，和第二列工具定义保持一致
REQUIRED_ARGS: dict[str, tuple[str, ...]] = {
    "list_tables": (),
    "describe_table": ("table",),
    "get_metric": (),
    "sample_column": ("table", "column"),
    "query_sql": ("sql",),
}

# 单条参数值的长度上限：防止模型把整段 DDL 塞进 table 参数
MAX_ARG_LEN = 120
# SQL 参数单独放宽：一条带 JOIN 的探路查询正常就有几百字符。
# 仍设上限，因为超长 SQL 基本意味着模型在计划阶段就想把最终答案算出来
MAX_SQL_LEN = 2000


class PlanStep(BaseModel):
    """计划里的一步。

    id 给 deps 引用；goal 是给人看的（排障时能指着说「错在第三步」），
    不参与执行；args 直接喂给对应工具。
    """
    id: str
    tool: str
    args: dict = Field(default_factory=dict)
    deps: list[str] = Field(default_factory=list)
    goal: str = ""


class Plan(BaseModel):
    steps: list[PlanStep] = Field(default_factory=list)


PLANNER_PROMPT = """你是 SQL 分析任务的规划器。你的唯一职责是：判断要正确回答用户问题，
需要先查看哪些表结构、哪些指标口径、需要先摸清哪些数据事实。你**不写最终 SQL**。

可用工具（只能从这五个里选）：
- list_tables(keyword)          列出表目录，可按关键词过滤
- describe_table(table)         取某张表的完整结构（列名/类型/注释/枚举取值/JOIN 条件）
- get_metric(word)              取指标口径（定义/公式/依赖表）
- sample_column(table, column)  看某列的真实取值分布（枚举/时间格式/异常值）
- query_sql(sql)                跑一条探路 SELECT，用来确认数据量级/取值/时间范围

规则：
1. 最多 {max_steps} 步（不含 query_sql）；能一步说清的就不要拆
2. describe_table / sample_column / query_sql 里的表名必须来自下面目录，不要臆造
3. 问题涉及指标（销售额/复购率/客单价/上月等）必须包含一步 get_metric
4. 需要多表关联时，每张要用的表各来一步 describe_table
5. 只在取值存疑（枚举、时间格式）时才用 sample_column，不要滥用
6. 目录里已经有列名了，不要再用 list_tables 重复列全库
7. deps 填依赖的步骤 id（通常为空；只有「知道 A 的结果才知道 B 该查什么」时才填）

query_sql 的硬性边界（最多 {max_queries} 步，只允许 SELECT）：
- 只用于摸清数据形状，三种正当用途：
  ① 确认数据量级：SELECT COUNT(*) FROM orders
  ② 确认取值集合：SELECT status, COUNT(*) FROM orders GROUP BY status LIMIT 10
  ③ 确认时间范围：SELECT MIN(order_time), MAX(order_time) FROM orders
- **绝对不要用它计算用户要的答案**。最终答案必须由执行阶段写一条完整 SQL 得出，
  用户要看到的就是那一条 SQL；你在计划里算出的数字只会变成一段无法复核的文本
- 表结构还没确认时不要查：先 describe_table，再决定 SQL 怎么写

只输出严格 JSON，不要 Markdown 代码块，不要任何解释：
{{"steps":[{{"id":"s1","goal":"确认订单表的金额与状态字段","tool":"describe_table","args":{{"table":"orders"}},"deps":[]}}]}}

【表目录】
{catalog}

【指标清单】
{metrics}
{prev_block}{spec_block}{decompose_block}
【用户问题】
{question}
"""


def build_prompt(question: str, max_steps: int, catalog: str | None = None,
                 prev_sql: str | None = None, max_queries: int = 0,
                 spec=None) -> str:
    """拼规划提示词。

    catalog 默认现取表目录：目录里已经有表名和列名，planner 才不会臆造表名，
    也就不用再花一步 list_tables。12 张表的目录约 900 字符，比让模型猜便宜得多。

    max_queries=0 时提示词里仍会说明边界（并写明「最多 0 步」），
    这样重规划路径（本来就不允许查询）不用拼两套模板，模型也仍然知道
    「计划阶段不负责算答案」这件事。

    spec：语义层解析出来的要素。给了它，规划就不再是「猜这句话要看哪几张表」，
    而是「已经知道要算客单价、按国家分组、时间 2011-11，那还需要先确认什么」。
    同时按意图给一段分解提示——对比/趋势/占比这类问题天然不止一个观察对象，
    只靠「能一步说清就不要拆」是规划不出多步的。
    """
    if catalog is None:
        catalog = schema_tools.list_tables()
    metrics = (schema_retriever.load_metrics() or {}).get("metrics") or {}
    prev_block = ""
    if prev_sql and prev_sql.strip():
        # 多轮追问的字面里没有主语，不给上一轮 SQL，planner 会按字面重新猜表
        sql = prev_sql.strip()
        if len(sql) > 800:
            sql = sql[:800] + "\n-- (已截断)"
        prev_block = f"\n【上一轮 SQL（多轮追问时作为上下文）】\n{sql}\n"

    spec_block = ""
    decompose_block = ""
    if spec is not None:
        rendered = semantics.render(spec)
        if rendered:
            spec_block = f"\n{rendered}\n"
        decompose_block = _decompose_hint(spec, max_queries)

    return PLANNER_PROMPT.format(
        max_steps=max_steps,
        max_queries=max_queries,
        catalog=catalog.strip(),
        metrics=" / ".join(metrics) or "（无语义层指标）",
        prev_block=prev_block,
        spec_block=spec_block,
        decompose_block=decompose_block,
        question=question.strip(),
    )


_DECOMPOSE = {
    "compare": ("这是一个对比问题：两个观察对象各自需要什么条件，分开列出来。"
                "如果两侧口径不同（例如一边按订单算、一边按明细算），用 query_sql 先各确认一次量级。"),
    "trend": ("这是一个趋势问题：时间粒度必须和你将要写的 GROUP BY 一致。"
              "先用 query_sql 确认时间列的取值范围与格式（是否有 00:00:00、是否有空值），"
              "别让「按天」变成「按秒」。"),
    "ratio": ("这是一个占比问题：分子和分母各自的口径都要先确认。"
              "分母是不是全量（不过滤）决定结论对不对，用 get_metric 或 query_sql 核对。"),
    "distribution": ("这是一个分布问题：先确认分组列的基数和取值（有没有 NULL、"
                     "有没有拼写变体），否则分布会被拆成几十个长尾桶。"),
    "list": ("这是一个列举/排名问题：确认排序键唯一性，并列时的次序会影响取前 N 的结果。"),
}


def _decompose_hint(spec, max_queries: int) -> str:
    """按意图给分解提示。max_queries=0（重规划）时不给——那条路径只补结构。"""
    if max_queries <= 0 or spec is None:
        return ""
    hint = _DECOMPOSE.get(getattr(spec, "intent", ""), "")
    if not hint:
        return ""
    return f"\n【分解提示】\n{hint}\n"


REPLAN_PROMPT = """你是 SQL 分析任务的规划器。上一条 SQL 已经执行失败，失败属于「信息缺失」类：
缺的是表结构、取值、口径，不是 SQL 写法。你的唯一任务是**补上没查过的那部分**。

【失败类型】{code}
【失败原因】{reason}
【失败详情】{detail}
【已经 describe 过的表】{seen}
【已拿到的上下文（节选）】
{context}

规则：
1. 只补缺的，不要重复已经看过的表——重复查一遍等于把同样的 token 再付一次
2. 最多 {max_steps} 步
3. **这一步只补结构，不许查数据**（不要输出 query_sql）。失败之后最缺的是表结构；
   而查数据本身也可能失败，会让补救路径多一个出错点。要看取值用 sample_column
4. 报「列不存在」时，先判断这个问题到底该由哪张表回答：很可能一开始就选错了表，
   用 list_tables 或 describe_table 确认，而不是在同一张表上找别的列
5. 报「结果为空」时优先用 sample_column：过滤列的枚举值、时间格式猜错是空结果
   最常见的原因，看一眼真实取值就能定
6. 报「比率越界 / 口径不明」时用 get_metric 重新取定义
7. 只输出严格 JSON，不要 Markdown 代码块，不要任何解释：
{{"steps":[{{"id":"s1","goal":"确认真实表名","tool":"list_tables","args":{{}},"deps":[]}}]}}

【表目录】
{catalog}
"""


def build_replan_prompt(question: str, code: str, reason: str,
                        detail: str = "", seen_tables: list[str] | None = None,
                        context: str = "", max_steps: int = 6,
                        catalog: str | None = None) -> str:
    """拼「失败后重规划」提示词。

    与首次规划的区别只有输入多两样：失败原因、已经看过什么。这两样缺一不可——
    不给失败原因，planner 只能把原计划再产一遍；不给已看过的表，它会先重复查表，
    重规划就退化成一次更贵的重试。
    """
    if catalog is None:
        catalog = schema_tools.list_tables()
    seen = ", ".join(seen_tables) if seen_tables else "（还没描述过任何表）"
    # 上下文只做节选：整段 DDL 会挤掉失败信息和规则，模型反而抓不住重点
    excerpt = (context or "").strip()
    if len(excerpt) > 1500:
        excerpt = excerpt[:1500] + "\n…(已截断)"
    return REPLAN_PROMPT.format(
        code=code,
        reason=reason,
        detail=(detail or "（无）")[:500],
        seen=seen,
        context=excerpt or "（无）",
        max_steps=max_steps,
        catalog=catalog.strip(),
    )


def parse(raw: str, max_steps: int, max_queries: int = 0) -> tuple[Plan | None, str]:
    """把模型输出解析成 Plan，返回 (计划, 错误原因)。

    容忍两种常见走样：外面包了 ```json 代码块、前后多说了几句话。
    JSON 结构本身不合法时直接判失败——这里放宽，后面的校验就没有意义了。

    max_queries 默认 0：重规划路径（只补检索）和任何不显式开启多步的调用方，
    都会把 query_sql 直接判为非法，不用各自写一遍过滤逻辑。
    """
    text = (raw or "").strip()
    if not text:
        return None, "planner 返回空内容"
    # 去掉代码块围栏（```json ... ``` / ``` ... ```）
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None, "planner 输出里找不到 JSON 对象"
        text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return None, f"计划 JSON 解析失败: {e}"
    if not isinstance(data, dict):
        return None, "计划顶层必须是 JSON 对象"
    try:
        plan = Plan.model_validate(data)
    except ValidationError as e:
        return None, f"计划结构不合法: {e.errors()[:2]}"
    errors = validate(plan, max_steps, max_queries)
    if errors:
        return None, "；".join(errors)
    return plan, ""


def _looks_select(sql: str) -> bool:
    """粗判是不是一条查询语句。

    只做前缀判断，真正的 AST 白名单校验在执行层（sql_tools.validate_sql）——
    这里的目的不是安全，而是尽早拦下「计划阶段就在算答案」的写语句，
    让失败表现为「计划不合法」，而不是执行时一次莫名其妙的拒绝。
    """
    head = sql.lstrip(" \t\r\n(").upper()
    return head.startswith("SELECT") or head.startswith("WITH")


def validate(plan: Plan, max_steps: int, max_queries: int = 0) -> list[str]:
    """结构校验，返回错误列表（空表示通过）。

    只拦结构性错误：未知工具、缺必填参数、id 重复、依赖不存在/成环、超步数、
    查询步数超限、查询语句不是 SELECT。
    表名/列名是否存在这类事实错误交给工具层——那里能返回候选，模型能自己改。
    """
    errors: list[str] = []
    if not plan.steps:
        return ["计划为空"]

    # 检索步与查询步分开计数：合并计数会让「多查一次数据」吃掉「多看一张表」的名额，
    # 而漏表的代价比少一次探路高得多
    n_query = sum(1 for s in plan.steps if s.tool == "query_sql")
    n_schema = len(plan.steps) - n_query
    if n_schema > max_steps:
        errors.append(f"检索步骤 {n_schema} 步，超过上限 {max_steps}")
    if n_query > max_queries:
        errors.append(f"query_sql {n_query} 步，超过上限 {max_queries}")
    if len(plan.steps) > 40:  # 防御：再多的步骤一定有重复，先截断再校验没有意义
        return errors

    seen_ids: set[str] = set()
    for i, s in enumerate(plan.steps, 1):
        if not s.id.strip():
            errors.append(f"第 {i} 步缺少 id")
        elif s.id in seen_ids:
            errors.append(f"步骤 id 重复: {s.id}")
        seen_ids.add(s.id)

        if s.tool not in ALLOWED_TOOLS:
            errors.append(f"第 {i} 步工具不在白名单: {s.tool}")
            continue

        for arg in REQUIRED_ARGS.get(s.tool, ()):
            val = s.args.get(arg)
            limit = MAX_SQL_LEN if (s.tool == "query_sql" and arg == "sql") else MAX_ARG_LEN
            if val is None or str(val).strip() == "":
                errors.append(f"第 {i} 步 {s.tool} 缺少参数 {arg}")
            elif len(str(val)) > limit:
                errors.append(f"第 {i} 步参数 {arg} 过长（> {limit} 字符）")

        if s.tool == "query_sql":
            sql = str(s.args.get("sql") or "").strip()
            if sql and not _looks_select(sql):
                errors.append(f"第 {i} 步 query_sql 只允许 SELECT / WITH 开头的查询")

    ids = [s.id for s in plan.steps]
    for s in plan.steps:
        for d in s.deps:
            if d not in ids:
                errors.append(f"步骤 {s.id} 依赖了不存在的 {d}")
    if errors:
        return errors

    if _has_cycle(plan):
        errors.append("步骤依赖成环")
    return errors


def _has_cycle(plan: Plan) -> bool:
    """Kahn 拓扑排序判环。"""
    ids = [s.id for s in plan.steps]
    indeg = {s.id: 0 for s in plan.steps}
    out: dict[str, list[str]] = {s.id: [] for s in plan.steps}
    for s in plan.steps:
        for d in s.deps:
            out[d].append(s.id)
            indeg[s.id] += 1
    queue = [i for i in ids if indeg[i] == 0]
    visited = 0
    while queue:
        n = queue.pop(0)
        visited += 1
        for m in out[n]:
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    return visited != len(ids)


def execution_order(plan: Plan) -> list[PlanStep]:
    """按依赖执行顺序（稳定：同层按计划里的原始顺序）。

    依赖在纯检索计划里很少用得上，但它是「上一步结果决定下一步查什么」的落点：
    比如先 COUNT(*) 发现表是空的，就没必要再 describe 另外三张表。
    顺序逻辑放在这里而不是执行器里，执行器只管按序跑。
    """
    remaining: list[PlanStep] = list(plan.steps)
    done: set[str] = set()
    ordered: list[PlanStep] = []
    while remaining:
        progressed = False
        rest: list[PlanStep] = []
        for s in remaining:
            if all(d in done for d in s.deps):
                ordered.append(s)
                done.add(s.id)
                progressed = True
            else:
                rest.append(s)
        remaining = rest
        if not progressed:  # 成环（validate 已经拦过，这里只是兜底不死循环）
            ordered.extend(remaining)
            break
    return ordered


def summarize(plan: Plan) -> str:
    """一行摘要，写进 trace 的 result_preview。"""
    return " → ".join(f"{s.id}:{s.tool}" for s in plan.steps)


def tools_of(plan: Plan) -> Iterable[str]:
    return (s.tool for s in plan.steps)
