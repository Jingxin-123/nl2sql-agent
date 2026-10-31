"""【已停用】旧自造 5 表库（nl2sql_demo）的建库灌数脚本。

项目已切换到 nl2sql_shop（UCI Online Retail II 真实电商数据，12 张表），
本脚本生成的是旧的 100 用户 / 50 商品小库，表结构（gender、city、
orders.product_id）在新库里都不存在，直接跑会报错或污染数据，因此保留代码
但默认拒绝执行，仅作历史参考。

当前建库方式：
  mysql -uroot -p < data/init_shop.sql        # 建库建表 + 只读账号授权
  python scripts/import_online_retail.py      # 自动建库建表并灌入真实数据
"""
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pymysql

# 保证从任意目录运行时都能 import app 包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import settings

ROOT = Path(__file__).resolve().parent.parent
INIT_SQL = ROOT / "data" / "init.sql"

# 数据规模（可调）
N_USERS = 100
N_CATEGORIES = 5
N_PRODUCTS = 50
N_ORDERS = 500
REFUND_RATE = 0.08  # 退款比例

CITIES = ["北京", "上海", "广州", "深圳", "杭州"]
GENDERS = ["男", "女"]
CATEGORIES = ["手机数码", "家用电器", "服饰鞋包", "食品生鲜", "美妆个护"]
# (商品名前缀, 价格区间) —— 每个类目 10 个商品，共 50 个
PRODUCT_NAMES = {
    "手机数码": ([f"手机{i}" for i in range(1, 6)] + [f"耳机{i}" for i in range(1, 6)], (299, 8999)),
    "家用电器": ([f"冰箱{i}" for i in range(1, 5)] + [f"洗衣机{i}" for i in range(1, 4)] + [f"空调{i}" for i in range(1, 4)], (899, 5999)),
    "服饰鞋包": ([f"T恤{i}" for i in range(1, 6)] + [f"运动鞋{i}" for i in range(1, 4)] + [f"背包{i}" for i in range(1, 3)], (59, 1299)),
    "食品生鲜": ([f"坚果礼盒{i}" for i in range(1, 5)] + [f"水果拼箱{i}" for i in range(1, 5)] + [f"咖啡豆{i}" for i in range(1, 3)], (19, 399)),
    "美妆个护": ([f"面霜{i}" for i in range(1, 5)] + [f"口红{i}" for i in range(1, 4)] + [f"洗面奶{i}" for i in range(1, 4)], (49, 899)),
}


def rand_time(start: datetime, end: datetime) -> datetime:
    """在 [start, end] 区间内均匀取一个时间。"""
    delta = end - start
    return start + timedelta(seconds=random.randint(0, int(delta.total_seconds())))


def build_data():
    """生成 5 张表的测试数据。"""
    random.seed(42)  # 固定种子，保证可复现

    # 注册时间：2024-01 ~ 2026-09
    reg_start, reg_end = datetime(2024, 1, 1), datetime(2026, 9, 30)
    users = [
        (f"用户{i:03d}", random.choice(GENDERS), random.choice(CITIES), rand_time(reg_start, reg_end))
        for i in range(1, N_USERS + 1)
    ]

    categories = [(name,) for name in CATEGORIES]

    # 上架时间：2024-01 ~ 2026-08
    sale_start, sale_end = datetime(2024, 1, 1), datetime(2026, 8, 31)
    products = []
    for cat_id, cat_name in enumerate(CATEGORIES, start=1):
        names, (lo, hi) = PRODUCT_NAMES[cat_name]
        for name in names:
            price = round(random.uniform(lo, hi), 2)
            products.append((name, cat_id, price, rand_time(sale_start, sale_end)))

    # 订单：2024-01 ~ 2026-09-30，保证"上月"（2026-09）有数据
    order_start, order_end = datetime(2024, 1, 1), datetime(2026, 9, 30, 23, 59, 59)
    orders = []
    for i in range(1, N_ORDERS + 1):
        uid = random.randint(1, N_USERS)
        pid = random.randint(1, len(products))
        qty = random.randint(1, 3)
        base_price = float(products[pid - 1][2])
        amount = round(base_price * qty * random.uniform(0.8, 1.0), 2)
        status = "refunded" if random.random() < REFUND_RATE else "paid"
        orders.append((uid, pid, amount, status, rand_time(order_start, order_end)))

    # 明细：1 单 1 条（简化但保留 JOIN 语义）
    order_items = [(i, o[1], random.randint(1, 3), o[2]) for i, o in enumerate(orders, start=1)]

    return users, categories, products, orders, order_items


def main() -> None:
    if not settings.db_admin_password:
        print("❌ 请先在 .env 中填写 DB_ADMIN_PASSWORD（MySQL root 密码）")
        return

    conn = pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_admin_user,
        password=settings.db_admin_password,
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        # 1) 执行 init.sql（建库建表建账号）
        with open(INIT_SQL, encoding="utf-8") as f:
            statements = [s.strip() for s in f.read().split(";") if s.strip()]
        with conn.cursor() as cur:
            for stmt in statements:
                cur.execute(stmt)
        print("✅ 建库/建表/只读账号完成")

        # 2) 灌数据
        users, categories, products, orders, order_items = build_data()
        with conn.cursor() as cur:
            cur.execute("USE nl2sql_demo")
            cur.executemany("INSERT INTO `user` (name, gender, city, register_time) VALUES (%s, %s, %s, %s)", users)
            cur.executemany("INSERT INTO category (name) VALUES (%s)", categories)
            cur.executemany(
                "INSERT INTO product (name, category_id, price, on_sale_time) VALUES (%s, %s, %s, %s)",
                products,
            )
            cur.executemany(
                "INSERT INTO orders (user_id, product_id, amount, status, order_time) VALUES (%s, %s, %s, %s, %s)",
                orders,
            )
            cur.executemany(
                "INSERT INTO order_item (order_id, product_id, quantity, amount) VALUES (%s, %s, %s, %s)",
                order_items,
            )
            # 复核
            cur.execute(
                "SELECT (SELECT COUNT(*) FROM `user`) u, (SELECT COUNT(*) FROM product) p, "
                "(SELECT COUNT(*) FROM category) c, (SELECT COUNT(*) FROM orders) o, "
                "(SELECT COUNT(*) FROM order_item) i"
            )
            counts = cur.fetchone()
        print(f"✅ 数据灌入完成: users={counts[0]} products={counts[1]} categories={counts[2]} orders={counts[3]} order_items={counts[4]}")
        print("✅ 初始化完成，可用只读账号 nl2sql_readonly 连接")
    except Exception as e:
        print(f"❌ 初始化失败: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    print("⚠️  本脚本已停用：它建的是旧的 nl2sql_demo 自造 5 表库，")
    print("    与当前目标库 nl2sql_shop 的表结构不兼容。")
    print()
    print("    建库请用：")
    print("      mysql -uroot -p < data/init_shop.sql")
    print("      python scripts/import_online_retail.py")
    raise SystemExit(0)
    main()  # noqa: unreachable —— 如需重建旧库，删掉上面三行后放开本行
