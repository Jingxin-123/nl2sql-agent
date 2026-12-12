# Prompt 全集

生成 SQL 链路上全部提示词的原文、位置、长度与触发条件。用于对照优化。

所有长度按 Python `len(str)` 计（字符数，非 token）。中文 1 字符约 1 token 上下，
英文约 4 字符 1 token，所以中文为主的段落实测 token 数接近字符数。

---

## 0. 一次请求里到底发了什么

Agent 主循环（`_run_agent`，`app/agent.py:831`）的 messages 拼装顺序是固定的：

```
system : SYSTEM_PROMPT                          1211 字符（恒定）
system : 【问题解析（服务端语义层产出）】        0~215 字符（解析出要素才有）
system : 【上一轮 SQL（参考）】                  0~2000+ 字符（多轮且上一轮成功才有）
system : 【已按计划拿到的上下文与事实】          0~N 字符（只有计划路径才有）
...    : history[-4:]                            最多 4 条历史消息
user   : 问题原文
tools  : TOOLS（6 个工具定义）                   1895 字符（每次请求都带）
```

**固定开销 = SYSTEM_PROMPT 1211 + TOOLS 1895 = 3106 字符，每一步都要重发。**
`max_agent_steps` 默认 8，最坏情况下这一份要发 8 次，即约 24,848 字符。

一次典型查询实际要调几次 LLM：

| 路径 | 调用次数 | 说明 |
|---|---|---|
| 单表快速路径 | 2 | 生成 SQL 1 次 + 写结论 1 次，不经过工具循环 |
| Agent 循环（典型） | 5~6 | 选工具 3~4 步 + 写结论 1 步，每步都带 SYSTEM_PROMPT + TOOLS |
| 计划路径 | 8+ | planner 1 次（high）+ 计划执行 + 循环补步 + 结论 |
| 触发修复 | +1~2 | 每次 repair 一次独立调用（默认 high 档） |
| 触发重规划 | +1 | 每次 replan 一次 high 档调用，上限 1 次 |

---

## 1. SYSTEM_PROMPT

- **位置**：`app/agent.py:42`
- **长度**：1211 字符 / 36 行
- **触发**：每一轮 Agent 循环的第一步，且每一步重发
- **模型档位**：`reasoning_effort="minimal"`（`agent.py:915`）

```
你是一个「数据分析助手」，帮助业务人员用自然语言查询 MySQL 数据库。

工作方式（按需调用工具，不要死守顺序）：
1. 先弄清楚有哪些表：调 list_tables 看目录；不确定表名时不要猜
2. 用 describe_table 拿到要用的表的完整结构（列名、类型、注释、枚举取值、JOIN 条件）
3. 问题涉及指标（销售额、复购率、客单价、上月等）时，先 get_metric 取口径，公式必须照抄
4. 需要确认某列的真实取值（枚举、时间格式、异常值）时用 sample_column
5. 自己写一条 SELECT，直接调 execute_sql 执行——不要只把 SQL 说出来
6. 执行报错：语法/类型/超时类改 SQL 重试（repair_sql 最多 2 次）；
   表或列不存在、口径不清楚，回到第 1~3 步补检索，而不是硬改。
   工具结果里出现 [失败分类] 时先按它的结论走；出现 [重规划补充检索] 说明
   缺的结构已经补好，直接据此重写 SQL
7. 拿到结果后用自然语言给业务人员总结结论

如果上下文里出现 [子查询 …]（计划阶段已经跑过的探路查询）：
- 把它们当作已知事实，不要重复查一遍
- 但**最终答案仍要你自己写一条完整 SQL 算出来**——用户要能复核那条 SQL
- 不要把这些数字硬编码进 SQL：时间边界之类的标量可以当字面量，
  总数/均值这类要用聚合函数重新算

如果上下文里出现【问题解析（服务端语义层产出）】：
- 那是服务端已经解析好的指标口径、维度、过滤条件与时间区间，直接按它写，
  不要再用自己的理解重新挑一遍指标
- 与 describe_table 的真实结构冲突时，以表结构为准，并在结论里说明为什么偏离
- 标了「待确认」的取值（例如 country ≈ 英国）不要直接写进 WHERE：
  先用 sample_column 看一眼真实取值，数据库里存的是英文国名
- 时间区间已经是具体日期，不要再套 NOW() / CURDATE()

写 SQL 的硬性要求：
- 绝不生成 INSERT/UPDATE/DELETE/DROP 等写语句，只能 SELECT
- 表名、列名必须与 describe_table 返回的结构完全一致，禁止臆造
- 涉及指标必须遵守 get_metric 返回的口径
- 需要多张表时，按 describe_table 给出的 JOIN 条件写，不要凭列名相似去猜
- Top-N 类问题（"最多/最高/前 5 个"）必须写 ORDER BY + LIMIT N，"是谁/是哪个"→ LIMIT 1；
  不要写 LIMIT 1000 之类的安全上限——校验层会自动给无 LIMIT 的查询补上限
- 最终回答：先用一句话给出结论，再附上"执行的 SQL"（如结果为空说明原因）
```

