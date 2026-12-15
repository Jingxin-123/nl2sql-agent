"""多步能力（S4）单测：探路查询的准入、结果压缩、执行编排。

这一层锁五件事：
1. query_sql 不是随时可用的——默认（max_queries=0）直接判非法，
   重规划路径也就自然拿不到它；
2. 检索步与查询步分开计数，查数据不能挤掉看结构的名额；
3. 非 SELECT 的语句在计划层就被拦下，不等到执行时才发现；
4. 中间结果被压成「事实」而不是原始 rows：标量、多行、0 行、失败四种形态
   要能区分，尤其「执行失败」不能长得像「查出 0 行」；
5. 探路查询失败不中断计划，也不污染最终的 result（前端不能画中间结果）。

运行：python -m pytest tests/test_multi_step.py -v
"""
import json
import types

import pytest

from app import agent, planner


def _plan(*steps) -> planner.Plan:
    return planner.Plan.model_validate({"steps": list(steps)})


def _query_step(sid: str = "q1", sql: str = "SELECT COUNT(*) AS n FROM orders") -> dict:
    return {"id": sid, "tool": "query_sql", "args": {"sql": sql},
            "deps": [], "goal": "看订单表量级"}


def _schema_step(sid: str = "s1") -> dict:
    return {"id": sid, "tool": "describe_table", "args": {"table": "orders"},
            "deps": [], "goal": "看订单表结构"}


# ---------- 准入：query_sql 需要显式开启 ----------

def test_query_step_rejected_by_default() -> None:
    """默认 max_queries=0：任何不显式开启多步的调用方（含重规划）都拿不到 query_sql。"""
    plan = _plan(_query_step())
    errs = planner.validate(plan, max_steps=6)
    assert any("超过上限 0" in e for e in errs)


def test_query_step_allowed_when_budget_given() -> None:
    assert planner.validate(_plan(_query_step()), max_steps=6, max_queries=2) == []


def test_query_step_over_budget() -> None:
    plan = _plan(_query_step("q1"), _query_step("q2"), _query_step("q3"))
    errs = planner.validate(plan, max_steps=6, max_queries=2)
    assert any("query_sql 3 步" in e for e in errs)


def test_schema_and_query_budgets_are_independent() -> None:
    """3 步检索 + 2 步查询：两个预算各自都不超，就不该报错。"""
    plan = _plan(
        _schema_step("s1"), _schema_step("s2"), _schema_step("s3"),
        _query_step("q1"), _query_step("q2"),
    )
    assert planner.validate(plan, max_steps=3, max_queries=2) == []
    # 反过来，检索超了要单独报出来（而不是笼统说「计划 5 步超过上限 3」）
    errs = planner.validate(plan, max_steps=2, max_queries=2)
    assert any("检索步骤 3 步" in e for e in errs)


# ---------- 语句形态 ----------

def test_query_step_rejects_non_select() -> None:
    plan = _plan(_query_step(sql="DROP TABLE orders"))
    errs = planner.validate(plan, max_steps=6, max_queries=2)
    assert any("只允许 SELECT" in e for e in errs)


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM orders",
    "  select 1",
    "(SELECT 1)",
    "WITH t AS (SELECT 1) SELECT * FROM t",
])
def test_looks_select_accepts_queries(sql: str) -> None:
    assert planner._looks_select(sql) is True


@pytest.mark.parametrize("sql", [
    "INSERT INTO orders VALUES (1)",
    "UPDATE orders SET amount = 0",
    "CREATE TEMPORARY TABLE t (id INT)",
])
def test_looks_select_rejects_writes(sql: str) -> None:
    assert planner._looks_select(sql) is False


def test_query_sql_arg_has_its_own_length_limit() -> None:
    """SQL 参数用 2000 的上限（普通参数的 120 对 JOIN 查询太短）。"""
    long_sql = "SELECT " + "a, " * 700 + "1 FROM orders"
    plan = _plan(_query_step(sql=long_sql))
    errs = planner.validate(plan, max_steps=6, max_queries=2)
    assert any("过长" in e and str(planner.MAX_SQL_LEN) in e for e in errs)


