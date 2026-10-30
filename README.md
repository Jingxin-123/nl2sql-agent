# 数据分析助手 Agent（NL2SQL 自然语言查数）

业务人员用自然语言查询 MySQL 数据库：自动生成 SQL、安全执行、图表化返回结果。

**Function Calling 驱动的 NL2SQL Agent**，核心解决四件事：SQL 准确率、执行安全、错误自恢复、结果可用性。

> 简历定位：与 RAG 知识库项目互补 —— 一个查非结构化文档，一个查结构化数据库。

***

## 架构

```
用户提问（可多轮）
   ↓
[JWT 鉴权]  未带 token → 401
   ↓
[会话层 session.py]  取历史 → [Query Rewrite] 指代消解（"那它的复购率呢" → "耳机4的复购率是多少"）
   ↓
[语义缓存 cache.py]  命中 → 0 次 LLM 调用直接返回（仅首轮问题走缓存）
   ↓ miss
[Agent 编排层] LLM Function Calling Loop
   ↓
[工具调用]
  ├─ search_schema      → 检索相关表/字段/指标口径
  ├─ generate_sql       → 基于上下文生成 SQL
  ├─ validate_sql       → sqlglot AST 校验（只允许 SELECT）
  ├─ execute_sql        → 只读执行，自动 LIMIT，超时保护
  └─ repair_sql         → 报错后按错误类型重写（上限 2 次）
   ↓
[结果层 chart.py]  结构化结果 → 判定 number / line / bar / table → 前端 ECharts 渲染
   ↓
返回：结论 + SQL + 数据表/图表 + 工具链 trace + token 统计
```

## 技术栈

| 层        | 选型                                  | 说明                                |
| -------- | ----------------------------------- | --------------------------------- |
| LLM      | 火山方舟 / DeepSeek / 通义千问 API          | 兼容 OpenAI SDK，支持 Function Calling |
| 语言       | Python 3.10+                        | 本地用 3.10.9 验证                      |
| Agent 编排 | 原生 OpenAI tools API + 手写 Agent Loop | 不用 LangChain，面试可讲细节               |
| Web 框架   | FastAPI                             | Swagger 自动文档                      |
| 数据库      | MySQL 8.0                           | 自造电商 5 张表                         |
| SQL 校验   | sqlglot                             | AST 白名单、防注入、自动 LIMIT              |
| 缓存       | Redis                               | 语义缓存，不可用时自动降级                     |
| 鉴权       | JWT (pyjwt)                         | 登录换 token，接口级依赖校验                 |
| 前端       | 原生 JS + ECharts（本地内置）               | 表格 + 折线/柱状/数字卡片                   |
| 测试       | pytest                              | 92 个用例，覆盖安全/鉴权/缓存/会话/图表          |
| 部署       | Docker Compose（app + mysql + redis）  | 本地无 Docker 也可跑                    |

## 快速开始（本地）

### 1. 初始化数据库

```
# 编辑 .env，填写：
#   DB_ADMIN_PASSWORD=你的 MySQL root 密码
#   LLM_API_KEY=你的火山方舟/DeepSeek API Key
#   AUTH_PASS=登录密码（留空则关闭鉴权）

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python scripts/init_db.py        # 建库建表灌数据 + 创建只读账号
```

### 2. （可选）启动 Redis

```
redis-server --port 6379
# 没装也行：缓存会自动降级为关闭
```

### 3. 启动服务

```
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

* 查询界面：<http://127.0.0.1:8000>
* Swagger 文档：<http://127.0.0.1:8000/docs>
* 健康检查：<http://127.0.0.1:8000/health>

### 4. 鉴权后查数

```
# 1) 登录拿 token
curl -X POST http://127.0.0.1:8000/api/login -H "Content-Type: application/json" `
  -d '{"username":"admin","password":"你的AUTH_PASS"}'

# 2) 带 token 查数
curl -X POST http://127.0.0.1:8000/api/query -H "Content-Type: application/json" `
  -H "Authorization: Bearer <token>" `
  -d '{"question":"按月统计销售额","session_id":"可选，追问时沿用"}'
```

> `AUTH_PASS` 为空时鉴权关闭，`/api/query` 可匿名调用（仅建议内网调试用）。

### Docker Compose 部署

