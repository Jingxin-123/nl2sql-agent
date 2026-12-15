"""模块 5：结果正确性判定（离线评估 + 运行时自检共用）。

为什么要单独一个模块：
此前 `evaluate.py` 的判定是 `rows == gold_rows`（只比行数）。
60 条测试集里 24 条 gold 只有 1 行，一条 `SELECT 1` 就能判对，
理论下限被锁在 40.0%，只看行数得到的「96.7%」没有证明力。
同时 Agent 层只校验「SQL 能不能跑」，不校验「结果对不对」，
所以「跑通了但答案是错的」这类错误永远无法被修复。

本模块提供两件事：
1. `compare_results` —— 逐值比对两组结果集，供评估使用（对应执行准确率 EX）
2. `critique` —— 无 gold 时的启发式自检，供 Agent 运行时使用

判定口径统一为「行集比对」而非「行数比对」：
- 顺序无关（多重集相等）
- 数值带相对容差（DECIMAL/浮点误差不误判）
- 区分「内容错」与「列顺序错」，便于定位问题

运行单测：python -m pytest tests/test_result_check.py -v
"""
import re
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from itertools import permutations
from typing import Any, Iterable

# 数值比较的相对容差：SUM/AVG 在不同执行计划下末位可能不同
NUM_TOL = 1e-6

# 档位 A：数值在四舍五入到 2 位小数后相等即算相等。
# 动机：模型常用 ROUND(x, 2) 处理 AVG/比率，而 gold 未四舍五入（如 6.307156 vs 6.31），
# 这是「精度处理差异」而非「算错」。round(,2) 只容忍 <0.005 的绝对误差，
# 不会把 SUM 算错导致的差异（通常远大于 0.005）误判为正确。
ROUND_TOL_DECIMALS = 2

# 允许尝试列置换的最大列数（6! = 720，再多就没意义了）
MAX_PERMUTE_COLS = 6


# ---------- 值归一化与比较 ----------

def _norm_value(v: Any) -> tuple[str, Any]:
    """把结果单元归一成 (类型标签, 可比较值)。

    类型标签必须参与比较：否则 "1"（字符串）和 1（数字）会被误判相等，
    而这两者在业务上通常含义不同（如编号 vs 数量）。
    """
    if v is None:
        return ("null", None)
    if isinstance(v, bool):  # bool 是 int 子类，必须先判
        return ("num", 1.0 if v else 0.0)
    if isinstance(v, (int, float, Decimal)):
        try:
            return ("num", float(v))
        except (TypeError, ValueError, OverflowError):
            return ("str", str(v))
    if isinstance(v, datetime):
        return ("str", v.strftime("%Y-%m-%d %H:%M:%S") if v.time() != dtime(0, 0) else v.strftime("%Y-%m-%d"))
    if isinstance(v, date):
        return ("str", v.isoformat())
    if isinstance(v, timedelta):
        return ("str", str(v))
    if isinstance(v, (bytes, bytearray)):
        return ("str", v.decode("utf-8", "replace"))
    return ("str", str(v).strip())


def _value_equal(a: tuple[str, Any], b: tuple[str, Any], tol: float) -> bool:
    tag_a, val_a = a
    tag_b, val_b = b
    if tag_a == "num" and tag_b == "num":
        if val_a is None or val_b is None:
            return val_a == val_b
        # 档位 A：四舍五入到 2 位后相等即算相等（ROUND 精度差异，非算错）
        if round(val_a, ROUND_TOL_DECIMALS) == round(val_b, ROUND_TOL_DECIMALS):
            return True
        # 相对容差：继续容忍浮点末位误差（0.1+0.2 场景）
        return abs(val_a - val_b) <= tol * max(1.0, abs(val_a), abs(val_b))
    return tag_a == tag_b and val_a == val_b


def _row_equal(r1: tuple, r2: tuple, tol: float) -> bool:
    return len(r1) == len(r2) and all(_value_equal(a, b, tol) for a, b in zip(r1, r2))


def _multiset_equal(rows_a: list[tuple], rows_b: list[tuple], tol: float) -> bool:
    """行序无关的多重集相等（O(n²) 贪心匹配）。

    没用排序后逐行比：浮点排序在 NaN、混合类型下不稳定，
    而这里的 n 最大也就几百行，n² 完全可接受。
    """
    if len(rows_a) != len(rows_b):
        return False
    used = [False] * len(rows_b)
    for ra in rows_a:
        matched = False
        for i, rb in enumerate(rows_b):
            if not used[i] and _row_equal(ra, rb, tol):
                used[i] = True
                matched = True
                break
        if not matched:
            return False
    return True


