"""LLM 客户端封装：兼容 OpenAI SDK。

默认接智谱 BigModel，模型 glm-5.3-flashx。
智谱 base_url: https://open.bigmodel.cn/api/paas/v4
换其他兼容 OpenAI 接口的服务，改 base_url + model 即可。

注意 glm-5.3-flashx 的思考控制（与 Doubao/DeepSeek 都不同，照抄会报错）：
- 默认开启深度思考（reasoning_effort 默认 max），思考内容计入输出 token；
- reasoning_effort 只支持 low / high / max 三档，其中 low 是「最低思考」；
- 不支持 minimal / none / 关闭思考——传 thinking.type=disabled 会报错。
"""
import logging
import time
from typing import Any, Optional

from openai import OpenAI

from app.config import settings

logger = logging.getLogger(__name__)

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

    reasoning_effort: 思考长度，None 表示用服务端默认（glm-5.3-flashx 默认 max）。
    该模型的思考内容算进 completion_tokens，是当前最大的单项成本。

    取值只有 low / high / max 三档，low 是「最低思考」（flashx 不支持关闭思考，
    也不能传 minimal / none，否则报错）。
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


# --------------------------------------------------------------- Responses API
#
# 用 Responses API 的两个理由，都跟「前缀缓存」有关：
# - 方舟的显式缓存只在 Responses API 开放，Chat API 只有隐式缓存（命中不可控）；
# - previous_response_id 让固定内容不再随每轮重发。
#
# 这里既用了前缀缓存，也用了链式引用，但两者分工不同：
# - 第一轮指回「前缀」那条 response：SYSTEM_PROMPT + 工具定义由服务端持有；
# - 之后每轮指回「上一轮」的 response：历史在服务端累积，客户端只传增量。
# 只指前缀（不链式）会让客户端不得不把历史全量重发，第 6 轮的 input 是
# 前 5 轮的总和，token 随轮数近似平方增长——这是实测 34240 tokens 的来源。
# 链式的代价是历史不能再裁剪，取舍写在 agent._ResponsesRunner 的 docstring 里。


def _cache_extra(prefix: bool) -> dict:
    """方舟专有参数的载体。

    caching / thinking / expire_at 不在 OpenAI SDK 的 responses.create 签名里，
    只能走 extra_body 透传。

    thinking 固定成 disabled：方舟要求前后赋值一致才能命中缓存，
    而工具循环每轮只是「选一个工具」或「复述结论」，关掉思考最省，
    语义上也与原来 Chat 调用的 reasoning_effort="minimal" 一致。
    """
    body: dict = {"thinking": {"type": "disabled"}}
    if prefix:
        body["caching"] = {"type": "enabled", "prefix": True}
    body["expire_at"] = int(time.time()) + settings.llm_prefix_cache_ttl
    return body


def create_prefix_cache(system_prompt: str, tools: list[dict]) -> Optional[str]:
    """把系统提示与工具定义存成服务端前缀，返回可作 previous_response_id 的 id。

    失败一律返回 None，由调用方回落 Chat API——缓存是优化项，不能变成单点故障。
    文档写明的常见失败原因：未开通「推理（缓存）定价」、input 不足 256 tokens、
    stream=true（这里没开）。
    """
    if not settings.llm_prefix_cache:
        return None
    try:
        resp = get_client().responses.create(
            model=settings.llm_model,
            input=[{"role": "system", "content": system_prompt}],
            tools=tools,
            store=True,
            extra_body=_cache_extra(prefix=True),
        )
        logger.info("前缀缓存已创建: %s", resp.id)
        return resp.id
    except Exception as e:  # noqa: BLE001 - 优化项失败只降级，不中断查询
        logger.warning(
            "前缀缓存创建失败，本次回落 Chat API"
            "（常见原因：未开通「推理（缓存）定价」或模型不支持显式缓存）: %s", e
        )
        return None


def responses_turn(prev_response_id: str, items: list[dict]) -> Any:
    """基于上一条 response 跑一轮。items 只含本轮新增内容。

    方舟会把 prev_response_id 那条 response 的完整上下文（含首轮带进去的
    tools）接在后面，所以这里既不用再传历史，也不用再传 tools——
    方舟规定 tools 只能在首轮设置，后续轮次再传会冲突报错。
    """
    return get_client().responses.create(
        model=settings.llm_model,
        input=items,
        previous_response_id=prev_response_id,
        store=True,
        extra_body=_cache_extra(prefix=False),
    )


def extract_turn(resp: Any) -> tuple[list[dict], str]:
    """把 Responses 的 output 数组拆成统一的 (tool_calls, text)。

    tool_calls 对齐成 {id, name, arguments}，与 Chat API 的形状一致，
    这样 agent 主循环不用为两种 API 各写一套分派。
    """
    calls: list[dict] = []
    texts: list[str] = []
    for item in getattr(resp, "output", None) or []:
        kind = getattr(item, "type", "")
        if kind == "function_call":
            calls.append({
                "id": getattr(item, "call_id", "") or getattr(item, "id", ""),
                "name": getattr(item, "name", ""),
                "arguments": getattr(item, "arguments", "") or "{}",
            })
        elif kind == "message":
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", "") == "output_text":
                    texts.append(getattr(part, "text", "") or "")
    return calls, "".join(texts)


def count_tokens_responses(resp: Any) -> dict:
    """Responses 的 usage 键名与 Chat 不同，统一成同一套。

    差别：input_tokens / output_tokens；缓存命中在 input_tokens_details.cached_tokens。
    """
    usage = getattr(resp, "usage", None)
    if usage is None:
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                "cached_tokens": 0}
    details = getattr(usage, "input_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) if details is not None else None
    return {
        "prompt_tokens": getattr(usage, "input_tokens", 0) or 0,
        "completion_tokens": getattr(usage, "output_tokens", 0) or 0,
        "total_tokens": getattr(usage, "total_tokens", 0) or 0,
        "cached_tokens": cached or 0,
    }


def drop_prefix_cache(prefix_id: str) -> None:
    """删除前缀缓存以停止计存储费。失败忽略——到期后同样会停止计费。"""
    try:
        get_client().responses.delete(prefix_id)
    except Exception as e:  # noqa: BLE001
        logger.info("前缀缓存删除失败（不影响查询）: %s", e)
