"""把《股票分析_N家_日期.xlsx》整份导入观察池，页面 /watch_pool 查看。

用法：
    python scripts/Others/import_watch_pool.py "C:/.../股票分析_96家_20261226.xlsx"
    python scripts/Others/import_watch_pool.py <文件> --dry-run     只检查，不写库

用新 Excel 替换旧的 Excel 数据，新文件里没有的公司移到「已删除」；页面上手动添加的保留，删除过的仍保持删除；
页面上更新过的现价比 Excel 新时保留新的。
文件格式不对会直接报错，旧数据不动。
"""
import argparse
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def main():
    ap = argparse.ArgumentParser(description='观察池 Excel 导入')
    ap.add_argument('file')
    ap.add_argument('--dry-run', action='store_true', help='只检查，不写库')
    args = ap.parse_args()

    from App import create_app
    app = create_app()
    with app.app_context():
        from App.services.watch_pool_service import import_workbook, parse_workbook
        if args.dry_run:
            pool, sheets = parse_workbook(args.file)
            print(f'检查通过：{len(pool)} 家；工作表 {"、".join(s["name"] for s in sheets)}')
            return
        r = import_workbook(args.file)
        print(f'已导入 {r["count"]} 家；工作表 {"、".join(r["sheets"])}')
        print(f'相比上次：新增 {len(r["added"])} {r["added"][:10]}，移到已删除 {len(r["removed"])} {r["removed"][:10]}')
        for key, label in (('manual_kept', '保留手动添加'), ('manual_replaced', '手动添加的已改用 Excel 数据'),
                           ('still_deleted', '之前删除过、仍不显示'),
                           ('price_kept', '现价比 Excel 新、已保留'),
                           ('edit_kept', '保留页面上的修改'), ('revalued', '新估值、已记入估值历史'), ('edit_replaced', 'Excel 也改了、页面修改被替换')):
            if r[key]:
                print(f'{label}：{"、".join(r[key])}')


if __name__ == '__main__':
    main()
