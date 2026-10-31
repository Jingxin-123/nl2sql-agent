"""语义层：把自然语言问题解析成 QuerySpec（结构化的问题表示）。

为什么需要这一层
----------------
检索层只回答「该看哪张表」，生成层只看到 DDL 和口径文本，两者之间原本没有
「这句话到底要算哪个指标、按什么维度、哪段时间、什么过滤、取前几名」的表示。
于是这些语义全部漂在自然语言里，由模型每轮从 DDL 自己悟，带来三个后果：

1. 不可校验：结果回来了，没有任何依据判断它算的是不是用户要的
2. 不可继承：多轮追问「只看英国的」，上一轮的过滤条件只存在于 SQL 文本里
3. 不可分解：规划器拿到的是一句问话，没有可拆分的结构，只能计划「看哪张表」

有了 spec，三件事才成立：多轮对它做增量（session 存 last_spec），规划在它上面
分解，结果回来对照它校验。

解析策略：词典优先，LLM 兜底，白名单收口
--------------------------------------
- 纯词典：可复现、零成本，但覆盖不了没写进词表的说法
- 纯 LLM：覆盖长尾，但不可复现、每题多一次调用，且会臆造出库里没有的指标名
- 所以先用词典把能确定的都确定下来；只有「看起来像分析问题，但一个字都没命中
  词表」时才问一次模型，且模型的输出必须落在 metrics.yaml 的指标名、真实维度名
  范围内，否则整份结果丢弃。

不确定的地方显式标注，而不是猜
------------------------------
过滤条件的取值（「英国的」到底是什么字符串）在不查库的前提下无法确认，
所以 spec 里带 confident 标记，渲染成「待 sample_column 确认」。宁可让模型多查
一次取值，也不要猜错——错过滤条件给出的是「数字看着合理但算错」。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field

from app import schema_retriever
from app.config import settings
from app.llm import chat

# 意图：决定后面怎么组织答案，目前只用于提示词与 trace，不改变执行路径
INTENTS = ("metric", "list", "compare", "trend", "ratio", "distribution", "unknown")

_INTENT_CN = {
    "metric": "指标查询",
    "list": "列举/排名",
    "compare": "对比",
    "trend": "趋势",
    "ratio": "占比",
    "distribution": "分布",
    "unknown": "未确定",
}


class Filter(BaseModel):
    """一个过滤条件。

    field 为空表示「只知道值、不知道字段」（例如「只看英国的」）：这类条件
    照样继承给下一轮，但会被标成待确认，让模型先用 sample_column 核对取值。
    """

    field: str = ""
    op: str = "="
    value: str
    raw: str = ""
    confident: bool = True


class TimeRange(BaseModel):
    """时间区间。end 为开区间（右边界不含），渲染时再换算成闭区间给人看。"""

    raw: str = ""
    start: str | None = None
    end: str | None = None
    grain: str | None = None
    anchor: str = ""
    resolved: bool = False


class QuerySpec(BaseModel):
    question: str = ""
    intent: str = "metric"
    metric: str | None = None
    metric_raw: str | None = None
    dimensions: list[str] = Field(default_factory=list)
    filters: list[Filter] = Field(default_factory=list)
    time: TimeRange | None = None
    order_by: str | None = None
    desc: bool = True
    limit: int | None = None
    needs_clarify: str | None = None
    inherited: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    source: str = "dict"

    def is_empty(self) -> bool:
        """没有任何可用要素：此时渲染成提示词只会白占 token。"""
        return not any([self.metric, self.dimensions, self.filters, self.time,
                        self.limit, self.order_by])


# ---------------------------------------------------------------- 词典

def _metrics() -> dict:
    return (schema_retriever.load_metrics() or {}).get("metrics") or {}


def _dimensions() -> dict:
    return (schema_retriever.load_metrics() or {}).get("dimensions") or {}


def _metric_alias() -> dict[str, str]:
    """{别名: 规范指标名}，长别名优先（「人均消费」要压过「消费」）。"""
    out: dict[str, str] = {}
    for name, meta in _metrics().items():
        for word in [name, *(meta.get("synonyms") or [])]:
            for piece in re.split(r"[\s/、，,]+", str(word)):
                piece = piece.strip().lower()
                if piece:
                    out.setdefault(piece, name)
    return out


def _dimension_alias() -> dict[str, str]:
    out: dict[str, str] = {}
    for name, meta in _dimensions().items():
        for word in [name, *(meta.get("synonyms") or [])]:
            piece = str(word).strip().lower()
            if piece:
                out.setdefault(piece, name)
    return out


def _column_alias() -> dict[str, str]:
    return {k.lower(): v for k, v in
            ((schema_retriever.load_metrics() or {}).get("column_synonyms") or {}).items()}


# ---------------------------------------------------------------- 时间锚点

_anchor_cache: date | None = None


def anchor_date(force: bool = False) -> date:
    """相对时间的锚点。

    「上月」到底指哪个月，取决于这个助手站在哪条时间轴上：
    - `data`（默认）：取数据里的最后一天。演示库截止 2011-12-09，
      锚当天的话「上月」永远查不到数据，而空集又会被评估当成「两边都空」判对。
    - `today`：接真实业务库时用这个。
    配置项 SEMANTIC_TIME_ANCHOR 控制，两种行为都可测。
    """
    global _anchor_cache
    if _anchor_cache and not force:
        return _anchor_cache
    if settings.semantic_time_anchor == "today":
        _anchor_cache = date.today()
        return _anchor_cache
    try:
        from app.db import get_readonly_conn

        conn = get_readonly_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(order_time) AS m FROM orders")
                row = cur.fetchone()
                m = list(row.values())[0] if isinstance(row, dict) else row[0]
        finally:
            conn.close()
        _anchor_cache = m.date() if isinstance(m, datetime) else date.today()
    except Exception:
        # 取不到数据边界时退回当天：宁可结果为空，也不要让语义层抛异常
        _anchor_cache = date.today()
    return _anchor_cache


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day)


def parse_time(text: str, anchor: date | None = None) -> TimeRange | None:
    """把时间表达解析成具体区间。解析不了返回 None（交给模型按结构判断）。"""
    q = text or ""
    a = anchor or anchor_date()
    note = f"锚点={a.isoformat()}"

    m = re.search(r"(\d{4})\s*[-/年]\s*(\d{1,2})\s*月?", q)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            s = date(y, mo, 1)
            return TimeRange(raw=m.group(0), start=s.isoformat(),
                             end=_add_months(s, 1).isoformat(), grain="month",
                             anchor=note, resolved=True)

    m = re.search(r"(上|本|这|下)\s*(?:个)?\s*月", q)
    if m:
        k = {"上": -1, "本": 0, "这": 0, "下": 1}[m.group(1)]
        s = _add_months(_month_start(a), k)
        return TimeRange(raw=m.group(0), start=s.isoformat(),
                         end=_add_months(s, 1).isoformat(), grain="month",
                         anchor=note, resolved=True)

    m = re.search(r"(上|本|这)\s*(?:个)?\s*季度", q)
    if m:
        k = -1 if m.group(1) == "上" else 0
        qm = ((a.month - 1) // 3) * 3 + 1 + k * 3
        s = date(a.year, 1, 1)
        s = _add_months(s, qm - 1)
        return TimeRange(raw=m.group(0), start=s.isoformat(),
                         end=_add_months(s, 3).isoformat(), grain="quarter",
                         anchor=note, resolved=True)

    m = re.search(r"(最近|近|过去)\s*(\d+)\s*(天|周|个月|月)", q)
    if m:
        n = int(m.group(2))
        unit = m.group(3)
        days = {"天": n, "周": n * 7, "个月": n * 30, "月": n * 30}[unit]
        s = a - timedelta(days=days)
        return TimeRange(raw=m.group(0), start=s.isoformat(),
                         end=(a + timedelta(days=1)).isoformat(), grain="day",
                         anchor=note, resolved=True)

    m = re.search(r"(去年|今年|前年)", q)
    if m:
        y = a.year + {"去年": -1, "今年": 0, "前年": -2}[m.group(1)]
        return TimeRange(raw=m.group(0), start=date(y, 1, 1).isoformat(),
                         end=date(y + 1, 1, 1).isoformat(), grain="year",
                         anchor=note, resolved=True)

    return None


# ---------------------------------------------------------------- 各要素抽取

def _match_metric(q: str) -> tuple[str | None, str | None]:
    alias = _metric_alias()
    low = q.lower()
    # 长别名优先：否则「人均消费」会先被「消费」截走
    for word in sorted(alias, key=len, reverse=True):
        if len(word) >= 2 and word in low:
            return alias[word], word
    return None, None


def _match_dimensions(q: str) -> list[str]:
    alias = _dimension_alias()
    hits: list[str] = []
    for word in sorted(alias, key=len, reverse=True):
        if len(word) >= 2 and word in q and alias[word] not in hits:
            hits.append(alias[word])
    return hits


def _match_intent(q: str, spec: QuerySpec) -> str:
    if re.search(r"占比|比例|份额|百分比|百分之", q):
        return "ratio"
    if re.search(r"对比|相比|比较|差别|差异|哪个更|谁更", q):
        return "compare"
    if re.search(r"趋势|走势|变化|逐月|每月|按天|每天|环比|同比|增长", q):
        return "trend"
    if re.search(r"分布", q):
        return "distribution"
    if re.search(r"有哪些|列出|明细|排名|前\s*\d+|top\s*\d+", q, re.I):
        return "list"
    return "metric" if (spec.metric or spec.dimensions) else "unknown"


def _match_order_limit(q: str) -> tuple[str | None, bool, int | None]:
    m = re.search(r"(?:前|top)\s*(\d+)", q, re.I)
    if m:
        return None, True, max(1, min(int(m.group(1)), 100))
    if re.search(r"最多|最高|最大|排名第一|最畅销|最好卖", q):
        return None, True, None
    if re.search(r"最少|最低|最小", q):
        return None, False, None
    return None, True, None


_VALUE_STOP = {"最高", "最低", "最多", "最少", "多少", "什么", "怎么样", "如何",
               "多少了", "哪个", "哪些"}


def _match_filters(q: str) -> list[Filter]:
    """只认显式句式；宁可漏，不可猜。

    「英国的销售额」这种没有连接词的表达不做过滤——那可能是维度（按国家分组），
    也可能是过滤（只看英国），两种 SQL 完全不同，猜错就是算错。
    """
    dims = _dimension_alias()
    cols = _column_alias()
    out: list[Filter] = []

    for m in re.finditer(r"(?:只看|仅看|只要|限定为?|筛选)\s*([^\s，。？,]+)", q):
        value = m.group(1).strip().rstrip("的吧呢")
        if value and value not in _VALUE_STOP and 1 <= len(value) <= 12:
            out.append(Filter(value=value, raw=m.group(0), confident=False))

    for m in re.finditer(r"([\u4e00-\u9fffA-Za-z_]{2,10})\s*(?:是|为|等于|=)\s*([^\s，。？,]+)", q):
        left, value = m.group(1).strip(), m.group(2).strip()
        if not left or not value or value in _VALUE_STOP:
            continue
        key = left.lower()
        if key in dims:
            out.append(Filter(field=dims[key], value=value, raw=m.group(0)))
        elif key in cols:
            out.append(Filter(field=cols[key], value=value, raw=m.group(0)))

    return out


# ---------------------------------------------------------------- 未命中时的兜底

_schema_text_cache: str | None = None


def _schema_text() -> str:
    global _schema_text_cache
    if _schema_text_cache is not None:
        return _schema_text_cache
    try:
        kb = schema_retriever.get_schema_kb()
        parts: list[str] = []
        for name, info in (kb.get("tables") or {}).items():
            parts.append(name)
            parts.append(info.get("comment") or "")
            for c in info.get("columns") or []:
                parts.append(c.get("name") or "")
                parts.append(c.get("comment") or "")
        _schema_text_cache = " ".join(parts)
    except Exception:
        _schema_text_cache = ""
    return _schema_text_cache


def _touches_schema(q: str) -> bool:
    """问题里有没有任何出现在表结构里的词。

    这是「该不该反问」的判据：连表名、列名、注视里都没有一个字对上，
    说明确实没听懂，此时反问比硬猜更有用；反过来只要沾到一点，就该去查。
    """
    text = _schema_text()
    if not text:
        return True  # 拿不到结构时不敢反问，直接放行
    # 必须是滑窗，不能直接 findall 出 2~4 字块：连续中文会被贪婪切成定长片段，
    # 跨片段的词就丢了。「有多少订单」切成 `['有多少订']`，剩下的「单」不足 2 字
    # 被丢弃，「订单」永远匹配不上——表现就是该查的题被反问，且「换话题」检测失效
    # 导致错误继承上一轮的指标
    for run in re.findall(r"[\u4e00-\u9fff]+", q):
        for n in (2, 3, 4):
            for i in range(len(run) - n + 1):
                if run[i:i + n] in text:
                    return True
    for tok in re.findall(r"[a-zA-Z_]{3,}", q):
        if tok in text:
            return True
    return False


_LLM_PROMPT = """从用户问题里抽取查询要素，只输出一个 JSON 对象，不要解释、不要代码块。
字段：intent（metric/list/compare/trend/ratio/distribution/unknown）、
metric（必须是给定指标名之一，没有就 null）、dimensions（从给定维度里选）、
limit（整数或 null）。
【可用指标】{metrics}
【可用维度】{dims}
【问题】{question}
"""


def _llm_parse(question: str) -> dict | None:
    """词典完全没命中时才调用。输出必须过白名单，否则整份丢弃。"""
    import json

    metrics = list(_metrics())
    dims = list(_dimensions())
    if not metrics and not dims:
        return None
    prompt = _LLM_PROMPT.format(metrics=" / ".join(metrics) or "（无）",
                                dims=" / ".join(dims) or "（无）",
                                question=question)
    try:
        resp = chat(messages=[{"role": "user", "content": prompt}],
                    temperature=0, max_tokens=200, reasoning_effort="minimal")
        raw = (resp.choices[0].message.content or "").strip()
    except Exception:
        return None
    raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    # 白名单收口：模型说了一个库里没有的指标名，整份结果不可信
    metric = data.get("metric")
    if metric not in metrics:
        metric = None
    clean_dims = [d for d in (data.get("dimensions") or []) if d in dims]
    intent = data.get("intent")
    limit = data.get("limit")
    try:
        limit = int(limit) if limit is not None else None
    except (TypeError, ValueError):
        limit = None
    if limit is not None and not (1 <= limit <= 100):
        limit = None
    return {"metric": metric, "dimensions": clean_dims,
            "intent": intent if intent in INTENTS else "unknown", "limit": limit}


# ---------------------------------------------------------------- 主入口

def parse(question: str, *, allow_llm: bool | None = None) -> QuerySpec:
    """解析一个问题。纯本地计算，不查库（时间锚点会查一次，且有缓存）。"""
    q = (question or "").strip()
    spec = QuerySpec(question=q)
    if not q or not settings.semantic_parse:
        return spec

    spec.metric, spec.metric_raw = _match_metric(q)
    spec.dimensions = _match_dimensions(q)
    spec.time = parse_time(q)
    spec.filters = _match_filters(q)
    spec.order_by, spec.desc, spec.limit = _match_order_limit(q)
    spec.intent = _match_intent(q, spec)

    use_llm = settings.semantic_llm_fallback if allow_llm is None else allow_llm
    if use_llm and spec.metric is None and spec.intent != "unknown":
        got = _llm_parse(q)
        if got:
            spec.metric = got["metric"]
            spec.dimensions = got["dimensions"] or spec.dimensions
            spec.limit = spec.limit or got["limit"]
            if got["intent"] != "unknown":
                spec.intent = got["intent"]
            spec.source = "llm"

    _annotate(spec)
    return spec


def _annotate(spec: QuerySpec) -> None:
    """补两类只有拿到结构信息才说得清楚的说明：时间越界、维度映射有损。"""
    if spec.time and spec.time.resolved and spec.time.end:
        a = anchor_date()
        try:
            end = date.fromisoformat(spec.time.end)
            if end > a + timedelta(days=1):
                spec.warnings.append(
                    f"所选区间晚于数据截止日 {a.isoformat()}，结果可能为空")
            elif spec.time.start and date.fromisoformat(spec.time.start) > a:
                spec.warnings.append(f"所选区间整体晚于数据截止日 {a.isoformat()}")
        except ValueError:
            pass

    if "国家" in spec.dimensions and re.search(r"城市|地区", spec.question):
        spec.warnings.append("库里没有城市字段，城市/地区按 user.country 处理")

    if (spec.metric is None and not spec.dimensions and not spec.filters
            and spec.time is None and not _touches_schema(spec.question)):
        spec.needs_clarify = ("想查哪个指标？比如销售额、客单价、复购率，"
                              "或者告诉我具体要看哪张表。")


def resolve(question: str, prev: QuerySpec | None = None,
            *, allow_llm: bool | None = None) -> QuerySpec:
    """多轮入口：先解析，再把上一轮的结构化状态合并进来。"""
    spec = parse(question, allow_llm=allow_llm)
    if prev is None:
        return spec
    return inherit(spec, prev)


def inherit(new: QuerySpec, prev: QuerySpec | None) -> QuerySpec:
    """把上一轮的 spec 合并进这一轮，返回新对象（不改入参）。

    合并规则按「追问的四种形态」定：
    - 只说「那 X 呢」：没提维度/过滤/时间 → 全部继承，只换指标
    - 「只看英国的」：没提指标 → 继承指标，过滤以新的为准
    - 「按月看」：自己带维度 → 维度用新的，其余继承
    - 「换成 2011-11」：自己带时间 → 时间用新的，其余继承

    唯一的例外：新问题里出现了表结构中的词（「有多少订单」），说明用户换了话题，
    此时不继承指标——否则会把上一轮的「销售额」硬安到「多少订单」上。
    """
    if prev is None:
        return new
    spec = new.model_copy(deep=True)
    if spec.needs_clarify:
        spec.needs_clarify = None

    fresh_topic = (spec.metric is None and not spec.dimensions
                   and not spec.filters and spec.time is None
                   and _touches_schema(spec.question))

    if not fresh_topic:
        if not spec.metric and prev.metric:
            spec.metric, spec.metric_raw = prev.metric, prev.metric_raw
            spec.inherited.append("metric")
        if not spec.dimensions and prev.dimensions:
            spec.dimensions = list(prev.dimensions)
            spec.inherited.append("dimensions")
        if not spec.filters and prev.filters:
            spec.filters = [f.model_copy() for f in prev.filters]
            spec.inherited.append("filters")
        if spec.time is None and prev.time is not None:
            spec.time = prev.time.model_copy()
            spec.inherited.append("time")

    if spec.metric and not spec.metric_raw:
        spec.metric_raw = prev.metric_raw if spec.inherited.count("metric") else None

    # 合并后要素可能变了（时间被替换、维度被换掉），旧 warnings 未必成立；
    # 重新标注一次，而不是把两份说明叠在一起
    spec.warnings = []
    _annotate(spec)
    return spec


def spec_tables(spec: QuerySpec | None) -> set[str]:
    """spec 指向的表：指标依赖表 + 各维度所在表。

    给检索层当「必须入选」的锚点用——指标认出来了却选不到它依赖的表，
    是这条链路上最贵的一类失败（SQL 报 Unknown column，或干脆少 join 一层）。
    """
    if spec is None:
        return set()
    tables: set[str] = set()
    if spec.metric:
        meta = _metrics().get(spec.metric) or {}
        tables |= schema_retriever._tables_in(str(meta.get("formula") or ""))
    for d in spec.dimensions:
        t = (_dimensions().get(d) or {}).get("table")
        if t:
            tables.add(t)
    return tables


def render(spec: QuerySpec | None) -> str:
    """渲染成给模型看的提示词片段。空 spec 返回空串，不占 token。"""
    if spec is None or spec.is_empty():
        return ""

    lines = ["【问题解析（服务端语义层产出）】"]
    lines.append(f"- 意图: {_INTENT_CN.get(spec.intent, spec.intent)}")

    if spec.metric:
        meta = _metrics().get(spec.metric) or {}
        raw = f"（用户原话「{spec.metric_raw}」）" if spec.metric_raw and \
            spec.metric_raw != spec.metric else ""
        lines.append(f"- 指标: {spec.metric}{raw}")
        if meta.get("formula"):
            lines.append(f"  口径: {meta['formula']}")
        if meta.get("definition"):
            lines.append(f"  说明: {meta['definition']}")
    else:
        lines.append("- 指标: 未识别，请按表结构自行判断该算哪个字段")

    if spec.dimensions:
        dims = []
        for d in spec.dimensions:
            meta = _dimensions().get(d) or {}
            col = meta.get("column")
            dims.append(f"{d}（{col}）" if col else d)
        lines.append(f"- 维度: {'、'.join(dims)}")

    if spec.filters:
        fs = []
        for f in spec.filters:
            if f.field and f.confident:
                fs.append(f"{f.field} = {f.value}")
            elif f.field:
                fs.append(f"{f.field} ≈ {f.value}（取值待确认）")
            else:
                fs.append(f"「{f.value}」（字段待确认，先用 sample_column 核对）")
        lines.append(f"- 过滤: {'；'.join(fs)}")

    if spec.time and spec.time.resolved:
        t = spec.time
        end = ""
        if t.end:
            try:
                end = (date.fromisoformat(t.end) - timedelta(days=1)).isoformat()
            except ValueError:
                end = t.end
        span = f"{t.start} 至 {end}" if end else str(t.start)
        lines.append(f"- 时间: {span}（用户原话「{t.raw}」，{t.anchor}）")

    if spec.limit or spec.order_by:
        direction = "降序" if spec.desc else "升序"
        lines.append(f"- 排序: {spec.order_by or '目标指标'} {direction}"
                     + (f"，取前 {spec.limit}" if spec.limit else ""))

    for w in spec.warnings:
        lines.append(f"- 注意: {w}")
    if spec.inherited:
        lines.append(f"- 承接上一轮: {'、'.join(spec.inherited)}（用户没重新指定，沿用上文）")

    lines.append("（以上解析可直接采用；若与 describe_table 的真实结构冲突，以表结构为准）")
    return "\n".join(lines)
