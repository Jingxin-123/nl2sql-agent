"""多轮对话 P0：上一轮 SQL 的跨轮传递。

这一层只回答一个问题——「上一轮怎么查的」能不能到达本轮生成 SQL 的提示里。
此前它到不了：get_history 把 sql 丢了，而 _call_generate_sql 是独立起一条
prompt，本来就看不到 messages 里的历史。所以多轮只能靠结论文字重新生成，
每轮都等于从零开始。

意图判定、增量校验、post_agg 包一层都在 P1/P2，这里不涉及。
"""
from app import agent
from app import session as session_mod


# ---------- 会话侧：取上一轮 SQL ----------

def test_last_sql_returns_latest_sql() -> None:
    sid = session_mod.create_session()
    session_mod.append_turn(sid, "q1", "a1", "SELECT 1")
    session_mod.append_turn(sid, "q2", "a2", "SELECT 2")
    assert session_mod.last_sql(sid) == "SELECT 2"
    session_mod.reset(sid)


def test_last_sql_none_when_no_turn() -> None:
    sid = session_mod.create_session()
    assert session_mod.last_sql(sid) is None
    session_mod.reset(sid)


def test_last_sql_skips_turn_without_sql() -> None:
    """执行失败的轮次不记 sql，取到的是更早那条能跑的。

    否则下一轮会拿一条跑不通的 SQL 当基底做增量修改，错误一路累积。
    """
    sid = session_mod.create_session()
    session_mod.append_turn(sid, "q1", "a1", "SELECT 1")
    session_mod.append_turn(sid, "q2", "执行失败", None)
    assert session_mod.last_sql(sid) == "SELECT 1"
    session_mod.reset(sid)


def test_last_sql_none_for_unknown_or_empty_session() -> None:
    assert session_mod.last_sql("no-such-session") is None
    assert session_mod.last_sql(None) is None


# ---------- 生成侧：上一轮 SQL 进不进提示 ----------

def _capture_prompt(monkeypatch, **call_kwargs) -> str:
    """跑一次 _call_generate_sql，把最终拼出来的 prompt 截下来。"""
    captured: dict = {}

    class _Resp:
        class _Choice:
            class _Message:
                content = "SELECT 1"
            message = _Message()
        choices = [_Choice()]
        usage = None

    def fake_chat(**kwargs):
        captured["prompt"] = kwargs["messages"][0]["content"]
        return _Resp()

    monkeypatch.setattr(agent, "chat", fake_chat)
    agent._call_generate_sql(**call_kwargs)
    return captured["prompt"]


def test_prompt_contains_prev_sql_when_given(monkeypatch) -> None:
    prompt = _capture_prompt(
        monkeypatch, question="只看英国的",
        schema_context="[schema]", prev_sql="SELECT country FROM `user`",
    )
    assert "SELECT country FROM `user`" in prompt
    assert "上一轮 SQL" in prompt
    # 必须同时给出「改」和「重来」两条路径，否则模型会在新问题上硬套旧表
    assert "最小修改" in prompt and "忽略上一轮" in prompt


def test_prompt_has_no_prev_block_by_default(monkeypatch) -> None:
    """首轮不应出现上一轮 SQL 块，避免无谓的 token 与误导。"""
    prompt = _capture_prompt(monkeypatch, question="各城市销售额", schema_context="[schema]")
    assert "上一轮 SQL" not in prompt


def test_prompt_truncates_overlong_prev_sql(monkeypatch) -> None:
    long_sql = "SELECT " + ", ".join(f"c{i}" for i in range(2000)) + " FROM t"
    prompt = _capture_prompt(monkeypatch, question="只看英国的",
                             schema_context="[s]", prev_sql=long_sql)
    assert "已截断" in prompt


# ---------- 编排侧：prev_sql 有没有被送进 Agent ----------

def test_agent_messages_contain_prev_sql_block(monkeypatch) -> None:
    """generate_sql 工具移除后，上一轮 SQL 改为一条 system 消息注入。

    模型现在自己写 SQL，看不到这段就等于每轮从零开始——所以这一条是
    多轮能不能工作的直接判据。
    """
    import types

    seen: dict = {}

    def fake_chat(messages=None, tools=None, **kwargs):
        seen["messages"] = messages
        msg = types.SimpleNamespace(content="完成。", tool_calls=None)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=msg)],
            usage=types.SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )

    monkeypatch.setattr(agent, "chat", fake_chat)
    monkeypatch.setattr(agent, "count_tokens",
                        lambda resp: {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2})

    out = agent._run_agent("只看英国的", prev_sql="SELECT 2")

    blob = "\n".join(m.get("content") or "" for m in seen["messages"])
    assert "上一轮 SQL" in blob and "SELECT 2" in blob
    # 参考块必须是 system 消息，不能混进用户问题里
    assert any(m["role"] == "system" and "SELECT 2" in (m.get("content") or "")
               for m in seen["messages"])
    assert out["answer"] == "完成。"


def test_run_passes_prev_sql_into_agent_loop(monkeypatch) -> None:
    """run() 要把 prev_sql 交到 _run_agent，不能在中途丢掉。"""
    seen: dict = {}
    monkeypatch.setattr(agent, "_run_agent",
                        lambda q, history=None, prev_sql=None, spec=None: seen.update(prev=prev_sql) or {"ok": True})
    agent.run("只看英国的", history=[{"role": "user", "content": "q1"}],
              prev_sql="SELECT 2")
    assert seen["prev"] == "SELECT 2"
