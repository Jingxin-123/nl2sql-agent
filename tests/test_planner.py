"""显式计划（S2）单测：解析 / 校验 / 依赖排序 / 计划路径编排。

这一层锁四件事：
1. 模型输出的走样（代码块围栏、前后废话）能解析，真不合法的必须判失败；
2. 校验拦的是结构问题（未知工具、缺参数、依赖成环、超步数），
   表名这种事实错误不拦——交给工具层给候选；
3. 依赖顺序真被执行（s2 依赖 s1 时，即使写在前面也后跑）；
4. 计划结果必须进 messages，否则模型会把查过的表再查一遍，计划等于白做。

运行：python -m pytest tests/test_planner.py -v
"""
import json
import types

import pytest

from app import agent, planner

VALID_PLAN = {
    "steps": [
        {"id": "s1", "tool": "describe_table", "args": {"table": "orders"},
         "deps": [], "goal": "看订单表的金额与状态字段"},
        {"id": "s2", "tool": "get_metric", "args": {"word": "销售额"},
         "deps": [], "goal": "取销售额口径"},
    ]
}


# ---------- 解析 ----------

def test_parse_plain_json() -> None:
    plan, err = planner.parse(json.dumps(VALID_PLAN), max_steps=6)
    assert err == ""
    assert [s.tool for s in plan.steps] == ["describe_table", "get_metric"]


def test_parse_strips_code_fence() -> None:
    raw = "```json\n" + json.dumps(VALID_PLAN) + "\n```"
    plan, err = planner.parse(raw, max_steps=6)
    assert err == "" and plan is not None and len(plan.steps) == 2


def test_parse_tolerates_surrounding_prose() -> None:
    raw = "好的，计划如下：\n" + json.dumps(VALID_PLAN) + "\n以上。"
    plan, err = planner.parse(raw, max_steps=6)
    assert err == "" and plan is not None


def test_parse_rejects_non_json() -> None:
    plan, err = planner.parse("我先看看订单表", max_steps=6)
    assert plan is None
    assert "JSON" in err


def test_parse_rejects_unknown_tool() -> None:
    raw = json.dumps({"steps": [{"id": "s1", "tool": "drop_table", "args": {}}]})
    plan, err = planner.parse(raw, max_steps=6)
    assert plan is None
    # 校验信息要能指到具体是哪一步，否则排障只能靠猜
    assert "白名单" in err and "drop_table" in err


def test_parse_enforces_max_steps() -> None:
    raw = json.dumps({"steps": [
        {"id": f"s{i}", "tool": "list_tables", "args": {}} for i in range(3)
    ]})
    plan, err = planner.parse(raw, max_steps=2)
    assert plan is None and "超过上限" in err


# ---------- 校验 ----------

def _plan(*steps) -> planner.Plan:
    return planner.Plan.model_validate({"steps": list(steps)})


def test_validate_missing_required_arg() -> None:
    errs = planner.validate(_plan({"id": "s1", "tool": "describe_table", "args": {}}), 6)
    assert any("缺少参数 table" in e for e in errs)


def test_validate_duplicate_id() -> None:
    errs = planner.validate(_plan(
        {"id": "s1", "tool": "list_tables"},
        {"id": "s1", "tool": "get_metric"},
    ), 6)
    assert any("重复" in e for e in errs)


def test_validate_unknown_dependency() -> None:
    errs = planner.validate(_plan(
        {"id": "s1", "tool": "describe_table", "args": {"table": "orders"}, "deps": ["s9"]},
    ), 6)
    assert any("不存在的 s9" in e for e in errs)


def test_validate_detects_cycle() -> None:
    errs = planner.validate(_plan(
        {"id": "s1", "tool": "list_tables", "deps": ["s2"]},
        {"id": "s2", "tool": "get_metric", "deps": ["s1"]},
    ), 6)
    assert any("成环" in e for e in errs)


def test_validate_allows_unknown_table() -> None:
    """表名不存在不拦：那是事实错误，工具层会返回候选让模型自己改。"""
    errs = planner.validate(_plan(
        {"id": "s1", "tool": "describe_table", "args": {"table": "orderz"}},
    ), 6)
    assert errs == []


# ---------- 执行顺序 ----------

def test_execution_order_respects_deps() -> None:
    plan = _plan(
        {"id": "s2", "tool": "get_metric", "deps": ["s1"]},
        {"id": "s1", "tool": "describe_table", "args": {"table": "orders"}},
    )
    assert [s.id for s in planner.execution_order(plan)] == ["s1", "s2"]


def test_execution_order_keeps_original_order_when_independent() -> None:
    plan = _plan(
        {"id": "a", "tool": "list_tables"},
        {"id": "b", "tool": "get_metric"},
    )
    assert [s.id for s in planner.execution_order(plan)] == ["a", "b"]


# ---------- 提示词 ----------

def test_build_prompt_includes_catalog_metrics_and_limit(monkeypatch) -> None:
    monkeypatch.setattr(planner.schema_tools, "list_tables",
                        lambda keyword="": "[catalog] orders / user")
    monkeypatch.setattr(planner.schema_retriever, "load_metrics",
                        lambda: {"metrics": {"销售额": {}, "复购率": {}}})
    p = planner.build_prompt("每个类目的销售额", max_steps=4)
    assert "[catalog] orders / user" in p
    assert "销售额" in p and "复购率" in p
    assert "最多 4 步" in p
    # JSON 示例的占位花括号必须被正确转义，否则 format 会抛 KeyError
    assert '"steps"' in p


