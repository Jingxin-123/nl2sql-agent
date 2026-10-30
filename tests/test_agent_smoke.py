"""Agent Loop 冒烟测试：mock 掉 LLM 与工具实现，验证编排逻辑本身。

不调真实 LLM、不连数据库，只验证：
- 工具调用序列能被正确编排，最终返回结构化结果
- repair_sql 达到上限后不再实际执行（防死循环）
- 单个工具抛异常不会让整条链路崩溃

运行：python -m pytest tests/test_agent_smoke.py -v
"""
from types import SimpleNamespace

import pytest

from app import agent


# ---------- 构造假 LLM 响应 ----------

def _tool_call(name: str, args: str, call_id: str = "call_1") -> SimpleNamespace:
    return SimpleNamespace(id=call_id, type="function",
                           function=SimpleNamespace(name=name, arguments=args))


def _tool_resp(name: str, args: str, call_id: str = "call_1") -> SimpleNamespace:
    """模拟 LLM 返回一个工具调用。"""
    msg = SimpleNamespace(content=None, tool_calls=[_tool_call(name, args, call_id)])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                           usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10, total_tokens=110))


def _text_resp(text: str) -> SimpleNamespace:
    """模拟 LLM 返回最终自然语言回答。"""
    msg = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                           usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120))


@pytest.fixture()
def fake_env(monkeypatch):
    """把 LLM 与工具实现替换为可控假件，并记录被调用的工具。"""
    calls: list[str] = []
    # 假件也读取必填参数，否则「漏传参数」的兜底逻辑测不出来
    impl = {
        "search_schema": lambda args: f"[schema] {args['question']}",
        "validate_sql": lambda args: f"{{'valid': True, 'reason': 'ok', 'sql': '{args['sql']}'}}",
        "repair_sql": lambda args: f"SELECT 1 -- repaired from {args['last_sql']}",
    }

    for name, fn in impl.items():
        def wrapped(args, _fn=fn, _name=name):
            calls.append(_name)
            return _fn(args)
        monkeypatch.setitem(agent.TOOL_IMPL, name, wrapped)

    # execute_sql 走独立通道（Agent 需要保留原始结果给前端），patch 到 sql_tools 上
    fake_result = {
        "ok": True,
        "columns": ["cnt"],
        "rows": [{"cnt": 100}],
        "row_count": 1,
        "latency_ms": 3,
        "sql": "SELECT COUNT(*) AS cnt FROM `user` LIMIT 1000",
    }

    def fake_execute(sql: str):
        calls.append("execute_sql")
        return fake_result

    monkeypatch.setattr(agent.sql_tools, "execute_sql", fake_execute)
    monkeypatch.setattr(agent, "_call_generate_sql",
                        lambda q, ctx: (calls.append("generate_sql"), "SELECT COUNT(*) AS cnt FROM `user`")[1])
    return calls


def _install_responses(monkeypatch, responses: list) -> None:
    """按顺序吐出假响应；chat 被调用时逐个返回。"""
    seq = iter(responses)
    monkeypatch.setattr(agent, "chat", lambda **kwargs: next(seq))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})


# ---------- 测试 ----------

def test_full_tool_chain(monkeypatch, fake_env) -> None:
    """search_schema -> generate_sql -> validate_sql -> execute_sql -> 最终回答。"""
    _install_responses(monkeypatch, [
        _tool_resp("search_schema", '{"question": "一共有多少个用户？"}', "c1"),
        _tool_resp("generate_sql",
                   '{"question": "一共有多少个用户？", "schema_context": "[schema]"}', "c2"),
        _tool_resp("validate_sql", '{"sql": "SELECT COUNT(*) FROM `user`"}', "c3"),
        _tool_resp("execute_sql", '{"sql": "SELECT COUNT(*) FROM `user` LIMIT 1000"}', "c4"),
        _text_resp("一共有 100 个用户。"),
    ])

    out = agent.run("一共有多少个用户？")

    assert out["answer"] == "一共有 100 个用户。"
    assert out["tool_names"] == ["search_schema", "generate_sql", "validate_sql", "execute_sql"]
    assert len(out["steps"]) == 4
    assert out["usage"]["total_tokens"] == 550  # 5 次调用 × 110
    assert out["latency_ms"] >= 0
    assert "truncated" not in out


