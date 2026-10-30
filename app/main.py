"""FastAPI 入口：数据分析助手 Agent 服务。

接口：
- POST /api/query  自然语言查数（Agent 全流程）
- GET  /api/schema 数据库 Schema 概览
- GET  /health     健康检查
- GET  /           Swagger 文档入口说明
"""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from app import agent, schema_retriever, sql_tools
from app.config import settings
from app.schemas import HealthResponse, QueryRequest, QueryResponse, SchemaResponse

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="数据分析助手 Agent",
    description="业务人员用自然语言查询 MySQL 数据库：自动生成 SQL、安全执行并返回结果。",
    version="0.1.0",
)


@app.get("/", tags=["meta"], include_in_schema=False)
def index():
    """返回可视化查询界面。"""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    db_ok = False
    try:
        from app.db import get_readonly_conn

        c = get_readonly_conn()
        with c.cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
        c.close()
        db_ok = True
    except Exception:
        db_ok = False
    return HealthResponse(
        status="ok" if db_ok else "degraded",
        db_connected=db_ok,
        llm_configured=bool(settings.llm_api_key),
    )


@app.post("/api/query", response_model=QueryResponse, tags=["query"])
def query(req: QueryRequest) -> QueryResponse:
    if not settings.llm_api_key:
        raise HTTPException(
            status_code=500,
            detail="未配置 LLM_API_KEY，请在项目根目录 .env 中填写火山方舟/DeepSeek API Key 后重启服务。",
        )
    try:
        result = agent.run(req.question)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Agent 执行异常: {e}")

    # 从步骤中提取最后成功执行的 SQL
    sql = None
    for s in reversed(result["steps"]):
        if s["tool"] == "execute_sql":
            sql = s["arguments"].get("sql")
            break

    return QueryResponse(
        question=req.question,
        answer=result["answer"],
        sql=sql,
        result=None,
        steps=result["steps"] if req.debug else [],
        tool_names=result["tool_names"],
        usage=result["usage"],
        latency_ms=result["latency_ms"],
    )


@app.get("/api/schema", response_model=SchemaResponse, tags=["query"])
def get_schema() -> SchemaResponse:
    schema = schema_retriever.get_all_schema()
    relations = schema_retriever.infer_relations(schema)
    return SchemaResponse(
        database=settings.db_name, tables=schema, relation_hints=relations
    )
