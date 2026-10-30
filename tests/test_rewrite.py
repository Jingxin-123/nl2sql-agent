"""Query Rewrite（指代消解）测试：mock LLM，不产生真实调用。"""
from types import SimpleNamespace

import pytest

from app import rewrite


def _resp(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


HISTORY = [
    {"role": "user", "content": "上月销售额最高的商品是哪个？"},
    {"role": "assistant", "content": "是「降噪耳机」，销售额 12.3 万。SQL: SELECT ..."},
]


def test_no_history_skips_rewrite() -> None:
    assert rewrite.needs_rewrite("有多少用户", []) is False
    assert rewrite.rewrite("有多少用户", []) == "有多少用户"


def test_rewrite_resolves_pronoun(monkeypatch) -> None:
    monkeypatch.setattr(rewrite, "chat", lambda **kw: _resp("降噪耳机的复购率是多少？"))
    out = rewrite.rewrite("那它的复购率呢", HISTORY)
    assert out == "降噪耳机的复购率是多少？"


def test_rewrite_strips_quotes_and_prefix(monkeypatch) -> None:
    monkeypatch.setattr(rewrite, "chat", lambda **kw: _resp("改写结果：“降噪耳机的复购率是多少？”"))
    out = rewrite.rewrite("那它的复购率呢", HISTORY)
    assert out == "降噪耳机的复购率是多少？"


def test_rewrite_degrades_on_llm_error(monkeypatch) -> None:
    """LLM 异常时必须降级为原问题，不能把整个查询打挂。"""

    def boom(**kwargs):
        raise RuntimeError("网络超时")

    monkeypatch.setattr(rewrite, "chat", boom)
    assert rewrite.rewrite("那它的复购率呢", HISTORY) == "那它的复购率呢"


def test_rewrite_degrades_on_empty_output(monkeypatch) -> None:
    monkeypatch.setattr(rewrite, "chat", lambda **kw: _resp("   "))
    assert rewrite.rewrite("那它的复购率呢", HISTORY) == "那它的复购率呢"


def test_rewrite_degrades_on_overlong_output(monkeypatch) -> None:
    monkeypatch.setattr(rewrite, "chat", lambda **kw: _resp("啊" * 400))
    assert rewrite.rewrite("那它的复购率呢", HISTORY) == "那它的复购率呢"


def test_history_is_truncated_in_prompt(monkeypatch) -> None:
    """超长结论要截断，避免把整段 SQL 塞进改写提示词。"""
    captured = {}

    def fake_chat(messages, **kwargs):
        captured["prompt"] = messages[0]["content"]
        return _resp("独立问题")

    monkeypatch.setattr(rewrite, "chat", fake_chat)
    rewrite.rewrite("那它的复购率呢", [{"role": "assistant", "content": "长" * 1000}])
    assert "…" in captured["prompt"]
