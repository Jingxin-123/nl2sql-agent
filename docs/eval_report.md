# 评估报告（D 版 / 完整版）

> 本文件由 `scripts/evaluate.py` 的运行结果整理而成，**不含查询结果行**
> （`pred_rows` 是真实业务数据，不入库）。原始 JSON 报告属本地运行产物。

## 运行环境

| 项 | 值 |
| -- | -- |
| 生成时间 | 2026-11-28T16:17:29 |
| 模型 | `glm-5.3-flashx` |
| 用例数 | 60 |
| 评估版本 | D（D = 检索 + Agent 编排 + 校验 + 错误自恢复） |
| 判定口径 | execution accuracy (row-set compare, order-insensitive, tol=1e-6) |

## 总体结果

| 指标 | 数值 |
| -- | -- |
| 样本数 | 60 |
| 可执行率 | 100.0% |
| **准确率（严格，逐值一致）** | **63.3%** |
| 准确率（宽松，含多给列取值全对） | 90.0% |
| 旧口径（仅比行数） | 96.7% |
| **口径虚高** | **33.3 个百分点** |
| 平均耗时 | 7.3 秒/题 |

### 判定类型分布

| 判定类型 | 条数 |
| -- | -- |
| 完全一致 | 38 |
| 多给列取值全对 | 16 |
| 行数对但内容错 | 4 |
| 行数或列数不同 | 2 |

## 按难度分层

| 难度 | 样本数 | 准确率（严格） | 准确率（宽松） | 旧口径 | 口径虚高 | 平均耗时 |
| -- | -- | -- | -- | -- | -- | -- |
| easy | 21 | 71.4% | 90.5% | 95.2% | 23.8pt | 5.9s |
| medium | 23 | 69.6% | 91.3% | 95.7% | 26.1pt | 8.3s |
| hard | 16 | 43.8% | 87.5% | 100.0% | 56.2pt | 7.6s |

## 逐条判定

> 只记录判定类型与模型生成的 SQL，不含结果行。

