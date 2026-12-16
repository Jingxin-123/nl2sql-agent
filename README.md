# 数据分析助手 Agent（NL2SQL 自然语言查数）

> **简体中文** ｜ [English](docs/README.en.md)

业务人员用自然语言查询 MySQL 数据库：自动生成 SQL、安全执行、图表化返回结果。

**Function Calling 驱动的 NL2SQL Agent**，核心解决四件事：SQL 准确率、执行安全、错误自恢复、结果可用性。

## 效果演示

截图来自真实 Web 界面，底层是仓库自带的 `nl2sql_shop` 数据集
（UCI Online Retail II，12 张表），模型 `glm-5.3-flashx`。

**指标类问题** —— Agent 先从语义层取到指标口径，再写 SQL，返回数字卡片。

![指标类问题](docs/screenshots/01-chat-overview.png)

**Top-N 问题** —— 结论、执行的 SQL、柱状图与结果表。

![Top-N 问题](docs/screenshots/02-refund-top-countries.png)

**工具链 trace** —— 每次工具调用的耗时与返回内容预览。

![工具链 trace](docs/screenshots/03-tool-trace.png)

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
[Agent 编排层]  按问题复杂度分流
   ├─ 单表且首轮、非 debug → 快速路径：检索 + 生成一次调用完成，失败再回退
   ├─ PLANNER_MODE=auto 且问题复杂（多表 / 环比同比 / 占比…）
   │    → 显式计划：一次调用产出可校验的检索计划（可含 ≤2 步探路查询）
   │      → 按依赖执行 → 结果压成事实 → 预热进工具循环
   └─ 其余（多表 / 多轮 / 调试）→ Function Calling Loop
   ↓
[工具调用]（6 个原子工具，模型按需组合，不强制顺序）
  ├─ list_tables       → 表目录：表名 / 表注释 / 行数 / 列名清单，可按关键词过滤
  ├─ describe_table    → 单表完整 DDL（不裁列）+ 可连接的表与 JOIN 条件 + 基数说明
  ├─ get_metric        → 指标口径：定义 + 公式 + 同义词 + 依赖表
  ├─ sample_column     → 列的真实取值分布（确认枚举 / 时间格式 / 异常值）
  ├─ execute_sql       → 内置 sqlglot AST 校验（只允许 SELECT）+ 只读执行，自动 LIMIT，超时保护
  └─ repair_sql        → 报错后按错误类型重写（上限 2 次）
   ↓ 执行失败
[失败分类 failure.py]  执行类（语法/类型/超时/权限外可修）→ 交 repair_sql 改 SQL
                       信息类（表/列不存在、结果为空、口径越界）→ 重规划补检索（上限 1 次）
   ↓ 执行成功
[结果自检 result_check.py]  空集/行数异常等可疑结果交还模型复查
   ↓
[结果层 chart.py]  结构化结果 → 判定 number / line / bar / table → 前端 ECharts 渲染
   ↓
返回：结论 + SQL + 数据表/图表 + 工具链 trace + token 统计
```

**工具为什么是「原子」的**：检索从一次 `search_schema(question)` 拆成了
「看目录 / 描述单表 / 取口径 / 采样取值」四步。工具的入参粒度就是模型能表达的
计划的上限——只能传一句问题，模型就没法表达「先看 refund 有没有 amount 列」这种
中间意图，只能被动接受一段拼好的上下文，漏了表也不知道漏了。

`generate_sql` 工具已移除：它内部又调一次 LLM，等于在主循环里嵌一层子调用，
而写 SQL 本来就是主模型拿着结构信息该干的事。现在主模型直接把 SQL 交给
`execute_sql`，少一次嵌套调用、少一轮往返；单表快速路径仍用独立的生成调用
（那是代码写死的流水线，不经过工具循环）。

**显式计划（S2，默认 off）**

`app/planner.py` 把「要正确回答这个问题，得先看什么」从循环里提出来，变成一次
调用产出的结构化对象，再按依赖顺序执行：

```json
{"steps": [{"id": "s1", "tool": "describe_table", "args": {"table": "orders"},
            "deps": [], "goal": "确认订单表的金额与状态字段"}]}
