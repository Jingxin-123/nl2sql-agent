"""模块 6：DDL 知识库（Schema 提取 + 切片）。

现有 `schema_retriever` 的能力边界（实测确认）：
- 只查 `information_schema.COLUMNS`，表注释、索引、低基数列取值全都没读
  —— 数据库里明明有（"订单表"、"status ∈ {paid, refunded}"），白白浪费
- 切片粒度是「整张表」，列多的时候直接撑爆上下文
- 命中两张表后不会补 JOIN 桥接表：比如命中 category 和 orders，
  但真正连接它们的是 product（category.id <- product.category_id），
  不补进来 SQL 根本写不出正确的 JOIN
- 没有落盘快照，schema 变了无法感知

本模块负责把「原始元数据」提炼成「可切片的知识库」，只做数据层，不改检索行为：
1. 提取：表注释 + 列 + 索引 + 主外键 + 低基数列枚举值 + 行数量级
2. 落盘：JSON 快照 + 指纹，支持 diff 做 schema drift 检测
3. 切片：列级裁剪（只保留相关列 + 主键外键）+ JOIN 路径闭包

关于外键：本库 `KEY_COLUMN_USAGE` 为空（一个外键约束都没建），
所以真实外键和命名推断两条路都要走，输出时标注来源，避免把推断当事实。

运行：python scripts/build_schema_kb.py
"""
import hashlib
import json
import re
from datetime import datetime
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable

from app.config import settings
from app.db import get_readonly_conn

KB_PATH = Path(__file__).resolve().parent.parent / "data" / "schema_kb.json"

# 只对这些类型做枚举采样：数值/时间/文本大字段采不出有意义的枚値
ENUM_TYPES = {"char", "varchar", "tinyint", "smallint", "enum"}
# 枚举值最多列几个，超过说明不是枚举而是主数据/自由文本
DEFAULT_MAX_CARDINALITY = 12

# 列级切片时，无论是否命中都要保留的列（主键/外键）
ALWAYS_KEEP_KEYS = {"PRI"}
# 时间列是通用过滤维度（"上月""昨天""最近30天"），一律保留
DATETIME_TYPES = {"datetime", "date", "timestamp", "time"}
# 数值型的「度量列」一律保留，绝不参与裁剪。
# 真实踩过：问「每个商品的累计销量」，order_item 被裁到只剩 id / product_id，
# quantity 因为注释写的是「数量」、问题里是「销量」，2-gram 命不中就被删了。
# 模型看不到任何数量列，只能去 orders 数订单条数，产出 COUNT(orders.id) —— 全错。
# 度量列是聚合的对象，数量又少，为省几十 token 裁掉它是纯粹的负收益。
MEASURE_TYPES = {
    "int", "integer", "bigint", "smallint", "mediumint", "tinyint",
    "decimal", "numeric", "float", "double", "real", "bit",
}


def _q(name: str) -> str:
    """反引号包裹标识符（user 是 MySQL 保留字）。"""
    return "`" + str(name).replace("`", "``") + "`"


# ---------- 1. 提取 ----------

def extract_tables(conn, db_name: str) -> dict[str, dict]:
    """表级元数据：表注释、引擎、行数估算。

    行数用 TABLE_ROWS（InnoDB 估算值，非精确）；为 0 时补一次 COUNT(*)，
    因为新建/刚导入的表统计信息常是 0，而"这张表有多少行"直接影响
    模型要不要加 LIMIT、要不要走聚合。
    """
    sql = """
        SELECT TABLE_NAME, TABLE_COMMENT, TABLE_ROWS, ENGINE
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME
    """
    with conn.cursor() as cur:
        cur.execute(sql, (db_name,))
        rows = cur.fetchall()

    out: dict[str, dict] = {}
    for r in rows:
        name = r["TABLE_NAME"]
        row_count = int(r["TABLE_ROWS"] or 0)
        estimated = True
        if row_count == 0:
            try:
                with conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) AS n FROM {_q(name)}")
                    row_count = int(cur.fetchone()["n"])
                estimated = False
            except Exception:
                row_count = 0
        out[name] = {
            "comment": (r["TABLE_COMMENT"] or "").strip(),
            "engine": r["ENGINE"] or "",
            "row_count": row_count,
            "row_count_estimated": estimated,
        }
    return out


