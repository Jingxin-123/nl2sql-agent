"""会话管理测试：新建/复用、历史记录、轮次截断、TTL 过期、清空。"""
import time

import pytest

from app import session


@pytest.fixture(autouse=True)
def clean_sessions():
    """每个用例前清空全局会话表，避免用例间相互污染。"""
    with session._lock:
        session._sessions.clear()
    yield
    with session._lock:
        session._sessions.clear()


def test_create_and_get() -> None:
    sid = session.create_session()
    assert session.get_session(sid) is not None


def test_unknown_session_returns_none() -> None:
    assert session.get_session("not-exist") is None
    assert session.get_history("not-exist") == []
    assert session.recent_turns("not-exist") == []


def test_ensure_session_creates_when_missing() -> None:
    sid = session.ensure_session(None)
    assert session.get_session(sid) is not None

    custom = session.ensure_session("my-fixed-id")
    assert custom == "my-fixed-id"
    assert session.get_session("my-fixed-id") is not None


def test_append_turn_and_history_format() -> None:
    sid = session.create_session()
    session.append_turn(sid, "上月销售额", "上月销售额为 100 万", "SELECT 1")

    history = session.get_history(sid)
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[0]["content"] == "上月销售额"
    # 只暴露 role/content，trace 细节不外泄
    assert set(history[0].keys()) == {"role", "content"}


def test_history_is_truncated_to_max_turns() -> None:
    sid = session.create_session()
    for i in range(session.MAX_HISTORY_TURNS + 5):
        session.append_turn(sid, f"问题{i}", f"回答{i}")

    history = session.get_history(sid)
    assert len(history) <= session.MAX_HISTORY_TURNS * 2
    # 保留的是最近的记录
    assert history[-1]["content"] == f"回答{session.MAX_HISTORY_TURNS + 4}"


def test_session_expires_after_ttl() -> None:
    sid = session.create_session()
    with session._lock:
        session._sessions[sid]["updated_at"] = time.time() - session.SESSION_TTL - 1
    assert session.get_session(sid) is None


def test_reset_removes_session() -> None:
    sid = session.create_session()
    assert session.reset(sid) is True
    assert session.get_session(sid) is None
    assert session.reset(sid) is False


def test_recent_turns_returns_last_n() -> None:
    sid = session.create_session()
    for i in range(3):
        session.append_turn(sid, f"Q{i}", f"A{i}")
    recent = session.recent_turns(sid, turns=1)
    assert len(recent) == 2
    assert recent[0]["content"] == "Q2"


def test_capacity_eviction() -> None:
    """超过上限时淘汰最久未使用的会话，防止内存无限增长。"""
    ids = [session.create_session() for _ in range(session.MAX_SESSIONS + 5)]
    assert session.stats()["sessions"] <= session.MAX_SESSIONS
    assert session.get_session(ids[0]) is None
    assert session.get_session(ids[-1]) is not None