def test_repair_capped_at_max_attempts(monkeypatch, fake_env) -> None:
    """repair_sql 超过上限后不再真正执行，避免无限重写。"""
    from app.config import settings

    responses = [
        _tool_resp("execute_sql", '{"sql": "SELECT bad"}', "c0"),
        _tool_resp("repair_sql", '{"question":"q","error_type":"SYNTAX_ERROR","error_detail":"e",'
                                 '"schema_context":"s","last_sql":"SELECT bad"}', "c1"),
        _tool_resp("repair_sql", '{"question":"q","error_type":"SYNTAX_ERROR","error_detail":"e",'
                                 '"schema_context":"s","last_sql":"SELECT bad"}', "c2"),
        _tool_resp("repair_sql", '{"question":"q","error_type":"SYNTAX_ERROR","error_detail":"e",'
                                 '"schema_context":"s","last_sql":"SELECT bad"}', "c3"),
        _text_resp("无法理解，请换个问法。"),
    ]
    _install_responses(monkeypatch, responses)

    out = agent.run("随便问点什么")

    assert fake_env.count("repair_sql") == settings.max_repair_attempts
    # steps = [execute, repair1, repair2, repair3]，第 3 次 repair 只返回提示，不再执行工具
    assert "已达到最大修复次数" in out["steps"][3]["result_preview"]
    assert out["answer"] == "无法理解，请换个问法。"


def test_tool_exception_does_not_crash(monkeypatch, fake_env) -> None:
    """工具抛异常时应转为工具结果回喂 LLM，而不是让整个请求 500。"""
    def boom(sql):
        raise RuntimeError("数据库炸了")

    monkeypatch.setattr(agent.sql_tools, "execute_sql", boom)
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", '{"sql": "SELECT 1"}', "c1"),
        _text_resp("查询失败，请稍后重试。"),
    ])

    out = agent.run("任意问题")

    assert "[工具执行异常]" in out["steps"][0]["result_preview"]
    assert out["answer"] == "查询失败，请稍后重试。"


def test_missing_argument_is_reported(monkeypatch, fake_env) -> None:
    """LLM 漏传参数时，应把缺参信息作为工具结果返回而不是崩掉。"""
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", "{}", "c1"),  # 缺 sql 参数
        _text_resp("参数不全。"),
    ])

    out = agent.run("任意问题")

    assert "[工具参数缺失]" in out["steps"][0]["result_preview"]
    assert out["answer"] == "参数不全。"


def test_max_steps_guard(monkeypatch, fake_env) -> None:
    """LLM 无限调工具时，达到 max_agent_steps 必须强制收口。"""
    from app.config import settings

    # 永远返回工具调用，永不给出最终回答
    monkeypatch.setattr(agent, "chat",
                        lambda **kwargs: _tool_resp("search_schema", '{"question": "x"}'))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})

    out = agent.run("死循环测试")

    assert out.get("truncated") is True
    assert len(out["steps"]) == settings.max_agent_steps


# ---------- 结构化结果回传（前端表格/图表依赖） ----------

def test_run_returns_structured_result(monkeypatch, fake_env) -> None:
    """Agent 必须把 execute_sql 的原始结果带回，而不是只给 200 字预览。"""
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", '{"sql": "SELECT COUNT(*) AS cnt FROM `user`"}', "c1"),
        _text_resp("一共 100 个用户。"),
    ])

    out = agent.run("一共有多少个用户？")

    assert out["result"] is not None
    assert out["result"]["columns"] == ["cnt"]
    assert out["result"]["rows"] == [{"cnt": 100}]
    assert out["result"]["row_count"] == 1


def test_run_result_is_none_without_execution(monkeypatch, fake_env) -> None:
    """只有检索、没有真正执行 SQL 时，不应编造结果。"""
    _install_responses(monkeypatch, [
        _tool_resp("search_schema", '{"question": "x"}', "c1"),
        _text_resp("暂时无法回答。"),
    ])

    out = agent.run("随便问问")
    assert out["result"] is None
