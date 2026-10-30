"""语义缓存模块测试。

分两类：
- 纯函数（归一化、key 构造）：不依赖 Redis
- 可用性降级：Redis 连不上时必须安全返回 None/False，绝不抛异常打断主流程
"""
import pytest

from app import cache


# ---------- 纯函数 ----------

def test_normalize_removes_punctuation_and_space() -> None:
    assert cache.normalize_question("  上月销售额是多少？ ") == "上月销售额是多少"
    assert cache.normalize_question("上月销售额是多少") == "上月销售额是多少"


def test_normalize_is_case_insensitive_for_english() -> None:
    assert cache.normalize_question("Top 5 PRODUCTS!") == "top5products"


def test_build_key_has_version_prefix() -> None:
    key = cache.build_key("一共有多少个用户？")
    assert key.startswith("nl2sql:v1:")
    assert key == "nl2sql:v1:一共有多少个用户"


def test_same_question_with_different_punctuation_hits_same_key() -> None:
    """这是缓存能命中的前提：标点/空格差异不影响 key。"""
    a = cache.build_key("销售额最高的5个商品？")
    b = cache.build_key("销售额最高的5个商品")
    c = cache.build_key("  销售额最高的5个商品! ")
    assert a == b == c


def test_different_questions_get_different_keys() -> None:
    assert cache.build_key("销售额") != cache.build_key("订单量")


# ---------- 降级行为 ----------

@pytest.fixture()
def dead_redis(monkeypatch):
    """把 Redis 指向一个不存在的端口，模拟服务不可用。"""
    from app.config import settings

    monkeypatch.setattr(settings, "redis_url", "redis://127.0.0.1:6399/0")
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_unavailable_until", 0.0)
    yield
    monkeypatch.setattr(cache, "_client", None)
    monkeypatch.setattr(cache, "_unavailable_until", 0.0)


def test_get_returns_none_when_redis_down(dead_redis) -> None:
    assert cache.get("任意问题") is None


def test_set_returns_false_when_redis_down(dead_redis) -> None:
    assert cache.set("任意问题", {"answer": "x"}) is False


def test_stats_reports_unavailable(dead_redis) -> None:
    s = cache.stats()
    assert s["redis_available"] is False
    assert s["redis_url"] is None


def test_cooldown_prevents_repeated_timeout(dead_redis, monkeypatch) -> None:
    """首次失败后应进入冷却期，冷却期内不再尝试连接。"""
    cache.get("问题A")  # 触发一次失败，设置冷却
    assert cache._unavailable_until > 0

    calls = []
    monkeypatch.setattr(cache.redis.Redis, "from_url",
                        lambda *a, **kw: calls.append(1))
    cache.get("问题B")
    assert calls == []  # 冷却期内没有再次建连