```

四条约束（都是被具体失败模式逼出来的）：

- **只接受 JSON + Pydantic**。自由文本计划没法校验，而校验是显式计划相对隐式循环的
  硬收益：未知工具、缺必填参数、依赖成环、超步数都在跑之前拦下，不用等一次调用失败。
- **计划只覆盖检索，不含写 SQL**。SQL 要看 DDL 才能写，而计划是在看 DDL 之前产出的；
  让 planner 直接写 SQL 等于要求它先猜表结构。
- **表名不存在不拦**。那是事实错误，`describe_table` 会返回候选让模型自己改；在计划层
  硬拦，反而把一个可恢复的幻觉变成一次直接失败。
- **执行完仍回到工具循环**。计划漏了表，模型还能自己补；计划不可用就回退，只多一次
  规划调用，不是单点故障。计划结果会作为 system 消息喂给循环，否则模型会把查过的表再查一遍。

配置：`PLANNER_MODE=off|auto|always`（默认 off）、`PLANNER_MAX_STEPS=6`（默认）。
规划用 `reasoning_effort=high`，执行步仍是 `minimal`——整条链路只放开这一处。
**默认 off 是刻意的**：计划路径多一次 LLM 调用，收益必须先用
`python scripts/evaluate.py --mode P` 与 D 版对比，而不是「看起来更像 agent」就上线。

**语义层（QuerySpec）：指标 / 维度 / 过滤 / 时间，一份可校验的表示**

检索层只回答「该看哪张表」，生成层只看到 DDL 和口径文本，两者之间原本没有
「这句话要算哪个指标、按什么维度、哪段时间、取前几名」的表示。这些语义全部漂在
自然语言里，由模型每轮自己悟，直接导致三件事做不成：结果无法校验、多轮无法继承、
计划无法分解。

`app/semantics.py` 把它变成 `QuerySpec`：

```
intent / metric / dimensions / filters / time / order_by / limit / warnings
```

解析策略是**词典优先、LLM 兜底、白名单收口**：词表能定的直接定（可复现、零成本）；
只有「看起来像分析问题但一个字都没命中」时才问一次模型，且它给的指标名必须存在于
`metrics.yaml`、维度名必须存在于 `dimensions`，否则整份结果丢弃。

三个消费点：

| 消费点 | 用法 |
|---|---|
| 检索 | 指标的依赖表 + 维度表作为 `anchor_tables`，认出「客单价」就不该漏掉 `orders` |
| 生成 | 渲染成一段 system 消息：指标口径、维度列、时间区间、Top-N。口径不再由模型自己认 |
| 规划 | 计划围绕 spec 展开；`compare/trend/ratio/distribution` 额外给一段分解提示 |

几个刻意的取舍：

- **不确定的标成待确认，不猜**。「只看英国的」只知道值不知道字段，渲染成
  `「英国」（字段待确认）`，让模型先 `sample_column` 核对——猜错过滤条件给出的
  是「数字看着合理但算错」，这是 NL2SQL 最贵的失败模式。
- **时间锚点可配**（`SEMANTIC_TIME_ANCHOR`）。演示库截止 2011-12-09，锚当天的话
  「上月」永远空集；默认 `data` 锚数据最后一天，接真实业务库改 `today`。
- **没听懂就反问**。只有当表名、列名、注释里一个字都对不上时才反问
  （`clarify=true`），避免把「有多少订单」这种正常问题也拦下来。
- **一个开关可回滚**：`SEMANTIC_PARSE=false` 时解析结果为空，行为回到纯文本链路。

**多步能力（S4）：探路查询，不是数据管道**

计划里多了一种步骤 `query_sql`，但它的用途被刻意压窄了：**只摸清数据形状，
不算最终答案**。三种正当用法——确认量级（`COUNT(*)`）、确认取值集合
（`GROUP BY … LIMIT 10`）、确认时间范围（`MIN/MAX`）。

为什么不做「多段 SQL 串起来」：

- 运行时是**只读账号**，`CREATE TEMPORARY TABLE` 会被 `validate_sql` 拦掉，
  中间结果没有地方落成表再 join 回去；
- 产物必须是**一条**可展示、可复核的 SQL。计划阶段算出的数字没有 SQL 可看，
  用户没法核对；
- 真需要多段聚合，正确做法是让主模型把子查询合成 CTE 写进那一条 SQL。

所以中间结果只以「事实」形态进上下文（`[子查询 q1] … 单个值 36594`），
供模型判断，不参与数据传递。三条实现上的线：

- **两个预算独立**：`PLANNER_MAX_STEPS` 只数检索步，`PLANNER_MAX_QUERIES`
  （默认 2）单独数查询步。合并计数会让「多查一次数据」吃掉「多看一张表」的名额，
  而漏表的代价比少一次探路高得多。
- **失败不中断**：探路查询挂了只丢一步事实，其它检索照跑；失败结果标成
  「不是事实，不要引用」——「执行失败」和「查出 0 行」在文本上太像，
  不显式区分，模型会把「查不了」当成「库里没有」。
- **中间结果不进 `result`**：只有最终那条 SQL 的结果会返回给前端，
  否则图表会画成探路查询的数字。

重规划路径（S3）**不允许** `query_sql`：失败后最缺的是表结构，而查数据本身也可能
失败，会让补救路径多一个出错点。`max_queries=0` 在校验层直接拒掉，不用另写过滤。

**失败分类（S3）：先判断该修 SQL 还是该补信息**

`repair_sql` 的前提是「计划对、SQL 错」。但最贵的一类失败恰好不是：检索漏了
`orders`，SQL 里根本没有那张表可 JOIN，这时把 `Unknown column 'amount'` 改成别的
列名能跑通，数字仍然是错的——修的是写法，缺的是信息。

`app/failure.py` 把失败分成三族，纯映射、不调模型：

| 族 | 典型错误 | 动作 |
|---|---|---|
| `execution` | 语法错、类型错、超时、被安全校验拦、同名列没加别名、缺 GROUP BY / Top-N | `repair_sql` 定向改 SQL（上限 2 次） |
| `information` | 表不存在、列不存在、结果为空、比率越界、口径不明 | 重规划补检索（上限 `MAX_REPLANS`，默认 1） |
| `none` | 只读账号无权限 | 直接止损，让模型如实说明，不再白烧修复次数 |

重规划与 S2 共用 `parse / validate / execution_order`，产出的仍是一份只含检索工具的
计划，区别只在输入多了两样：**失败原因**和**已经 describe 过的表**。不给失败原因，
planner 只能把原计划再产一遍；不给已看过的表，它会先重复查表——重规划就退化成一次
更贵的重试。补到的结构会拼进工具结果并累积进上下文，模型下一轮据此重写。
分类结果落在 trace 的 `steps[].failure` 里，响应带 `replans` 计数。

**多轮对话：四层继承，缺一层就退化成单轮**

多轮的难点不是「记住上文」，而是**继承什么**。四层各管一件事，每层失效的症状都不一样：

| 层 | 继承的东西 | 缺了会怎样 |
|---|---|---|
| 指代消解 `rewrite.py` | 把「那它的复购率呢」补全成独立问句 | 检索和生成都拿到半句话，选错表 |
| 语义继承 `semantics.resolve` | 上一轮的 `QuerySpec` 当基底合并 | 换指标可以，加过滤条件会丢 |
| SQL 继承 `prev_sql` | 上一轮那条能跑的 SQL 注入生成提示 | 每轮从零重写，改一处要重写整句 |
| 表锚定 `anchor_tables` | 上一轮用过的表强制并入检索候选 | 追问字面没有表名，检索选不到那张表 |

第四层是实测补上的，起因是一组反直觉的结果：`prev_sql` 已经进了生成提示，
但**带不带它，产出的 SQL 完全相同**。查下去发现根因不在生成侧——
追问「只看英国的」字面里没有表名，检索按打分排不到 `orders`，上下文里根本没有这张表；
模型看到 `prev_sql` 提到一张「不存在的表」，只能判定它不可用，另起炉灶。

锚定表的两条约束都是为了不引入新问题：

- **只保证在场，不参与排序**。让它参与打分，一张上一轮用过但本轮无关的表会把真正
  该选的表挤出去——这和「列同义词参与选表导致漏表」是同一类错误。
- **不裁列**（`slice_ddl(full_tables=...)`）。裁掉一列，模型会以为上一轮那个字段不存在，
  于是放弃增量修改。省下几十 token，换来一次全量重写。

`anchor_tables` 默认 `None` 时检索行为与改动前逐字节一致，单轮评估不受影响。

## 技术栈

| 层        | 选型                                  | 说明                                |
| -------- | ----------------------------------- | --------------------------------- |
| LLM      | 任意兼容 OpenAI 的接口（需支持 tool calling）  | `.env.example` 默认火山方舟 `doubao-seed-evolving`；下文评测用 `glm-5.3-flashx` |
| 语言       | Python 3.10+                        | 本地用 3.10.9 验证                      |
| Agent 编排 | 原生 OpenAI tools API + 手写 Agent Loop | 不用 LangChain，编排逻辑完全可控               |
| Web 框架   | FastAPI                             | Swagger 自动文档                      |
| 数据库      | MySQL 8.0                           | UCI Online Retail II 真实电商数据，12 张表 |
| SQL 校验   | sqlglot                             | AST 白名单、防注入、自动 LIMIT              |
| 缓存       | Redis                               | 语义缓存，不可用时自动降级                     |
| 鉴权       | JWT (pyjwt)                         | 登录换 token，接口级依赖校验                 |
| 前端       | 原生 JS + ECharts（本地内置）               | 表格 + 折线/柱状/数字卡片                   |
| 测试       | pytest                              | 覆盖语义层 / 检索 / 原子工具 / 计划 / 多步 / 失败分类 / 结果校验 / 鉴权 / 缓存 / 会话 / 图表 / 多轮 |
| 部署       | Docker Compose（app + mysql + redis）  | 本地无 Docker 也可跑                    |

## 快速开始（本地）

### 1. 初始化数据库

```
# 编辑 .env，填写：
#   DB_ADMIN_PASSWORD=你的 MySQL root 密码
#   LLM_API_KEY=你的火山方舟 API Key（模型默认 Doubao-Seed-Evolving）
#   AUTH_PASS=登录密码（留空则关闭鉴权）

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 建库建表 + 只读账号授权（表结构说明见 data/SHOP_DATASET.md）
mysql -uroot -p < data/init_shop.sql
# 灌入真实数据（UCI Online Retail II，约 3.7 万订单 / 80 万条明细）
python scripts/import_online_retail.py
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
docker compose up -d   # mysql 首启自动执行 data/init_shop.sql 建库建表
docker compose exec app python scripts/import_online_retail.py   # 灌入 UCI 交易数据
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
│   ├── agent.py             # 编排入口：单表快速路径 / 显式计划 / Function Calling Loop
│   ├── semantics.py         # 语义层：问题 -> QuerySpec（指标/维度/过滤/时间/Top-N）
│   ├── planner.py           # 显式计划：产出可校验的检索步骤，按依赖执行
│   ├── schema_tools.py      # 原子检索工具：list_tables / describe_table / get_metric / sample_column
│   ├── schema_retriever.py  # Schema 检索：语义层同义词打分 + 锚定表并入
│   ├── schema_kb.py         # DDL 知识库（真实外键 / JOIN 闭包 / 按检索词切片）
│   ├── sql_tools.py         # sqlglot AST 安全校验 + 执行 + 结果序列化
│   ├── failure.py           # 失败分类：执行类 / 信息类 / 无解
│   ├── repair.py            # 按错误类型定向改 SQL
│   ├── result_check.py      # 结果自检 + 逐值比对（评估与运行时共用）
│   ├── chart.py             # 图表类型判定 + 图表数据构造
│   ├── cache.py             # Redis 语义缓存（可降级）
│   ├── auth.py              # JWT 签发与校验
│   ├── session.py           # 多轮会话（LRU + TTL，存 history / sql / spec）
│   ├── rewrite.py           # Query Rewrite 指代消解
│   ├── llm.py               # LLM 客户端（OpenAI SDK 兼容）
│   ├── db.py                # 只读账号连接
│   ├── config.py            # pydantic-settings 配置
│   ├── schemas.py           # Pydantic 模型
│   └── static/
│       ├── index.html       # 查询界面（图表 / 表格 / 工具链 trace）
│       ├── login.html       # 登录页
│       └── vendor/echarts.min.js  # 内置 ECharts，离线可用
├── data/
│   ├── init_shop.sql        # 建库建表（12 张表）+ 只读账号授权（当前使用）
│   ├── SHOP_DATASET.md      # 数据集说明：字段来源（真实/派生/模拟）、已知脏数据
│   ├── metrics.yaml         # 语义层：指标口径 / 同义词 / 历史 SQL
│   ├── schema_kb.json       # 表结构快照（scripts/build_schema_kb.py 重建）
│   └── init.sql             # 历史：旧 nl2sql_demo 5 表，已停用，勿执行
├── docs/
│   ├── PROMPTS.md           # 提示词设计说明
│   ├── eval_report.md       # 最近一次评估报告（不含结果行）
│   ├── README.en.md         # 英文 README
│   └── screenshots/         # README 用的 demo 截图
├── tests/
│   ├── conftest.py
│   ├── test_set.json        # 60 条评估集（easy 21 / medium 23 / hard 16），按 nl2sql_shop 编写
│   └── test_*.py            # 检索 / 知识库 / SQL 校验 / 结果判定 / 编排 / 快速路径 / 多轮 /
│                            # 语义层 / 原子工具 / 计划 / 多步 / 失败分类 / 缓存 / 鉴权 / 会话 / 图表
├── scripts/
│   ├── import_online_retail.py  # 灌入 UCI Online Retail II → 12 表
│   ├── build_schema_kb.py   # 重建 data/schema_kb.json
│   ├── evaluate.py          # 消融评估 A/C/D（逐值比对口径）
│   ├── self_check.py        # 全量自检
│   └── init_db.py           # 历史：旧 nl2sql_demo 灌数脚本，已停用
├── .env.example / .env      # 配置（.env 不入库）
├── requirements.txt
├── Dockerfile / docker-compose.yml / .dockerignore
├── LICENSE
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

