"""FastAPI 入口：数据分析助手 Agent 服务。

接口：
- POST /api/login       登录换取 JWT
- POST /api/query       自然语言查数（需 Bearer token，带语义缓存 + 多轮对话）
- POST /api/session/reset 清空会话历史
- GET  /api/schema      数据库 Schema 概览
- GET  /api/cache/stats 缓存命中统计
- GET  /api/session/stats 会话统计
- GET  /health          健康检查
- GET  /                Swagger 文档入口说明
"""
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import agent, auth, cache, rewrite as rewrite_mod, schema_retriever, sql_tools
from app import chart as chart_mod
from app import semantics
from app import session as session_mod
from app.config import settings
from app.semantics import QuerySpec
from app.schemas import (
    HealthResponse,
    LoginRequest,
    LoginResponse,
    QueryRequest,
    QueryResponse,
    SchemaResponse,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(
    title="数据分析助手 Agent",
    description="业务人员用自然语言查询 MySQL 数据库：自动生成 SQL、安全执行并返回结果。",
    version="0.1.0",
)


# 页面本身不缓存：前端改动频繁，避免浏览器复用旧 HTML 导致"改了没生效"
_NO_CACHE = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/", tags=["meta"], include_in_schema=False)
def index():
    """返回可视化查询界面。未登录时由页面自身跳转到 /login。"""
    return FileResponse(STATIC_DIR / "index.html", headers=_NO_CACHE)


@app.get("/login", tags=["meta"], include_in_schema=False)
def login_page():
    """独立的登录页。登录成功后写入 token 并跳回首页。"""
    return FileResponse(STATIC_DIR / "login.html", headers=_NO_CACHE)


# 静态资源（本地内置 ECharts，避免演示环境访问不了 CDN）
class _Static(StaticFiles):
    """HTML 不缓存（改前端立刻生效），其他静态资源保持默认缓存。"""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if path.endswith(".html"):
            resp.headers.update(_NO_CACHE)
        return resp


app.mount("/static", _Static(directory=STATIC_DIR), name="static")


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
        redis_connected=cache.stats()["redis_available"],
        auth_enabled=auth.auth_enabled(),
    )


@app.post("/api/login", response_model=LoginResponse, tags=["auth"])
def login(req: LoginRequest) -> LoginResponse:
    """用配置里的固定账号换取 JWT（demo 用，生产应查用户表 + 密码哈希）。"""
    if not auth.auth_enabled():
        raise HTTPException(
            status_code=503,
            detail="服务端未启用鉴权（未配置 AUTH_PASS），/api/query 当前可匿名调用。",
        )
    if not auth.verify_credentials(req.username, req.password):
        # 不区分「用户不存在」和「密码错误」，避免账号枚举
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    token, expires_at = auth.create_token(req.username)
    return LoginResponse(
        token=token,
        expires_in=settings.jwt_expire_seconds,
        expires_at=expires_at,
    )


def _load_prev_spec(sid: str, is_first_turn: bool) -> QuerySpec | None:
    """取上一轮的结构化表示。首轮、或存下来的内容不合法时返回 None（退回单轮语义）。"""
    if is_first_turn:
        return None
    raw = session_mod.last_spec(sid)
    if not raw:
        return None
    try:
        return QuerySpec.model_validate(raw)
    except Exception:
        return None