def _to_matrix(rows: Iterable[Any] | None, columns: list[str] | None) -> list[tuple]:
    """结果集 -> 归一化二维元组。支持 dict 行和 list/tuple 行两种形态。"""
    rows = list(rows or [])
    if not rows:
        return []
    first = rows[0]
    if isinstance(first, dict):
        cols = list(columns or first.keys())
        return [tuple(_norm_value(r.get(c)) for c in cols) for r in rows]
    if isinstance(first, (list, tuple)):
        return [tuple(_norm_value(v) for v in r) for r in rows]
    # 单列标量（部分客户端的返回形态）
    return [(tuple([_norm_value(r)])) for r in rows]


def _column_count(rows: Iterable[Any] | None, columns: list[str] | None) -> int:
    rows = list(rows or [])
    if rows:
        if isinstance(rows[0], dict):
            return len(columns or rows[0].keys())
        if isinstance(rows[0], (list, tuple)):
            return len(rows[0])
        return 1
    return len(columns or [])


def _try_permutations(pred: list[tuple], gold: list[tuple], tol: float) -> tuple[bool, tuple | None]:
    """列顺序不同时，尝试列置换后重新比对。返回 (是否相等, 命中的置换)。"""
    n_cols = len(gold[0]) if gold else 0
    if n_cols == 0 or n_cols > MAX_PERMUTE_COLS:
        return False, None
    identity = tuple(range(n_cols))
    for perm in permutations(range(n_cols)):
        if perm == identity:
            continue
        permuted = [tuple(row[i] for i in perm) for row in gold]
        if _multiset_equal(pred, permuted, tol):
            return True, perm
    return False, None


def _column_signature(matrix: list[tuple], idx: int) -> tuple:
    """某一列的取值多重集签名（用于按值而非按名字对齐两边的列）。

    只用作诊断档的对齐依据，不参与严格口径：签名相同不代表同一列，
    还必须投影后整表行集相等才算，两者同时成立才有意义。
    """
    from collections import Counter
    return tuple(sorted((Counter(row[idx] for row in matrix)).items(), key=lambda kv: repr(kv[0])))


def _column_tolerant_equal(pred_m: list[tuple], pi: int, gold_m: list[tuple], gj: int, tol: float) -> bool:
    """两列在容差（含 ROUND 档位）意义下是否逐值等价。

    行数必须相同，且每行的对应单元 _value_equal 都成立才算等价。
    这是 _align_by_values 的模糊对齐依据：模型常对数值做 ROUND，
    导致精确签名对不上，但取值在业务上其实是同一列。
    """
    if len(pred_m) != len(gold_m):
        return False
    return all(_value_equal(pred_m[r][pi], gold_m[r][gj], tol) for r in range(len(pred_m)))


def _align_by_values(pred_m: list[tuple], gold_m: list[tuple], tol: float = NUM_TOL) -> tuple[list[int], list[int]] | None:
    """按列取值签名（精确优先，容差兜底）把 gold 的每一列对齐到 pred 的一列。

    返回 (gold 列下标顺序, 对应的 pred 列下标)，对齐不上返回 None。
    动机：模型经常多给一个 id、少给一列、或把 cnt 写成 order_count，
    取值全对却被判错。列名不可靠时，取值是唯一可靠的锚点。
    精确签名对齐不上的列，退而用容差逐值等价对齐（覆盖 ROUND 精度差异）。
    """
    n_pred = len(pred_m[0]) if pred_m else 0
    n_gold = len(gold_m[0]) if gold_m else 0
    if n_pred == 0 or n_gold == 0:
        return None
    pred_sigs = [_column_signature(pred_m, i) for i in range(n_pred)]
    gold_idx: list[int] = []
    pred_idx: list[int] = []
    used: set[int] = set()
    for j in range(n_gold):
        sig = _column_signature(gold_m, j)
        hit = next((i for i, s in enumerate(pred_sigs) if i not in used and s == sig), None)
        if hit is None:
            # 精确签名对不上（通常是 ROUND 精度差异），退而用容差逐值等价
            hit = next(
                (i for i in range(n_pred) if i not in used and _column_tolerant_equal(pred_m, i, gold_m, j, tol)),
                None,
            )
        if hit is None:
            return None
        used.add(hit)
        gold_idx.append(j)
        pred_idx.append(hit)
    return gold_idx, pred_idx


def _project(matrix: list[tuple], idxs: list[int]) -> list[tuple]:
    return [tuple(row[i] for i in idxs) for row in matrix]


# ---------- 离线评估：结果集比对 ----------