## 工程细节

**缓存 key 怎么设计？** `nl2sql:v1:` + 归一化问题（小写、去空白、去标点）。带版本前缀，提示词或生成逻辑大改时升版本即可整体失效；只缓存成功回答，失败不缓存；Redis 连不上时 1s 超时 + 30s 冷却后降级为无缓存。

**为什么多轮不走缓存？** 追问的答案依赖上文，同一个"它的复购率"在不同会话里指代不同实体，用原问题当 key 会串味。因此只对首轮问题启用缓存。

**指代消解为什么单独一步？** 检索和 SQL 生成都需要"完整、无指代"的问题；把历史直接塞进工具循环会污染工具调用上下文、抬高 token 成本。先用一次轻量调用把问题收敛成独立问句，后续链路只处理这一句。

**鉴权为什么做成依赖？** `Depends(auth.require_user)` 让新增受保护接口只加一行；token 只放 `sub` + 过期时间，不放权限等易变信息。

**结果为什么要归一化？** MySQL 的 DECIMAL 返回 `Decimal`、DATETIME 返回 `datetime`，既无法 JSON 序列化返回给前端，也写不进 Redis（`json.dumps` 抛异常）。

## 测试

```
python -m pytest -v          # 用例数以 pytest 收集结果为准
python scripts/self_check.py # 安全白名单 / 错误分类 / 检索 / 测试集结构自检
```

