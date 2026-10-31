"""Query Rewrite：多轮指代消解。

把「那它的复购率呢」「这个类目上月多少」这类依赖上文的追问，
补全成可独立执行的完整问题，再交给 Agent 生成 SQL。

为什么要单独一步（面试可讲）：
- 检索和 SQL 生成都需要「完整、无指代」的问题，否则 schema 检索命中率会掉；
- 历史对话直接塞进 tools 循环会污染工具调用上下文、抬高 token 成本，
  先用一次轻量 LLM 调用把问题收敛成一句独立问句，后续链路只处理这一句。
- 改写失败（网络/解析异常）时降级为原问题，绝不阻断主流程。
"""
from typing import Optional

from app.llm import chat

REWRITE_PROMPT = """你是查询改写助手。根据对话历史，把用户最新的问题改写成一句**独立、完整、无指代**的中文查询问题。

规则：
1. 只做指代补全和省略补充，不要改变用户意图，不要新增条件
2. 把「它/这个/那个/该商品/上述」等指代替换成历史中的具体实体
3. 如果最新问题本身已经完整（不依赖上文），原样输出
4. 只输出改写后的问题，不要解释、不要引号、不要任何前缀

【对话历史】
{history}

【最新问题】{question}

【改写结果】"""


def _format_history(history: list[dict]) -> str:
    lines = []
    for m in history:
        role = "用户" if m.get("role") == "user" else "助手"
        content = (m.get("content") or "").strip().replace("\n", " ")
        if len(content) > 200:  # 结论可能很长，截断避免挤占提示词
            content = content[:200] + "…"
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def needs_rewrite(question: str, history: list[dict]) -> bool:
    """无历史时不需要改写；有历史时一律尝试改写（由 LLM 判断是否真的需要）。"""
    return bool(history) and bool(question.strip())


def rewrite(question: str, history: list[dict], max_retries: int = 0) -> str:
    """返回改写后的问题；任何异常都降级返回原问题。"""
    if not needs_rewrite(question, history):
        return question

    prompt = REWRITE_PROMPT.format(
        history=_format_history(history[-4:]),  # 最近 2 轮
        question=question,
    )
    try:
        # minimal：只做指代消解（把「它」补成具体对象），不需要推理
        resp = chat(messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=200,
                    reasoning_effort="minimal")
        new_q = (resp.choices[0].message.content or "").strip()
    except Exception:
        return question

    # 清洗模型可能带出来的前缀/引号（先剥前缀再剥引号，顺序不能反）
    new_q = (new_q or "").strip()
    if new_q.startswith("改写结果"):
        new_q = new_q.split("：", 1)[-1].split(":", 1)[-1] if ("：" in new_q or ":" in new_q) else ""
    new_q = new_q.strip().strip('"“”\'').strip()
    if not new_q or len(new_q) > 300:
        return question
    return new_q
