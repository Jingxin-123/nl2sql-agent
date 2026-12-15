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
        "list_tables": lambda args: f"[tables] {args.get('keyword', '')}",
        "describe_table": lambda args: f"[ddl] {args['table']}",
        "repair_sql": lambda args: f"SELECT 1 -- repaired from {args['last_sql']}",
    }

    for name, fn in impl.items():
        def wrapped(args, _fn=fn, _name=name):
            calls.append(_name)
            return _fn(args)
        monkeypatch.setitem(agent.TOOL_IMPL, name, wrapped)

    # 模型跳过检索直接执行时，服务端会补一次 search_schema——这里必须打桩，
    # 否则单测会真的连库拉 information_schema
    def fake_search(q, top_n=3, anchor_tables=None):
        calls.append("auto_retrieval")
        return "[auto schema]"

    monkeypatch.setattr(agent.schema_retriever, "search_schema", fake_search)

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
                        lambda q, ctx, prev=None: (calls.append("write_sql"), "SELECT COUNT(*) AS cnt FROM `user`")[1])
    return calls


def _install_responses(monkeypatch, responses: list) -> None:
    """按顺序吐出假响应；chat 被调用时逐个返回。"""
    seq = iter(responses)
    monkeypatch.setattr(agent, "chat", lambda **kwargs: next(seq))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110})


# ---------- 测试 ----------

def test_full_tool_chain(monkeypatch, fake_env) -> None:
    """list_tables -> describe_table -> execute_sql -> 最终回答。

    generate_sql 已从工具列表移除（写 SQL 是主模型的活，不再嵌套一次 LLM），
    所以完整链路是 4 次 LLM 调用、3 步工具。validate_sql 也已并入 execute_sql。
    """
    _install_responses(monkeypatch, [
        _tool_resp("list_tables", '{"keyword": ""}', "c1"),
        _tool_resp("describe_table", '{"table": "user"}', "c2"),
        _tool_resp("execute_sql", '{"sql": "SELECT COUNT(*) FROM `user` LIMIT 1000"}', "c3"),
        _text_resp("一共有 100 个用户。"),
    ])

    out = agent.run("一共有多少个用户？", fast_path=False)

    assert out["answer"] == "一共有 100 个用户。"
    assert out["tool_names"] == ["list_tables", "describe_table", "execute_sql"]
    assert len(out["steps"]) == 3
    assert out["usage"]["total_tokens"] == 440  # 4 次调用 × 110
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

    out = agent.run("随便问点什么", fast_path=False)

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

    out = agent.run("任意问题", fast_path=False)

    assert "[工具执行异常]" in out["steps"][0]["result_preview"]
    assert out["answer"] == "查询失败，请稍后重试。"


def test_missing_argument_is_reported(monkeypatch, fake_env) -> None:
    """LLM 漏传参数时，应把缺参信息作为工具结果返回而不是崩掉。"""
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", "{}", "c1"),  # 缺 sql 参数
        _text_resp("参数不全。"),
    ])

    out = agent.run("任意问题", fast_path=False)

    assert "[工具参数缺失]" in out["steps"][0]["result_preview"]
    assert out["answer"] == "参数不全。"


def test_max_steps_guard(monkeypatch, fake_env) -> None:
    """LLM 无限调工具时，达到 max_agent_steps 必须强制收口。"""
    from app.config import settings

    # 永远返回工具调用，永不给出最终回答
    monkeypatch.setattr(agent, "chat",
                        lambda **kwargs: _tool_resp("list_tables", '{"keyword": "x"}'))
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})

    out = agent.run("死循环测试", fast_path=False)

    assert out.get("truncated") is True
    assert len(out["steps"]) == settings.max_agent_steps


# ---------- 结构化结果回传（前端表格/图表依赖） ----------

def test_run_returns_structured_result(monkeypatch, fake_env) -> None:
    """Agent 必须把 execute_sql 的原始结果带回，而不是只给 200 字预览。"""
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", '{"sql": "SELECT COUNT(*) AS cnt FROM `user`"}', "c1"),
        _text_resp("一共 100 个用户。"),
    ])

    out = agent.run("一共有多少个用户？", fast_path=False)

    assert out["result"] is not None
    assert out["result"]["columns"] == ["cnt"]
    assert out["result"]["rows"] == [{"cnt": 100}]
    assert out["result"]["row_count"] == 1


