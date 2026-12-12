"""模块 1：Schema 检索 + 语义层。

- 解析 MySQL information_schema，得到表名、字段名、类型、注释
- 加载 YAML 语义层（核心指标口径 + 列同义词 + 表关系 + 历史 SQL 示例）
- 用户提问时按关键词相关度检索「相关表 DDL」，只把相关上下文喂给 LLM，不全库塞入
"""
import re
from functools import lru_cache
from pathlib import Path

import yaml
from pymysql.cursors import DictCursor

from app import schema_kb
from app.config import settings
from app.db import get_readonly_conn

METRICS_YAML = Path(__file__).resolve().parent.parent / "data" / "metrics.yaml"

# 同义词命中一张表时给的分：要明显高于「表名/列名子串命中」的 3 分，
# 否则「销售额」这种业务词仍然抢不过字面命中，等于没接线。
SYNONYM_TABLE_BONUS = 5

# 业务动词 -> 表 的兜底映射。问题里「退过款」「下过单」这类词中间夹字，
# 子串匹配对不上指标 synonyms（「退过款」不含「退款」），但动词指向的事实表
# 是确定的。动词是强语义：给的分要压过「事实权重」对模拟表的压制（fact 只有 2 分），
# 否则「发货 → logistics」这类模拟表会被 fact 挤掉、进不了 top_n。
VERB_TABLES = {
    "退": "refund", "退款": "refund", "退货": "refund",
    "下单": "orders", "购买": "orders",
    "发货": "logistics", "物流": "logistics",
}

# 表级「事实权重」：真实/派生表在选表时优先于模拟表。
# 依据 SHOP_DATASET.md 的数据可信度分级——模拟表不可用于业务结论，
# 真实/派生表都可回溯。这里只分「模拟 vs 非模拟」两档：
# 「真实」和「派生」同权（派生列也是由真实字段算出、可信），只有「模拟」不享加成。
# 只加分不扣分：模拟表不降权，只是不享受事实加成，用户明确问「购物车/支付方式」时，
# 表名直接命中仍能正常选中。
FACT_BONUS = {"真实": 2, "派生": 2, "模拟": 0}


def _table_fact_level(comment: str) -> str:
    """按表注释判断数据可信度：真实 > 派生 > 模拟。无标注按「派生」中性处理。"""
    c = comment or ""
    if "模拟" in c:
        return "模拟"
    if "真实" in c:
        return "真实"
    return "派生"

# 从 formula 里剥掉的 SQL 关键字与函数名，剩下的标识符才可能是列名
SQL_KEYWORDS = {
    "select", "from", "where", "group", "by", "order", "limit", "having",
    "and", "or", "not", "null", "case", "when", "then", "else", "end",
    "distinct", "as", "on", "join", "inner", "left", "right", "outer",
    "desc", "asc", "like", "between", "in", "is",
    "sum", "count", "avg", "max", "min", "abs", "round", "cast",
    "interval", "date_format", "date_sub", "curdate", "now",
    # INTERVAL 1 MONTH 里的时间单位不是列名
    "second", "minute", "hour", "day", "week", "month", "quarter", "year",
    "if", "ifnull", "coalesce",
}


# ---------- 元数据解析 ----------

@lru_cache(maxsize=1)
def load_metrics() -> dict:
    """加载语义层 YAML。"""
    with open(METRICS_YAML, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


@lru_cache(maxsize=1)
def get_all_schema() -> dict:
    """从 information_schema 拉取全部表结构：{表名: [列信息...]}。"""
    sql = """
        SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE,
               COLUMN_KEY, COLUMN_COMMENT
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME, ORDINAL_POSITION
    """
    conn = get_readonly_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, (settings.db_name,))
            rows = cur.fetchall()
    finally:
        conn.close()

    schema: dict[str, list[dict]] = {}
    for r in rows:
        schema.setdefault(r["TABLE_NAME"], []).append(
            {
                "name": r["COLUMN_NAME"],
                "type": r["COLUMN_TYPE"],
                "nullable": r["IS_NULLABLE"],
                "key": r["COLUMN_KEY"],
                "comment": r["COLUMN_COMMENT"] or "",
            }
        )
    return schema


