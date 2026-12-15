"""失败后重规划（S3）编排单测：什么时候触发、补完怎么回喂、上限在哪停。

锁四件事：
1. 信息类失败（表/列不存在、结果为空）必须触发一次补检索，并把补到的结构
   拼进工具结果——不拼进去，模型下一轮还是拿着空的上下文重写；
2. 执行类失败（语法/超时）不触发重规划，走 repair 更便宜；
3. 权限这类无解失败直接让模型止损，不再白烧修复次数；
4. 上限生效：补一次没救回来就停，不能让「补检索」变成新的死循环。

运行：python -m pytest tests/test_replan.py -v
"""
import types

import pytest

from app import agent, planner
from app.config import settings

FAILED_TABLE = {
    "ok": False, "error_type": "TABLE_NOT_FOUND",
    "error": "Table 'nl2sql_shop.orderz' doesn't exist",
    "columns": [], "rows": None, "row_count": 0, "latency_ms": 1,
    "sql": "SELECT name FROM orderz",
}
FAILED_SYNTAX = {
    "ok": False, "error_type": "SYNTAX_ERROR", "error": "You have an error in your SQL",
    "columns": [], "rows": None, "row_count": 0, "latency_ms": 1,
    "sql": "SELECT FROM",
}
FAILED_PERMISSION = {
    "ok": False, "error_type": "PERMISSION_DENIED",
    "error": "SELECT command denied to user",
    "columns": [], "rows": None, "row_count": 0, "latency_ms": 1,
    "sql": "SELECT * FROM payment",
}
OK_RESULT = {
    "ok": True, "columns": ["name", "sales"],
    "rows": [{"name": "手机数码", "sales": 753122.85}], "row_count": 1,
    "latency_ms": 2, "sql": "SELECT name, sales FROM category",
}


# ---------- 假 LLM 响应 ----------

def _tool_resp(name: str, args: str, call_id: str = "c1") -> types.SimpleNamespace:
    call = types.SimpleNamespace(
        id=call_id, type="function",
        function=types.SimpleNamespace(name=name, arguments=args),
    )
    msg = types.SimpleNamespace(content=None, tool_calls=[call])
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)],
        usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110),
    )


def _text_resp(text: str) -> types.SimpleNamespace:
    msg = types.SimpleNamespace(content=text, tool_calls=None)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)],
        usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110),
    )


def _install(monkeypatch, responses: list) -> None:
    seq = iter(responses)
    monkeypatch.setattr(agent, "chat", lambda **kwargs: next(seq))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 100, "completion_tokens": 10,
                                      "total_tokens": 110})


@pytest.fixture()
def env(monkeypatch):
    """把重规划、检索、工具实现都换成可控假件，并记录重规划被调用了几次。"""
    calls: list[dict] = []

    def fake_replan(question, fail, prev_sql, seen, schema_context, anchors):
        calls.append({"failure": fail.as_dict(), "seen": list(seen),
                      "context": schema_context})
        step = {"tool": "describe_table", "arguments": {"table": "orders"},
                "result_preview": "[ddl] orders", "latency_ms": 1, "replanned": True}
        usage = {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55}
        return "[ddl] orders", [step], usage, ""

    monkeypatch.setattr(agent, "_replan_after_failure", fake_replan)
    # 模型跳过检索直接执行时服务端会补一次检索，这里必须打桩，否则会真连库
    monkeypatch.setattr(agent.schema_retriever, "search_schema",
                        lambda q, top_n=3, anchor_tables=None: "[auto schema]")
    monkeypatch.setitem(agent.TOOL_IMPL, "describe_table",
                        lambda args: f"[ddl] {args['table']}")
    return calls


# ---------- 触发条件 ----------