## 消融评估

```
python scripts/evaluate.py            # 60 条 × 3 版
python scripts/evaluate.py --mode D   # 只跑完整版
python scripts/evaluate.py --limit 5  # 快速冒烟
```

| 版本 | 配置                     | 测什么                  |
| -- | ---------------------- | -------------------- |
| A  | 裸 Prompt，直接问 LLM       | 基线准确率（表名列名幻觉）        |
| C  | A + Schema 检索          | 检索是否提升准确率            |
| D  | C + Agent 编排 + 错误自恢复   | 编排与自恢复能救回多少比例        |

结果输出到 `evaluation_report.json`（本地运行产物，不入库）。最近一次完整结果见
[`docs/eval_report.md`](docs/eval_report.md)。

### 实测结果（nl2sql_shop，60 条，2026-11-28）

> 判定口径：**结果集逐值一致**（顺序无关、数值容差 1e-6，另有 ROUND 精度容差档）。
> 完整版（D）单版实测，模型 glm-5.3-flashx，平均 7.3 秒/题。

| 口径 | 数值 | 说明 |
| -- | -- | -- |
| 可执行率 | 100%（60/60） | SQL 全部跑通，0 执行失败 |
| **准确率（严格）** | **63.3%**（38/60） | 结果集与 gold 逐值一致 |
| 准确率（宽松） | 90.0%（54/60） | 另含「多给列但取值全对」16 条 |
| 旧口径（仅比行数） | 96.7% | **比严格口径虚高 33.3 个百分点** |

