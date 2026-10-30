"""导出数据库数据：5 张表 → CSV（utf-8-sig，Excel 可直接打开）。

用法：python scripts/export_data.py
输出：data/export/{user,category,product,orders,order_item}.csv
"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import get_readonly_conn  # noqa: E402

TABLES = ["user", "category", "product", "orders", "order_item"]
EXPORT_DIR = Path(__file__).resolve().parent.parent / "data" / "export"


def main() -> None:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    conn = get_readonly_conn()
    try:
        for table in TABLES:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM `{table}` ORDER BY id")
                rows = cur.fetchall()
                cols = [d[0] for d in cur.description]
            out = EXPORT_DIR / f"{table}.csv"
            with open(out, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=cols)
                w.writeheader()
                w.writerows(rows)
            print(f"✅ {table}.csv  {len(rows)} 行 -> {out}")
    finally:
        conn.close()
    print(f"\n全部导出完成，目录: {EXPORT_DIR}")


if __name__ == "__main__":
    main()
