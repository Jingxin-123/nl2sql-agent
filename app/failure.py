"""模块 7：失败分类（failure）——决定「修 SQL」还是「回检索层重规划」。

`repair_sql` 的前提是「计划对、SQL 错」。但实测里最贵的一类失败恰好不是这样：
「每个类目的销售额」检索时漏了 `orders`，SQL 里根本没有那张表可 JOIN。
这时把 `Unknown column 'amount'` 改成别的列名能跑通，数字仍然是错的——
修 SQL 修的是一个**从没进到上下文里的信息缺口**，怎么改都改不对。

所以执行失败要先分类，再决定往哪修：

- `execution`（执行类）：语法错、类型错、超时、被安全校验拦、同名列没加别名、
  聚合层级写错。信息是够的，只是 SQL 写错 → 交给 `repair_sql` 定向改。
- `information`（信息类）：表不存在、列不存在、结果为空、比率越界、口径不明。
  SQL 怎么写都缺信息 → 回检索层补（describe_table / sample_column / get_metric），
  由 `agent._replan_after_failure` 重新规划并执行。
- `none`（无解）：只读账号没权限这类，改 SQL 和补检索都没用 → 让模型停下来
  如实说明，而不是继续白烧两轮 repair。

**为什么不把分类交给模型**

错误类型本来就是结构化信息（`sql_tools.classify_error` 已按 pymysql error code
归类），让模型再判一次只是多一次调用、多一个出错点。这一层只做映射，
所以能写单测、能在 trace 里复现——它是确定性代码，不是概率性判断。
"""
from dataclasses import dataclass

# 失败族
EXECUTION = "execution"
INFORMATION = "information"
NONE = "none"

# 处置动作
REPAIR = "repair"
REPLAN = "replan"
STOP = "stop"


@dataclass(frozen=True)
class Failure:
    """一次失败的分类结果。detail 只用于喂给重规划提示词，不参与判定。"""
    family: str
    action: str
    code: str
    reason: str
    detail: str = ""

    def as_dict(self) -> dict:
        return {"family": self.family, "action": self.action,
                "code": self.code, "reason": self.reason}


# ---------- 数据库错误类型 -> (族, 动作, 原因) ----------
# 键是 sql_tools.classify_error 的产出，不是 pymysql 原始 code
_ERROR_RULES: dict[str, tuple[str, str, str]] = {
    "TABLE_NOT_FOUND": (
        INFORMATION, REPLAN,
        "表名在库里不存在：多半是猜的，或者这张表叫别的名字",
    ),
    "COLUMN_NOT_FOUND": (
        INFORMATION, REPLAN,
        "列在选中的表里不存在：可能是表选错了，也可能这个字段在另一张表上",
    ),
    "AMBIGUOUS_COLUMN": (
        EXECUTION, REPAIR,
        "同名列需要加表别名，SQL 改一下就行",
    ),
    "SYNTAX_ERROR": (
        EXECUTION, REPAIR,
        "语法错：表结构信息是够的，只是写法不对",
    ),
    "TIMEOUT": (
        EXECUTION, REPAIR,
        "查询超时：减少 JOIN、缩小时间范围，属于写法问题",
    ),
    "BLOCKED_BY_VALIDATOR": (
        EXECUTION, REPAIR,
        "被安全校验拦下：只允许单条 SELECT，属于写法规格",
    ),
    "OUT_OF_RANGE": (
        EXECUTION, REPAIR,
        "数值/日期越界：表达式或类型转换写错",
    ),
    "UNKNOWN_ERROR": (
        EXECUTION, REPAIR,
        "未归类错误：先按 SQL 问题处理，修不好再回检索",
    ),
    # 权限不是「写错」，改 SQL 和补检索都救不回来，必须显式止损：
    # 否则模型会照着同一个错误连修两轮，白花两次 LLM 调用
    "PERMISSION_DENIED": (
        NONE, STOP,
        "只读账号没有该表/列的权限：改 SQL 和补检索都无解",
    ),
}

