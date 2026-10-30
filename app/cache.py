"""语义缓存：相同问题直接命中缓存，省掉整条 LLM 调用链。

设计要点（面试可讲）：
1. key 用「归一化后的问题」而不是原文——去掉空格/标点/大小写差异，
   "上月销售额是多少？" 和 "上月销售额是多少" 命中同一个 key。
2. 只在回答成功时写入，失败不缓存——避免把一次网络抖动固化成永久错误。
3. Redis 连不上时自动降级为「无缓存」，不阻塞主流程（缓存是优化项，不是依赖项）。
4. 带版本前缀 nl2sql:v1:，提示词或 SQL 生成逻辑大改时提升版本号即可整体失效。
"""
import json
import re
import time
from typing import Any, Optional

import redis

from app.config import settings

# 归一化时要清掉的字符：空白 + 中英文标点
_NOISE = re.compile(
    r"[\s\u3000,，.。?？!！;；:：、\"'“”‘’()（）\[\]【】{}<>《》\-—_/\\|~`*#@$%^&+=]+"
)

KEY_PREFIX = "nl2sql:v1:"

# Redis 初始化失败后的冷却时间（秒）：期间直接判定为不可用，避免每次请求都等超时
_RETRY_COOLDOWN = 30

_client: Optional[redis.Redis] = None
_unavailable_until: float = 0.0

# 简易命中统计（进程内计数，够 demo 用；生产应上报到 Prometheus）
_stats = {"hit": 0, "miss": 0, "set": 0, "error": 0}


def normalize_question(question: str) -> str:
    """归一化问题文本：小写 + 去空白 + 去标点，作为缓存 key 的语义部分。"""
    return _NOISE.sub("", (question or "").strip().lower())


def build_key(question: str) -> str:
    """构造缓存 key。"""
    return KEY_PREFIX + normalize_question(question)


def get_client() -> Optional[redis.Redis]:
    """惰性建立 Redis 连接；不可用时返回 None（调用方按无缓存处理）。"""
    global _client, _unavailable_until

    if _client is not None:
        return _client
    if time.time() < _unavailable_until:
        return None

    try:
        client = redis.Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=1,  # 连不上最多卡 1s
            socket_timeout=1,
            # redis-py 8.x 默认协商 RESP3（HELLO 3），Redis < 6 不支持该命令，
            # 显式降到 RESP2 以兼容老版本（如 Windows 上的 Redis 5.0）
            protocol=2,
        )
        client.ping()
        _client = client
        return client
    except Exception:
        # 冷却期内不再重试，避免每次请求都付 1s 超时代价
        _unavailable_until = time.time() + _RETRY_COOLDOWN
        return None


def get(question: str) -> Optional[dict]:
    """查缓存。命中返回 dict，未登录/未命中/不可用都返回 None。"""
    client = get_client()
    if client is None:
        return None
    try:
        raw = client.get(build_key(question))
    except Exception:
        _stats["error"] += 1
        return None
    if raw is None:
        _stats["miss"] += 1
        return None
    try:
        _stats["hit"] += 1
        return json.loads(raw)
    except json.JSONDecodeError:
        _stats["error"] += 1
        return None


def set(question: str, value: dict[str, Any], ttl: Optional[int] = None) -> bool:
    """写缓存。只有调用方确认「回答成功」时才写。返回是否写入成功。"""
    client = get_client()
    if client is None:
        return False
    try:
        client.set(
            build_key(question),
            json.dumps(value, ensure_ascii=False),
            ex=ttl if ttl is not None else settings.cache_ttl,
        )
        _stats["set"] += 1
        return True
    except Exception:
        _stats["error"] += 1
        return False


def stats() -> dict:
    """缓存统计：给 /api/cache/stats 用的观测量。"""
    client = get_client()
    total = _stats["hit"] + _stats["miss"]
    return {
        "redis_available": client is not None,
        "redis_url": settings.redis_url if client is not None else None,
        "ttl_seconds": settings.cache_ttl,
        **{("hits" if k == "hit" else "misses" if k == "miss" else k): v
           for k, v in _stats.items()},
        "hit_rate": round(_stats["hit"] / total, 3) if total else 0.0,
    }


def clear_stats() -> None:
    for k in _stats:
        _stats[k] = 0


def invalidate(question: str) -> bool:
    """主动失效单条缓存（数据更新后调用）。"""
    client = get_client()
    if client is None:
        return False
    try:
        return bool(client.delete(build_key(question)))
    except Exception:
        return False
