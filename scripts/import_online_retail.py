"""把 UCI Online Retail II 真实交易数据导入 nl2sql_shop。

数据来源
--------
https://archive.ics.uci.edu/dataset/502/online+retail+ii
一家英国在线零售商 2009-12 ~ 2011-12 的完整交易流水，1,067,371 行明细。
原始结构是单表明细：Invoice / StockCode / Description / Quantity /
InvoiceDate / Price / Customer ID / Country

做了什么
--------
把单表拆成 12 张规范化表，并把原始数据的脏的部分整理成 refund 表。

数据可信度分级（重要）
----------------------
[真实] 直接来自原始字段，可回溯到原文件
[派生] 由真实字段计算或归类得到，规则在本文件里可查
[模拟] 原始数据不存在，为演示关系查询合成，不可用于业务结论

逐表口径：
  user        id/name/country 真实，register_time 派生（首次下单时间）
  category    全部派生（原始无类目，按 Description 关键词归类）
  supplier    全部模拟
  product     stock_code/name 真实，category/price/on_sale_time 派生，supplier 模拟
  orders      invoice_no/user_id/order_time 真实，amount 派生，status 固定 paid
  order_item  全部真实
  payment     全部模拟（原始数据无支付方式）
  refund      全部真实（从主表剔除的取消单/退货行整理而来）
  review      全部模拟
  inventory   全部模拟
  logistics   模拟
  cart        模拟

过滤规则（"只保留有效交易"）
--------------------------
剔除以下行进入主表：
  1. Invoice 以 C 开头        取消单
  2. Quantity <= 0            退货 / 库存调整
  3. Price <= 0               异常价格 / 调整行
  4. Customer ID 为空         散客，无身份无法做用户维度分析
  5. StockCode 非实物         邮费 POST、折扣 D、手工调整 M、银行手续费等
其中 1、2 两类不丢弃，转存 refund 表（是真实退货数据）。

用法
----
  python scripts/import_online_retail.py --xlsx D:/data/online_retail_II.xlsx
  python scripts/import_online_retail.py --xlsx ... --dry-run   # 只统计不写库
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import openpyxl
import pymysql

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings

ROOT = Path(__file__).resolve().parent.parent
INIT_SQL = ROOT / "data" / "init_shop.sql"
DB_NAME = "nl2sql_shop"

# ============================================================
# 规则表
# ============================================================

# 非实物商品编码：邮费、折扣、手工调整、银行手续费、测试商品
NON_PRODUCT_CODES = {
    "POST", "DOT", "C2", "D", "M", "S", "B", "GIFT",
    "BANK CHARGES", "TEST001", "TEST002", "CRUK", "PADS",
    "SP1002", "AMAZONFEE", "ADJUST", "ADJUST2", "PADS TO MATCH",
}

# 按商品描述关键词归类，顺序敏感：先匹配到的优先
CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("圣诞节日装饰", ("CHRISTMAS", "XMAS", "SANTA", "ADVENT", "REINDEER",
                     "SNOWMAN", "NOEL", "MISTLETOE", "EASTER", "HALLOWEEN")),
    ("灯饰蜡烛", ("LIGHT", "LAMP", "LANTERN", "CANDLE", "TEALIGHT",
                  "T-LIGHT", "TEA LIGHT", "HOLDER")),
    ("厨房餐具", ("MUG", "BOWL", "PLATE", "CUP", "TEAPOT", "JUG", "CUTLERY",
                  "SPOON", "JAR", "BOTTLE", "CAKE", "CHOPSTICK", "COOK",
                  "BAKING", "TRAY", "EGG CUP", "FRYING", "KITCHEN")),
    ("家居装饰", ("FRAME", "BOX", "ORNAMENT", "HANGING", "DECORATION", "HEART",
                  "SIGN", "CLOCK", "MIRROR", "DOORSTOP", "HOOK", "STAND",
                  "PHOTO", "CABINET")),
    ("文具礼品袋", ("BAG", "CARD", "PAPER", "NOTEBOOK", "PEN", "PENCIL",
                    "ENVELOPE", "WRAP", "STICKER", "RIBBON", "TAPE", "JOURNAL")),
    ("儿童玩具", ("TOY", "GAME", "DOLL", "PLAYHOUSE", "PUZZLE", "SKIPPING",
                  "BALLOON", "CHILDREN", "KIDS", "BABY", "TEDDY", "SOFT TOY")),
    ("花园户外", ("GARDEN", "PLANT", "FLOWER", "WATERING", "BIRD", "SEED",
                  "POT", "WINDMILL", "PARASOL")),
    ("珠宝饰品", ("NECKLACE", "BRACELET", "EARRING", "JEWELLERY", "JEWELRY",
                  "RING", "BROOCH", "PENDANT", "BEAD")),
    ("纺织家纺", ("CUSHION", "COVER", "TOWEL", "APRON", "BLANKET", "THROW",
                  "PILLOW", "FABRIC", "BED", "QUILT")),
]
CATEGORY_OTHER = "其他"

# 40 个模拟供应商：8 个前缀 x 5 个后缀
_SUP_PREFIX = ("Northwind", "Albion", "Thames", "Crown", "Highland",
               "Meridian", "Kestrel", "Riverside")
_SUP_SUFFIX = ("Trading", "Supplies", "Imports", "Wholesale", "Partners")
SUPPLIER_NAMES = [f"{p} {s}" for p in _SUP_PREFIX for s in _SUP_SUFFIX]
SUPPLIER_COUNTRIES = ["United Kingdom", "Germany", "France", "Netherlands", "Belgium"]

PAY_METHODS_UK = ["card", "card", "card", "paypal", "transfer", "cash"]
PAY_METHODS_INTL = ["card", "paypal", "transfer", "transfer"]

REVIEW_TEXTS = {
    5: "非常满意，质量超出预期",
    4: "整体不错，包装完好",
    3: "一般，和描述基本一致",
    2: "有点失望，做工一般",
    1: "质量不好，不推荐",
}

# ============================================================
# 工具函数
# ============================================================

def digest(text: str) -> int:
    """稳定哈希：同一输入永远同一结果，保证脚本可重复执行得到相同数据。"""
    return int(hashlib.md5(text.encode("utf-8")).hexdigest()[:8], 16)


def is_non_product(stock: str) -> bool:
    """判断是否为非实物编码（邮费/折扣/调整行）。"""
    s = stock.strip().upper()
    if s in NON_PRODUCT_CODES:
        return True
    # 单字母或双字母且不含数字的编码（如 'B' 'D' 'M'）一律视为非实物
    if len(s) <= 2 and not any(ch.isdigit() for ch in s):
        return True
    return False


def classify(description: str) -> str:
    """按描述关键词归类，返回类目名。"""
    text = (description or "").upper()
    for name, keywords in CATEGORY_RULES:
        if any(k in text for k in keywords):
            return name
    return CATEGORY_OTHER


def mode(counter: Counter):
    """取众数；空 Counter 返回 None。"""
    return counter.most_common(1)[0][0] if counter else None


def scan_all(xlsx_path: Path):
    """扫一遍原始表，收集维度信息与订单聚合。返回 (users, products, orders, refunds, stats)。"""
    users: dict[int, dict] = {}
    products: dict[str, dict] = {}
    orders: dict[str, dict] = {}
    refunds: list[tuple] = []
    stats: Counter = Counter()

    wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    try:
        for sheet in wb.sheetnames:
            ws = wb[sheet]
            rows = ws.iter_rows(values_only=True)
            next(rows)  # 表头
            for row in rows:
                inv, stock, desc, qty, dt, price, cid, ctry = row

                if inv is None or stock is None or not isinstance(dt, datetime):
                    stats["skip_bad_row"] += 1
                    continue

                stock_s = str(stock).strip().upper()
                if is_non_product(stock_s):
                    stats["skip_non_product"] += 1
                    continue

                inv_s = str(inv).strip()
                q = int(qty) if qty is not None else 0
                p = float(price) if price is not None else 0.0
                cid_i = int(cid) if cid is not None else None
                is_cancel = inv_s.upper().startswith("C")

                # 取消单 / 负数量 -> 转存 refund，不进主表
                if (is_cancel or q < 0) and q != 0:
                    refunds.append((inv_s, cid_i, stock_s, abs(q), abs(p), dt))
                    stats["refund_rows"] += 1
                    continue

                # 有效交易过滤
                if q <= 0 or p <= 0:
                    stats["skip_bad_qty_price"] += 1
                    continue
                if cid_i is None:
                    stats["skip_guest"] += 1
                    continue

                # 用户维度
                u = users.get(cid_i)
                if u is None:
                    u = users[cid_i] = {"country": Counter(), "first": dt}
                if ctry:
                    u["country"][ctry] += 1
                if dt < u["first"]:
                    u["first"] = dt

                # 商品维度
                pr = products.get(stock_s)
                if pr is None:
                    pr = products[stock_s] = {"desc": Counter(), "price": Counter(), "first": dt}
                if desc:
                    pr["desc"][str(desc).strip()] += 1
                pr["price"][round(p, 2)] += 1
                if dt < pr["first"]:
                    pr["first"] = dt

                # 订单聚合
                o = orders.get(inv_s)
                if o is None:
                    o = orders[inv_s] = {"uid": cid_i, "time": dt, "amount": 0.0}
                o["amount"] += q * p

                stats["valid_rows"] += 1
    finally:
        wb.close()

    return users, products, orders, refunds, stats


def stream_items(xlsx_path: Path, invoice_to_id: dict[str, int],
                 stock_to_id: dict[str, int], batch_size: int, cur):
    """第二遍扫描：流式写入 order_item，不把 78 万行全部读进内存。"""
    buf: list[tuple] = []
    total = 0

    def flush():
        nonlocal buf, total
        if not buf:
            return
        cols = ("order_id", "product_id", "quantity", "amount")
        col_sql = ",".join(f"`{c}`" for c in cols)
        # 分批是为了不让单条 SQL 超过 max_allowed_packet
        for i in range(0, len(buf), batch_size):
            chunk = buf[i:i + batch_size]
            ph = ",".join("(" + ",".join(["%s"] * 4) + ")" for _ in chunk)
            cur.execute(
                f"INSERT INTO order_item ({col_sql}) VALUES {ph}",
                [v for r in chunk for v in r],
            )
        total += len(buf)
        buf = []

    wb = openpyxl.load_workbook(xlsx_path, read_only=True)
    try:
        for sheet in wb.sheetnames:
            ws = wb[sheet]
            rows = ws.iter_rows(values_only=True)
            next(rows)
            for row in rows:
                inv, stock, _desc, qty, dt, price, cid, _ctry = row
                if inv is None or stock is None or cid is None:
                    continue
                stock_s = str(stock).strip().upper()
                if is_non_product(stock_s):
                    continue
                q = int(qty) if qty is not None else 0
                p = float(price) if price is not None else 0.0
                if q <= 0 or p <= 0:
                    continue
                oid = invoice_to_id.get(str(inv).strip())
                pid = stock_to_id.get(stock_s)
                if oid is None or pid is None:
                    continue
                buf.append((oid, pid, q, round(q * p, 2)))
                if len(buf) >= 20000:
                    flush()
    finally:
        wb.close()
    flush()
    return total


def bulk_insert(cur, table: str, cols: tuple[str, ...], rows: list[tuple], batch: int = 3000) -> int:
    """多值 INSERT 批量写入，比 executemany 快一个量级。"""
    if not rows:
        return 0
    col_sql = ",".join(f"`{c}`" for c in cols)
    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        ph = ",".join("(" + ",".join(["%s"] * len(cols)) + ")" for _ in chunk)
        cur.execute(f"INSERT INTO `{table}` ({col_sql}) VALUES {ph}",
                    [v for r in chunk for v in r])
    return len(rows)


# ============================================================
# 主流程
# ============================================================

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--xlsx", default="D:/数据分析助手/_dataset/online_retail_II.xlsx")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    args = ap.parse_args()

    xlsx = Path(args.xlsx)
    if not xlsx.exists():
        print(f"❌ 找不到数据文件: {xlsx}")
        return

    # ---------- 第 1 步：扫描原始数据 ----------
    print(f"① 扫描原始数据 {xlsx.name} ...")
    t0 = time.time()
    users, products, orders, refunds, stats = scan_all(xlsx)
    print(f"   耗时 {time.time() - t0:.0f}s")
    print(f"   有效交易行 : {stats['valid_rows']:,}")
    print(f"   订单       : {len(orders):,}")
    print(f"   商品       : {len(products):,}")
    print(f"   用户       : {len(users):,}")
    print(f"   退款候选行 : {len(refunds):,}")
    print(f"   剔除统计   : 散客 {stats['skip_guest']:,} / "
          f"数量价格异常 {stats['skip_bad_qty_price']:,} / "
          f"非实物 {stats['skip_non_product']:,} / "
          f"坏行 {stats['skip_bad_row']:,}")

    if args.dry_run:
        print("\n--dry-run 结束，未写库")
        return

    if not settings.db_admin_password:
        print("❌ 请先在 .env 中填写 DB_ADMIN_PASSWORD（MySQL 管理员密码）")
        return

    # ---------- 第 2 步：建库建表 ----------
    conn = pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_admin_user,
        password=settings.db_admin_password,
        charset="utf8mb4",
        autocommit=False,
    )
    cur = conn.cursor()
    try:
        print("② 执行建库建表脚本 ...")
        sql_text = INIT_SQL.read_text(encoding="utf-8")
        for stmt in [s.strip() for s in sql_text.split(";") if s.strip()]:
            # 跳过纯注释语句
            body = "\n".join(l for l in stmt.splitlines() if not l.strip().startswith("--"))
            if body.strip():
                cur.execute(stmt)
        conn.commit()
        print("   ✅ 12 张表就绪")

        cur.execute(f"USE {DB_NAME}")

        # ---------- 第 3 步：维度表 ----------
        print("③ 写入维度表 ...")

        # 类目：固定 9 个 + 其他
        cat_names = [name for name, _ in CATEGORY_RULES] + [CATEGORY_OTHER]
        bulk_insert(cur, "category", ("name",), [(n,) for n in cat_names])
        cat_id = {n: i for i, n in enumerate(cat_names, start=1)}
        print(f"   类目 {len(cat_names)} 条")

        # 供应商
        sup_rows = [
            (name, SUPPLIER_COUNTRIES[i % len(SUPPLIER_COUNTRIES)], f"sales{i:02d}@example.com")
            for i, name in enumerate(SUPPLIER_NAMES, start=1)
        ]
        bulk_insert(cur, "supplier", ("name", "country", "contact"), sup_rows)
        print(f"   供应商 {len(sup_rows)} 条")

        # 用户
        user_rows = []
        for cid, meta in sorted(users.items()):
            country = mode(meta["country"]) or "United Kingdom"
            user_rows.append((cid, f"Customer {cid}", country, meta["first"]))
        bulk_insert(cur, "user", ("id", "name", "country", "register_time"), user_rows)
        print(f"   用户 {len(user_rows):,} 条")

        # 商品：先按 stock_code 排序分配 ID，保证可复现
        stock_to_id: dict[str, int] = {}
        product_rows = []
        for pid, stock in enumerate(sorted(products), start=1):
            meta = products[stock]
            stock_to_id[stock] = pid
            desc = mode(meta["desc"]) or stock
            price = mode(meta["price"]) or 0.0
            cat = classify(desc)
            sup = digest(stock) % len(SUPPLIER_NAMES) + 1
            product_rows.append((pid, stock, desc[:160], cat_id[cat], sup, price, meta["first"]))
        bulk_insert(cur, "product",
                    ("id", "stock_code", "name", "category_id", "supplier_id", "price", "on_sale_time"),
                    product_rows)
        print(f"   商品 {len(product_rows):,} 条")

        # ---------- 第 4 步：订单表 ----------
        print("④ 写入订单表 ...")
        invoice_to_id: dict[str, int] = {}
        order_rows = []
        for oid, inv in enumerate(sorted(orders, key=lambda k: (orders[k]["time"], k)), start=1):
            meta = orders[inv]
            invoice_to_id[inv] = oid
            order_rows.append((oid, inv, meta["uid"], round(meta["amount"], 2), "paid", meta["time"]))
        bulk_insert(cur, "orders", ("id", "invoice_no", "user_id", "amount", "status", "order_time"), order_rows)
        conn.commit()
        print(f"   订单 {len(order_rows):,} 条")

        # ---------- 第 5 步：明细表（流式，内存友好） ----------
        print("⑤ 写入订单明细（第二遍扫描）...")
        t1 = time.time()
        n_items = stream_items(xlsx, invoice_to_id, stock_to_id, 5000, cur)
        conn.commit()
        print(f"   明细 {n_items:,} 行，耗时 {time.time() - t1:.0f}s")

        # ---------- 第 6 步：退款表 ----------
        # 退款单号与有效订单号是两套独立号段（实测 0 条可关联），
        # 所以存原始单号，不伪造 order_id 关联
        print("⑥ 写入退款表 ...")
        refund_rows = [
            (
                inv_s,
                cid_i or 0,
                stock_to_id.get(stock_s, 0),
                q,
                round(q * p, 2),
                "customer_return",
                dt,
            )
            for inv_s, cid_i, stock_s, q, p, dt in refunds
        ]
        bulk_insert(cur, "refund",
                    ("invoice_no", "user_id", "product_id", "quantity", "amount", "reason", "refund_time"),
                    refund_rows)
        conn.commit()
        print(f"   退款 {len(refund_rows):,} 条")

        # ---------- 第 7 步：模拟派生表 ----------
        print("⑦ 生成派生表（payment / logistics / review / inventory / cart）...")

        # 订单按 (时间, 发票号) 排好序，与第 4 步分配到 order_id 的顺序完全一致，
        # 否则派生表的 order_id 会和 orders 表对不上
        ordered_invoices = sorted(orders, key=lambda k: (orders[k]["time"], k))
        # 商品列表也只排一次，避免在 4 万次循环里重复排序 5000 个字符串
        stock_list = sorted(products)
        n_stocks = len(stock_list)

        pay_rows, log_rows, review_rows, cart_rows = [], [], [], []
        for oid, inv in enumerate(ordered_invoices, start=1):
            meta = orders[inv]
            uid, otime, amount = meta["uid"], meta["time"], meta["amount"]
            country = mode(users[uid]["country"]) or "United Kingdom"
            seed = digest(inv)

            # 支付：英国客户偏 card，海外偏 transfer
            pool = PAY_METHODS_UK if country == "United Kingdom" else PAY_METHODS_INTL
            method = pool[seed % len(pool)]
            pay_rows.append((oid, method, round(amount, 2),
                             otime + timedelta(minutes=seed % 30), "success"))

            # 物流：1~3 天后发货；数据截止 2011-12-09，故历史订单全部 delivered
            log_rows.append((oid, "delivered", otime + timedelta(days=1 + seed % 3)))

            # 评价：约 30% 的订单生成
            rseed = digest("rv" + inv)
            if rseed % 100 < 30:
                pid = stock_to_id.get(stock_list[rseed % n_stocks])
                if pid is not None:
                    # 偏正分布：5 星 45%、4 星 30%、3 星 15%、2 星 7%、1 星 3%
                    r = rseed % 100
                    rating = 5 if r < 45 else 4 if r < 75 else 3 if r < 90 else 2 if r < 97 else 1
                    review_rows.append((uid, pid, rating, REVIEW_TEXTS[rating],
                                        otime + timedelta(days=1 + rseed % 30)))

            # 购物车：抽 8% 的订单当作"加购记录"
            cseed = digest("ct" + inv)
            if cseed % 100 < 8:
                pid = stock_to_id.get(stock_list[cseed % n_stocks])
                if pid is not None:
                    cart_rows.append((uid, pid, 1 + cseed % 3,
                                      otime - timedelta(days=cseed % 4)))

        # 库存：确定性扰动，范围 50~999
        inventory_rows = [
            (stock_to_id[s], 50 + (digest(s) % 950), datetime(2011, 12, 9, 23, 59))
            for s in stock_list
        ]

        bulk_insert(cur, "payment", ("order_id", "method", "amount", "pay_time", "status"), pay_rows)
        bulk_insert(cur, "logistics", ("order_id", "status", "ship_time"), log_rows)
        bulk_insert(cur, "review", ("user_id", "product_id", "rating", "content", "create_time"), review_rows)
        bulk_insert(cur, "inventory", ("product_id", "stock", "update_time"), inventory_rows)
        bulk_insert(cur, "cart", ("user_id", "product_id", "quantity", "add_time"), cart_rows)
        conn.commit()
        print(f"   支付 {len(pay_rows):,} / 物流 {len(log_rows):,} / "
              f"评价 {len(review_rows):,} / 库存 {len(inventory_rows):,} / 购物车 {len(cart_rows):,}")

        # ---------- 第 8 步：复核 ----------
        print("⑧ 复核 ...")
        tables = ["user", "category", "supplier", "product", "orders", "order_item",
                  "payment", "refund", "review", "inventory", "logistics", "cart"]
        total = 0
        for t in tables:
            cur.execute(f"SELECT COUNT(*) FROM `{t}`")
            n = cur.fetchone()[0]
            total += n
            print(f"   {t:<12} {n:>9,}")
        print(f"   {'合计':<12} {total:>9,}")

        cur.execute("SELECT COUNT(*), ROUND(SUM(amount), 2) FROM orders")
        n_o, sum_o = cur.fetchone()
        cur.execute("SELECT COUNT(*), ROUND(SUM(amount), 2) FROM order_item")
        n_i, sum_i = cur.fetchone()
        print(f"\n   订单 {n_o:,} 笔，金额合计 {sum_o:,.2f}")
        print(f"   明细 {n_i:,} 行，金额合计 {sum_i:,.2f}")
        diff = abs(float(sum_o) - float(sum_i))
        print(f"   两者差额 {diff:.2f} {'✅ 一致' if diff < 1 else '❌ 不一致，需排查'}")

    except Exception as e:
        conn.rollback()
        print(f"❌ 导入失败: {e}")
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
