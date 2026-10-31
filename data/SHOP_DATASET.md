# nl2sql_shop：真实电商数据集

当前项目唯一使用的数据库。原先的 `nl2sql_demo`（自造 5 表小库）已停用，其建库脚本
`data/init.sql` 与灌数脚本 `scripts/init_db.py` 仅作历史保留，不再执行。

## 数据来源

| 项 | 值 |
|---|---|
| 数据集 | [Online Retail II](https://archive.ics.uci.edu/dataset/502/online+retail+ii) |
| 来源 | UCI Machine Learning Repository |
| 内容 | 一家英国在线零售商 2009-12 ~ 2011-12 的完整交易流水 |
| 原始规模 | 1,067,371 行明细，2 个 sheet |
| 原始字段 | Invoice / StockCode / Description / Quantity / InvoiceDate / Price / Customer ID / Country |
| 许可 | 公开数据集，可自由用于研究 |

原始数据是**单表明细**，本库把它拆成 12 张规范化表。

## 表结构与规模

| 表 | 行数 | 说明 |
|---|---:|---|
| `user` | 5,852 | 客户，id 复用原始 Customer ID |
| `category` | 10 | 按商品描述关键词归类 |
| `supplier` | 40 | 模拟 |
| `product` | 4,619 | 唯一 StockCode |
| `orders` | 36,594 | 有效订单 |
| `order_item` | 802,632 | 交易明细 |
| `payment` | 36,594 | 支付记录 |
| `refund` | 21,741 | 取消/退货行 |
| `review` | 11,196 | 约 30% 订单生成 |
| `inventory` | 4,619 | 一品一条 |
| `logistics` | 36,594 | 一单一条 |
| `cart` | 2,916 | 抽 8% 订单 |
| **合计** | **963,407** | |

## 数据可信度分级（重要）

看到任何数字前，先确认它属于哪一级：

| 级别 | 含义 | 涉及表 |
|---|---|---|
| **真实** | 直接来自原始字段，可回溯到原文件 | `order_item` 全部；`user.name/country`、`product.stock_code/name`、`orders.invoice_no/user_id/order_time`、`refund` 全部 |
| **派生** | 由真实字段计算或归类得到，规则可查 | `orders.amount`、`user.register_time`、`product.price/on_sale_time/category_id`、`category` 全部 |
| **模拟** | 原始数据不存在，为演示关系查询而合成，**不可用于业务结论** | `payment.method`、`review` 全部、`inventory` 全部、`logistics` 全部、`cart` 全部、`supplier` 全部、`refund.reason` |

每张表的列注释里也标了 `[真实] / [派生] / [模拟]`，`SHOW FULL COLUMNS` 可以直接看到。

## 过滤规则

主表（`orders` / `order_item`）只保留有效交易，剔除以下行：

| 规则 | 行数 | 去向 |
|---|---:|---|
| Invoice 以 `C` 开头（取消单） | 19,494 | → `refund` |
| Quantity ≤ 0（退货/调整） | 2,717 | → `refund`（部分） |
| Customer ID 为空（散客） | 234,447 | 丢弃 |
| Price ≤ 0（异常价格） | 含在上一行 | 丢弃 |
| StockCode 非实物（邮费/折扣/手续费） | 5,834 | 丢弃 |

合计 1,067,371 = 802,632（有效）+ 21,741（退款）+ 234,447（散客）+ 2,717（异常）+ 5,834（非实物）。

散客 22.8% 是这份数据的真实特征，也是它比合成数据有价值的地方：**「用户数」和「订单数」不能直接相除算客单价**，会凭空多出一批没有身份的单。

## 已知限制（不要踩坑）

1. **时间跨度是 2009-12 ~ 2011-12，不是当前时间。** 原因是我们保留了原始时间戳没有平移，好处是可追溯、能对上原始文件。代价：问「上个月销售额」会返回空。指标口径应写成「数据最大月份」而不是 `CURRENT_DATE`。

2. **`refund` 不能 JOIN `orders`。** 已实测：22,951 条退款行中 0 条的原单号能匹配到有效订单。这份数据的取消单使用独立号段，不指向具体原订单。所以 `refund` 存的是原始退款单号 `invoice_no`，退款分析请走 `user_id` / `product_id` 维度。

3. **`category` 是关键词归类，不是原始类目。** 原始数据没有类目字段。`其他` 类目约占 22%（1,019/4,619），因为商品描述很多是 "ASSORTED"、"PACK OF" 这类通用词。

4. **`orders` 表没有 `product_id` 字段。** 原 `nl2sql_demo` 的 orders 带 product_id，是「一单一商品」的简化假设。真实订单含多商品，商品维度只在 `order_item`。这是真实数据暴露出来的原设计缺陷。

5. **`payment` / `review` / `inventory` / `logistics` / `cart` / `supplier` 全部是模拟数据。** 可以演示多表 JOIN，但任何基于它们的结论（如「哪种支付方式最受欢迎」）都是假的。

## 如何切换项目使用这个库

改 `.env`：

```ini
DB_NAME=nl2sql_shop
```

重启服务即可。只读账号 `nl2sql_readonly` 已授权 `nl2sql_shop.*` 的 SELECT。

注意：`metrics.yaml` 与本文件已按 nl2sql_shop 的 schema 重写；但 `tests/test_set.json`
仍是旧库的 30 条题（含 gender / city / orders.product_id），在新库上 gold 有 8 条不可执行，
需按下文「已知差异」重写后才能用于评估。

## 重新导入

```bash
python scripts/import_online_retail.py \
  --xlsx D:/数据分析助手/_dataset/online_retail_II.xlsx

# 只看过滤统计不写库
python scripts/import_online_retail.py --xlsx ... --dry-run
```

脚本是幂等的：每次执行会重建 12 张表再灌数，结果完全一致（所有模拟字段用 md5 稳定哈希，不用随机数）。