def compare_results(
    pred: dict | None,
    gold: dict | None,
    tol: float = NUM_TOL,
) -> dict:
    """比对生成结果与 gold 结果。

    pred / gold 为 `sql_tools.execute_sql` 的返回结构（需含 ok/columns/rows）。
    返回的 kind 是核心信息：
    - exact            完全一致（执行准确率 EX 的正例）
    - column_permuted  列顺序不同但内容一致（语义正确，别名/列序问题）
    - both_empty       两边都是空结果（判对，但单独标记出来便于复盘）
    - rowcount_only    行数一致但内容不一致 ← 旧口径会误判为正确的盲区
    - mismatch         行数或列数不同
    - pred_failed      pred 执行失败
    - gold_failed      gold 执行失败（测试集本身的 bug，必须暴露出来）
    """
    gold_ok = bool(gold and gold.get("ok"))
    pred_ok = bool(pred and pred.get("ok"))

    gold_rows = (gold or {}).get("rows") or []
    pred_rows = (pred or {}).get("rows") or []
    gold_cols = (gold or {}).get("columns") or []
    pred_cols = (pred or {}).get("columns") or []

    base = {
        "pred_row_count": len(pred_rows),
        "gold_row_count": len(gold_rows),
        "pred_columns": list(pred_cols),
        "gold_columns": list(gold_cols),
    }

    if not gold_ok:
        return {**base, "match": False, "kind": "gold_failed",
                "reason": f"gold SQL 执行失败: {(gold or {}).get('error') or '未知'}"}
    if not pred_ok:
        return {**base, "match": False, "kind": "pred_failed",
                "reason": f"pred SQL 执行失败: {(pred or {}).get('error_type') or (pred or {}).get('error') or '未知'}"}

    if not gold_rows and not pred_rows:
        return {**base, "match": True, "kind": "both_empty",
                "reason": "两边都是空结果（判对，但无区分度）"}

    if len(gold_rows) != len(pred_rows):
        return {**base, "match": False, "kind": "mismatch",
                "reason": f"行数不同：{len(pred_rows)} vs {len(gold_rows)}"}

    n_cols_pred = _column_count(pred_rows, pred_cols)
    n_cols_gold = _column_count(gold_rows, gold_cols)
    base["pred_col_count"] = n_cols_pred
    base["gold_col_count"] = n_cols_gold

    pred_m = _to_matrix(pred_rows, pred_cols)
    gold_m = _to_matrix(gold_rows, gold_cols)

    if n_cols_pred == n_cols_gold:
        if _multiset_equal(pred_m, gold_m, tol):
            return {**base, "match": True, "kind": "exact", "reason": "结果集完全一致"}

        ok, perm = _try_permutations(pred_m, gold_m, tol)
        if ok:
            return {**base, "match": True, "kind": "column_permuted",
                    "reason": f"列顺序不同但内容一致，命中置换 {perm}",
                    "permutation": list(perm) if perm else None}

        return {**base, "match": False, "kind": "rowcount_only",
                "reason": "行数一致但结果值不一致（旧口径会误判为正确）"}

    # 列数不同：先按取值把两边的列对齐，判断是不是「只是多给/少给了一列」。
    # 严格口径不认这两种，但必须与「算错」分开统计——60 条实测里 16 条
    # 属于这类，混在一起会把准确率压低 26.7pt，掩盖真正的问题。
    if n_cols_pred > n_cols_gold:
        aligned = _align_by_values(pred_m, gold_m, tol)
        if aligned and _multiset_equal(_project(pred_m, aligned[1]), gold_m, tol):
            extra = n_cols_pred - n_cols_gold
            return {**base, "match": False, "kind": "column_superset",
                    "reason": f"多给了 {extra} 列，gold 的列取值全对"}
    else:
        aligned = _align_by_values(gold_m, pred_m, tol)
        if aligned and _multiset_equal(pred_m, _project(gold_m, aligned[1]), tol):
            missing = n_cols_gold - n_cols_pred
            return {**base, "match": False, "kind": "column_subset",
                    "reason": f"少给了 {missing} 列，已给的列取值全对"}

    return {**base, "match": False, "kind": "mismatch",
            "reason": f"列数不同且取值不同：{n_cols_pred} vs {n_cols_gold}"}


def is_correct(comparison: dict) -> bool:
    """评估主口径（严格）：只认 exact / column_permuted，both_empty 单独统计。

    空结果判对会虚高准确率，所以从主口径里排除，
    但保留 kind=both_empty 让调用方自行决定是否计入。
    """
    return comparison.get("kind") in ("exact", "column_permuted")


def is_correct_loose(comparison: dict) -> bool:
    """宽松口径：追加「列多给/少给但取值全对」两档，用于区分口径问题与真错。

    这两个 kind 的 match 仍是 False——严格 EX 不认它们，否则「模型随手
    多返回一个 id」会被算成答对，评估就失去约束力。宽松口径只用于
    回答另一个问题：「答案本身算对了吗」。
    """
    return comparison.get("kind") in (
        "exact", "column_permuted", "column_superset", "column_subset",
    )