def extract_columns(conn, db_name: str) -> dict[str, list[dict]]:
    """列级元数据：类型、可空、键、默认值、注释。"""
    sql = """
        SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE,
               COLUMN_KEY, COLUMN_DEFAULT, COLUMN_COMMENT, DATA_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME, ORDINAL_POSITION
    """
    with conn.cursor() as cur:
        cur.execute(sql, (db_name,))
        rows = cur.fetchall()

    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["TABLE_NAME"], []).append({
            "name": r["COLUMN_NAME"],
            "type": r["COLUMN_TYPE"],
            "data_type": (r["DATA_TYPE"] or "").lower(),
            "nullable": r["IS_NULLABLE"] == "YES",
            "key": r["COLUMN_KEY"] or "",
            "default": r["COLUMN_DEFAULT"],
            "comment": (r["COLUMN_COMMENT"] or "").strip(),
            "enums": None,
        })
    return out


def extract_foreign_keys(conn, db_name: str) -> list[dict]:
    """真实外键约束。本库为空（没建约束），生产库通常有。"""
    sql = """
        SELECT TABLE_NAME, COLUMN_NAME, CONSTRAINT_NAME,
               REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
        FROM information_schema.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
        ORDER BY TABLE_NAME, COLUMN_NAME
    """
    with conn.cursor() as cur:
        cur.execute(sql, (db_name,))
        rows = cur.fetchall()
    return [
        {
            "table": r["TABLE_NAME"],
            "column": r["COLUMN_NAME"],
            "ref_table": r["REFERENCED_TABLE_NAME"],
            "ref_column": r["REFERENCED_COLUMN_NAME"],
            "constraint": r["CONSTRAINT_NAME"],
            "source": "constraint",
        }
        for r in rows
    ]


def extract_indexes(conn, db_name: str) -> dict[str, list[dict]]:
    """索引。联合索引按 SEQ_IN_INDEX 合并成一条。"""
    sql = """
        SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
    """
    with conn.cursor() as cur:
        cur.execute(sql, (db_name,))
        rows = cur.fetchall()

    grouped: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (r["TABLE_NAME"], r["INDEX_NAME"])
        if key not in grouped:
            grouped[key] = {
                "name": r["INDEX_NAME"],
                "unique": not int(r["NON_UNIQUE"]),
                "columns": [],
            }
        grouped[key]["columns"].append(r["COLUMN_NAME"])

    out: dict[str, list[dict]] = {}
    for (table, _), idx in grouped.items():
        out.setdefault(table, []).append(idx)
    return out


def _should_sample_enum(row_count: int, cardinality: int, max_card: int) -> bool:
    """判断一列该不该采枚举值。

    关键是把「枚举列」和「主数据列」分开：
    - orders.status: 2 个值 / 500 行 -> 枚举，必须告诉模型
    - category.name: 5 个值 / 5 行  -> 这是主数据（类目清单），不是枚举
    规则：基数足够小，且远小于行数（< 50%）。
    """
    if cardinality == 0 or cardinality > max_card:
        return False
    if row_count and cardinality >= row_count * 0.5:
        return False
    return True


def extract_enum_values(
    conn,
    columns: dict[str, list[dict]],
    row_counts: dict[str, int],
    max_card: int = DEFAULT_MAX_CARDINALITY,
) -> int:
    """给低基数列补充真实取值，就地写入 columns 的 enums 字段。返回采样列数。

    这是整份知识库里 ROI 最高的一块：
    metrics.yaml 说「销售额 = status='paid' 的订单」，但模型不知道
    有 paid 这个值，也不知道还有 refunded，只能靠猜。
    """
    sampled = 0
    for table, cols in columns.items():
        row_count = row_counts.get(table, 0)
        for col in cols:
            if col["data_type"] not in ENUM_TYPES:
                continue
            if col["name"].endswith("_id"):
                continue  # 外键列不采样
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT COUNT(DISTINCT {_q(col['name'])}) AS n FROM {_q(table)}"
                    )
                    card = int(cur.fetchone()["n"] or 0)
                    if not _should_sample_enum(row_count, card, max_card):
                        continue
                    cur.execute(
                        f"SELECT DISTINCT {_q(col['name'])} AS v FROM {_q(table)} LIMIT %s",
                        (max_card,),
                    )
                    vals = [str(r["v"]) for r in cur.fetchall() if r["v"] is not None]
            except Exception:
                continue
            if vals:
                col["enums"] = sorted(vals)
                sampled += 1
    return sampled