def test_information_failure_triggers_replan(monkeypatch, env) -> None:
    """表不存在 = 信息缺失：必须补检索，并把补到的结构拼进工具结果。"""
    results = iter([FAILED_TABLE, OK_RESULT])
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: next(results))
    _install(monkeypatch, [
        _tool_resp("describe_table", '{"table": "category"}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT name FROM orderz"}', "c2"),
        _tool_resp("execute_sql", '{"sql": "SELECT name, sales FROM category"}', "c3"),
        _text_resp("手机数码销售额最高。"),
    ])

    out = agent.run("每个类目的销售额", fast_path=False)

    assert out["replans"] == 1
    assert len(env) == 1
    assert env[0]["failure"]["family"] == "information"
    assert env[0]["failure"]["action"] == "replan"
    # 已经 describe 过的表要传给重规划，否则它会重复查一遍
    assert env[0]["seen"] == ["category"]

    exec_steps = [s for s in out["steps"] if s["tool"] == "execute_sql"]
    assert exec_steps[0]["failure"]["action"] == "replan"
    assert "[失败分类]" in exec_steps[0]["result_preview"]
    # 重规划产出的检索步骤要在 trace 里，且排在失败之后
    assert any(s.get("replanned") for s in out["steps"])
    assert out["answer"] == "手机数码销售额最高。"


def test_execution_failure_does_not_replan(monkeypatch, env) -> None:
    """语法错属于写法问题：走 repair 更便宜，不该再花一次 high 档规划。"""
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: FAILED_SYNTAX)
    _install(monkeypatch, [
        _tool_resp("describe_table", '{"table": "category"}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT FROM"}', "c2"),
        _text_resp("查询失败。"),
    ])

    out = agent.run("每个类目的销售额", fast_path=False)

    assert out["replans"] == 0
    assert env == []
    step = [s for s in out["steps"] if s["tool"] == "execute_sql"][0]
    assert step["failure"]["action"] == "repair"
    assert "repair_sql" in step["result_preview"]


def test_permission_denied_tells_model_to_stop(monkeypatch, env) -> None:
    """权限不足改 SQL 无解：指令必须是「别重试，直接说明」，不然会白修两轮。"""
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: FAILED_PERMISSION)
    _install(monkeypatch, [
        _tool_resp("describe_table", '{"table": "payment"}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT * FROM payment"}', "c2"),
        _text_resp("没有权限查询该表。"),
    ])

    out = agent.run("上月退款总额", fast_path=False)

    assert out["replans"] == 0 and env == []
    step = [s for s in out["steps"] if s["tool"] == "execute_sql"][0]
    assert step["failure"]["family"] == "none"
    assert "不要再重试" in step["result_preview"]


def test_critique_empty_result_triggers_replan(monkeypatch, env) -> None:
    """跑通但结果为空也属于信息缺失：多半是枚举值/时间格式猜错。"""
    empty = {**OK_RESULT, "rows": [], "row_count": 0}
    results = iter([empty, OK_RESULT])
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: next(results))
    _install(monkeypatch, [
        _tool_resp("describe_table", '{"table": "category"}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT name, sales FROM category"}', "c2"),
        _tool_resp("execute_sql", '{"sql": "SELECT name, sales FROM category"}', "c3"),
        _text_resp("完成。"),
    ])

    out = agent.run("每个类目的销售额", fast_path=False)

    assert out["replans"] == 1
    assert env[0]["failure"]["code"] == "EMPTY_RESULT"


# ---------- 上限 ----------

def test_replan_stops_at_max_replans(monkeypatch, env) -> None:
    """连续失败时只补一次：补不回来说明缺的不是信息，再补就是重复付费。"""
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: FAILED_TABLE)
    _install(monkeypatch, [
        _tool_resp("describe_table", '{"table": "category"}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT 1"}', "c2"),
        _tool_resp("execute_sql", '{"sql": "SELECT 2"}', "c3"),
        _tool_resp("execute_sql", '{"sql": "SELECT 3"}', "c4"),
        _text_resp("查不出来。"),
    ])

    out = agent.run("每个类目的销售额", fast_path=False)

    assert out["replans"] == settings.max_replans == 1
    assert len(env) == 1
    # 后两次失败只给提示，不再补检索
    exec_steps = [s for s in out["steps"] if s["tool"] == "execute_sql"]
    assert len(exec_steps) == 3
    assert all("[失败分类]" in s["result_preview"] for s in exec_steps)