def infer_relations(schema: dict) -> list[str]:
    """按字段命名约定推断表关系（xxx_id -> xxx.id），输出 JOIN 提示。"""
    relations: list[str] = []
    for table, cols in schema.items():
        for c in cols:
            m = re.fullmatch(r"(.+)_id", c["name"])
            if m and m.group(1) in schema:
                relations.append(f"{table}.{c['name']} = {m.group(1)}.id")
    return relations


# ---------- 相关度检索 ----------

def _tables_in(text: str) -> set[str]:
    """从指标 formula 里认出它依赖哪些表。

    metrics.yaml 的 formula 有两种写法，都要覆盖：
    - 带 FROM 的完整片段：FROM orders
    - 只有限定列名的表达式：SUM(orders.amount)
    """
    text = text or ""
    tables = set(re.findall(r"(?:FROM|JOIN)\s+`?(\w+)`?", text, re.I))
    tables |= set(re.findall(r"\b([a-z_][a-z0-9_]*)\.\w+", text))
    return tables


def _columns_in(text: str, known_tables: set[str] | None = None) -> set[str]:
    """从指标 formula 里认出它依赖哪些列。

    metrics.yaml 的列有两种写法，都要覆盖：
    - 带表限定：SUM(orders.amount) -> amount
    - 裸列名：SUM(amount) / COUNT(DISTINCT user_id) -> amount, user_id

    先去掉字符串字面量：status='paid' 里的 paid 是取值不是列名，
    留着它会把「用 paid 这个词」也算成命中。
    """
    text = re.sub(r"'[^']*'", " ", text or "")
    found = set(re.findall(r"\b[a-z_][a-z0-9_]*\.([a-z_][a-z0-9_]*)\b", text))
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text):
        low = tok.lower()
        if len(low) < 2 or low in SQL_KEYWORDS:
            continue
        if known_tables and low in known_tables:
            continue
        found.add(low)
    return found


@lru_cache(maxsize=1)
def get_schema_kb() -> dict:
    """DDL 知识库：优先用落盘快照，快照缺失或与实时库对不上时现场重建。

    对不上指的是表集合不同。快照是离线产物，数据库改了表而快照没重跑时，
    照它渲染会给出已经不存在的表/列，比没有知识库更糟，所以退回实时构建。
    """
    kb = schema_kb.load_cached()
    live = set(get_all_schema())
    if kb and kb.get("db_name") == settings.db_name and set(kb.get("tables", {})) == live:
        return kb
    return schema_kb.build()


@lru_cache(maxsize=1)
def build_synonym_index() -> dict[str, dict[str, set[str]]]:
    """把语义层编译成 {业务词: {"tables": {...}, "columns": {...}}}。

    此前 metrics.yaml 的 synonyms 只被当作文本拼进 prompt，从未参与打分，
    所以「销售额」这类核心指标命不中 orders 表，得 0 分后被过滤掉。

    表和列必须分开存：表名可以用来选表，列名不行。`类目 -> category_id`
    这类列同义词如果也拿来加分，所有**持有该外键**的表（orders、order_item）
    都会得分，真正该选的维度表 category 反而被挤出去。
    """
    index: dict[str, dict[str, set[str]]] = {}

    def add(word: str, *, table: str | None = None, column: str | None = None) -> None:
        w = (word or "").strip().lower()
        if not w:
            return
        slot = index.setdefault(w, {"tables": set(), "columns": set()})
        if table:
            slot["tables"].add(table)
        if column:
            slot["columns"].add(column)

    metrics = load_metrics()
    known_tables = set(_all_table_names())
    for name, meta in (metrics.get("metrics") or {}).items():
        formula = meta.get("formula", "")
        # 显式 tables 优先：指标真实依赖的表，比从 formula 反推更全。
        # 「销售额」依赖 order_item（商品维度），但 formula 里只写了 orders，
        # 光靠 _tables_in 提不出 order_item，导致「销售额最高的 5 个商品」漏表。
        explicit = meta.get("tables")
        table_targets = set(explicit) if explicit else _tables_in(formula)
        column_targets = _columns_in(formula, known_tables)
        # 指标名本身也当作同义词：用户说「销售额」，与 synonyms 里的词等价
        for word in [name, *(meta.get("synonyms") or [])]:
            # 指标名常写成「客单价 ARPU」，按空白/分隔符拆开才能被子串命中
            for piece in re.split(r"[\s/、，,]+", word):
                for table in table_targets:
                    add(piece, table=table)
                for column in column_targets:
                    add(piece, column=column)

    for word, column in (metrics.get("column_synonyms") or {}).items():
        add(word, column=column)

    return index


