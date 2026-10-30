"""Pydantic 请求/响应模型。"""
from typing import Any, Optional

from pydantic import BaseModel, Field


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500, description="自然语言问题")
    debug: bool = Field(False, description="是否返回完整工具调用过程")
    session_id: Optional[str] = Field(
        None, max_length=64, description="会话 ID；不传则新建会话，多轮追问需沿用同一 ID"
    )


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
    session_id: Optional[str] = Field(None, description="会话 ID，追问时回传")
    rewritten_question: Optional[str] = Field(
        None, description="指代消解后实际用于生成 SQL 的问题（无历史时同原问题）"
    )


class HealthResponse(BaseModel):
    status: str
    db_connected: bool
    llm_configured: bool
    redis_connected: bool = False
    auth_enabled: bool = False


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class LoginResponse(BaseModel):
    token: str
    token_type: str = "bearer"
    expires_in: int
    expires_at: int


class SchemaResponse(BaseModel):
    database: str
    tables: dict[str, list[dict]]
    relation_hints: list[str]
