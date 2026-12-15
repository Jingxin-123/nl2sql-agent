"""单表快速路径：分流判断、调用次数、失败回退。

快速路径省的是「让模型决定先调哪个工具」的那几轮往返。这里锁三件事：
1. 只有单表问题才分流，多表一定要走 Agent（表数量是直接证据）
2. 一次成功查询只有 1 次 LLM 调用（生成 SQL 的那次在 _call_generate_sql 里，被 mock 掉了；
   真实是 2 次：生成 + 总结），且不需要带工具定义
3. 执行失败要回退到 Agent 循环，不能直接把错误抛给用户
"""
import types

import pytest

from app import agent

SINGLE = "【相关表结构】\nCREATE TABLE `orders` (\n  `id` int unsigned\n)\n"
MULTI = SINGLE + "\nCREATE TABLE `user` (\n  `id` int unsigned\n)\n"


def _resp(content: str | None = None, tool_calls=None):
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(
            message=types.SimpleNamespace(content=content, tool_calls=tool_calls))],
        usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def _ok_result(sql: str = "SELECT COUNT(*) FROM orders") -> dict:
    return {
        "ok": True, "columns": ["cnt"], "rows": [{"cnt": 5}], "row_count": 1,
        "error_type": None, "error": None, "latency_ms": 1, "sql": sql,
    }


def _bad_result(sql: str = "SELECT nope FROM orders") -> dict:
    return {
        "ok": False, "columns": [], "rows": None, "row_count": 0,
        "error_type": "COLUMN_NOT_FOUND", "error": "Unknown column 'nope'",
        "latency_ms": 1, "sql": sql,
    }


# ---------- 分流判断 ----------

def test_single_table_goes_fast(monkeypatch) -> None:
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    assert agent._single_table_context("一共下了多少单？") == SINGLE


def test_multi_table_stays_on_agent(monkeypatch) -> None:
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: MULTI)
    assert agent._single_table_context("每个类目的销售额") is None


def test_complex_wording_forces_agent(monkeypatch) -> None:
    """单表但问的是跨表语义时，仍然交给 Agent 判断。"""
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    assert agent._single_table_context("销售额环比对比") is None


# ---------- 快速路径本身 ----------

def test_fast_path_three_steps_one_call(monkeypatch) -> None:
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    monkeypatch.setattr(agent, "_call_generate_sql", lambda q, ctx, prev=None: "SELECT COUNT(*) FROM orders")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: _ok_result(sql))

    calls: list = []

    def fake_chat(messages, tools=None, **kwargs):
        calls.append({"tools": tools, "n_messages": len(messages)})
        return _resp("一共 5 单。")

    monkeypatch.setattr(agent, "chat", fake_chat)

    out = agent.run("一共下了多少单？")

    assert out["fast_path"] is True
    # 快速路径的 steps 记的是阶段名（retrieve / write_sql），不是工具名：
    # 工具循环里的 list_tables / describe_table 在这里被代码写死地走完了
    assert out["tool_names"] == ["retrieve", "write_sql", "execute_sql"]
    assert out["answer"] == "一共 5 单。"
    assert out["usage"]["total_tokens"] == 15
    # 只有总结那一次：不带工具定义，一条消息
    assert len(calls) == 1
    assert calls[0]["tools"] is None
    assert calls[0]["n_messages"] == 1
    assert out["result"]["columns"] == ["cnt"]


def test_fast_path_disabled_by_flag(monkeypatch) -> None:
    """fast_path=False 必须回到 Agent 循环（消融实验靠它隔离变量）。"""
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    monkeypatch.setitem(agent.TOOL_IMPL, "list_tables", lambda args: "[tables] ok")

    seen: list = []

    def fake_chat(messages, tools=None, **kwargs):
        seen.append(tools is not None)
        if len(seen) == 1:
            return _resp(tool_calls=[types.SimpleNamespace(
                id="c1", type="function",
                function=types.SimpleNamespace(name="list_tables",
                                               arguments='{"keyword": ""}'))])
        return _resp("完成。")

    monkeypatch.setattr(agent, "chat", fake_chat)

    out = agent.run("一共下了多少单？", fast_path=False)

    assert "fast_path" not in out
    assert seen[0] is True  # 第一轮带工具定义，走的是编排


def test_debug_forces_agent(monkeypatch) -> None:
    """debug 要看完整工具链路，不能走快速路径。"""
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    monkeypatch.setattr(agent, "chat", lambda messages, tools=None, **kw: _resp("完成。"))

    out = agent.run("一共下了多少单？", debug=True)

    assert "fast_path" not in out


def test_failed_repair_falls_back_to_agent(monkeypatch) -> None:
    """修复也失败时必须回退 Agent，不能把失败直接抛给用户。"""
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    monkeypatch.setattr(agent, "_call_generate_sql", lambda q, ctx, prev=None: "SELECT nope FROM orders")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: _bad_result(sql))
    monkeypatch.setattr(agent.repair_mod, "repair_sql", lambda *a, **kw: "")

    fallback = {"called": False}

    def fake_run_agent(question, history=None, prev_sql=None, spec=None):
        fallback["called"] = True
        return {"question": question, "answer": "走了 Agent", "steps": [],
                "usage": {}, "latency_ms": 0, "tool_names": [],
                "critique_triggered": 0, "result": None}

    monkeypatch.setattr(agent, "_run_agent", fake_run_agent)

    out = agent.run("一共下了多少单？")

    assert fallback["called"] is True
    assert out["answer"] == "走了 Agent"


def test_repair_once_then_success(monkeypatch) -> None:
    """修复成功时继续走快速路径，不回退。"""
    monkeypatch.setattr(agent.schema_retriever, "search_schema", lambda q: SINGLE)
    monkeypatch.setattr(agent, "_call_generate_sql", lambda q, ctx, prev=None: "SELECT nope FROM orders")
    monkeypatch.setattr(agent.repair_mod, "repair_sql",
                        lambda *a, **kw: "SELECT COUNT(*) FROM orders")

    state = {"n": 0}

    def fake_exec(sql):
        state["n"] += 1
        return _bad_result(sql) if state["n"] == 1 else _ok_result(sql)

    monkeypatch.setattr(agent.sql_tools, "execute_sql", fake_exec)
    monkeypatch.setattr(agent, "chat", lambda messages, tools=None, **kw: _resp("一共 5 单。"))

    out = agent.run("一共下了多少单？")

    assert out["fast_path"] is True
    assert out["tool_names"] == [
        "retrieve", "write_sql", "execute_sql", "repair_sql", "execute_sql"
    ]
    assert out["answer"] == "一共 5 单。"