# ---------- 结果自检 code（result_check.critique）-> (族, 动作, 原因) ----------
_CRITIQUE_RULES: dict[str, tuple[str, str, str]] = {
    "EMPTY_RESULT": (
        INFORMATION, REPLAN,
        "结果为空：过滤条件里的枚举值或时间范围多半猜错了，值得先看一眼真实取值",
    ),
    "RATIO_OUT_OF_RANGE": (
        INFORMATION, REPLAN,
        "比率类列越界：分子分母口径不一致，需要重新取指标定义",
    ),
    "MISSING_GROUP_BY": (
        EXECUTION, REPAIR,
        "要求分组却没有 GROUP BY：SQL 写法问题",
    ),
    "MISSING_TOP_N": (
        EXECUTION, REPAIR,
        "要求 Top-N 却没有 ORDER BY + LIMIT：SQL 写法问题",
    ),
    "DEGENERATE_SINGLE": (
        EXECUTION, REPAIR,
        "分组/排名类问题退化成单值：聚合层级写错",
    ),
    "ALL_ZERO": (
        EXECUTION, REPAIR,
        "结果全为 0：先检查 JOIN 条件，仍不行再考虑数据本身",
    ),
}

# 兜底：未知自检 code 一律当写法问题（repair 比 replan 便宜，先试便宜的）
_CRITIQUE_FALLBACK = (EXECUTION, REPAIR, "结果可疑：先按 SQL 问题复查")


def from_error(error_type: str | None, detail: str = "") -> Failure:
    """按执行失败的错误类型分类。未知类型归 execution，不归 information——
    分错方向的代价不对称：把信息类判成执行类，最多白修一次 SQL；
    把执行类判成信息类，会多做一次重规划调用（贵 4~6 倍）。"""
    code = (error_type or "").strip().upper() or "UNKNOWN_ERROR"
    family, action, reason = _ERROR_RULES.get(code, _ERROR_RULES["UNKNOWN_ERROR"])
    return Failure(family=family, action=action, code=code, reason=reason,
                   detail=(detail or "")[:500])


def from_critique(findings: list[dict]) -> Failure | None:
    """按结果自检的命中项分类；没有命中返回 None。

    同一批里既有 `EMPTY_RESULT` 又有 `MISSING_TOP_N` 时优先取信息类：
    先补信息再改写法，否则改完写法结果还是空。
    """
    if not findings:
        return None
    detail = "；".join(str(f.get("message") or "") for f in findings)[:500]

    for f in findings:
        code = str(f.get("code") or "")
        rule = _CRITIQUE_RULES.get(code)
        if rule and rule[1] == REPLAN:
            return Failure(family=rule[0], action=rule[1], code=code,
                           reason=rule[2], detail=detail)

    code = str(findings[0].get("code") or "UNKNOWN")
    family, action, reason = _CRITIQUE_RULES.get(code, _CRITIQUE_FALLBACK)
    return Failure(family=family, action=action, code=code,
                   reason=reason, detail=detail)


def hint(f: Failure, supplemented: bool = False) -> str:
    """给模型看的处置指令，会拼在工具结果末尾。

    `supplemented=True` 表示服务端已经补过检索，指令要变成「据此重写」而不是
    「自己去查」——否则模型会把刚拿到的结构再查一遍。
    """
    head = f"[失败分类] {f.family} / {f.code}：{f.reason}"
    if f.action == REPLAN:
        if supplemented:
            body = ("→ 缺的是表结构/取值/口径，不是 SQL 写法。已自动补充检索（见下），"
                    "请据此重写 SQL，不要靠猜列名。")
        else:
            body = ("→ 缺的是表结构/取值/口径，不是 SQL 写法。请用 list_tables / "
                    "describe_table / sample_column 明确查一次再写，不要硬改。")
    elif f.action == REPAIR:
        body = "→ 计划没问题，属于 SQL 写法问题：直接调 repair_sql 定向修复，不必重新检索。"
    else:
        body = "→ 改 SQL 和补检索都无解，不要再重试，直接向用户说明原因。"
    return f"{head}\n{body}"