# ---------- 快速路径 ----------

def test_single_shot_returns_none_when_table_not_found(monkeypatch) -> None:
    """单表路径上文只有一张表的 DDL：表不存在说明检索选错了表，这里补不了，
    交回 Agent（有重规划）。"""
    monkeypatch.setattr(agent, "_call_generate_sql",
                        lambda q, ctx, prev=None: "SELECT name FROM orderz")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: FAILED_TABLE)

    assert agent._run_single_shot("有多少复购用户？", "[ddl] orders") is None


def test_single_shot_repairs_column_not_found(monkeypatch) -> None:
    """列不存在不同：DDL 是完整的，只是列名猜错，repair 带候选字段能修——
    退回 Agent 反而更贵。"""
    calls = {"repair": 0}

    def fake_repair(question, etype, detail, ctx, sql):
        calls["repair"] += 1
        return "SELECT COUNT(*) FROM orders"

    bad = {**FAILED_TABLE, "error_type": "COLUMN_NOT_FOUND", "error": "Unknown column 'nope'"}
    results = iter([bad, OK_RESULT])
    monkeypatch.setattr(agent, "_call_generate_sql",
                        lambda q, ctx, prev=None: "SELECT nope FROM orders")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: next(results))
    monkeypatch.setattr(agent.repair_mod, "repair_sql", fake_repair)
    monkeypatch.setattr(agent, "chat", lambda **kw: _text_resp("共 1 行。"))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 10, "completion_tokens": 5,
                                      "total_tokens": 15})

    out = agent._run_single_shot("有多少复购用户？", "[ddl] orders")

    assert calls["repair"] == 1
    assert out is not None and out["fast_path"] is True


def test_single_shot_repairs_execution_failure(monkeypatch) -> None:
    """执行类失败仍走原来的一次定向修复，不改变既有行为。"""
    calls = {"repair": 0}

    def fake_repair(question, etype, detail, ctx, sql):
        calls["repair"] += 1
        return "SELECT COUNT(*) FROM orders"

    results = iter([FAILED_SYNTAX, OK_RESULT])
    monkeypatch.setattr(agent, "_call_generate_sql",
                        lambda q, ctx, prev=None: "SELECT FROM")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: next(results))
    monkeypatch.setattr(agent.repair_mod, "repair_sql", fake_repair)
    monkeypatch.setattr(agent, "chat", lambda **kw: _text_resp("共 1 行。"))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 10, "completion_tokens": 5,
                                      "total_tokens": 15})

    out = agent._run_single_shot("有多少复购用户？", "[ddl] orders")

    assert calls["repair"] == 1
    assert out is not None and out["fast_path"] is True


# ---------- 重规划提示词 ----------

def test_build_replan_prompt_carries_failure_and_seen(monkeypatch) -> None:
    monkeypatch.setattr(planner.schema_tools, "list_tables",
                        lambda keyword="": "[catalog] category / product / orders")
    p = planner.build_replan_prompt(
        "每个类目的销售额",
        code="TABLE_NOT_FOUND",
        reason="表名在库里不存在",
        detail="Table 'nl2sql_shop.orderz' doesn't exist",
        seen_tables=["category", "product"],
        context="[ddl] category",
        max_steps=4,
    )
    assert "TABLE_NOT_FOUND" in p
    assert "orderz" in p
    # 已看过的表必须出现在提示里，否则重规划会把它们再查一遍
    assert "category, product" in p
    assert "最多 4 步" in p
    assert "[catalog]" in p
    assert '"steps"' in p


def test_build_replan_prompt_truncates_context(monkeypatch) -> None:
    """上下文只做节选：整段 DDL 会挤掉失败信息，模型反而抓不住重点。"""
    monkeypatch.setattr(planner.schema_tools, "list_tables", lambda keyword="": "[c]")
    p = planner.build_replan_prompt("q", code="X", reason="r", context="A" * 5000)
    assert len(p) < 3000
    assert "(已截断)" in p
