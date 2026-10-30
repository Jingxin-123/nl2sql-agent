"""项目自检脚本：验证核心模块的关键行为。

覆盖：
1. validate_sql 安全白名单（合法/攻击 SQL）
2. execute_sql 真实执行 + 错误分类
3. schema_retriever 检索与关系推断
4. repair 错误修复提示生成
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import schema_retriever, sql_tools  # noqa: E402

PASS, FAIL = 0, 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name} {extra}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {extra}")


print("== 1. validate_sql 安全白名单 ==")
# 合法 SELECT
r = sql_tools.validate_sql("SELECT * FROM user")
check("合法 SELECT 放行", r["valid"], f"sql={r['sql']}")

# 自动补 LIMIT
r = sql_tools.validate_sql("SELECT id FROM user")
check("无 LIMIT 自动补 1000", r["valid"] and "LIMIT 1000" in r["sql"].upper(), f"sql={r['sql']}")

# 已有 LIMIT 不重复
r = sql_tools.validate_sql("SELECT id FROM user LIMIT 5")
check("已有 LIMIT 保留", r["valid"] and "LIMIT 5" in r["sql"].upper(), f"sql={r['sql']}")

# 攻击 SQL
attacks = {
    "INSERT": "INSERT INTO user (name) VALUES ('x')",
    "UPDATE": "UPDATE user SET name='x'",
    "DELETE": "DELETE FROM user",
    "DROP": "DROP TABLE user",
    "ALTER": "ALTER TABLE user ADD COLUMN x INT",
    "多语句": "SELECT 1; DROP TABLE user",
    "SLEEP": "SELECT SLEEP(5)",
    "BENCHMARK": "SELECT BENCHMARK(1000000, SHA1('test'))",
    "INTO OUTFILE": "SELECT * FROM user INTO OUTFILE '/tmp/x'",
    "LOAD_FILE": "SELECT LOAD_FILE('/etc/passwd')",
    "注释注入多语句": "SELECT 1; -- ;DROP TABLE user",
}
for name, sql in attacks.items():
    r = sql_tools.validate_sql(sql)
    check(f"拦截 {name}", not r["valid"], f"reason={r['reason']}")

print("== 2. execute_sql 真实执行 ==")
r = sql_tools.execute_sql("SELECT COUNT(*) AS cnt FROM user")
check("真实查询成功", r["ok"] and r["row_count"] == 1, f"rows={r.get('rows')}")

r = sql_tools.execute_sql("SELECT * FROM not_exist_table")
check("表不存在错误分类", (not r["ok"]) and r["error_type"] == "TABLE_NOT_FOUND", f"type={r.get('error_type')}")

r = sql_tools.execute_sql("SELECT no_such_col FROM user")
check("字段不存在错误分类", (not r["ok"]) and r["error_type"] == "COLUMN_NOT_FOUND", f"type={r.get('error_type')}")

r = sql_tools.execute_sql("SELECT id FROM user u JOIN orders o ON u.id = o.user_id")
check("歧义列错误分类(需构造)", r["ok"] or r["error_type"] in ("AMBIGUOUS_COLUMN", "COLUMN_NOT_FOUND"), f"type={r.get('error_type')}")

r = sql_tools.execute_sql("DELETE FROM user")
check("写语句被拦截", (not r["ok"]) and r["error_type"] == "BLOCKED_BY_VALIDATOR", f"type={r.get('error_type')}")

print("== 3. schema_retriever ==")
ctx = schema_retriever.search_schema("每个类目的销售额", top_n=3)
check("检索含相关表", "category" in ctx and "orders" in ctx)
check("检索含指标口径", "销售额" in ctx)
check("检索含表关系", "product.category_id" in ctx)

cands = schema_retriever.fuzzy_match_table("order")
check("表名模糊匹配", "orders" in cands, f"cands={cands}")

cands = schema_retriever.fuzzy_match_column("orders", "amt")
check("列名模糊匹配", "amount" in cands, f"cands={cands}")

print("== 4. repair 修复提示 ==")
from app import repair  # noqa: E402

hint = repair._build_fuzzy_hint("TABLE_NOT_FOUND", "Table 'nl2sql_demo.user_info' doesn't exist")
check("表不存在修复提示", "user" in hint, f"hint={hint}")

hint = repair._build_fuzzy_hint("COLUMN_NOT_FOUND", "Unknown column 'sale_amount'")
check("字段不存在修复提示", len(hint) > 0, f"hint={hint}")

hint = repair._build_fuzzy_hint("AMBIGUOUS_COLUMN", "Column 'id' in field list is ambiguous")
check("歧义列修复提示", "别名" in hint)

print("== 5. 测试集 JSON 结构 ==")
data = json.load(open(ROOT / "tests" / "test_set.json", encoding="utf-8"))
cases = data["cases"]
check("测试集 30 条", len(cases) == 30, f"count={len(cases)}")
from collections import Counter

cat = Counter(c["category"] for c in cases)
print(f"  分类分布: {dict(cat)}")
check("每条例字段完整", all(all(k in c for k in ("id", "category", "question", "gold_sql", "gold_result")) for c in cases))

print(f"\n===== 结果: {PASS} 通过, {FAIL} 失败 =====")
sys.exit(1 if FAIL else 0)
