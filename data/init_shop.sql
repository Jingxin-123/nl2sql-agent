-- ============================================================
-- nl2sql_shop：真实电商数据集（UCI Online Retail II）建库脚本
--
-- 数据来源：https://archive.ics.uci.edu/dataset/502/online+retail+ii
-- 真实内容：一家英国在线零售商的完整交易流水，2009-12 ~ 2011-12
-- 原始结构：Invoice / StockCode / Description / Quantity /
--           InvoiceDate / Price / Customer ID / Country  （单表明细）
--
-- 本脚本把单表明细拆成 12 张规范化表。
-- 【重要】每张表的 COMMENT 都标注了数据来源是"真实"还是"派生"：
--   [真实] 直接来自原始数据的字段，可追溯
--   [派生] 由真实字段计算/归类得到，规则写在 scripts/import_online_retail.py
--   [模拟] 原始数据不存在，为演示关系查询而合成，不可用于业务结论
-- 这样任何看到 schema 的人都能分清哪些数字可信。
--
-- 与 nl2sql_demo 的关系：完全独立的新库，不改动原库。
--
-- 执行方式：
--   mysql -uroot -p < data/init_shop.sql
--   或 python scripts/import_online_retail.py  （自动建库建表并灌数）
-- ============================================================

CREATE DATABASE IF NOT EXISTS nl2sql_shop
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE nl2sql_shop;

-- 先删子表，避免重建时残留
DROP TABLE IF EXISTS `cart`;
DROP TABLE IF EXISTS `logistics`;
DROP TABLE IF EXISTS `inventory`;
DROP TABLE IF EXISTS `review`;
DROP TABLE IF EXISTS `refund`;
DROP TABLE IF EXISTS `payment`;
DROP TABLE IF EXISTS `order_item`;
DROP TABLE IF EXISTS `orders`;
DROP TABLE IF EXISTS `product`;
DROP TABLE IF EXISTS `supplier`;
DROP TABLE IF EXISTS `category`;
DROP TABLE IF EXISTS `user`;

-- ---------- 1. 用户表 ----------
-- id 直接复用数据集原始 Customer ID，不重新编号，保证可回溯到原始数据
CREATE TABLE `user` (
  `id`            INT UNSIGNED NOT NULL COMMENT '用户ID [真实] 数据集原始 Customer ID',
  `name`          VARCHAR(48)  NOT NULL COMMENT '用户名称 [模拟] 原始数据已匿名，统一为 Customer+ID',
  `country`       VARCHAR(64)  NOT NULL COMMENT '所在国家 [真实] 原始 Country 字段取众数',
  `register_time` DATETIME     NOT NULL COMMENT '注册时间 [派生] 取该用户首次下单时间',
  PRIMARY KEY (`id`),
  KEY `idx_country` (`country`),
  KEY `idx_register_time` (`register_time`)
) ENGINE=InnoDB COMMENT='用户表（真实数据集 5942 个客户）';

-- ---------- 2. 商品类目表 ----------
-- 原始数据没有类目字段，按商品描述关键词归类，规则见 ETL 脚本 CATEGORY_RULES
CREATE TABLE `category` (
  `id`   INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '类目ID',
  `name` VARCHAR(64)  NOT NULL COMMENT '类目名称 [派生] 按 Description 关键词归类',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_name` (`name`)
) ENGINE=InnoDB COMMENT='商品类目表（派生，9 个类目 + 其他）';

-- ---------- 3. 供应商表 ----------
CREATE TABLE `supplier` (
  `id`      INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '供应商ID',
  `name`    VARCHAR(64)  NOT NULL COMMENT '供应商名称 [模拟] 原始数据无供应商信息',
  `country` VARCHAR(64)  NOT NULL COMMENT '供应商所在国家 [模拟]',
  `contact` VARCHAR(64)  NOT NULL COMMENT '联系方式 [模拟]',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB COMMENT='供应商表（模拟派生）';

-- ---------- 4. 商品表 ----------
CREATE TABLE `product` (
  `id`           INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '商品ID',
  `stock_code`   VARCHAR(32)  NOT NULL COMMENT '商品编码 [真实] 原始 StockCode',
  `name`         VARCHAR(160) NOT NULL COMMENT '商品名称 [真实] 原始 Description',
  `category_id`  INT UNSIGNED NOT NULL COMMENT '类目ID [派生] 关键词归类',
  `supplier_id`  INT UNSIGNED NOT NULL COMMENT '供应商ID [模拟] 按哈希分配',
  `price`        DECIMAL(10,2) NOT NULL COMMENT '参考单价 [派生] 取该商品出现频次最高的单价',
  `on_sale_time` DATETIME     NOT NULL COMMENT '首次售出时间 [派生]',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_stock_code` (`stock_code`),
  KEY `idx_category` (`category_id`),
  KEY `idx_supplier` (`supplier_id`),
  KEY `idx_price` (`price`)
) ENGINE=InnoDB COMMENT='商品表（真实 5131 个商品编码）';