def test_parse_honours_max_queries() -> None:
    raw = json.dumps({"steps": [_query_step()]})
    plan, err = planner.parse(raw, max_steps=6)          # 默认不允许
    assert plan is None and "超过上限" in err
    plan, err = planner.parse(raw, max_steps=6, max_queries=2)
    assert err == "" and plan is not None


def test_prompt_states_query_boundary(monkeypatch) -> None:
    # 表目录和指标清单都打桩，单测不连库
    monkeypatch.setattr(planner.schema_tools, "list_tables",
                        lambda keyword="": "[catalog] orders / user")
    monkeypatch.setattr(planner.schema_retriever, "load_metrics",
                        lambda: {"metrics": {"退款率": {}, "销售额": {}}})
    p = planner.build_prompt("退款率最高的类目", max_steps=4, max_queries=2)
    # 边界必须写进提示词：不写，模型会把「探路」当「算答案」
    assert "query_sql" in p and "最多 2 步" in p
    assert "不要用它计算用户要的答案" in p


# ---------- 结果压缩 ----------

def _ok(rows: list[dict], columns: list[str], row_count: int | None = None) -> dict:
    return {"ok": True, "columns": columns, "rows": rows,
            "row_count": row_count if row_count is not None else len(rows)}


def test_fact_scalar_is_flagged() -> None:
    fact = agent._subquery_fact("q1", "SELECT MIN(order_time) FROM orders",
                                _ok([{"m": "2010-12-01"}], ["m"]))
    assert "单个值 2010-12-01" in fact
    assert "标量" in fact and "硬编码" in fact


def test_fact_truncates_rows() -> None:
    rows = [{"status": f"s{i}", "n": i} for i in range(20)]
    fact = agent._subquery_fact("q1", "SELECT status, COUNT(*) FROM orders GROUP BY status",
                                _ok(rows, ["status", "n"], row_count=20),
                                preview_rows=5)
    assert "结果: 20 行" in fact
    assert "仅展示前 5 行" in fact
    assert fact.count("|") <= 10          # 5 行 × 1 个分隔符


def test_fact_empty_result_is_a_fact() -> None:
    fact = agent._subquery_fact("q1", "SELECT 1 FROM orders WHERE 1=0",
                                _ok([], [], row_count=0))
    assert "0 行" in fact and "没有数据" in fact


def test_fact_failure_is_marked_unusable() -> None:
    """失败不能长得像「0 行」：模型会把「查不了」当成「库里没有」。"""
    fact = agent._subquery_fact("q1", "SELECT nope FROM orders", {
        "ok": False, "error_type": "COLUMN_NOT_FOUND", "error": "Unknown column 'nope'",
        "rows": None, "row_count": 0,
    })
    assert "执行失败" in fact and "不是事实" in fact
    assert "0 行" not in fact


def test_fact_handles_none_raw() -> None:
    fact = agent._subquery_fact("q1", "SELECT 1", None)
    assert "未能执行" in fact and "不要引用" in fact


# ---------- 执行编排 ----------

@pytest.fixture()
def exec_env(monkeypatch):
    """工具层打桩：检索返回文本，查询返回可控结果，全程不连库。"""
    state: dict = {"sql_calls": [], "result": _ok([{"n": 36594}], ["n"]),
                   "describe_calls": []}

    monkeypatch.setitem(agent.TOOL_IMPL, "describe_table",
                        lambda args: (state["describe_calls"].append(args["table"]),
                                      f"[ddl] {args['table']}")[1])

    def fake_execute(sql: str):
        state["sql_calls"].append(sql)
        return state["result"]

    monkeypatch.setattr(agent.sql_tools, "execute_sql", fake_execute)
    return state


