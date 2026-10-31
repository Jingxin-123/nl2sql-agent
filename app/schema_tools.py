"""模块 2.5：原子检索工具（list_tables / describe_table / get_metric / sample_column）。

为什么要把 `search_schema(question)` 拆成四个工具：

工具的入参粒度就是「模型能表达的计划」的上限。`search_schema` 只接受一句问题，
模型无法表达「我只想看 refund 表有没有 amount 列」这种中间意图，也就无从判断
「还要不要继续检索」——它只能被动接受一段已经拼好、裁好、混好口径的上下文，
然后去生成 SQL。一旦这段上下文漏了东西（比如漏了 orders 表），模型既不知道
漏了，也没有手段补。

拆开之后，检索从「一次黑盒调用」变成「可以被计划描述的动作」：
先看目录（list_tables），再挑表（describe_table），口径单独取（get_metric），
对取值存疑时自己验证（sample_column）。

四个工具共同的两个约定：
1. 只读。list/describe/metric 走本地缓存，sample 走只读账号的 SELECT。
2. 失败返回「错误 + 候选」，不抛异常。模型看到候选能自己纠正；
   抛异常只能中断链路，把一次可恢复的错误变成一次失败请求。
"""
import re

from app import schema_kb, schema_retriever
from app.db import get_readonly_conn

# 目录里每张表最多列几个列名：列名清单是用来「判断该不该 describe 这张表」的，
# 列全了就退化成 DDL 本身，目录也就失去了「便宜、能一眼扫完」的意义
MAX_LIST_COLUMNS = 8
# 采样上限：这是给模型看分布用的，不是取数据。超过 20 行只是把 token 花在长尾上
MAX_SAMPLE_ROWS = 20
DEFAULT_SAMPLE_ROWS = 8


def _norm(name: str) -> str:
    """去掉模型可能带上的反引号/空格（`orders` → orders）。"""
    return (name or "").strip().strip("`").strip()


def _kb() -> dict:
    return schema_retriever.get_schema_kb()


def _col_brief(meta: dict) -> str:
    cols = [c["name"] for c in (meta.get("columns") or [])]
    if not cols:
        return "无列信息"
    shown = ", ".join(cols[:MAX_LIST_COLUMNS])
    if len(cols) > MAX_LIST_COLUMNS:
        shown += f" …（共 {len(cols)} 列）"
    return shown


# ---------- 1. 表目录 ----------

def list_tables(keyword: str = "") -> str:
    """列出库里的表：表名、注释、行数、列名清单，可按关键词过滤。

    这是模型的入口工具。此前没有它时，模型只能凭「表名长什么样」猜，
    猜错一次就是一轮 execute_sql 报错 + 一次 repair。
    """
    tables = _kb().get("tables") or {}
    kw = _norm(keyword).lower()

    rows: list[tuple[str, dict]] = []
    for name in sorted(tables):
        meta = tables[name]
        if kw:
            hay = " ".join(
                [name, meta.get("comment") or ""]
                + [c["name"] for c in (meta.get("columns") or [])]
                + [c.get("comment") or "" for c in (meta.get("columns") or [])]
            ).lower()
            if kw not in hay:
                continue
        rows.append((name, meta))

    if not rows:
        return (
            f"[未找到] 没有表名/注释/列名包含「{keyword}」。"
            f"库中共 {len(tables)} 张表：{', '.join(sorted(tables))}。"
            "可以不带关键词调用 list_tables 看全部目录。"
        )

    head = f"【表目录】共 {len(tables)} 张表"
    if kw:
        head += f"，匹配「{keyword}」的 {len(rows)} 张"
    lines = [head]
    for name, meta in rows:
        comment = (meta.get("comment") or "").strip()
        bits = []
        if comment:
            bits.append(comment)
        if meta.get("row_count") is not None:
            est = "（估算）" if meta.get("row_count_estimated") else ""
            bits.append(f"约 {meta['row_count']} 行{est}")
        suffix = f"（{'，'.join(bits)}）" if bits else ""
        lines.append(f"- {name}{suffix}: {_col_brief(meta)}")
    lines.append("")
    lines.append("下一步：用 describe_table 取具体表的完整结构；表名/列名不确定时不要猜。")
    return "\n".join(lines)


# ---------- 2. 单表完整结构 ----------

def describe_table(table: str) -> str:
    """返回单张表的完整 DDL（不裁列）+ 可连接的表 + 基数说明。

    不裁列是刻意的：模型明确点名要看这张表，说明它认为这张表相关，
    此时按问题关键词裁列反而会把「它还不知道自己需要」的列裁掉——
    这正是原来 `search_schema` 在窄问句上最容易出错的地方。
    """
    name = _norm(table)
    kb = _kb()
    tables = kb.get("tables") or {}
    if name not in tables:
        cands = schema_retriever.fuzzy_match_table(name)
        msg = f"[表不存在] 「{name}」不在库中。"
        if cands:
            msg += f" 可能是：{', '.join(cands)}（请用准确表名重新调用 describe_table）"
        else:
            msg += f" 现有表：{', '.join(sorted(tables))}。"
        return msg

    ddl = schema_kb.slice_ddl(kb, [name], tokens=None, with_closure=False)
    lines = [ddl]

    # 该表参与的所有连接关系。写成 `a.col = b.col` 而不是 `a.col -> b.id`，
    # 是为了让模型能直接抄进 ON，不用再做一次「这是谁的主键」的推断。
    rels = [
        r for r in (kb.get("relations") or [])
        if name in (r.get("table"), r.get("ref_table"))
    ]
    if rels:
        rendered = []
        for r in rels:
            left = f"{r['table']}.{r['column']}"
            right = f"{r['ref_table']}.{r['ref_column']}"
            tag = "" if r.get("source") == "constraint" else "（命名推断）"
            rendered.append(f"{left} = {right}{tag}")
        lines += ["", "【可连接的表（JOIN 条件）】"]
        lines += [f"- {x}" for x in dict.fromkeys(rendered)]
        neighbours = sorted(
            {r["ref_table"] if r["table"] == name else r["table"] for r in rels} - {name}
        )
        if neighbours:
            lines.append(f"- 关联表：{', '.join(neighbours)}（需要它们的列时再调 describe_table）")

    # schema_tips 里的基数说明（「一个用户多笔订单」）是代码推不出来的，
    # 直接影响要不要写 COUNT(DISTINCT ...)，只要提到这张表就带上
    tips = [
        t for t in ((schema_retriever.load_metrics() or {}).get("schema_tips") or [])
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\.", t)
    ]
    if tips:
        lines += ["", "【注意】"]
        lines += [f"- {t}" for t in tips]

    return "\n".join(lines)