@app.post("/api/query", response_model=QueryResponse, tags=["query"])
def query(req: QueryRequest, user: dict = Depends(auth.require_user)) -> QueryResponse:
    if not settings.llm_api_key:
        raise HTTPException(
            status_code=500,
            detail="未配置 LLM_API_KEY，请在项目根目录 .env 中填写火山方舟 API Key 后重启服务。",
        )

    # 0) 会话：沿用传入的 session_id，首次调用则新建
    sid = session_mod.ensure_session(req.session_id)
    history = session_mod.get_history(sid)
    is_first_turn = not history

    # 1) 指代消解：有历史才改写，把「那它的复购率呢」补全成独立问题
    resolved_question = req.question
    if not is_first_turn:
        resolved_question = rewrite_mod.rewrite(req.question, history)

    # 2) 语义缓存：只对首轮问题启用（多轮答案依赖上文，用原问题当 key 会串味）
    if is_first_turn:
        hit = cache.get(req.question)
        if hit:
            # 缓存命中也要落 spec：否则下一轮追问拿不到「上一轮算了什么」，
            # 只能退回从 SQL 文本反推。这里不调模型（allow_llm=False），零成本
            cached_spec = semantics.parse(req.question, allow_llm=False)
            session_mod.append_turn(
                sid, req.question, hit.get("answer", ""), hit.get("sql"),
                spec=cached_spec.model_dump(),
            )
            return QueryResponse(
                question=req.question,
                answer=hit.get("answer", ""),
                sql=hit.get("sql"),
                result=hit.get("result"),
                chart_type=hit.get("chart_type"),
                chart=hit.get("chart"),
                steps=[],  # 缓存命中没有真实工具调用过程，不伪造 trace
                tool_names=hit.get("tool_names", []),
                # 命中缓存没有产生任何 LLM 调用，token 必须归零，
                # 否则统计里会把首次调用的消耗重复计入
                usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                       "cached_tokens": 0},
                latency_ms=0,
                cached=True,
                session_id=sid,
                rewritten_question=resolved_question,
                spec=cached_spec.model_dump(),
            )

    # 2.5) 语义解析：把问题解析成结构化表示（指标 / 维度 / 过滤 / 时间 / Top-N）
    # 多轮时先进上一轮的 spec 当基底再做合并——这是「只看英国的」能继承
    # 上一轮指标的原因；只靠 rewrite 把问句写完整，条件仍然会丢
    spec = semantics.resolve(resolved_question, _load_prev_spec(sid, is_first_turn))

    # 什么都没听懂时反问，而不是硬猜一个指标然后给出一个像样的错数
    if spec.needs_clarify:
        session_mod.append_turn(sid, req.question, spec.needs_clarify,
                                spec=spec.model_dump())
        return QueryResponse(
            question=req.question,
            answer=spec.needs_clarify,
            steps=[],
            tool_names=[],
            usage={"prompt_tokens": 0, "completion_tokens": 0,
                   "total_tokens": 0, "cached_tokens": 0},
            latency_ms=0,
            cached=False,
            session_id=sid,
            rewritten_question=resolved_question,
            spec=spec.model_dump(),
            clarify=True,
        )

    # 3) miss：走完整流程（debug 要完整工具链路，因此强制走 Agent 循环）
    # 上一轮执行过的 SQL 交给生成环节做增量基底。只传 SQL，不传结果值：
    # 多轮要继承的是「怎么查的」，而不是「查出了什么」。
    prev_sql = session_mod.last_sql(sid)
    try:
        result = agent.run(resolved_question, history=history, debug=req.debug,
                           prev_sql=prev_sql, spec=spec)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Agent 执行异常: {e}")

    # 从步骤中提取最后成功执行的 SQL
    sql = None
    for s in reversed(result["steps"]):
        if s["tool"] == "execute_sql":
            sql = s["arguments"].get("sql")
            break

    # 结构化结果 + 图表判定：把 execute_sql 的真实结果回传，前端才能画图
    exec_result = result.get("result")
    chart_type = chart_mod.choose_chart_type(exec_result)

    resp = QueryResponse(
        question=req.question,
        answer=result["answer"],
        sql=sql,
        result=exec_result,
        chart_type=chart_type,
        chart=chart_mod.build_chart_payload(exec_result, chart_type),
        steps=result["steps"] if req.debug else [],
        tool_names=result["tool_names"],
        usage=result["usage"],
        latency_ms=result["latency_ms"],
        cached=False,
        session_id=sid,
        rewritten_question=resolved_question,
        spec=spec.model_dump(),
    )

    # 4) 记录本轮对话，供下一轮指代消解 + 增量改写使用
    # sql 只在真正执行成功时记录：失败轮次若也存下来，下一轮会拿一条跑不通的
    # SQL 当基底做增量，错误会一路累积（exec_result 只有成功时才非空）
    # spec 无论成败都记：失败轮次的结构（想算哪个指标、按什么维度）对下一轮
    # 仍然有效，丢掉它反而会让下一轮重新从零猜
    session_mod.append_turn(sid, req.question, resp.answer,
                            resp.sql if exec_result else None,
                            rewritten=resolved_question if not is_first_turn else None,
                            spec=spec.model_dump())

    # 5) 只缓存成功回答：空回答、被截断（未走完流程）都不写缓存
    if is_first_turn and resp.answer and not result.get("truncated"):
        cache.set(
            req.question,
            {
                "answer": resp.answer,
                "sql": resp.sql,
                "result": resp.result,
                "chart_type": resp.chart_type,
                "chart": resp.chart,
                "tool_names": resp.tool_names,
                "usage": resp.usage,
                "latency_ms": resp.latency_ms,
            },
        )

    return resp


@app.post("/api/session/reset", tags=["query"])
def reset_session(req: QueryRequest, user: dict = Depends(auth.require_user)) -> dict:
    """清空会话历史，开始新对话。"""
    if not req.session_id:
        return {"reset": False, "reason": "未提供 session_id"}
    return {"reset": session_mod.reset(req.session_id), "session_id": req.session_id}


@app.get("/api/session/stats", tags=["query"])
def session_stats() -> dict:
    return session_mod.stats()


@app.get("/api/cache/stats", tags=["query"])
def cache_stats() -> dict:
    """缓存命中率等观测指标。"""
    return cache.stats()


@app.get("/api/schema", response_model=SchemaResponse, tags=["query"])
def get_schema() -> SchemaResponse:
    schema = schema_retriever.get_all_schema()
    relations = schema_retriever.infer_relations(schema)
    return SchemaResponse(
        database=settings.db_name, tables=schema, relation_hints=relations
    )
