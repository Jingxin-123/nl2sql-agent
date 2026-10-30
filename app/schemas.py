"""Pydantic 请求/响应模型。"""
from typing import Any, Optional

from pydantic import BaseModel, Field


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="自然语言问题")
    debug: bool = Field(False, description="是否返回完整工具调用过程")


class QueryResponse(BaseModel):
    question: str
    answer: str
    sql: Optional[str] = None  # 最后执行的 SQL（可从 steps 中提取）
    result: Optional[dict] = None
    steps: list[dict] = Field(default_factory=list)
    tool_names: list[str] = Field(default_factory=list)
    usage: dict = Field(default_factory=dict)
    latency_ms: int = 0
    cached: bool = Field(False, description="是否命中语义缓存")


class HealthResponse(BaseModel):
    status: str
    db_connected: bool
    llm_configured: bool


class SchemaResponse(BaseModel):
    database: str
    tables: dict[str, list[dict]]
    relation_hints: list[str]