def test_run_result_is_none_without_execution(monkeypatch, fake_env) -> None:
    """只有检索、没有真正执行 SQL 时，不应编造结果。"""
    _install_responses(monkeypatch, [
        _tool_resp("list_tables", '{"keyword": ""}', "c1"),
        _text_resp("暂时无法回答。"),
    ])

    out = agent.run("随便问问", fast_path=False)
    assert out["result"] is None


# ---------- 跳过检索直接执行：服务端必须补上下文 ----------

def test_execute_without_retrieval_gets_auto_context(monkeypatch, fake_env) -> None:
    """模型没检索就执行时，服务端补一次检索并随工具结果回喂。

    这是「先 list/describe」从软约束变硬约束的地方：不拦执行（拦了就白付一轮），
    但把结构塞回给它，下一次它才有依据改对。
    """
    _install_responses(monkeypatch, [
        _tool_resp("execute_sql", '{"sql": "SELECT COUNT(*) FROM `user`"}', "c1"),
        _text_resp("一共 100 个用户。"),
    ])

    out = agent.run("一共有多少个用户？", fast_path=False)

    assert fake_env.count("auto_retrieval") == 1
    assert out["answer"] == "一共 100 个用户。"


# ---------- 结果自检接入（Agent 3.0 的自我复查能力） ----------

def _run_with_exec_result(monkeypatch, result: dict, question: str = "每个类目的销售额") -> dict:
    """用给定的执行结果跑一遍完整 Agent，用于验证自检是否被触发。

    重规划在这里打桩：EMPTY_RESULT 属于信息类失败，会真的触发一次 high 档
    规划调用。本文件只关心「自检提示有没有拼进工具结果」，重规划的编排
    在 tests/test_replan.py 里单独测，两边不互相绑架。
    """
    monkeypatch.setitem(agent.TOOL_IMPL, "list_tables", lambda args: "[tables] ok")
    monkeypatch.setattr(agent.sql_tools, "execute_sql", lambda sql: result)
    monkeypatch.setattr(agent, "_replan_after_failure",
                        lambda *a, **k: ("", [], {}, "stub"))
    _install_responses(monkeypatch, [
        _tool_resp("list_tables", '{"keyword": ""}', "c1"),
        _tool_resp("execute_sql", '{"sql": "SELECT name FROM category"}', "c3"),
        _text_resp("完成。"),
    ])
    return agent.run(question, fast_path=False)


def _exec_result(rows: list[dict], columns: list[str]) -> dict:
    return {"ok": True, "columns": columns, "rows": rows, "row_count": len(rows),
            "latency_ms": 1, "sql": "SELECT name FROM category"}


def test_critique_hint_is_appended_on_suspicious_result(monkeypatch) -> None:
    """结果可疑时，自检提示必须拼进工具返回值交给模型，而不是只记日志。"""
    out = _run_with_exec_result(monkeypatch, _exec_result([], []))

    assert out["critique_triggered"] == 1
    step = [s for s in out["steps"] if s["tool"] == "execute_sql"][0]
    assert "critique" in step
    assert "EMPTY_RESULT" in step["critique"]["codes"]
    assert "[结果自检]" in step["result_preview"]


def test_critique_silent_on_healthy_result(monkeypatch) -> None:
    """正常结果不打扰模型：自检只在该说话的时候说话。"""
    rows = [{"name": "手机数码", "sales": 753122.85}, {"name": "家用电器", "sales": 460025.88}]
    out = _run_with_exec_result(monkeypatch, _exec_result(rows, ["name", "sales"]))

    assert out["critique_triggered"] == 0
    step = [s for s in out["steps"] if s["tool"] == "execute_sql"][0]
    assert "critique" not in step
    assert "[结果自检]" not in step["result_preview"]


def test_critique_skipped_when_execution_failed(monkeypatch) -> None:
    """执行失败交给 repair 处理，不该再叠加一层自检提示。"""
    failed = {"ok": False, "error_type": "SYNTAX_ERROR", "error": "bad sql",
              "columns": [], "rows": None, "row_count": 0, "latency_ms": 1,
              "sql": "SELECT name FROM category"}
    out = _run_with_exec_result(monkeypatch, failed)

    assert out["critique_triggered"] == 0
    assert "[结果自检]" not in out["steps"][-1]["result_preview"]
