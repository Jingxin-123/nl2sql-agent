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
        table_targets = _tables_in(formula)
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


def search_schema(question: str, top_n: int = 3) -> str:
    """检索与问题相关的表 DDL + 指标口径 + 历史 SQL，拼成上下文文本。"""
    schema = get_all_schema()
    tokens = set(_tokenize(question))
    syn_tables, syn_columns = synonym_targets(question)

    def _score(name: str, cols: list[dict]) -> int:
        return score_table(tokens, name, cols, syn_tables)

    ranked = sorted(schema.items(), key=lambda kv: _score(*kv), reverse=True)
    related = [(t, cols) for t, cols in ranked[:top_n] if _score(t, cols) > 0]
    if not related:
        related = ranked[: min(top_n, len(ranked))]  # 兜底：全库表太少时给前 N 张

    # 切片词 = 检索词 + 指标口径依赖的列。判分要准，切片宁多不少：
    # 少了 amount，「销售额」这条就只能拿一张没有金额列的表去写 SQL。
    slice_tokens = tokens | syn_tables | syn_columns
    ddl = schema_kb.slice_ddl(get_schema_kb(), [t for t, _ in related], tokens=slice_tokens)

    lines: list[str] = ["【相关表结构】", ddl, ""]

    metrics = load_metrics()
    if metrics.get("metrics"):
        lines.append("【指标口径（业务定义，生成 SQL 时必须遵守）】")
        for name, meta in metrics["metrics"].items():
            lines.append(f"- {name}: {meta.get('definition', '')}")
            if meta.get("formula"):
                lines.append(f"  口径 SQL: {meta['formula']}")
        lines.append("")

    if metrics.get("schema_tips"):
        lines.append("【表关系提示】")
        lines.extend(f"- {tip}" for tip in metrics["schema_tips"])
        lines.append("")

    if metrics.get("history_sql"):
        lines.append("【历史 SQL 示例（风格参考）】")
        for item in metrics["history_sql"]:
            lines.append(f"- 问题: {item['question']}\n  SQL: {item['sql']}")
        lines.append("")

    relations = infer_relations(schema)
    if relations:
        lines.append("【自动推断的 JOIN 关系】")
        lines.extend(f"- {rel}" for rel in relations)

    return "\n".join(lines)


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