@lru_cache(maxsize=1)
def _all_table_names() -> tuple[str, ...]:
    """全库表名，用于把 formula 里的表名和列名区分开。"""
    return tuple(get_all_schema().keys())


def match_synonyms(question: str) -> dict[str, dict[str, set[str]]]:
    """在原始问题里做子串匹配，找出命中的业务词及其目标（表/列分开）。

    必须用原始串，不能用 _tokenize 的结果：中文按 2 字切片后，
    「销售额」会变成「销售」「售额」两个碎片，三字词在 token 里根本不存在，
    拿 token 去比对必然漏。
    """
    q = question.lower()
    return {word: targets for word, targets in build_synonym_index().items() if word in q}


def synonym_targets(question: str) -> tuple[set[str], set[str]]:
    """命中的业务词指向的 (表名集, 列名集)。

    表名给选表打分用，列名只给切片用——列名是「别把这一列裁掉」的依据，
    不是「该用哪张表」的依据。
    """
    tables: set[str] = set()
    columns: set[str] = set()
    for hit in match_synonyms(question).values():
        tables |= hit["tables"]
        columns |= hit["columns"]
    return tables, columns


def _tokenize(text: str) -> list[str]:
    """把中文/英文/数字问题切成检索词。"""
    # 中文按字词切分（2 元 gram），英文按小写词
    tokens: set[str] = set()
    for zh in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(zh) <= 2:
            tokens.add(zh)
        for i in range(len(zh) - 1):
            tokens.add(zh[i : i + 2])
    for en in re.findall(r"[a-zA-Z_]+", text.lower()):
        tokens.add(en)
    return [t for t in tokens if t]


def score_table(
    question_tokens: set[str],
    table: str,
    columns: list[dict],
    syn_tables: set[str] | None = None,
) -> int:
    """计算一张表与问题的相关度：表名、列名、列注释命中数加权。

    syn_tables 是语义层命中的**表名**（不是列名）。它必须单独加权，
    不能塞进 question_tokens：`id` 这类短列名会给每张表都加分，
    排名被抹平，反而更容易漏表。
    """
    score = 0
    for tok in question_tokens:
        if tok in table.lower():
            score += 3
        for c in columns:
            if tok in c["name"].lower():
                score += 2
            if tok in (c["comment"] or "").lower():
                score += 1
    if syn_tables and table.lower() in syn_tables:
        score += SYNONYM_TABLE_BONUS
    return score


def relevant_metrics(question: str) -> dict[str, dict]:
    """按问题筛出真正相关的指标口径。

    此前 6 个指标全量注入（532 字符），问「一共有多少个用户」也要带上
    复购率、客单价、上月——这些口径既用不上，又会把模型往「是不是该算
    个指标」的方向带偏。口径是硬约束，只该在问题真的提到时才出现。
    """
    metrics = load_metrics().get("metrics") or {}
    q = question.lower()
    hit: dict[str, dict] = {}
    for name, meta in metrics.items():
        words = [name, *(meta.get("synonyms") or [])]
        # 指标名常写成「客单价 ARPU」，按空白/分隔符拆开才能被子串命中
        pieces = [p for w in words for p in re.split(r"[\s/、，,]+", w) if p]
        if any(p.lower() in q for p in pieces):
            hit[name] = meta
    return hit


