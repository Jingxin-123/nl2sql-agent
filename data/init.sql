-- ============================================================
-- 【已停用】旧自造 5 表库（nl2sql_demo）的建库脚本
--
-- 项目已切换到 nl2sql_shop（UCI Online Retail II 真实数据，12 张表），
-- 当前建库请用 data/init_shop.sql。本文件保留仅作历史参考，
-- 新环境不要执行——建出来的表结构与现有语义层（metrics.yaml）对不上。
-- ============================================================

CREATE DATABASE IF NOT EXISTS nl2sql_demo
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE nl2sql_demo;

-- ---------- 用户表 ----------
DROP TABLE IF EXISTS `user`;
CREATE TABLE `user` (
  `id`            INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '用户ID',
  `name`          VARCHAR(64)  NOT NULL COMMENT '用户姓名',
  `gender`        VARCHAR(8)   NOT NULL DEFAULT '男' COMMENT '性别',
  `city`          VARCHAR(32)  NOT NULL COMMENT '城市',
  `register_time` DATETIME     NOT NULL COMMENT '注册时间',
  PRIMARY KEY (`id`),
  KEY `idx_city` (`city`),
  KEY `idx_register_time` (`register_time`)
) ENGINE=InnoDB COMMENT='用户表';

-- ---------- 商品类目表 ----------
DROP TABLE IF EXISTS `category`;
CREATE TABLE `category` (
  `id`   INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '类目ID',
  `name` VARCHAR(64)  NOT NULL COMMENT '类目名称',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB COMMENT='商品类目表';

-- ---------- 商品表 ----------
DROP TABLE IF EXISTS `product`;
CREATE TABLE `product` (
  `id`           INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '商品ID',
  `name`         VARCHAR(128) NOT NULL COMMENT '商品名称',
  `category_id`  INT UNSIGNED NOT NULL COMMENT '类目ID',
  `price`        DECIMAL(10,2) NOT NULL COMMENT '价格',
  `on_sale_time` DATETIME     NOT NULL COMMENT '上架时间',
  PRIMARY KEY (`id`),
  KEY `idx_category` (`category_id`),
  KEY `idx_price` (`price`)
) ENGINE=InnoDB COMMENT='商品表';

-- ---------- 订单表 ----------
DROP TABLE IF EXISTS `orders`;
CREATE TABLE `orders` (
  `id`         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '订单ID',
  `user_id`    INT UNSIGNED NOT NULL COMMENT '用户ID',
  `product_id` INT UNSIGNED NOT NULL COMMENT '商品ID',
  `amount`     DECIMAL(12,2) NOT NULL COMMENT '订单金额',
  `status`     VARCHAR(16)  NOT NULL DEFAULT 'paid' COMMENT '状态: paid/refunded',
  `order_time` DATETIME     NOT NULL COMMENT '下单时间',
  PRIMARY KEY (`id`),
  KEY `idx_user` (`user_id`),
  KEY `idx_product` (`product_id`),
  KEY `idx_order_time` (`order_time`),
  KEY `idx_status` (`status`)
) ENGINE=InnoDB COMMENT='订单表';

-- ---------- 订单明细表 ----------
DROP TABLE IF EXISTS `order_item`;
CREATE TABLE `order_item` (
  `id`         INT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '明细ID',
  `order_id`   INT UNSIGNED NOT NULL COMMENT '订单ID',
  `product_id` INT UNSIGNED NOT NULL COMMENT '商品ID',
  `quantity`   INT UNSIGNED NOT NULL DEFAULT 1 COMMENT '数量',
  `amount`     DECIMAL(12,2) NOT NULL COMMENT '明细金额',
  PRIMARY KEY (`id`),
  KEY `idx_order` (`order_id`),
  KEY `idx_product` (`product_id`)
) ENGINE=InnoDB COMMENT='订单明细表';

-- ---------- 只读账号（运行时专用，最低权限） ----------
-- 只授予 SELECT，即使 SQL 校验被绕过也无法写库
CREATE USER IF NOT EXISTS 'nl2sql_readonly'@'%' IDENTIFIED BY 'nl2sql_readonly_pwd';
GRANT SELECT ON nl2sql_demo.* TO 'nl2sql_readonly'@'%';
FLUSH PRIVILEGES;