```
cp .env.example .env   # 填好 LLM_API_KEY / DB_ADMIN_PASSWORD / AUTH_PASS / JWT_SECRET
docker compose up -d
docker compose exec app python scripts/init_db.py   # 灌测试数据
```

## 接口一览

| 方法   | 路径                   | 鉴权 | 说明                                |
| ---- | -------------------- | -- | --------------------------------- |
| POST | `/api/login`         | 否  | 账号密码换 JWT（有效期 1 天）                |
| POST | `/api/query`         | 是  | 自然语言查数，返回结论 + SQL + 结果表 + 图表 + trace |
| POST | `/api/session/reset` | 是  | 清空会话历史                            |
| GET  | `/api/schema`        | 否  | 数据库 Schema 概览                     |
| GET  | `/api/cache/stats`   | 否  | 缓存命中率统计                           |
| GET  | `/api/session/stats` | 否  | 会话数量与容量                           |
| GET  | `/health`            | 否  | 数据库 / LLM / Redis / 鉴权 状态         |

## 项目结构

```
nl2sql-agent/
├── app/
│   ├── main.py              # FastAPI 入口：登录、查数、会话、统计
│   ├── agent.py             # Function Calling Agent Loop（5 个工具定义）
│   ├── schema_retriever.py  # 模块1：Schema 检索 + 语义层
│   ├── sql_tools.py         # 模块3：sqlglot AST 安全校验 + 执行 + 结果序列化
│   ├── repair.py            # 模块4：错误分类自恢复
│   ├── chart.py             # 模块6：图表类型判定 + 图表数据构造
│   ├── cache.py             # 模块5：Redis 语义缓存（可降级）
│   ├── auth.py              # 模块7：JWT 签发与校验
│   ├── session.py           # 模块8：多轮会话（LRU + TTL）
│   ├── rewrite.py           # 模块8：Query Rewrite 指代消解
│   ├── llm.py               # LLM 客户端（OpenAI SDK 兼容）
│   ├── db.py                # 只读账号连接
│   ├── config.py            # pydantic-settings 配置
│   ├── schemas.py           # Pydantic 模型
│   └── static/
│       ├── index.html       # 查询界面（登录 / 图表 / 表格）
│       └── vendor/echarts.min.js  # 内置 ECharts，离线可用
├── data/
│   ├── init.sql             # 建库建表 + 只读账号
│   └── metrics.yaml         # 语义层：指标口径 / 同义词 / 历史 SQL
├── tests/
│   ├── conftest.py
│   ├── test_set.json        # 30 条评估集（simple 10 / join 8 / agg 6 / time 6）
│   ├── test_sql_tools.py    # 安全校验 + 错误分类（32 用例）
│   ├── test_agent_smoke.py  # Agent 编排（8 用例，mock LLM）
│   ├── test_cache.py        # 缓存归一化与降级（9 用例）
│   ├── test_auth.py         # JWT 签发/过期/篡改（13 用例）
│   ├── test_session.py      # 会话生命周期（9 用例）
│   ├── test_rewrite.py      # 指代消解（7 用例）
│   └── test_chart.py        # 图表判定（19 用例）
├── scripts/
│   ├── init_db.py           # 初始化数据库 + 灌测试数据
│   ├── evaluate.py          # 消融评估 A/C/D
│   └── self_check.py        # 全量自检
├── .env.example / .env      # 配置（.env 不入库）
├── requirements.txt
├── Dockerfile / docker-compose.yml / .dockerignore
└── README.md
```

## 安全执行（多层防御）

1. **AST 白名单**：sqlglot 解析，只允许 SELECT，拒绝一切写语句与多语句
2. **危险函数拦截**：SLEEP / BENCHMARK / LOAD_FILE / GET_LOCK 等
3. **自动 LIMIT**：无 LIMIT 的查询自动补 `LIMIT 1000`
4. **只读账号**：运行时用 `nl2sql_readonly`，仅有 SELECT 权限（校验被绕过也写不了库）
5. **超时保护**：连接 5s / 读 10s
6. **接口鉴权**：`/api/query` 需 Bearer token，账号密码用常量时间比较

## 错误自恢复