def _metric_line(name: str, meta: dict) -> str:
    """一条指标压成一行：业务定义 + 可执行口径，去掉独立缩进行。"""
    definition = (meta.get("definition") or "").strip()
    formula = (meta.get("formula") or "").strip()
    if definition and formula:
        return f"- {name}: {definition} ｜ {formula}"
    return f"- {name}: {definition or formula}"


def _join_lines(kb: dict, tables: set[str]) -> list[str]:
    """只输出「两端都在本次选中表内」的 JOIN 条件。

    此前把全库关系都拼进上下文，问「有多少个用户」也附带
    order_item.product_id = product.id 这种用不上的连接。渲染成
    `a.col = b.col` 而不是 `a.col -> b.id`，是模型直接能抄进 ON 的形式。
    """
    out: list[str] = []
    for rel in kb.get("relations", []):
        a, b = rel["table"], rel["ref_table"]
        if a in tables and b in tables and a != b:
            out.append(f"{a}.{rel['column']} = {b}.{rel['ref_column']}")
    return sorted(set(out))


def _relevant_tips(tips: list[str], tables: set[str]) -> list[str]:
    """人工关系提示里，只留「有补充语义」且涉及选中表的那几条。

    schema_tips 有两种内容：
    - 「user.id 与 orders.user_id 关联」→ 和 JOIN 条件完全重复，删
    - 「…（一个用户多笔订单）」→ 括号里的基数说明是代码推不出来的（影响
      要不要 DISTINCT），值得留
    """
    kept: list[str] = []
    for tip in tips:
        mentioned = sorted(
            t for t in tables if re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}\.", tip)
        )
        if len(mentioned) < 2:
            continue
        note = re.search(r"[（(](.+?)[)）]", tip)
        if note:
            kept.append(f"{note.group(1)}（{' / '.join(mentioned)}）")
    return kept


def relevant_history_sql(question: str, tokens: set[str] | None = None) -> list[dict]:
    """历史 SQL 示例只取最相关的一条，全不相关就不给。

    示例的作用是让模型看到本项目的写法习惯（别名、GROUP BY 粒度），
    不是必须遵守的规格。两条全量注入时，多数问题与示例毫无交集，
    等于用 278 字符换零信息。
    """
    items = load_metrics().get("history_sql") or []
    if not items:
        return []
    toks = tokens if tokens is not None else set(_tokenize(question))
    best: dict | None = None
    best_score = 0
    for item in items:
        text = f"{item.get('question', '')} {item.get('sql', '')}".lower()
        score = sum(1 for t in toks if t in text)
        if score > best_score:
            best, best_score = item, score
    return [best] if best else []


def _month_hint(question: str) -> str | None:
    """问句要按月分组时补一行格式约定。

    `%Y-%m` 原本只出现在「上月」指标的口径里，按需过滤指标后这类问句
    就拿不到了。格式串虽是 MySQL 通用知识，但少一行就可能写出
    `%Y%m` / `Y-m` 这类跑不通的写法，补一行的成本远低于一次失败重写。
    """
    if any(w in question for w in ("按月", "每月", "月度", "每个月", "各月")):
        return "- 按月分组: DATE_FORMAT(<时间列>, '%Y-%m')"
    return None


def tables_in_sql(sql: str | None, known: set[str] | None = None) -> list[str]:
    """从一条 SQL 里认出它用了哪些表（按出现顺序去重）。

    多轮要拿上一轮的表做锚，而锚的来源就是上一轮那条 SQL——追问的字面里
    基本不会有表名。只认真实表名：`o.status` 里的 o 是别名，被 known 过滤掉。
    """
    if not sql:
        return []
    known = known if known is not None else set(get_all_schema())
    found: list[str] = []
    for m in re.finditer(r"(?:\bFROM|\bJOIN)\s+`?([A-Za-z_]\w*)`?", sql, re.I):
        found.append(m.group(1))
    # 带表限定的列：orders.amount -> orders
    for m in re.finditer(r"\b([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b", sql):
        found.append(m.group(1))
    return [t for t in dict.fromkeys(found) if t in known]


