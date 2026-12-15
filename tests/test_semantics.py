"""语义层（QuerySpec）单测。

全部走确定性路径：不打网络、不连库。
- 时间锚点用 monkeypatch 固定，避免「上月」的断言随真实日期漂移
- 解析统一 allow_llm=False，保证断言的是词典行为，不是模型行为
"""
from datetime import date

import pytest

from app import semantics
from app.config import settings


FIXED = date(2011, 12, 9)


@pytest.fixture(autouse=True)
def _fixed_env(monkeypatch):
    monkeypatch.setattr(semantics, "anchor_date", lambda force=False: FIXED)
    # 结构文本固定，_touches_schema 才不会去连库拉 information_schema
    monkeypatch.setattr(semantics, "_schema_text_cache",
                        "orders 订单表 order_time 下单时间 user 用户表 country 所在国家 "
                        "category 类目表 name 类目名称 product 商品表")
    monkeypatch.setattr(settings, "semantic_parse", True)
    monkeypatch.setattr(settings, "semantic_llm_fallback", False)


def _p(q: str) -> semantics.QuerySpec:
    return semantics.parse(q, allow_llm=False)


# ---------- 指标 ----------

def test_metric_matches_canonical_name() -> None:
    s = _p("销售额是多少")
    assert s.metric == "销售额"
    assert s.metric_raw == "销售额"


def test_metric_uses_synonym() -> None:
    assert _p("GMV 有多少").metric == "销售额"
    assert _p("退款有多少").metric == "退款金额"


def test_metric_longest_alias_wins() -> None:
    """「人均消费」必须压过更短的「消费」，否则会算成销售额。"""
    s = _p("人均消费是多少")
    assert s.metric == "人均消费 ARPU"


# ---------- 维度 ----------

def test_dimension_alias_maps_to_canonical() -> None:
    s = _p("各城市销售额")
    assert "国家" in s.dimensions       # 库里没有城市字段，统一按 country 处理
    assert s.metric == "销售额"
    # 有损映射要显式说出来，不能让模型自己去猜
    assert any("城市" in w for w in s.warnings)


def test_dimension_by_category() -> None:
    assert "类目" in _p("每个类目的销售额").dimensions


# ---------- 时间 ----------

def test_relative_month_resolves_against_data_anchor() -> None:
    t = _p("上月销售额").time
    assert t is not None and t.resolved
    assert t.start == "2011-11-01"
    assert t.end == "2011-12-01"


def test_absolute_month() -> None:
    t = _p("2011年11月的销售额").time
    assert (t.start, t.end) == ("2011-11-01", "2011-12-01")


def test_recent_days() -> None:
    t = _p("最近 7 天的销售额").time
    assert t.start == "2011-12-02"
    assert t.end == "2011-12-10"


def test_partial_month_is_flagged() -> None:
    """本月只到 12-09，要提示区间不完整，否则结论会被当成整月。"""
    s = _p("本月销售额")
    assert s.time.start == "2011-12-01"
    assert any("晚于数据截止日" in w for w in s.warnings)


def test_no_time_expression() -> None:
    assert _p("销售额是多少").time is None


# ---------- 意图 / Top-N ----------

@pytest.mark.parametrize("q,intent", [
    ("各类目销售额占比", "ratio"),
    ("英国和法国的销售额对比", "compare"),
    ("销售额逐月趋势", "trend"),
    ("客单价分布", "distribution"),
    ("销售额前 5 名", "list"),
])
def test_intent_detection(q: str, intent: str) -> None:
    assert _p(q).intent == intent


def test_top_n_limit() -> None:
    s = _p("销售额前 5 名")
    assert s.limit == 5
    assert s.desc is True


# ---------- 过滤 ----------

def test_explicit_filter_keeps_field() -> None:
    s = _p("国家的销售额，国家是英国")
    assert s.filters
    f = s.filters[0]
    assert f.field == "国家" and f.value == "英国" and f.confident


def test_value_only_filter_marked_unconfirmed() -> None:
    """「只看英国的」只知道值不知道字段，必须标成待确认，不能猜字段。"""
    s = _p("销售额只看英国的")
    assert s.filters
    assert s.filters[0].value == "英国"
    assert s.filters[0].confident is False


# ---------- 澄清 ----------

def test_unrecognized_question_asks_back() -> None:
    s = _p("帮我看看")
    assert s.needs_clarify
    assert s.is_empty() is True          # 没有可渲染的要素
    assert semantics.render(s) == ""


def test_question_touching_schema_does_not_ask_back() -> None:
    """「有多少订单」没有指标也没有维度，但提到了表，应该去查而不是反问。"""
    assert _p("有多少订单").needs_clarify is None


# ---------- 多轮继承 ----------

def test_inherit_dimensions_when_switching_metric() -> None:
    prev = _p("各城市销售额")
    new = semantics.inherit(_p("那复购率呢"), prev)
    assert new.metric == "复购率"
    assert "国家" in new.dimensions
    assert "dimensions" in new.inherited


def test_inherit_metric_when_adding_filter() -> None:
    prev = _p("各城市销售额")
    new = semantics.inherit(_p("只看英国的"), prev)
    assert new.metric == "销售额"
    assert new.filters and new.filters[0].value == "英国"


def test_inherit_replaces_time() -> None:
    prev = _p("上月销售额")
    new = semantics.inherit(_p("2011年11月的销售额"), prev)
    assert new.time.start == "2011-11-01"
    assert "time" not in new.inherited


def test_new_topic_does_not_inherit_metric() -> None:
    """换了话题（提到别的表）时不能继承上一轮的指标，否则答案会张冠李戴。"""
    prev = _p("各城市销售额")
    new = semantics.inherit(_p("有多少订单"), prev)
    assert new.metric is None


# ---------- 依赖表 / 渲染 ----------

def test_spec_tables_from_metric_formula() -> None:
    assert semantics.spec_tables(_p("客单价是多少")) == {"orders"}


def test_spec_tables_include_dimension_table() -> None:
    tables = semantics.spec_tables(_p("各城市复购率"))
    assert {"orders", "user"} <= tables


def test_render_contains_caliber_and_time() -> None:
    text = semantics.render(_p("上月各城市客单价"))
    assert "客单价" in text
    assert "口径" in text
    assert "2011-11-01" in text
    assert "user.country" in text


def test_render_empty_spec_is_blank() -> None:
    """空 spec 不渲染，否则每轮都白送一段「未识别」给模型。"""
    assert semantics.render(_p("帮我看看")) == ""


def test_switch_off_returns_empty_spec(monkeypatch) -> None:
    monkeypatch.setattr(settings, "semantic_parse", False)
    s = _p("上月各城市销售额")
    assert s.metric is None and s.time is None and s.dimensions == []


# ---------- 会话存储 ----------

def test_session_keeps_last_spec() -> None:
    """多轮继承的基底必须能在会话里取回来，否则 inherit 无从下手。"""
    from app import session as session_mod

    sid = session_mod.create_session()
    try:
        spec = _p("各城市销售额")
        session_mod.append_turn(sid, "各城市销售额", "答案", spec=spec.model_dump())
        got = session_mod.last_spec(sid)
        assert got and got["metric"] == "销售额"
        assert got["dimensions"] == ["国家"]
    finally:
        session_mod.reset(sid)


def test_session_without_spec_returns_none() -> None:
    from app import session as session_mod

    sid = session_mod.create_session()
    try:
        session_mod.append_turn(sid, "随便问问", "答案")
        assert session_mod.last_spec(sid) is None
    finally:
        session_mod.reset(sid)