| # | 难度 | 问题 | 判定 | 行数(模型/gold) |
| -- | -- | -- | -- | -- |
| 1 | easy | 一共有多少个用户？ | 完全一致 | 1/1 |
| 2 | easy | 一共有多少个商品？ | 完全一致 | 1/1 |
| 3 | easy | 有哪些商品类目？ | 完全一致 | 10/10 |
| 4 | easy | 来自英国的用户有多少？ | 完全一致 | 1/1 |
| 5 | easy | 一共产生过多少笔退款？ | 完全一致 | 1/1 |
| 6 | easy | 有多少个供应商？ | 完全一致 | 1/1 |
| 7 | easy | 单笔订单金额最高是多少？ | 多给列取值全对 | 1/1 |
| 8 | easy | 一共有多少条订单明细？ | 完全一致 | 1/1 |
| 9 | easy | 一共有多少条商品评价？ | 完全一致 | 1/1 |
| 10 | easy | 库存表里一共有多少件商品在库？ | 多给列取值全对 | 1/1 |
| 11 | medium | 每个类目的销售额是多少？ | 完全一致 | 10/10 |
| 12 | medium | 每个类目下有多少个商品？ | 完全一致 | 10/10 |
| 13 | medium | 销售额最高的 5 个商品是哪些？ | 多给列取值全对 | 5/5 |
| 14 | medium | 每个国家有多少笔订单？ | 完全一致 | 41/41 |
| 15 | medium | 各类目的退款金额排名？ | 多给列取值全对 | 10/10 |
| 16 | medium | 每个供应商供了多少个商品？ | 完全一致 | 40/40 |
| 17 | medium | 各支付方式的订单数是多少？ | 完全一致 | 4/4 |
| 18 | medium | 被评价次数最多的 5 个商品是哪些？ | 行数对但内容错 | 5/5 |
| 19 | hard | 复购率是多少？ | 行数对但内容错 | 1/1 |
| 20 | medium | 销售额最高的 5 个国家是哪些？ | 完全一致 | 5/5 |
| 21 | easy | 平均每单金额是多少？ | 完全一致 | 1/1 |
| 22 | medium | 下过 3 笔及以上订单的用户有多少？ | 完全一致 | 1/1 |
| 23 | medium | 退款金额最高的 5 个国家是哪些？ | 完全一致 | 5/5 |
| 24 | medium | 各支付方式的金额合计是多少？ | 完全一致 | 4/4 |
| 25 | medium | 有评价的商品有多少个？ | 完全一致 | 1/1 |
| 26 | medium | 按月统计销售额 | 多给列取值全对 | 25/25 |
| 27 | medium | 2011 年每个月的订单数是多少？ | 完全一致 | 12/12 |
| 28 | medium | 2010 年第四季度的销售额是多少？ | 完全一致 | 1/1 |
| 29 | medium | 2011 年 12 月的退款金额是多少？ | 完全一致 | 1/1 |
| 30 | medium | 每年的销售额是多少？ | 完全一致 | 3/3 |
| 31 | easy | 名字里带 CHRISTMAS 的商品有多少个？ | 完全一致 | 1/1 |
| 32 | easy | 来自德国的用户有多少？ | 完全一致 | 1/1 |
| 33 | easy | 2010 年下单的用户有多少个？ | 完全一致 | 1/1 |
| 34 | easy | 库存低于 100 的商品有多少个？ | 完全一致 | 1/1 |
| 35 | easy | 一共有多少种支付方式？ | 完全一致 | 1/1 |
| 36 | easy | 名字里带 CAKE 的商品有哪些？ | 行数或列数不同 | 128/50 |
| 37 | easy | 2011 年之后注册的用户有多少？ | 行数对但内容错 | 1/1 |
| 38 | easy | 单价在 10 到 50 元之间的商品有多少个？ | 完全一致 | 1/1 |
| 39 | easy | 单价最高的商品价格是多少？ | 多给列取值全对 | 1/1 |
| 40 | easy | 价格最高的商品叫什么名字？ | 多给列取值全对 | 1/1 |
| 41 | medium | 每个国家的退款笔数是多少？ | 完全一致 | 30/30 |
| 42 | medium | 2011 年各月份的退款金额是多少？ | 完全一致 | 12/12 |
| 43 | medium | 每个供应商的商品的参考单价平均值是多少？ | 多给列取值全对 | 40/40 |
| 44 | medium | 每个类目的商品平均单价是多少？ | 多给列取值全对 | 10/10 |
| 45 | medium | 2011 年各月份的发货订单数是多少？ | 行数或列数不同 | 2/12 |
| 46 | hard | 每个用户平均下了多少笔订单？ | 完全一致 | 1/1 |
| 47 | hard | 复购用户（下单至少 2 次）的平均消费金额是多少？ | 多给列取值全对 | 1/1 |
| 48 | hard | 销量（件数）最高的 5 个商品是哪些？ | 多给列取值全对 | 5/5 |
| 49 | hard | 退款金额最高的 5 个商品是哪些？ | 多给列取值全对 | 5/5 |
| 50 | hard | 有退款记录的用户有多少？ | 行数对但内容错 | 1/1 |
| 51 | hard | 每个类目的销量（件数）合计是多少？ | 完全一致 | 10/10 |
| 52 | hard | 2011 年销售额最高的月份是几月？ | 完全一致 | 1/1 |
| 53 | hard | 同时下过单又退过款的用户有多少？ | 完全一致 | 1/1 |
| 54 | hard | 下单量不少于 10 单的国家里，客单价最高的 5 个国家是哪些？ | 多给列取值全对 | 5/5 |
| 55 | hard | 评价平均分最高的 5 个类目是哪些？ | 多给列取值全对 | 5/5 |
| 56 | hard | 下单至少 3 次的用户里，人均消费金额是多少？ | 多给列取值全对 | 1/1 |
| 57 | hard | 每个供应商的平均库存是多少？ | 完全一致 | 40/40 |
| 58 | hard | 2011 年各季度的销售额是多少？ | 完全一致 | 4/4 |
| 59 | hard | 下单量最高的 5 个国家，其平均单笔订单金额是多少？ | 完全一致 | 5/5 |
| 60 | hard | 退货数量（件数）最多的 5 个商品是哪些？ | 多给列取值全对 | 5/5 |