按难度分层（严格口径）：easy 71.4%（21 条）/ medium 69.6%（23 条）/ hard 43.8%（16 条）。

**为什么必须用逐值口径**：60 条里有 24 条 gold 只有 1 行，一条 `SELECT 1` 就能在
「行数一致」口径下被判对。旧口径的 96.7% 里，有 33.3 个百分点是「行数碰巧对、
内容其实错」或「多返回了列」。把口径收紧后真实准确率是 63.3%——这个数字比
好看的 96.7% 更能说明系统现状，也指明了改进方向（hard 档 43.8% 是主要失分点）。

> A / C / D 三版消融对比尚未在 nl2sql_shop + 逐值口径下重跑，因此本文不给出
> 三版对比表。`scripts/evaluate.py` 默认跑 A/C/D，跑完可得到检索与编排各自的贡献。


## 已知改进项

* **指标依赖表仍靠 formula 文本解析**：同义词已经接入打分（`synonym_targets`），但词表里每个词映射到哪张表，取决于 `_tables_in` 能不能从 formula 里认出表——它只认 `SUM(orders.amount)`、`FROM orders` 两种写法。公式写成裸列或纯中文（如「下单次数>=2」）时就解析不出表，这个词自然也就映射不到任何表。修法是给指标加显式 `tables:` 字段，缺失时再回退到解析。
* **检索主表仍可能漏**：指标依赖表和多轮锚定表已经能保底入场（`anchor_tables`），但**纯关键词命中的主表**没进 `top_n` 仍然补不回来——`join_closure` 只补桥接表，不补主表。
* **锚定表的效果还没实测确认**：代码已接线，但「带锚定后第二轮 SQL 是否真的与第一轮不同」还没跑真机 A/B。这是判断多轮是否真正接通的唯一判据，跑通之前不能算已解决。
* **消融对比待重跑**：上文只给了 D 版（完整版）单版实测。A / C / D 三版对比尚未在 nl2sql_shop + 逐值口径下跑过，检索与编排各自的贡献还没有数字。
* **单表快速路径覆盖面有限**：只在「首轮 + 单表 + 非 debug」生效，多表题和多轮追问仍走 Agent 工具循环，延迟高一个量级。
* **显式计划还没被评估验证**：`planner.py` 与 `--mode P` 已就位，但 `PLANNER_MODE` 默认 off。
  计划合法率、平均步数、以及 P 相对 D 的准确率/耗时差，都要跑一遍 60 条才能定是否切 auto。