-- ---------- 5. 订单表 ----------
-- 注意：没有 product_id 字段。真实订单含多个商品，商品明细只在 order_item。
-- 原 nl2sql_demo 的 orders 带 product_id 是"单商品订单"简化假设，在真实数据下不成立。
CREATE TABLE `orders` (
  `id`         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '订单ID',
  `invoice_no` VARCHAR(24)  NOT NULL COMMENT '订单号 [真实] 原始 Invoice',
  `user_id`    INT UNSIGNED NOT NULL COMMENT '用户ID [真实]',
  `amount`     DECIMAL(12,2) NOT NULL COMMENT '订单金额 [派生] SUM(明细金额)',
  `status`     VARCHAR(16)  NOT NULL DEFAULT 'paid' COMMENT '状态 [派生] 本表只含有效交易，固定 paid',
  `order_time` DATETIME     NOT NULL COMMENT '下单时间 [真实] 原始 InvoiceDate',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_invoice` (`invoice_no`),
  KEY `idx_user` (`user_id`),
  KEY `idx_order_time` (`order_time`),
  KEY `idx_status` (`status`),
  KEY `idx_amount` (`amount`)
) ENGINE=InnoDB COMMENT='订单表（仅有效交易，已剔除取消单/散客/退货行）';

-- ---------- 6. 订单明细表 ----------
CREATE TABLE `order_item` (
  `id`         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '明细ID',
  `order_id`   INT UNSIGNED NOT NULL COMMENT '订单ID [真实]',
  `product_id` INT UNSIGNED NOT NULL COMMENT '商品ID [真实]',
  `quantity`   INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '数量 [真实] 已剔除负数行',
  `amount`     DECIMAL(12,2) NOT NULL COMMENT '明细金额 [派生] quantity * 单价',
  PRIMARY KEY (`id`),
  KEY `idx_order` (`order_id`),
  KEY `idx_product` (`product_id`)
) ENGINE=InnoDB COMMENT='订单明细表（真实交易行）';

-- ---------- 7. 支付表 ----------
CREATE TABLE `payment` (
  `id`       INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '支付ID',
  `order_id` INT UNSIGNED NOT NULL COMMENT '订单ID [真实]',
  `method`   VARCHAR(16)  NOT NULL COMMENT '支付方式 [模拟] card/paypal/transfer/cash 按哈希分配',
  `amount`   DECIMAL(12,2) NOT NULL COMMENT '支付金额 [派生] 等于订单金额',
  `pay_time` DATETIME     NOT NULL COMMENT '支付时间 [派生] 下单后 0~30 分钟',
  `status`   VARCHAR(16)  NOT NULL DEFAULT 'success' COMMENT '支付状态 [模拟]',
  PRIMARY KEY (`id`),
  KEY `idx_order` (`order_id`),
  KEY `idx_method` (`method`),
  KEY `idx_pay_time` (`pay_time`)
) ENGINE=InnoDB COMMENT='支付表（模拟派生，用于支付方式维度分析）';

-- ---------- 8. 退款表 ----------
-- 数据来源：主表过滤掉的取消单（Invoice 以 C 开头）与负数量行，是真实数据
-- 注意：本数据集的退款单号与有效订单号是两套独立号段，22,951 条退款行中
--       0 条能匹配到主表的 order（已实测），所以这里存原始单号而不是 order_id。
--       退款分析请走 user_id / product_id 维度，不要试图 JOIN orders。
CREATE TABLE `refund` (
  `id`          INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '退款ID',
  `invoice_no`  VARCHAR(24)  NOT NULL COMMENT '退款单号 [真实] 原始 Invoice，C 开头为取消单',
  `user_id`     INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '用户ID [真实] 0 表示该行无客户ID',
  `product_id`  INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '商品ID [真实] 0 表示非实物行',
  `quantity`    INT          NOT NULL DEFAULT 1 COMMENT '退货数量 [真实] 取绝对值',
  `amount`      DECIMAL(12,2) NOT NULL COMMENT '退款金额 [真实] 数量*单价，取绝对值',
  `reason`      VARCHAR(32)  NOT NULL DEFAULT 'customer_return' COMMENT '退款原因 [模拟]',
  `refund_time` DATETIME     NOT NULL COMMENT '退款时间 [真实] 原始 InvoiceDate',
  PRIMARY KEY (`id`),
  KEY `idx_invoice` (`invoice_no`),
  KEY `idx_user` (`user_id`),
  KEY `idx_product` (`product_id`),
  KEY `idx_refund_time` (`refund_time`)
) ENGINE=InnoDB COMMENT='退款表（真实取消/退货数据；与原订单号无重叠，不可 JOIN orders）';

-- ---------- 9. 评价表 ----------
CREATE TABLE `review` (
  `id`          INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '评价ID',
  `user_id`     INT UNSIGNED NOT NULL COMMENT '用户ID [真实]',
  `product_id`  INT UNSIGNED NOT NULL COMMENT '商品ID [真实]',
  `rating`      TINYINT UNSIGNED NOT NULL COMMENT '评分 1-5 [模拟] 偏正分布',
  `content`     VARCHAR(255) NOT NULL DEFAULT '' COMMENT '评价内容 [模拟] 按评分选模板',
  `create_time` DATETIME     NOT NULL COMMENT '评价时间 [模拟] 下单后 1~30 天',
  PRIMARY KEY (`id`),
  KEY `idx_user` (`user_id`),
  KEY `idx_product` (`product_id`),
  KEY `idx_rating` (`rating`),
  KEY `idx_create_time` (`create_time`)
) ENGINE=InnoDB COMMENT='商品评价表（模拟派生，约 30% 订单生成）';

-- ---------- 10. 库存表 ----------
CREATE TABLE `inventory` (
  `id`          INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '库存ID',
  `product_id`  INT UNSIGNED NOT NULL COMMENT '商品ID [真实]',
  `stock`       INT          NOT NULL DEFAULT 0 COMMENT '库存量 [模拟] 与销量反相关',
  `update_time` DATETIME     NOT NULL COMMENT '更新时间 [模拟] 数据集最后一天',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_product` (`product_id`),
  KEY `idx_stock` (`stock`)
) ENGINE=InnoDB COMMENT='库存表（模拟派生）';

