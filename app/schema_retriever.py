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

from app.config import settings
from app.db import get_readonly_conn

METRICS_YAML = Path(__file__).resolve().parent.parent / "data" / "metrics.yaml"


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


def table_to_ddl(table: str, columns: list[dict]) -> str:
    """把一张表的元数据渲染成精简 DDL 文本，喂给 LLM。"""
    lines = [f"CREATE TABLE {table} ("]
    for c in columns:
        pk = " PRIMARY KEY" if c["key"] == "PRI" else ""
        comment = f" -- {c['comment']}" if c["comment"] else ""
        lines.append(f"  {c['name']} {c['type']}{pk},{comment}")
    lines.append(")")
    return "\n".join(lines)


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


@lru_cache(maxsize=1)
def build_synonym_index() -> dict[str, set[str]]:
    """把语义层编译成 {业务词: {表名或列名}} 的反查表。

    此前 metrics.yaml 的 synonyms 只被当作文本拼进 prompt，从未参与打分，
    所以「销售额」这类核心指标命不中 orders 表，得 0 分后被过滤掉。
    """
    index: dict[str, set[str]] = {}

    def add(word: str, target: str) -> None:
        w = (word or "").strip().lower()
        if w:
            index.setdefault(w, set()).add(target)

    metrics = load_metrics()
    for name, meta in (metrics.get("metrics") or {}).items():
        tables = _tables_in(meta.get("formula", ""))
        # 指标名本身也当作同义词：用户说「销售额」，与 synonyms 里的词等价
        for word in [name, *(meta.get("synonyms") or [])]:
            # 指标名常写成「客单价 ARPU」，按空白/分隔符拆开才能被子串命中
            for piece in re.split(r"[\s/、，,]+", word):
                for table in tables:
                    add(piece, table)

    for word, column in (metrics.get("column_synonyms") or {}).items():
        add(word, column)

    return index


def match_synonyms(question: str) -> dict[str, set[str]]:
    """在原始问题里做子串匹配，找出命中的业务词及其目标。

    必须用原始串，不能用 _tokenize 的结果：中文按 2 字切片后，
    「销售额」会变成「销售」「售额」两个碎片，三字词在 token 里根本不存在，
    拿 token 去比对必然漏。
    """
    q = question.lower()
    return {word: targets for word, targets in build_synonym_index().items() if word in q}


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


def score_table(question_tokens: set[str], table: str, columns: list[dict]) -> int:
    """计算一张表与问题的相关度：表名、列名、列注释命中数加权。"""
    score = 0
    for tok in question_tokens:
        if tok in table.lower():
            score += 3
        for c in columns:
            if tok in c["name"].lower():
                score += 2
            if tok in (c["comment"] or "").lower():
                score += 1
    return score


def search_schema(question: str, top_n: int = 3) -> str:
    """检索与问题相关的表 DDL + 指标口径 + 历史 SQL，拼成上下文文本。"""
    schema = get_all_schema()
    tokens = set(_tokenize(question))

    ranked = sorted(
        schema.items(), key=lambda kv: score_table(tokens, kv[0], kv[1]), reverse=True
    )
    related = ranked[:top_n]
    # 相关度 0 的表不喂给 LLM；避免无关表噪音
    related = [(t, cols) for t, cols in related if score_table(tokens, t, cols) > 0]
    if not related:
        related = ranked[: min(top_n, len(ranked))]  # 兜底：全库表太少时给前 N 张

    lines: list[str] = ["【相关表结构】"]
    for t, cols in related:
        lines.append(table_to_ddl(t, cols))
        lines.append("")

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
    """全量 Schema 文本（用于消融基线 A 模式 / GET /api/schema）。"""
    schema = get_all_schema()
    lines: list[str] = []
    for t, cols in schema.items():
        lines.append(table_to_ddl(t, cols))
        lines.append("")
    return "\n".join(lines)