# ---------- 计划路径编排 ----------

def _text_resp(text: str) -> types.SimpleNamespace:
    msg = types.SimpleNamespace(content=text, tool_calls=None)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)],
        usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


@pytest.fixture()
def plan_env(monkeypatch):
    """mock 掉规划提示词、工具实现与 LLM，只保留编排逻辑。"""
    seen: dict = {"chat": [], "plan_raw": json.dumps(VALID_PLAN)}

    monkeypatch.setattr(agent.planner_mod, "build_prompt",
                        lambda q, max_steps, prev_sql=None, max_queries=0, spec=None: "PLAN_PROMPT")
    monkeypatch.setitem(agent.TOOL_IMPL, "describe_table", lambda args: f"[ddl] {args['table']}")
    monkeypatch.setitem(agent.TOOL_IMPL, "get_metric", lambda args: f"[metric] {args.get('word', '')}")
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 20, "completion_tokens": 5,
                                      "total_tokens": 25})

    def fake_chat(messages, tools=None, **kwargs):
        seen["chat"].append({"messages": messages, "tools": tools, "kwargs": kwargs})
        if len(seen["chat"]) == 1:      # 第一次：规划
            return _text_resp(seen["plan_raw"])
        return _text_resp("完成。")

    monkeypatch.setattr(agent, "chat", fake_chat)
    return seen


def test_run_planned_executes_plan_and_seeds_loop(plan_env) -> None:
    out = agent._run_planned("每个类目的销售额")

    assert out["planner"] is True
    assert out["plan"]["executed"] == 2
    # trace 顺序：计划在前，计划执行的检索步骤在后
    assert out["tool_names"] == ["plan", "describe_table", "get_metric"]
    assert all(s.get("planned") for s in out["steps"][1:])
    assert out["answer"] == "完成。"

    # 规划用 high、执行步仍 minimal——只放开一处，成本可控
    assert plan_env["chat"][0]["kwargs"].get("reasoning_effort") == "high"
    assert plan_env["chat"][1]["kwargs"].get("reasoning_effort") == "minimal"

    # 计划执行的结果进了 messages，模型不用再查一遍
    blob = "\n".join(m.get("content") or "" for m in plan_env["chat"][1]["messages"])
    assert "[ddl] orders" in blob and "[metric] 销售额" in blob

    # usage = 规划 1 次 + 循环 1 次
    assert out["usage"]["total_tokens"] == 50


def test_run_planned_falls_back_when_plan_invalid(plan_env) -> None:
    plan_env["plan_raw"] = json.dumps({"steps": [{"id": "s1", "tool": "drop_table"}]})

    out = agent._run_planned("每个类目的销售额")

    assert out["planner"] is False
    assert "白名单" in out["plan_error"]
    # 回退后仍走工具循环，不空手返回
    assert out["answer"] == "完成。"
    assert out["tool_names"] == []


def test_run_planned_handles_planner_exception(plan_env, monkeypatch) -> None:
    calls = {"n": 0}

    def flaky(messages, tools=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("模型超时")
        return _text_resp("回退完成。")

    monkeypatch.setattr(agent, "chat", flaky)
    out = agent._run_planned("每个类目的销售额")
    # 规划失败要包装成 plan_error 并回退，而不是让整个请求 500
    assert out["planner"] is False
    assert "planner 调用失败" in out["plan_error"]
    assert out["answer"] == "回退完成。"


# ---------- 分流 ----------

def test_resolve_planner_flag_overrides_config(monkeypatch) -> None:
    monkeypatch.setattr(agent.settings, "planner_mode", "off")
    assert agent._resolve_planner(True, "任意问题") is True
    assert agent._resolve_planner(False, "每个类目的销售额") is False


def test_resolve_planner_off_by_default(monkeypatch) -> None:
    monkeypatch.setattr(agent.settings, "planner_mode", "off")
    assert agent._resolve_planner(None, "销售额环比对比") is False


def test_resolve_planner_auto_targets_complex_questions(monkeypatch) -> None:
    monkeypatch.setattr(agent.settings, "planner_mode", "auto")
    # 命中复杂词，不触发检索，测试不依赖数据库
    assert agent._resolve_planner(None, "销售额环比对比") is True
    # 单表问题不值得先规划：用打桩的检索结果模拟「只选中一张表」
    monkeypatch.setattr(agent, "_single_table_context", lambda q, spec=None: "单表上下文")
    assert agent._resolve_planner(None, "一共有多少个用户？") is False
    # 检索选不出单表（多表题）时走计划
    monkeypatch.setattr(agent, "_single_table_context", lambda q, spec=None: None)
    assert agent._resolve_planner(None, "每个类目的销售额") is True


def test_run_routes_to_planner(monkeypatch) -> None:
    monkeypatch.setattr(agent, "_run_planned",
                        lambda q, history=None, prev_sql=None, spec=None: {"planner": True})
    monkeypatch.setattr(agent, "_run_agent", lambda *a, **k: {"planner": False})

    assert agent.run("x", fast_path=False, use_planner=True) == {"planner": True}
    assert agent.run("x", fast_path=False, use_planner=False) == {"planner": False}