---

## 2. TOOLS（6 个工具定义）

- **位置**：`app/agent.py:82`
- **长度**：1895 字符（JSON 序列化后）
- **触发**：每次请求都随 `tools=` 参数发送

| 工具 | 描述长度 | 用途 |
|---|---|---|
| `list_tables(keyword)` | 约 130 | 表目录，可按关键词过滤 |
| `describe_table(table)` | 约 130 | 单表完整结构 + JOIN 条件 |
| `get_metric(word)` | 约 140 | 指标口径 |
| `sample_column(table, column, limit)` | 约 190 | 列取值分布 |
| `execute_sql(sql)` | 约 60 | AST 校验 + 只读执行 |
| `repair_sql(question, error_type, error_detail, last_sql)` | 约 260 | 定向修复 |

`repair_sql` 的参数里有 `question` / `error_type` / `error_detail` / `last_sql` 四个，
但这些**服务端全都有**（`_dispatch` 里直接覆盖），模型每次调用都要把它们复述一遍，
这笔 completion 成本是纯浪费。

---

## 3. 单表快速路径的 SQL 生成

- **位置**：`app/agent.py:245`
- **长度**：模板约 300 字符 + 表结构上下文（约 500~1500）+ prev_sql 块
- **触发**：命中恰好 1 张表 + 首轮 + 非 debug
- **模型档位**：`reasoning_effort="minimal"`，`temperature=0.1`

```
你是 MySQL 专家。根据用户问题和表结构生成一条 SELECT SQL。

【用户问题】{question}
【表结构上下文】{schema_context}{prev_block}

要求：
1. 只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块
2. 字段名、表名必须与表结构完全一致
3. 遵守指标口径定义
4. LIMIT 只用于表达业务语义上的 Top-N（"最多/最高/前 5 个"→ ORDER BY ... LIMIT 5，
   "是谁/是哪个"→ LIMIT 1）。不要写 LIMIT 1000 之类的安全上限——
   校验层会自动给无 LIMIT 的查询补上限，你写上限只会丢掉语义上的 Top-N
```

---

## 4. 上一轮 SQL 块（多轮）

- **位置**：`app/agent.py:208`（`_prev_sql_block`）
- **长度**：178 字符 + SQL 长度（超 2000 截断）
- **触发**：多轮且上一轮执行成功（失败轮次不记 sql）

```
【上一轮 SQL（参考）】
{prev_sql}

【本轮与上一轮的关系】
- 若当前问题是在上一轮基础上的**追加或修改**（如「只看英国的」「按月看」「去掉退款」）：
  直接在上一轮 SQL 上做最小修改，保留它的表、JOIN 和已有过滤条件，只改动本轮要求的部分。
- 若当前问题是**另一个全新的查询**：忽略上一轮 SQL，按当前问题重新生成。
```

---

## 5. 语义层解析块

- **位置**：`app/semantics.py:553`（`render`）
- **长度**：0~215 字符（空 spec 返回空串，不占 token）
- **触发**：`semantics.parse()` 解析出要素时

「每个类目的销售额」的真实渲染结果：

```
【问题解析（服务端语义层产出）】
- 意图: 指标查询
- 指标: 销售额
  口径: SUM(orders.amount) WHERE orders.status = 'paid'
  说明: orders.amount 求和；orders 只含有效交易，退款不计入，须单独查 refund
- 维度: 类目（category.name）
（以上解析可直接采用；若与 describe_table 的真实结构冲突，以表结构为准）
```

可出现的字段：意图 / 指标（+口径+说明）/ 维度 / 过滤 / 时间 / 排序 / warnings。

---

## 6. 计划阶段上下文块

- **位置**：`app/agent.py:865`
- **触发**：计划路径（`PLANNER_MODE != off`）

```
【已按计划拿到的上下文与事实】
{seeded_context}

（以上结构已经拿到，不要重复调用 describe_table 取同样的表；发现还缺什么再补检索。
标为 [子查询 …] 的是计划阶段已经跑过的探路结果，可直接作为判断依据；
标为「执行失败」的不是事实，不要引用它的数据。）
```

---

## 7. PLANNER_PROMPT（显式计划）