def _anchor_names(anchor_tables: list[str] | None, schema: dict) -> set[str]:
    """剔除锚定表里当前库不存在的名字（上一轮 SQL 引用了已删除的表）。"""
    return {t for t in (anchor_tables or ()) if t in schema}


def _with_anchors(
    related: list[tuple[str, list[dict]]],
    anchor_tables: list[str] | None,
    schema: dict,
) -> list[tuple[str, list[dict]]]:
    """把锚定表并到候选后面，不动原有的打分顺序。

    排在前面的仍是问题直接命中、得分高的表；锚定表只保证「在场」，
    不抢排序，也不参与 top_n 的截断。
    """
    anchors = [t for t in dict.fromkeys(anchor_tables or ()) if t in schema]
    if not anchors:
        return related
    picked = [t for t, _ in related]
    return related + [(t, schema[t]) for t in anchors if t not in picked]


def search_schema(question: str, top_n: int = 3,
                  anchor_tables: list[str] | None = None) -> str:
    """检索与问题相关的表 DDL + 指标口径 + 表关系 + 历史 SQL，拼成上下文文本。

    每一段都按问题过滤：只有被问到的口径、只给选中表之间的 JOIN、
    只放最相关的一条示例。全量注入会让「有多少个用户」这种问题
    也背上 1,143 字符的固定开销。

    anchor_tables：上一轮 SQL 用过的表，无条件并入候选且不裁列。
    追问（「只看英国的」「按月看」）的字面里没有表名，光靠打分一定选不到
    上一轮那张表，上下文里没有它，模型就只能无视 prev_sql 另起炉灶——
    实测带不带 prev_sql 产出的 SQL 完全相同，多轮等于没接。
    默认 None 时行为与加参数前完全一致，单轮评估与 diag 脚本不受影响。
    """
    schema = get_all_schema()
    tokens = set(_tokenize(question))
    syn_tables, syn_columns = synonym_targets(question)

    # 表级事实权重：真实/派生表优先于模拟表。提前取 kb 拿表注释。
    kb = get_schema_kb()
    fact_bonus = {
        t: FACT_BONUS[_table_fact_level(meta.get("comment", ""))]
        for t, meta in kb.get("tables", {}).items()
    }

    # 方案 B 兜底：synonym 命中的「业务列」反推持有它的表，给一个低权重分，
    # 确保该表「在场」但不抢高分排序。只反推纯业务列（amount/quantity/status），
    # 绝不反推 xxx_id 外键列——否则所有持该外键的表一起得分，维度表会被挤出去。
    extra_tables = set()
    if syn_columns:
        for t, cols in schema.items():
            col_names = {c["name"].lower() for c in cols}
            for col in syn_columns:
                if col.lower() in col_names and not col.lower().endswith("_id"):
                    extra_tables.add(t)
                    break

    # 动词兜底：退→refund、下单→orders、发货→logistics。
    # 动词是强语义，单独记 verb_tables、给高于事实权重(2)的分，模拟表也能进候选。
    verb_tables = set()
    q_lower = question.lower()
    for verb, tbl in VERB_TABLES.items():
        if verb in q_lower:
            verb_tables.add(tbl)

    def _score(name: str, cols: list[dict]) -> int:
        base = score_table(tokens, name, cols, syn_tables)
        # 列反推表给 1 分兜底：高于 0（不会被过滤），远低于同义词 5 分和字面 3 分
        if name in extra_tables and name not in syn_tables:
            base += 1
        # 动词强语义：+4 压过事实权重(2)，确保模拟表(如 logistics)也能进 top_n
        if name in verb_tables and name not in syn_tables:
            base += 4
        # 事实权重：真实/派生表 +2，模拟表 +0
        base += fact_bonus.get(name, 0)
        return base

    # 同分时事实表优先（fact_bonus 作 tie-break），不回落字母序
    ranked = sorted(
        schema.items(),
        key=lambda kv: (_score(*kv), fact_bonus.get(kv[0], 0)),
        reverse=True,
    )
    related = [(t, cols) for t, cols in ranked[:top_n] if _score(t, cols) > 0]
    if not related:
        related = ranked[: min(top_n, len(ranked))]  # 兜底：全库表太少时给前 N 张
    related = _with_anchors(related, anchor_tables, schema)

    # 切片词 = 检索词 + 指标口径依赖的列。判分要准，切片宁多不少：
    # 少了 amount，「销售额」这条就只能拿一张没有金额列的表去写 SQL。
    slice_tokens = tokens | syn_tables | syn_columns
    # 闭包补进来的桥接表也算「已选中」，否则它们与外层表的 JOIN 条件会被漏掉
    selected = schema_kb.join_closure(kb, [t for t, _ in related])
    ddl = schema_kb.slice_ddl(
        kb, selected, tokens=slice_tokens, with_closure=False,
        full_tables=_anchor_names(anchor_tables, schema),
    )

    lines: list[str] = ["【相关表结构】", ddl, ""]

    metrics = load_metrics()
    picked = relevant_metrics(question)
    month_hint = _month_hint(question)
    if picked or month_hint:
        lines.append("【指标口径（必须遵守）】")
        lines.extend(_metric_line(n, m) for n, m in picked.items())
        if month_hint:
            lines.append(month_hint)
        lines.append("")

    join_lines = _join_lines(kb, set(selected))
    tips = _relevant_tips(metrics.get("schema_tips") or [], set(selected))
    if join_lines or tips:
        lines.append("【表关系】")
        lines.extend(f"- {x}" for x in join_lines)
        lines.extend(f"- {x}" for x in tips)
        lines.append("")

    examples = relevant_history_sql(question, tokens)
    if examples:
        lines.append("【历史 SQL 示例】")
        lines.extend(f"- {item['question']}: {item['sql']}" for item in examples)

    return "\n".join(lines).rstrip()