-- ---------- 11. 物流表 ----------
CREATE TABLE `logistics` (
  `id`        INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '物流ID',
  `order_id`  INT UNSIGNED NOT NULL COMMENT '订单ID [真实]',
  `status`    VARCHAR(16)  NOT NULL COMMENT '物流状态 [模拟] delivered/shipped/pending',
  `ship_time` DATETIME     NOT NULL COMMENT '发货时间 [模拟] 下单后 1~3 天',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_order` (`order_id`),
  KEY `idx_status` (`status`),
  KEY `idx_ship_time` (`ship_time`)
) ENGINE=InnoDB COMMENT='物流表（模拟派生）';

-- ---------- 12. 购物车表 ----------
CREATE TABLE `cart` (
  `id`         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '购物车ID',
  `user_id`    INT UNSIGNED NOT NULL COMMENT '用户ID [真实]',
  `product_id` INT UNSIGNED NOT NULL COMMENT '商品ID [真实]',
  `quantity`   INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '数量 [模拟]',
  `add_time`   DATETIME     NOT NULL COMMENT '加入时间 [模拟] 订单前 0~3 天',
  PRIMARY KEY (`id`),
  KEY `idx_user` (`user_id`),
  KEY `idx_product` (`product_id`),
  KEY `idx_add_time` (`add_time`)
) ENGINE=InnoDB COMMENT='购物车表（模拟派生）';

-- ---------- 只读账号授权到新库 ----------
-- 只给 SELECT：即便 SQL 注入绕过校验层，也改不动数据
GRANT SELECT ON nl2sql_shop.* TO 'nl2sql_readonly'@'%';
FLUSH PRIVILEGES;