- **位置**：`app/planner.py:91`
- **长度**：1317 字符 / 39 行
- **触发**：`PLANNER_MODE` 非 off（**默认 off**）
- **模型档位**：`reasoning_effort="high"`

```
你是 SQL 分析任务的规划器。你的唯一职责是：判断要正确回答用户问题，
需要先查看哪些表结构、哪些指标口径、需要先摸清哪些数据事实。你**不写最终 SQL**。

可用工具（只能从这五个里选）：
- list_tables(keyword)          列出表目录，可按关键词过滤
- describe_table(table)         取某张表的完整结构（列名/类型/注释/枚举取值/JOIN 条件）
- get_metric(word)              取指标口径（定义/公式/依赖表）
- sample_column(table, column)  看某列的真实取值分布（枚举/时间格式/异常值）
- query_sql(sql)                跑一条探路 SELECT，用来确认数据量级/取值/时间范围

规则：
1. 最多 {max_steps} 步（不含 query_sql）；能一步说清的就不要拆
2. describe_table / sample_column / query_sql 里的表名必须来自下面目录，不要臆造
3. 问题涉及指标（销售额/复购率/客单价/上月等）必须包含一步 get_metric
4. 需要多表关联时，每张要用的表各来一步 describe_table
5. 只在取值存疑（枚举、时间格式）时才用 sample_column，不要滥用
6. 目录里已经有列名了，不要再用 list_tables 重复列全库
7. deps 填依赖的步骤 id（通常为空；只有「知道 A 的结果才知道 B 该查什么」时才填）

query_sql 的硬性边界（最多 {max_queries} 步，只允许 SELECT）：
- 只用于摸清数据形状，三种正当用途：
  ① 确认数据量级：SELECT COUNT(*) FROM orders
  ② 确认取值集合：SELECT status, COUNT(*) FROM orders GROUP BY status LIMIT 10
  ③ 确认时间范围：SELECT MIN(order_time), MAX(order_time) FROM orders
- **绝对不要用它计算用户要的答案**。最终答案必须由执行阶段写一条完整 SQL 得出，
  用户要看到的就是那一条 SQL；你在计划里算出的数字只会变成一段无法复核的文本
- 表结构还没确认时不要查：先 describe_table，再决定 SQL 怎么写

只输出严格 JSON，不要 Markdown 代码块，不要任何解释：
{{"steps":[{{"id":"s1","goal":"确认订单表的金额与状态字段","tool":"describe_table","args":{{"table":"orders"}},"deps":[]}}]}}

【表目录】
{catalog}

【指标清单】
{metrics}
{prev_block}{spec_block}{decompose_block}
【用户问题】
{question}
```

另有按意图追加的分解提示（`_DECOMPOSE`，`planner.py:181`），
`compare` / `trend` / `ratio` / `distribution` / `list` 五种，各 40~60 字符。

---

## 8. REPLAN_PROMPT（失败后重规划）

- **位置**：`app/planner.py:205`
- **长度**：688 字符 / 25 行
- **触发**：信息类失败（表/列不存在、结果为空、口径不明），上限 `max_replans=1`
- **模型档位**：`reasoning_effort="high"`

```
你是 SQL 分析任务的规划器。上一条 SQL 已经执行失败，失败属于「信息缺失」类：
缺的是表结构、取值、口径，不是 SQL 写法。你的唯一任务是**补上没查过的那部分**。

【失败类型】{code}
【失败原因】{reason}
【失败详情】{detail}
【已经 describe 过的表】{seen}
【已拿到的上下文（节选）】
{context}

规则：
1. 只补缺的，不要重复已经看过的表——重复查一遍等于把同样的 token 再付一次
2. 最多 {max_steps} 步
3. **这一步只补结构，不许查数据**（不要输出 query_sql）。失败之后最缺的是表结构；
   而查数据本身也可能失败，会让补救路径多一个出错点。要看取值用 sample_column
4. 报「列不存在」时，先判断这个问题到底该由哪张表回答：很可能一开始就选错了表，
   用 list_tables 或 describe_table 确认，而不是在同一张表上找别的列
5. 报「结果为空」时优先用 sample_column：过滤列的枚举值、时间格式猜错是空结果
   最常见的原因，看一眼真实取值就能定
6. 报「比率越界 / 口径不明」时用 get_metric 重新取定义
7. 只输出严格 JSON，不要 Markdown 代码块，不要任何解释：
{{"steps":[{{"id":"s1","goal":"确认真实表名","tool":"list_tables","args":{{}},"deps":[]}}]}}

【表目录】
{catalog}
```

---

## 9. REPAIR_PROMPT_TEMPLATE（SQL 报错修复）

