# 数据分析助手 Agent（NL2SQL 自然语言查数）

业务人员用自然语言查询 MySQL 数据库：自动生成 SQL、安全执行并返回结果。

**Function Calling 驱动的 NL2SQL Agent**，核心解决：SQL 准确率、执行安全、错误自恢复。

> 简历定位：与 RAG 知识库项目互补 —— 一个查非结构化文档，一个查结构化数据库。



***

## 架构



```
用户提问
   ↓
[Agent 编排层] LLM Function Calling Loop
   ↓
[工具调用]
  ├─ search_schema      → 检索相关表/字段/指标口径
  ├─ generate_sql       → 基于上下文生成 SQL
  ├─ validate_sql       → sqlglot AST 校验（只允许 SELECT）
  ├─ execute_sql        → 只读执行，自动 LIMIT，超时保护
  └─ repair_sql          → 报错后按错误类型重写
   ↓
返回：SQL + 查询结果 + 自然语言结论
```

## 技术栈



| 层        | 选型                                  | 说明                                |
| -------- | ----------------------------------- | --------------------------------- |
| LLM      | 火山方舟 / DeepSeek / 通义千问 API          | 兼容 OpenAI SDK，支持 Function Calling |
| 语言       | Python 3.11+                        | 本地已用 3.13 验证                      |
| Agent 编排 | 原生 OpenAI tools API + 手写 Agent Loop | 不用 LangChain，面试可讲细节               |
| Web 框架   | FastAPI                             | Swagger 自动文档                      |
| 数据库      | MySQL 8.0                           | 自造电商 5 张表                         |
| SQL 校验   | sqlglot                             | AST 白名单、防注入、自动 LIMIT              |
| 部署       | Docker Compose（可选）/ 本地              | 本地无 Docker 也可跑                    |

## 快速开始（本地部署）

### 1. 初始化数据库



```
# 编辑 .env，填写：
#   DB_ADMIN_PASSWORD=你的 MySQL root 密码
#   LLM_API_KEY=你的火山方舟/DeepSeek API Key

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python scripts/init_db.py        # 建库建表灌数据 + 创建只读账号
```

### 2. 启动服务



```
uvicorn app.main:app --host 127.0.0.1 --port 8000
```



* Swagger 文档：[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

* 健康检查：[http://127.0.0.1:8000/health](http://127.0.0.1:8000/health)

* 查数接口：`POST /api/query`，body `{"question": "上月销售额最高的商品"}`

### 3. 示例



```
curl -X POST http://127.0.0.1:8000/api/query -H "Content-Type: application/json" `
  -d '{"question": "上月销售额是多少？"}'
```

### Docker Compose 部署（可选）



```
cp .env.example .env   # 填好 LLM_API_KEY / DB_ADMIN_PASSWORD
docker compose up -d
# 灌测试数据
docker compose exec app python scripts/init_db.py
```

## 项目结构



```
nl2sql-agent/
├── app/
│   ├── main.py              # FastAPI 入口
│   ├── agent.py             # Function Calling Agent Loop（5 个工具定义）
│   ├── schema_retriever.py  # 模块1：Schema 检索 + 语义层
│   ├── sql_tools.py         # 模块3：sqlglot AST 安全校验 + 执行
│   ├── repair.py            # 模块4：错误分类自恢复
│   ├── llm.py               # LLM 客户端（OpenAI SDK 兼容）
│   ├── db.py                # 只读账号连接
│   ├── config.py            # pydantic-settings 配置
│   └── schemas.py           # Pydantic 模型
├── data/
│   ├── init.sql             # 建库建表 + 只读账号
│   └── metrics.yaml         # 语义层：指标口径 / 同义词 / 历史 SQL
├── tests/test_set.json      # 30 条测试集（单表10/JOIN8/聚合7/时间5）
├── scripts/
│   ├── init_db.py           # 初始化数据库 + 灌测试数据
│   └── evaluate.py          # 消融评估 A/C/D
├── .env.example / .env      # 配置
├── requirements.txt
├── Dockerfile / docker-compose.yml
└── README.md
```

## 安全执行（多层防御）



1. **AST 白名单**：sqlglot 解析，只允许 SELECT，拒绝一切写语句与多语句

2. **危险函数拦截**：SLEEP / BENCHMARK / LOAD\_FILE / INTO OUTFILE 等

3. **自动 LIMIT**：无 LIMIT 的查询自动补 `LIMIT 1000`

4. **只读账号**：运行时用 `nl2sql_readonly`，仅有 SELECT 权限（校验被绕过也写不了库）

5. **超时保护**：执行超时 10 秒

## 错误自恢复



| 错误类型  | 修复策略                         |
| ----- | ---------------------------- |
| 语法错误  | 根据报错位置重写                     |
| 表不存在  | 模糊匹配真实表名（包含 + 编辑距离）          |
| 字段不存在 | 候选字段召回 + 同义词映射（metrics.yaml） |
| 歧义列   | 提示加表别名                       |
| 超时    | 简化查询                         |

重写时拼入：原问题 + 错误类型 + 相关 DDL + 上次 SQL，最多 2 次，仍失败返回 "无法理解，请换个问法"。

## 消融评估



```
python scripts/evaluate.py            # 30 条 × 3 版
python scripts/evaluate.py --mode D   # 只跑完整版
python scripts/evaluate.py --limit 5  # 快速冒烟
```



| 版本 | 配置               | 测什么                 |
| -- | ---------------- | ------------------- |
| A  | 裸 Prompt，直接问 LLM | 基线准确率               |
| C  | A + Schema 检索    | 检索是否提升准确率、省多少 Token |
| D  | C + 错误自恢复        | 错误恢复能救回多少比例         |

结果输出到 `evaluation_report.json`。

## 自检

```
python scripts/self_check.py   # 安全白名单 / 错误分类 / 检索 / 测试集结构 全量自检
```

## 面试高频问题（速答）



1. **为什么不直接让 LLM 写 SQL？** 列名幻觉、不懂表关系、报错不恢复、安全不可控

2. **Function Calling 怎么用？** LLM 调 search\_schema /generate\_sql/validate\_sql /execute\_sql/repair\_sql 五个工具

3. **Schema 检索怎么做？** 解析元数据 + YAML 指标口径 + 按问题检索相关表

4. **sqlglot 做什么？** AST 白名单校验，比关键字黑名单专业

5. **错误自恢复是什么？** 错误分类后定向重写，不是简单重试

6. **和 RAG 知识库项目区别？** 一个查非结构化文档，一个查结构化数据库；都用检索增强思路

7. **会不会删库？** 只读账号 + AST 白名单 + 禁止多语句 + LIMIT + 超时

8. **怎么评估？** 30 条测试集，跑 A/C/D 三版对比可执行率

9. **为什么不用 LangChain？** 想搞懂 Agent Loop 底层，原生 tools API 可控性强

10. **为什么不做模型微调？** 没 GPU，项目重点是 Agent 工程和检索增强