def fuzzy_match_table(name: str, threshold: float = 0.6) -> list[str]:
    """表不存在时：从真实表名中做模糊匹配（包含 + 编辑距离）。"""
    from difflib import get_close_matches

    tables = list(get_all_schema().keys())
    lowered = name.lower()
    # 1) 包含匹配
    contains = [t for t in tables if lowered in t.lower() or t.lower() in lowered]
    # 2) 编辑距离
    close = get_close_matches(name, tables, n=3, cutoff=threshold)
    return list(dict.fromkeys(contains + close))


def fuzzy_match_column(table: str, name: str, threshold: float = 0.6) -> list[str]:
    """字段不存在时：从指定表的真实列中模糊匹配候选。"""
    from difflib import get_close_matches

    schema = get_all_schema()
    cols = [c["name"] for c in schema.get(table, [])]
    lowered = name.lower()
    contains = [c for c in cols if lowered in c.lower() or c.lower() in lowered]
    close = get_close_matches(name, cols, n=3, cutoff=threshold)
    return list(dict.fromkeys(contains + close))


def format_schema_for_prompt() -> str:
    """全量 Schema 文本（用于消融基线 C 模式 / GET /api/schema）。

    不裁剪，但用知识库渲染：表注释、行数、枚举取值都带上。
    C 版和 D 版必须看到同样质量的表结构，否则两者之差就不再是
    「有没有工具和检索」，而是「谁的表结构信息更全」，消融结论会失真。
    """
    kb = get_schema_kb()
    return schema_kb.slice_ddl(kb, list(kb.get("tables", {})), tokens=None, with_closure=False)