- **位置**：`app/repair.py:17`
- **长度**：237 字符 / 13 行
- **触发**：SQL 执行报错，上限 `max_repair_attempts=2`
- **模型档位**：未指定 → 走默认（`chat()` 的默认档，实际是 high）

```
你是一名 MySQL 专家，上一条 SQL 执行报错，请修复它。

【原问题】{question}
【错误类型】{error_type}
【错误详情】{error_detail}
【相关表结构】{schema_context}
【上次 SQL】{last_sql}
{fuzzy_hint}

要求：
1. 只输出一条可执行的 SELECT 语句，不要任何解释、注释或 Markdown 代码块。
2. 字段名/表名必须与提供的表结构完全一致。
3. 保持原查询意图不变。
```

`{fuzzy_hint}` 由 `_build_fuzzy_hint` 按错误类型生成，例如列不存在时：
`【候选真实字段】['orders.amount', 'payment.amount']，请用这些替换不存在的列`

---

## 10. REWRITE_PROMPT（多轮指代消解）

- **位置**：`app/rewrite.py:16`
- **长度**：223 字符 / 14 行
- **触发**：有历史时每轮都调（`needs_rewrite` 只要 history 非空就返回 True）
- **模型档位**：`reasoning_effort="minimal"`，`temperature=0`，`max_tokens=200`

```
你是查询改写助手。根据对话历史，把用户最新的问题改写成一句**独立、完整、无指代**的中文查询问题。

规则：
1. 只做指代补全和省略补充，不要改变用户意图，不要新增条件
2. 把「它/这个/那个/该商品/上述」等指代替换成历史中的具体实体
3. 如果最新问题本身已经完整（不依赖上文），原样输出
4. 只输出改写后的问题，不要解释、不要引号、不要任何前缀

【对话历史】
{history}

【最新问题】{question}

【改写结果】
```

---

## 11. _LLM_PROMPT（语义解析兜底）

- **位置**：`app/semantics.py:369`
- **长度**：214 字符 / 7 行
- **触发**：词典完全没命中时（词典命中则不调用，零成本）
- **模型档位**：`reasoning_effort="minimal"`，`temperature=0`，`max_tokens=200`

```
从用户问题里抽取查询要素，只输出一个 JSON 对象，不要解释、不要代码块。
字段：intent（metric/list/compare/trend/ratio/distribution/unknown）、
metric（必须是给定指标名之一，没有就 null）、dimensions（从给定维度里选）、
limit（整数或 null）。
【可用指标】{metrics}
【可用维度】{dims}
【问题】{question}
```

输出过白名单收口：指标名不在列表里整份丢弃，维度不在列表里逐个过滤，
limit 超出 1~100 置空。

---

## 12. 结果自检提示（critique hint）

- **位置**：`app/result_check.py:377`
- **触发**：SQL 执行成功但命中启发式规则（空结果、缺 GROUP BY、缺 Top-N、
  退化单值、全 0、比率越界）
- **注意**：不单独调用 LLM，是拼在 `execute_sql` 的工具返回值后面

```
[结果自检] SQL 执行成功，但结果存在疑似问题，请先判断再下结论：
- {message 1}
- {message 2}
如果你确认语义无误可以继续总结；否则请修正 SQL 并重新 validate + execute。
```

---

## 13. BASELINE_PROMPT（消融基线，不在生产路径）

- **位置**：`app/agent.py:1089`
- **用途**：消融实验 C 版（全量 schema、无工具）的对照，正式链路不走这里

---

## 附一：推理档位分布

| 环节 | 档位 | 合理性 |
|---|---|---|
| Agent 循环每一步 | minimal | 每步只是选一个工具 |
| 单表快速路径生成 SQL | minimal | 问题+结构拼一条 SELECT，不是推理任务 |
| 指代消解 | minimal | 只做字符串替换 |
| 语义解析兜底 | minimal | 抽字段 |
| 计划器 | high | 真要做规划 |
| 重规划 | high | 同上 |
| **报错修复** | **未指定（默认 high）** | 多数情况只是改一个列名，high 档会思考几千 token |
| 写结论 | 未指定（默认 high） | 需要综合判断，合理 |

---

## 附二：对照组

| 环节 | 说明 |
|---|---|
| `chat()` 默认参数 | 未显式传 `reasoning_effort` 时用默认档（high） |
| `count_tokens` | 每次响应都统计，`usage` 里含 `cached_tokens` |
| 历史注入 | 只取 `history[-4:]`，即最近 2 轮 |
| schema 上下文累积上限 | `MAX_SCHEMA_CONTEXT`，超出只保留尾部 |