| 错误类型  | 修复策略                         |
| ----- | ---------------------------- |
| 语法错误  | 根据报错位置重写                     |
| 表不存在  | 模糊匹配真实表名（包含 + 编辑距离）          |
| 字段不存在 | 候选字段召回 + 同义词映射（metrics.yaml） |
| 歧义列   | 提示加表别名                       |
| 超时    | 简化查询                         |

重写时拼入：原问题 + 错误类型 + 相关 DDL + 上次 SQL，最多 2 次，仍失败返回"无法理解，请换个问法"。

## 工程细节（面试常问）

**缓存 key 怎么设计？** `nl2sql:v1:` + 归一化问题（小写、去空白、去标点）。带版本前缀，提示词或生成逻辑大改时升版本即可整体失效；只缓存成功回答，失败不缓存；Redis 连不上时 1s 超时 + 30s 冷却后降级为无缓存。

**为什么多轮不走缓存？** 追问的答案依赖上文，同一个"它的复购率"在不同会话里指代不同实体，用原问题当 key 会串味。因此只对首轮问题启用缓存。

**指代消解为什么单独一步？** 检索和 SQL 生成都需要"完整、无指代"的问题；把历史直接塞进工具循环会污染工具调用上下文、抬高 token 成本。先用一次轻量调用把问题收敛成独立问句，后续链路只处理这一句。

**鉴权为什么做成依赖？** `Depends(auth.require_user)` 让新增受保护接口只加一行；token 只放 `sub` + 过期时间，不放权限等易变信息。

**结果为什么要归一化？** MySQL 的 DECIMAL 返回 `Decimal`、DATETIME 返回 `datetime`，既无法 JSON 序列化返回给前端，也写不进 Redis（`json.dumps` 抛异常）。

## 测试

```
python -m pytest -v          # 92 个用例，全绿
python scripts/self_check.py # 安全白名单 / 错误分类 / 检索 / 测试集结构自检
```

## 消融评估

```
python scripts/evaluate.py            # 30 条 × 3 版
python scripts/evaluate.py --mode D   # 只跑完整版
python scripts/evaluate.py --limit 5  # 快速冒烟
```

| 版本 | 配置                     | 测什么                  |
| -- | ---------------------- | -------------------- |
| A  | 裸 Prompt，直接问 LLM       | 基线准确率（表名列名幻觉）        |
| C  | A + Schema 检索          | 检索是否提升准确率            |
| D  | C + Agent 编排 + 错误自恢复   | 编排与自恢复能救回多少比例        |

结果输出到 `evaluation_report.json`。

### 实测结果（30 条，2026-10-30）

| 版本 | 可执行率   | 准确率（行数一致） | 平均耗时  |
| -- | ------ | ---------- | ----- |
| A  | 26.7%  | 26.7%      | 41.1s |
| C  | 100%   | 100%       | 32.0s |
| D  | 100%   | 96.7%      | 59.0s |

三条结论：

1. **Schema 检索是决定性变量**：可执行率 26.7% → 100%。A 版失败原因全部是表名幻觉（臆造 `users`、`goods_category`），报 MySQL 1146。
2. **检索同时降低耗时**：41.1s → 32.0s。裸 Prompt 反复报错，带 DDL 一次成 SQL。
3. **Agent 编排在本数据集上是负收益**：D 准确率 96.7% < C 的 100%，耗时 59.0s（+84%）。根因是 LLM 把校验层"自动补 LIMIT 1000"误当成语义约束，导致 TOP-N 丢失（"下单最多的用户"返回 100 行）。已在 `generate_sql` 提示词中明确"LIMIT 只表达业务 Top-N"，复核通过。

> 第 3 条不是缺陷而是发现：多工具编排引入的额外 LLM 往返会带来上下文漂移。真要提准确率，应该减少往返（把检索与生成合并成一次调用），而不是增加工具。


## 已知改进项

* `search_schema` 只做关键词加权匹配，未使用 `metrics.yaml` 里的 `synonyms`，"销售额/GMV"这类词检索不到 `orders` 表（30 条测试集中有 8 条因此缺表）
* Schema 检索的 `top_n=3` 对需要 4 张表 JOIN 的查询会漏表
* `scripts/evaluate.py` 的准确率口径是"结果行数一致"，偏宽松，应改为结果集逐值比对
* 会话状态存进程内存，多副本部署需换 Redis