# ---------- 3. 指标口径 ----------

def get_metric(word: str = "") -> str:
    """按指标名/同义词取业务口径；不给参数则列出全部指标。

    口径是硬约束（比如「销售额」只算 paid 且要扣退款），原来靠
    `search_schema` 顺手拼进上下文，模型是否遵守全看它有没有注意到。
    现在改成显式的一步：模型必须先取口径，再写 SQL。
    """
    metrics = (schema_retriever.load_metrics() or {}).get("metrics") or {}
    q = _norm(word).lower()

    if not q:
        hits = dict(metrics)
    else:
        hits = {}
        for name, meta in metrics.items():
            words = [name, *(meta.get("synonyms") or [])]
            pieces = [p for w in words for p in re.split(r"[\s/、，,]+", w) if p]
            definition = (meta.get("definition") or "").lower()
            if (
                any(p.lower() in q or q in p.lower() for p in pieces)
                or (q and q in definition)
            ):
                hits[name] = meta

    if not hits:
        return (
            f"[未命中指标] 「{word}」不在语义层。"
            f"现有指标：{', '.join(metrics)}。"
            "如果问题只是普通聚合（求和/计数/平均），直接按列算，不要硬套指标口径。"
        )

    lines = ["【指标口径（必须遵守）】"]
    for name, meta in hits.items():
        lines.append(schema_retriever._metric_line(name, meta))
        syn = [s for s in (meta.get("synonyms") or []) if s]
        if syn:
            lines.append(f"  - 同义说法：{' / '.join(syn)}")
        # 依赖表从 formula 推：口径里写了 orders.amount，就说明必须用 orders。
        # 这正是「同义词能映射到表」的依据，直接告诉模型可以少走一次 describe。
        tabs = sorted(schema_retriever._tables_in(meta.get("formula") or ""))
        if tabs:
            lines.append(f"  - 依赖表：{', '.join(tabs)}")
    return "\n".join(lines)


# ---------- 4. 列取值采样 ----------

def sample_column(table: str, column: str, limit: int = DEFAULT_SAMPLE_ROWS) -> str:
    """取某一列的真实取值分布，用来确认枚举/日期格式/异常值。

    为什么值得单独做一个工具：本库 `status` 的真实取值是 paid/refunded 这类
    约定，注释里未必写全；`order_time` 是 datetime 还是字符串，只看类型名也不保险。
    模型拿这些去写 WHERE 比拿一段 DDL 靠谱得多。

    表名/列名先按真实库结构白名单校验，再拼进 SQL——校验在白名单上，
    不在字符串转义上，所以这里不存在注入面。
    """
    t = _norm(table)
    c = _norm(column)
    kb = _kb()
    tables = kb.get("tables") or {}
    if t not in tables:
        cands = schema_retriever.fuzzy_match_table(t)
        return (
            f"[表不存在] 「{t}」不在库中。"
            + (f" 可能是：{', '.join(cands)}" if cands else f" 现有表：{', '.join(sorted(tables))}")
        )

    cols = {x["name"]: x for x in (tables[t].get("columns") or [])}
    if c not in cols:
        cands = schema_retriever.fuzzy_match_column(t, c)
        return (
            f"[列不存在] {t} 里没有列「{c}」。"
            + (f" 可能是：{', '.join(cands)}" if cands else f" 现有列：{', '.join(cols)}")
        )

    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = DEFAULT_SAMPLE_ROWS
    n = max(1, min(n, MAX_SAMPLE_ROWS))

    q_t = "`" + t.replace("`", "``") + "`"
    q_c = "`" + c.replace("`", "``") + "`"
    try:
        conn = get_readonly_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) AS total, COUNT(DISTINCT {q_c}) AS distinct_cnt FROM {q_t}"
                )
                stat = cur.fetchone() or {}
                cur.execute(
                    f"SELECT {q_c} AS v, COUNT(*) AS n FROM {q_t} "
                    f"GROUP BY {q_c} ORDER BY n DESC LIMIT {n}"
                )
                rows = cur.fetchall() or []
        finally:
            conn.close()
    except Exception as e:  # 采样失败不该中断整条链路，把原因交回模型
        return f"[取值采样失败] {t}.{c}: {e}"

    meta = cols[c]
    head = [
        f"【列取值】{t}.{c} {meta.get('type')}"
        + (f"（{meta['comment']}）" if meta.get("comment") else ""),
        f"- 总行数 {stat.get('total', 0)}，不同取值 {stat.get('distinct_cnt', 0)} 个",
    ]
    if meta.get("enums"):
        head.append(f"- 知识库采样到的取值：{' / '.join(meta['enums'])}")
    head.append(f"- 出现最多的 {len(rows)} 个取值：")
    for r in rows:
        head.append(f"  {r.get('v')} × {r.get('n')}")
    return "\n".join(head)