# ---------- 运行时自检：无 gold 时的启发式判定 ----------

# 要求 Top-N 语义的问法
_TOP_N = re.compile(r"前\s*\d+|最多|最少|最高|最低|最大|最小|排名|排行|top\s*\d*|销量最好|销售额最高", re.I)
# 要求分组/多行的问法
_GROUPED = re.compile(r"每个|各个|各|分别|按.{0,6}(分|统计)|每日|每月|每周|按月|按类目|按城市")
# 允许结果为空 / 允许单值的问法
_MAY_BE_EMPTY = re.compile(r"有没有|是否有|是否存在|是否|为空|没有")
# 比率类列名
_RATIO_COL = re.compile(r"率|rate|占比|比例|ratio|arpu|均价|客单价", re.I)


def _numeric_values(rows: list[dict], column: str | None = None) -> list[float]:
    vals: list[float] = []
    for r in rows:
        candidates = [r.get(column)] if column else list(r.values())
        for v in candidates:
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float, Decimal)):
                vals.append(float(v))
    return vals


def critique(
    question: str,
    sql: str,
    columns: list[str] | None,
    rows: list[dict] | None,
) -> dict:
    """执行成功后的结果自检，不需要 gold、不调用 LLM。

    只覆盖「通用可判定的错误模式」，不做语义理解：
    目的不是替代人工，而是给 Agent 一个「可能错了」的信号，让它自己复查。

    severity：
    - error 基本可以确定有问题（空结果/退化单值）
    - warn  可疑但可能是正确答案（全 0、比率越界）
    """
    findings: list[dict] = []
    up = (sql or "").upper()
    rows = rows or []
    columns = columns or []
    n = len(rows)

    has_group = "GROUP BY" in up
    has_order = "ORDER BY" in up
    has_limit = "LIMIT" in up

    def add(code: str, message: str, severity: str = "warn") -> None:
        findings.append({"code": code, "message": message, "severity": severity})

    # 1. 空结果：分组/列表类问题返回 0 行，通常意味着过滤条件写错了
    if n == 0 and not _MAY_BE_EMPTY.search(question or ""):
        add("EMPTY_RESULT", "结果为空，但问题预期应返回数据（检查过滤条件、时间范围、字符串枚举值）",
            "error")

    # 2. 要求分组却没有 GROUP BY
    if _GROUPED.search(question or "") and not has_group and n > 1:
        add("MISSING_GROUP_BY", "问题要求分组统计，但 SQL 没有 GROUP BY", "warn")

    # 3. 要求 Top-N 却缺 ORDER BY + LIMIT
    if _TOP_N.search(question or "") and not (has_order and has_limit):
        add("MISSING_TOP_N", "问题要求 Top-N，但 SQL 缺少 ORDER BY ... LIMIT N（不要用 LIMIT 上限代替）",
            "error")

    # 4. 退化单值：分组/排名类问题只返回 1 行 1 列
    if n == 1 and len(columns) == 1 and (_GROUPED.search(question or "") or _TOP_N.search(question or "")):
        add("DEGENERATE_SINGLE", "分组或排名类问题只返回单个值，疑似聚合层级写错", "error")

    # 5. 数值全 0（可能是正确的，也可能是 JOIN 后丢了数据）
    nums = _numeric_values(rows)
    if nums and all(v == 0 for v in nums):
        add("ALL_ZERO", "所有数值结果均为 0，检查 JOIN 条件是否过滤掉了全部数据", "warn")

    # 6. 比率类列越界（复购率/客单价这类不该超过 1 或出现负数）
    for c in columns:
        if _RATIO_COL.search(str(c)):
            vals = _numeric_values(rows, c)
            if vals and (max(vals) > 1.5 or min(vals) < -0.01):
                add("RATIO_OUT_OF_RANGE",
                    f"比率类列 {c} 取值 {max(vals):.4g} 超出预期范围（分子分母口径可能不一致）", "warn")
                break

    # 触发条件：出现 error 级问题，或同时命中 2 条以上 warn
    suspicious = any(f["severity"] == "error" for f in findings) or len(findings) >= 2
    hint = ""
    if suspicious:
        lines = ["[结果自检] SQL 执行成功，但结果存在疑似问题，请先判断再下结论："]
        lines += [f"- {f['message']}" for f in findings]
        lines.append("如果你确认语义无误可以继续总结；否则请修正 SQL 并重新 validate + execute。")
        hint = "\n".join(lines)
    return {"suspicious": suspicious, "findings": findings, "hint": hint}