* **失败分类的收益还没量化**：`failure.py` + 重规划已接入，但 D 版准确率有没有提升、
  重规划救回了多少条、多花多少 token，都要跑一遍 60 条才知道。分类规则本身也可能分错，
  需要在 `steps[].failure` 上做一次人工核对。
* **多步能力缺用例集**：`query_sql` 已接进计划和编排，但现有 60 条全是单跳题，
  结构上答不出「同比 / 环比 / Top-N 内占比」这类问题。没有多步用例集，
  `PLANNER_MAX_QUERIES=2` 到底该不该开、开了值不值，都无法用数字回答——
  这是 S4 遗留的唯一硬缺口，也是一切多步收益的前提。
* **语义层只覆盖「已经写进词表的概念」**：维度靠 `metrics.yaml` 的 `dimensions` 段，
  指标靠 `synonyms`。新黑话（「动销」「大盘」「客单」）仍然命中不了，
  只是现在会退化成「指标未识别」而不是悄悄选错表。下一步是把维度词表从列注释里挖出来。
* **多轮继承按「字段是否为空」判断**：能处理换指标、加过滤、改时间，
  但用户想**清空**某个条件（「不管英国了」）时无法表达，只能当作新问题重来。
* **计划还不消费 spec 做分解**：spec 已经进到规划提示词，`compare/trend/ratio`
  会有分解提示，但计划仍只产出「检索 + 探路」，多个子目标最终怎么合成一条 SQL
  还是交给主模型自由发挥。真正把子目标映射成 CTE 是下一步。
* **会话状态存进程内存**：多副本部署需换 Redis。

## 许可证

[MIT](LICENSE)
