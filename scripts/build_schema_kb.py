"""构建 DDL 知识库快照。

用法：
  python scripts/build_schema_kb.py                     # 构建并落盘 data/schema_kb.json
  python scripts/build_schema_kb.py --diff              # 与现有快照对比，检测 schema drift
  python scripts/build_schema_kb.py --no-enum           # 跳过枚举采样（不连表数据，更快）
  python scripts/build_schema_kb.py --show orders      # 打印某张表的切片 DDL
  python scripts/build_schema_kb.py --slice category,orders   # 演示 JOIN 闭包 + 列级裁剪
  python scripts/build_schema_kb.py --dry-run           # 只构建不落盘
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import schema_kb  # noqa: E402
from app.schema_retriever import _tokenize  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--diff", action="store_true", help="与现有快照对比")
    parser.add_argument("--no-enum", action="store_true", help="跳过低基数列枚举采样")
    parser.add_argument("--show", default=None, help="打印指定表的切片 DDL")
    parser.add_argument("--slice", default=None, help="逗号分隔表名，演示闭包与裁剪")
    parser.add_argument("--question", default="", help="配合 --slice 演示按问题裁剪列")
    parser.add_argument("--dry-run", action="store_true", help="不落盘")
    args = parser.parse_args()

    old = schema_kb.load() if args.diff else None
    kb = schema_kb.build(sample_enums=not args.no_enum)

    print(schema_kb.summary(kb))

    if args.diff:
        d = schema_kb.diff(old, kb)
        print("\n=== 与历史快照对比 ===")
        if d.get("note"):
            print(f"  {d['note']}")
        elif not d["fingerprint_changed"]:
            print("  结构无变化（指纹一致）")
        else:
            print(f"  新增表: {d['added_tables'] or '无'}")
            print(f"  删除表: {d['removed_tables'] or '无'}")
            if d["changed_tables"]:
                print(f"  变更表: {json.dumps(d['changed_tables'], ensure_ascii=False, indent=4)}")
            else:
                print("  表结构明细无变化（可能是指纹以外的字段变动）")

    if args.show:
        meta = kb["tables"].get(args.show)
        if not meta:
            print(f"\n表 {args.show} 不存在")
        else:
            print(f"\n=== {args.show} 全列 DDL ===")
            print(schema_kb.slice_table(dict(meta, name=args.show)))

    if args.slice:
        names = [x.strip() for x in args.slice.split(",") if x.strip()]
        closure = schema_kb.join_closure(kb, names)
        tokens = set(_tokenize(args.question)) if args.question else None
        print(f"\n=== 切片 {names} ===")
        print(f"  JOIN 闭包结果: {closure}" + ("" if closure == names else "  ← 补入了桥接表"))
        print(f"  列裁剪: {'按问题 ' + args.question if tokens else '未裁剪（未提供 --question）'}")
        print()
        print(schema_kb.slice_ddl(kb, names, tokens=tokens))

    if not args.dry_run:
        path = schema_kb.save(kb)
        print(f"\n知识库已保存: {path}")
    else:
        print("\n(dry-run，未落盘)")


if __name__ == "__main__":
    main()