def infer_naming_relations(columns: dict[str, list[dict]]) -> list[dict]:
    """按 `xxx_id -> xxx.id` 命名约定推断关系。

    本库没有外键约束，这是唯一的 JOIN 信息来源，不能砍。
    输出里标 source=naming，和真实约束区分开。
    """
    tables = set(columns)
    out: list[dict] = []
    for table, cols in columns.items():
        for c in cols:
            m = re.fullmatch(r"(.+)_id", c["name"])
            if not m:
                continue
            ref = m.group(1)
            if ref in tables and ref != table:
                out.append({
                    "table": table,
                    "column": c["name"],
                    "ref_table": ref,
                    "ref_column": "id",
                    "constraint": None,
                    "source": "naming",
                })
    return out


def build(
    conn=None,
    db_name: str | None = None,
    sample_enums: bool = True,
    max_card: int = DEFAULT_MAX_CARDINALITY,
) -> dict:
    """构建完整知识库。返回可直接 json.dump 的 dict。"""
    own_conn = conn is None
    conn = conn or get_readonly_conn()
    db_name = db_name or settings.db_name
    try:
        tables = extract_tables(conn, db_name)
        columns = extract_columns(conn, db_name)
        fks = extract_foreign_keys(conn, db_name)
        indexes = extract_indexes(conn, db_name)

        # 表只保留在 COLUMNS 里真实存在的（视图/临时表过滤）
        tables = {t: meta for t, meta in tables.items() if t in columns}

        row_counts = {t: meta["row_count"] for t, meta in tables.items()}
        sampled = extract_enum_values(conn, columns, row_counts, max_card) if sample_enums else 0
    finally:
        if own_conn:
            conn.close()

    # 真实外键和命名推断合并：同一 (表, 列) 以约束为准
    naming = infer_naming_relations(columns)
    seen = {(f["table"], f["column"]) for f in fks}
    relations = list(fks) + [r for r in naming if (r["table"], r["column"]) not in seen]

    for table in tables:
        tables[table]["columns"] = columns.get(table, [])
        tables[table]["indexes"] = indexes.get(table, [])
        tables[table]["foreign_keys"] = [
            r for r in relations if r["table"] == table
        ]

    kb = {
        "version": 1,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "db_name": db_name,
        "tables": tables,
        "relations": relations,
        "stats": {
            "table_count": len(tables),
            "column_count": sum(len(c) for c in columns.values()),
            "relation_count": len(relations),
            "enum_sampled_columns": sampled,
        },
    }
    kb["fingerprint"] = fingerprint(kb)
    return kb


# ---------- 2. 落盘与版本 ----------

def fingerprint(kb: dict) -> str:
    """结构指纹：只对表名+列名+类型做哈希，改名/加列/改类型才会变。

    不含注释和行数——那些变动频繁，不该触发"结构变了"。
    """
    lines: list[str] = []
    for t in sorted(kb.get("tables", {})):
        cols = kb["tables"][t].get("columns", [])
        lines.append(t + "|" + ",".join(f"{c['name']}:{c['type']}" for c in cols))
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:12]


