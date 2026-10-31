"""会话管理：保存多轮对话历史，供指代消解与上下文拼装使用。

存储选择：进程内字典（OrderedDict 做 LRU + TTL 淘汰）。
- demo 场景够用，零依赖；
- 生产应换成 Redis（多副本共享）或数据库（持久化 + 审计），
  接口签名保持不变即可平滑替换。
"""
import threading
import time
import uuid
from collections import OrderedDict
from typing import Optional

MAX_SESSIONS = 500        # 最多保留的会话数，超出按 LRU 淘汰
SESSION_TTL = 3600        # 单会话闲置过期时间（秒）
MAX_HISTORY_TURNS = 6     # 单会话最多保留的轮次（一问一答算一轮）

_lock = threading.Lock()
_sessions: "OrderedDict[str, dict]" = OrderedDict()


def create_session() -> str:
    """新建会话，返回 session_id。"""
    sid = uuid.uuid4().hex[:16]
    with _lock:
        _sessions[sid] = {"history": [], "created_at": time.time(), "updated_at": time.time()}
        _sessions.move_to_end(sid)
        _evict_locked()
    return sid


def _evict_locked() -> None:
    """按 TTL 与容量淘汰（调用方需持有 _lock）。"""
    now = time.time()
    for sid in [s for s, v in _sessions.items() if now - v["updated_at"] > SESSION_TTL]:
        _sessions.pop(sid, None)
    while len(_sessions) > MAX_SESSIONS:
        _sessions.popitem(last=False)  # 淘汰最久未使用的


def get_session(session_id: str) -> Optional[dict]:
    """取会话；不存在或已过期返回 None。"""
    with _lock:
        _evict_locked()
        s = _sessions.get(session_id)
        if s is None:
            return None
        _sessions.move_to_end(session_id)
        return s


def ensure_session(session_id: Optional[str]) -> str:
    """传入 sid 则复用（不存在则新建并沿用该 id），不传则新建。"""
    if session_id:
        with _lock:
            if session_id not in _sessions:
                _sessions[session_id] = {"history": [], "created_at": time.time(),
                                         "updated_at": time.time()}
            return session_id
    return create_session()


def append_turn(session_id: str, question: str, answer: str,
                sql: Optional[str] = None, rewritten: Optional[str] = None,
                spec: Optional[dict] = None) -> None:
    """记录一轮问答。history 只存「问题 + 最终结论」，不存工具调用 trace。

    spec 单独存在会话上，不进 history：它是「上一轮到底要算什么」的结构化状态，
    下一轮要拿它做增量（换指标、加过滤、改时间），而不是拼进 messages 让模型
    从两段文字里反推。只保留最近一份——多轮继承只需要上一轮。
    """
    with _lock:
        s = _sessions.setdefault(
            session_id, {"history": [], "created_at": time.time(), "updated_at": time.time()}
        )
        s["history"].append(
            {"role": "user", "content": question, "rewritten": rewritten, "ts": time.time()}
        )
        s["history"].append(
            {"role": "assistant", "content": answer, "sql": sql, "ts": time.time()}
        )
        if spec:
            s["last_spec"] = spec
        # 只保留最近 N 轮
        del s["history"][: max(0, len(s["history"]) - MAX_HISTORY_TURNS * 2)]
        s["updated_at"] = time.time()
        _sessions.move_to_end(session_id)


def get_history(session_id: Optional[str]) -> list[dict]:
    """取历史消息（role/content 格式，可直接拼进 messages）。"""
    if not session_id:
        return []
    s = get_session(session_id)
    if not s:
        return []
    return [{"role": m["role"], "content": m["content"]} for m in s["history"]]


def last_sql(session_id: Optional[str]) -> Optional[str]:
    """取最近一条成功执行过的 SQL，作为下一轮的增量基底。

    只回传 SQL，不回传结果值：多轮要继承的是「怎么查的」，不是「查出了什么」。
    结果值进上下文既费 token，又容易被模型当成事实依据复述。

    失败轮次不记录 sql（见 append_turn 调用处），因此这里拿到的一定可执行，
    否则下一轮会在一条跑不通的 SQL 上做增量修改，错误会一路累积。
    """
    if not session_id:
        return None
    s = get_session(session_id)
    if not s:
        return None
    for m in reversed(s["history"]):
        if m.get("role") == "assistant" and (m.get("sql") or "").strip():
            return m["sql"]
    return None


def recent_turns(session_id: Optional[str], turns: int = 2) -> list[dict]:
    """取最近 N 轮原始记录（含 rewritten/sql），给 rewrite 提示词用。"""
    if not session_id:
        return []
    s = get_session(session_id)
    if not s:
        return []
    return s["history"][-turns * 2:]


def last_spec(session_id: Optional[str]) -> Optional[dict]:
    """取上一轮的结构化问题表示（QuerySpec 的 dict 形态）。

    多轮继承的基底。没有它的话，「只看英国的」这类追问只能让模型对着一句
    上一轮的 SQL 文本做最小修改——改没改对没有任何依据。
    """
    if not session_id:
        return None
    s = get_session(session_id)
    if not s:
        return None
    spec = s.get("last_spec")
    return spec if isinstance(spec, dict) else None


def reset(session_id: str) -> bool:
    with _lock:
        return _sessions.pop(session_id, None) is not None


def stats() -> dict:
    with _lock:
        return {"sessions": len(_sessions), "max_sessions": MAX_SESSIONS,
                "ttl_seconds": SESSION_TTL, "max_history_turns": MAX_HISTORY_TURNS}