def test_execute_plan_runs_query_through_execute_path(exec_env) -> None:
    plan = _plan(_schema_step(), _query_step())
    steps, context = agent._execute_plan(plan, "有多少订单？", None, [])

    # 查询走的是 execute_sql 通道（AST 校验/只读/超时都在里面），不另开一条路
    assert exec_env["sql_calls"] == ["SELECT COUNT(*) AS n FROM orders"]
    assert [s["tool"] for s in steps] == ["describe_table", "query_sql"]

    q = steps[1]
    assert q["query"] is True and q["ok"] is True
    assert q["row_count"] == 1
    assert q["planned"] is True
    # 中间结果只以事实形态进上下文，原始 rows 不进 trace
    assert "36594" in context and "rows" not in q

    # 结构步骤的产出也要在上下文里，两者共存（顺序保持计划顺序）
    assert context.index("[ddl] orders") < context.index("[子查询 q1]")


def test_query_failure_does_not_stop_plan(exec_env) -> None:
    exec_env["result"] = {"ok": False, "error_type": "TABLE_NOT_FOUND",
                          "error": "Table 'x.orderz' doesn't exist",
                          "rows": None, "row_count": 0}
    plan = _plan(_query_step(), _schema_step("s2"))
    steps, context = agent._execute_plan(plan, "x", None, [])

    # 探路失败只丢一步事实，后面的结构检索照跑
    assert [s["tool"] for s in steps] == ["query_sql", "describe_table"]
    assert steps[0]["ok"] is False
    assert "执行失败" in context and "[ddl] orders" in context


def test_execute_plan_keeps_query_result_out_of_last_result(exec_env) -> None:
    """_execute_plan 的返回值里没有 raw 结果——中间的探路数字不能变成前端图表。"""
    steps, _ = agent._execute_plan(_plan(_query_step()), "x", None, [])
    assert "result" not in steps[0]
    assert {"tool", "arguments", "result_preview", "query", "sql", "row_count"} <= set(steps[0])


# ---------- 计划路径统计 ----------

def _text_resp(text: str) -> types.SimpleNamespace:
    msg = types.SimpleNamespace(content=text, tool_calls=None)
    return types.SimpleNamespace(
        choices=[types.SimpleNamespace(message=msg)],
        usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


@pytest.fixture()
def multi_env(monkeypatch, exec_env):
    plan_raw = {"raw": json.dumps({"steps": [_schema_step(), _query_step()]})}
    monkeypatch.setattr(agent.planner_mod, "build_prompt",
                        lambda q, max_steps, prev_sql=None, max_queries=0, spec=None: "PLAN_PROMPT")
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 20, "completion_tokens": 5,
                                      "total_tokens": 25})

    calls = {"n": 0}

    def fake_chat(messages, tools=None, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _text_resp(plan_raw["raw"])
        return _text_resp("完成。")

    monkeypatch.setattr(agent, "chat", fake_chat)
    return {"plan": plan_raw, "exec": exec_env}


def test_run_planned_counts_subqueries(multi_env) -> None:
    out = agent._run_planned("有多少订单？")
    assert out["planner"] is True
    assert out["subqueries"] == 1
    assert out["plan"]["queries"] == 1
    assert out["plan"]["queries_failed"] == 0
    assert out["tool_names"] == ["plan", "describe_table", "query_sql"]
    # 探路有了、最终 SQL 却没有：这种情况必须能被观测到，
    # 否则模型「拿子查询的数字当答案」会静默退化成一个没有 SQL 可复核的结论
    assert out.get("no_final_sql") is True


def test_run_planned_counts_subquery_failures(multi_env) -> None:
    multi_env["exec"]["result"] = {"ok": False, "error_type": "COLUMN_NOT_FOUND",
                                   "error": "Unknown column 'n'",
                                   "rows": None, "row_count": 0}
    out = agent._run_planned("有多少订单？")
    assert out["subqueries"] == 1 and out["plan"]["queries_failed"] == 1
    # 计划被判失败时不能整单回退：结构检索已经跑过，回退等于重付一次
    assert out["planner"] is True
