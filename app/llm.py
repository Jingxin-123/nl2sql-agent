"""LLM 客户端封装：兼容 OpenAI SDK（火山方舟 / DeepSeek / 通义千问均适用）。

火山方舟 base_url: https://ark.cn-beijing.volces.com/api/v3
DeepSeek 官方   base_url: https://api.deepseek.com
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
                "未配置 LLM_API_KEY，请在 .env 中填写火山方舟 / DeepSeek 的 API Key。"
            )
        _client = OpenAI(api_key=settings.llm_api_key, base_url=settings.llm_base_url)
    return _client


def chat(
    messages: list[dict],
    tools: Optional[list[dict]] = None,
    temperature: float = 0.2,
    max_tokens: int = 2000,
) -> Any:
    """调用 LLM，支持 Function Calling（tools）。返回原始响应对象。"""
    kwargs: dict = dict(
        model=settings.llm_model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"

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
    """从响应中提取 token 用量。"""
    if resp.usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return {
        "prompt_tokens": resp.usage.prompt_tokens or 0,
        "completion_tokens": resp.usage.completion_tokens or 0,
        "total_tokens": resp.usage.total_tokens or 0,
    }