## 未通过的用例明细

> 「多给列取值全对」不算答错（用户问「最高订单」时给出单号更有用），
> 因此单列一节说明；「行数对但内容错」与「行数或列数不同」是真错。

### 行数对但内容错（真错）（4 条）

**#18 被评价次数最多的 5 个商品是哪些？**

- gold SQL：`SELECT p.name, COUNT(rv.id) AS review_cnt FROM review rv JOIN product p ON p.id = rv.product_id GROUP BY p.id, p.name ORDER BY review_cnt DESC LIMIT 5`
- 模型 SQL：`SELECT product_id, COUNT(*) AS review_cnt FROM review GROUP BY product_id ORDER BY review_cnt DESC LIMIT 5`
- 判定：行数一致但结果值不一致（旧口径会误判为正确）（行数 5 / gold 5）

**#19 复购率是多少？**

- gold SQL：`SELECT COUNT(DISTINCT CASE WHEN t.c >= 2 THEN t.user_id END) / COUNT(DISTINCT t.user_id) AS repurchase_rate FROM (SELECT user_id, COUNT(*) AS c FROM orders GROUP BY user_id) t`
- 模型 SQL：`SELECT ROUND(COUNT(DISTINCT CASE WHEN cnt >= 2 THEN user_id END) / COUNT(DISTINCT user_id) * 100, 2) AS repurchase_rate_pct FROM (SELECT user_id, COUNT(*) AS cnt FROM orders GROUP BY user_id) AS t LIMIT 1000`
- 判定：行数一致但结果值不一致（旧口径会误判为正确）（行数 1 / gold 1）

**#37 2011 年之后注册的用户有多少？**

- gold SQL：`SELECT COUNT(*) AS cnt FROM `user` WHERE register_time >= '2011-01-01'`
- 模型 SQL：`SELECT COUNT(*) AS cnt FROM user WHERE register_time >= '2012-01-01' LIMIT 1000`
- 判定：行数一致但结果值不一致（旧口径会误判为正确）（行数 1 / gold 1）

**#50 有退款记录的用户有多少？**

- gold SQL：`SELECT COUNT(DISTINCT user_id) AS cnt FROM refund WHERE user_id != 0`
- 模型 SQL：`SELECT COUNT(DISTINCT user_id) AS refund_users FROM refund LIMIT 1000`
- 判定：行数一致但结果值不一致（旧口径会误判为正确）（行数 1 / gold 1）

### 行数或列数不同（真错）（2 条）

**#36 名字里带 CAKE 的商品有哪些？**

- gold SQL：`SELECT name FROM product WHERE name LIKE '%CAKE%' ORDER BY name LIMIT 50`
- 模型 SQL：`SELECT id, stock_code, name, price FROM product WHERE name LIKE '%CAKE%' ORDER BY name LIMIT 1000`
- 判定：行数不同：128 vs 50（行数 128 / gold 50）

**#45 2011 年各月份的发货订单数是多少？**

- gold SQL：`SELECT DATE_FORMAT(ship_time, '%Y-%m') AS month, COUNT(*) AS ship_cnt FROM logistics WHERE YEAR(ship_time) = 2011 GROUP BY DATE_FORMAT(ship_time, '%Y-%m') ORDER BY month`
- 模型 SQL：`SELECT DATE_FORMAT(ship_time, '%Y-%m') AS 月份, COUNT(DISTINCT order_id) AS 发货订单数 FROM logistics WHERE ship_time >= '2011-11-01' AND ship_time < '2012-01-01' GROUP BY 月份 ORDER BY 月份 LIMIT 1000`
- 判定：行数不同：2 vs 12（行数 2 / gold 12）

