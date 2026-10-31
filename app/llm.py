"""LLM 客户端封装：兼容 OpenAI SDK。

默认接火山方舟，模型 Doubao-Seed-Evolving。
火山方舟 base_url: https://ark.cn-beijing.volces.com/api/v3
换其他兼容 OpenAI 接口的服务，改 base_url + model 即可。

注意 Doubao-Seed-Evolving 的两处差异（按 DeepSeek 的写法传参会报错）：
- 默认开启深度思考，思考内容计入输出 token，是当前最大的成本项；
- 控制思考长度用 reasoning_effort，官方支持取值是 minimal/low/medium/high
  （默认 high），其中 minimal 表示关闭思考；不要照 DeepSeek 的写法传 none。
"""
import time
from typing import Any, Optional

from openai import OpenAI

from app.config import settings

_client: Optional[OpenAI] = None

# 简单重试：网络抖动 / 限流时最多重试 3 次，指数退避
RETRY_TIMES = 3


def get_client() -> OpenAI:
    global _client
    if _client is None:
        if not settings.llm_api_key:
            raise RuntimeError(
                "未配置 LLM_API_KEY，请在 .env 中填写火山方舟的 API Key。"
            )
        _client = OpenAI(api_key=settings.llm_api_key, base_url=settings.llm_base_url)
    return _client


def chat(
    messages: list[dict],
    tools: Optional[list[dict]] = None,
    temperature: float = 0.2,
    max_tokens: int = 2000,
    reasoning_effort: Optional[str] = None,
) -> Any:
    """调用 LLM，支持 Function Calling（tools）。返回原始响应对象。

    reasoning_effort: 思考长度，None 表示用服务端默认（Doubao-Seed-Evolving 默认 high）。
    该模型的思考内容算进 completion_tokens，是当前最大的单项成本：
    实测写一条 SELECT 时默认档思考了 3,251 token、耗时 100 秒，
    切到 minimal 后是 54 token、2.6 秒，生成的 SQL 与默认档一致。

    取值只有 minimal / low / medium / high，关闭思考用 minimal。
    """
    kwargs: dict = dict(
        model=settings.llm_model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if reasoning_effort:
        kwargs["reasoning_effort"] = reasoning_effort

    last_exc: Optional[Exception] = None
    for attempt in range(RETRY_TIMES):
        try:
            return get_client().chat.completions.create(**kwargs)
        except Exception as e:
            last_exc = e
            if attempt < RETRY_TIMES - 1:
                time.sleep(1 + attempt)  # 指数退避
    raise last_exc  # type: ignore[misc]


def count_tokens(resp: Any) -> dict:
    """从响应中提取 token 用量。

    cached_tokens 是「命中前缀缓存、按折扣计费」的那部分输入量。
    它已经包含在 prompt_tokens 里（不额外增加总量），但决定真实账单：
    火山方舟的隐式缓存命中部分按原价 4 折计费，所以不看这个数字，
    就无法判断「token 花得多」到底是内容太胖，还是缓存没命中。

    字段位置因厂商而异，这里按优先级依次尝试：
    - 火山方舟 / OpenAI：usage.prompt_tokens_details.cached_tokens
    - DeepSeek 官方 API：usage.prompt_cache_hit_tokens
    """
    if resp.usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                "cached_tokens": 0}
    usage = resp.usage
    details = getattr(usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    if cached is None:
        cached = getattr(usage, "prompt_cache_hit_tokens", None)
    return {
        "prompt_tokens": usage.prompt_tokens or 0,
        "completion_tokens": usage.completion_tokens or 0,
        "total_tokens": usage.total_tokens or 0,
        "cached_tokens": cached or 0,
    }