def save(kb: dict, path: Path | str = KB_PATH) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(kb, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load(path: Path | str = KB_PATH) -> dict | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


@lru_cache(maxsize=1)
def load_cached() -> dict | None:
    return load()


def diff(old: dict | None, new: dict) -> dict:
    """对比两份知识库，用于 schema drift 检测。

    只关心结构变化（表/列的增删改类型），注释和行数变化不报。
    """
    result: dict[str, Any] = {
        "fingerprint_changed": True,
        "added_tables": [],
        "removed_tables": [],
        "changed_tables": {},
    }
    if not old:
        result["note"] = "无历史快照，视为首次构建"
        return result
    if old.get("fingerprint") == new.get("fingerprint"):
        result["fingerprint_changed"] = False
        return result

    old_t, new_t = old.get("tables", {}), new.get("tables", {})
    result["added_tables"] = sorted(set(new_t) - set(old_t))
    result["removed_tables"] = sorted(set(old_t) - set(new_t))

    for t in sorted(set(old_t) & set(new_t)):
        old_cols = {c["name"]: c["type"] for c in old_t[t].get("columns", [])}
        new_cols = {c["name"]: c["type"] for c in new_t[t].get("columns", [])}
        added = sorted(set(new_cols) - set(old_cols))
        removed = sorted(set(old_cols) - set(new_cols))
        retyped = {
            c: f"{old_cols[c]} -> {new_cols[c]}"
            for c in set(old_cols) & set(new_cols)
            if old_cols[c] != new_cols[c]
        }
        if added or removed or retyped:
            result["changed_tables"][t] = {
                "added_columns": added,
                "removed_columns": removed,
                "retyped_columns": retyped,
            }
    return result


# ---------- 3. 切片 ----------

def build_adjacency(kb: dict) -> dict[str, set[str]]:
    """把 relations 摊成无向邻接表（JOIN 两个方向都成立）。"""
    graph: dict[str, set[str]] = {t: set() for t in kb.get("tables", {})}
    for r in kb.get("relations", []):
        a, b = r["table"], r["ref_table"]
        if a in graph and b in graph and a != b:
            graph[a].add(b)
            graph[b].add(a)
    return graph


def _shortest_path(graph: dict[str, set[str]], start: str, goal: str) -> list[str]:
    """BFS 最短路。表数量级很小，无需优化。"""
    if start == goal:
        return [start]
    prev: dict[str, str] = {start: start}
    queue = [start]
    while queue:
        cur = queue.pop(0)
        for nxt in sorted(graph.get(cur, ())):
            if nxt in prev:
                continue
            prev[nxt] = cur
            if nxt == goal:
                path = [goal]
                while path[-1] != start:
                    path.append(prev[path[-1]])
                return list(reversed(path))
            queue.append(nxt)
    return []


def join_closure(kb: dict, table_names: Iterable[str]) -> list[str]:
    """补全 JOIN 桥接表。

    命中 {category, orders} 时，真正连接两者的是 product：
    category.id <- product.category_id、product.id <- orders.product_id。
    不补进来，模型拿着两张表也写不出 JOIN。
    """
    graph = build_adjacency(kb)
    selected = [t for t in dict.fromkeys(table_names) if t in graph]
    if len(selected) < 2:
        return selected

    result = set(selected)
    for a, b in combinations(sorted(selected), 2):
        path = _shortest_path(graph, a, b)
        if path:
            result |= set(path)
    # 保持原顺序在前，补进来的桥接表在后
    extra = sorted(result - set(selected))
    return selected + extra


def _column_hits(col: dict, tokens: set[str], synonyms: dict[str, str]) -> bool:
    """列是否与问题相关：列名/注释命中 token，或列同义词命中。"""
    name = col["name"].lower()
    comment = (col.get("comment") or "").lower()
    for tok in tokens:
        if tok in name or tok in comment:
            return True
    for alias, real in (synonyms or {}).items():
        if alias in tokens and str(real).lower() == name:
            return True
    return False


def slice_table(
    meta: dict,
    tokens: set[str] | None = None,
    synonyms: dict[str, str] | None = None,
    min_cols: int = 4,
) -> str:
    """把一张表渲染成带裁剪的 DDL 文本。

    裁剪规则：主键、外键、时间列、带枚举值的列必留；列名/注释命中 token 的留下；
    其余裁掉。不做事后补齐——补进来的只能是任意无关列，反而制造噪声。

    min_cols 只用来决定「这张表要不要裁」：列本来就少时不裁，避免小表被切碎。
    tokens 为 None 表示不裁剪。
    """
    cols: list[dict] = meta.get("columns", [])
    fk_cols = {fk["column"] for fk in meta.get("foreign_keys", [])}
    kept = cols
    dropped = 0

    if tokens and len(cols) > min_cols:
        picked: list[dict] = []
        for c in cols:
            # 必留：主键、外键（JOIN 要用）、时间列（过滤维度）、带枚举值的列
            # （枚举列几乎都是 WHERE 的候选，且"销售额"这类口径就依赖 status='paid'，
            #  裁掉它会让模型不知道该怎么算）、数值度量列（聚合的对象）
            always = (
                c["key"] in ALWAYS_KEEP_KEYS
                or c["name"] in fk_cols
                or c.get("data_type") in DATETIME_TYPES
                or c.get("data_type") in MEASURE_TYPES
                or bool(c.get("enums"))
            )
            if always or _column_hits(c, tokens, synonyms or {}):
                picked.append(c)
        if not picked:
            picked = cols[:min_cols]  # 极端兜底：一列都没命中时给前几列
        kept = picked
        dropped = len(cols) - len(kept)

    header = f"CREATE TABLE {_q(meta.get('name', ''))} ("
    comment = meta.get("comment") or ""
    bits = []
    if comment:
        bits.append(comment)
    row_count = meta.get("row_count")
    if row_count is not None:
        bits.append(f"约 {row_count} 行" + ("（估算）" if meta.get("row_count_estimated") else ""))
    if dropped:
        bits.append(f"共 {len(cols)} 列，已裁剪至 {len(kept)} 列")
    if bits:
        header += f"  -- {'，'.join(bits)}"

    lines = [header]
    for c in kept:
        parts = [f"  {_q(c['name'])} {c['type']}"]
        if c["key"] == "PRI":
            parts.append("PRIMARY KEY")
        elif c["key"] == "UNI":
            parts.append("UNIQUE")
        if not c.get("nullable", True):
            parts.append("NOT NULL")
        # 逗号必须在注释之前：写成 "NOT NULL -- 注释," 会把逗号一起注释掉，
        # 生成的 DDL 直接是语法错误，模型照抄就更糟
        line = " ".join(parts) + ","
        trailing = []
        if c.get("comment"):
            trailing.append(c["comment"])
        if c.get("enums"):
            trailing.append(f"[取值: {' / '.join(c['enums'])}]")
        if trailing:
            line += "  -- " + " ".join(trailing)
        lines.append(line)
    lines.append(")")

    # 索引 / 外键是"怎么写 JOIN、能不能走索引"的关键，单独列出来更省 token。
    # 但必须过滤掉引用了被裁列的项：只剩半截的索引信息比没有更糟，
    # 模型会以为能走 idx_price 而写出不存在的列。
    kept_names = {c["name"] for c in kept}
    idxs = [
        i for i in (meta.get("indexes") or [])
        if all(col in kept_names for col in i["columns"])
    ]
    if idxs:
        # 只给「哪些列有索引」：模型不会去写索引名，但会关心某列能不能过滤。
        # 带索引名渲染（idx_user(user_id)）时每张表多花约 75 字符买零信息。
        # PRIMARY 跳过——主键已经在列定义里标了。
        cols = [
            f"{c}[唯一]" if i["unique"] else c
            for i in idxs if i["name"] != "PRIMARY"
            for c in i["columns"]
        ]
        if cols:
            lines.append(f"-- 索引列: {', '.join(dict.fromkeys(cols))}")
    fks = [fk for fk in (meta.get("foreign_keys") or []) if fk["column"] in kept_names]
    if fks:
        rendered = ", ".join(
            f"{fk['column']} -> {fk['ref_table']}.{fk['ref_column']}"
            + ("" if fk.get("source") == "constraint" else "(命名推断)")
            for fk in fks
        )
        lines.append(f"-- 外键: {rendered}")

    return "\n".join(lines)


def slice_ddl(
    kb: dict,
    table_names: Iterable[str],
    tokens: set[str] | None = None,
    synonyms: dict[str, str] | None = None,
    with_closure: bool = True,
    full_tables: Iterable[str] | None = None,
) -> str:
    """多表切片。默认先补 JOIN 桥接表，再逐表裁剪渲染。

    full_tables：这些表不裁列。给多轮场景的「锚定表」用——上一轮 SQL 用过
    的表，本轮要拿它做增量修改。裁掉一列，模型就会以为上一轮那个列不存在，
    于是放弃增量、重新另造一张表，prev_sql 白给。
    """
    names = list(table_names)
    if with_closure:
        names = join_closure(kb, names)
    tables = kb.get("tables", {})
    full = set(full_tables or ())
    chunks: list[str] = []
    for n in names:
        if n not in tables:
            continue
        meta = dict(tables[n], name=n)  # 表名本身不存在 columns 里，补上
        chunks.append(slice_table(meta, None if n in full else tokens, synonyms))
    return "\n\n".join(chunks)


def summary(kb: dict) -> str:
    """人读的摘要，给 CLI 用。"""
    s = kb.get("stats", {})
    lines = [
        f"数据库 {kb.get('db_name')} | 指纹 {kb.get('fingerprint')} | "
        f"{s.get('table_count', 0)} 表 / {s.get('column_count', 0)} 列 / "
        f"{s.get('relation_count', 0)} 关系 / {s.get('enum_sampled_columns', 0)} 列采到枚举值"
    ]
    for t, meta in kb.get("tables", {}).items():
        enum_cols = [c for c in meta.get("columns", []) if c.get("enums")]
        flag = f"  枚举: {', '.join(c['name'] for c in enum_cols)}" if enum_cols else ""
        lines.append(
            f"  {t:12s} {len(meta.get('columns', [])):2d} 列  "
            f"约 {meta.get('row_count', 0):5d} 行  "
            f"{len(meta.get('indexes', []))} 索引  {meta.get('comment') or '(无注释)'}{flag}"
        )
    return "\n".join(lines)
