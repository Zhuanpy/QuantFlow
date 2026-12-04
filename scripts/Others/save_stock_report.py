"""把一份个股分析报告存进 eval_stock_report，之后在 /stock 与 /stock/live 的「分析报告」卡片里看。

用法：
    python scripts/Others/save_stock_report.py --file report.md --meta meta.json
    python scripts/Others/save_stock_report.py --list 002281

meta.json 字段（口径见 App/models/evaluation/StockReport.py）：
    stock_code*      "002281"
    title*           "6/22 时点估值：是否严重高估"
    as_of_date       "2026-06-22"   站在哪一天分析，缺省今天
    report_type      "valuation"
    stock_name       缺省从 data_stock_info 查
    basis_report     "2026Q1 + 2025年报"
    report_period    "2026-09-30"   依据的最新一期财报报告期末（关联 data_stock_financial_report，
                     日线查看器靠它把估值挂到对应财报上、并判断「估值是否已过期」）
    price_at         当天价格，缺省取 data_stock_daily 当天（或之前最近一天）收盘
    fair_low / fair_mid / fair_high
    verdict          severely_over / over / fair / under / severely_under
    mos_required     要求的安全边际 0~1，逐只定（确定性高的龙头可低，周期/亏损/高杠杆要高）
    buy_below        买入价上限，缺省 = fair_mid × (1 − mos_required)
    mos_reason       为什么要求这个安全边际（一句话）
    is_retrospective 写报告时是否已知 as_of_date 之后的走势
    summary          一句话结论
    sources          [{"title": "...", "url": "..."}]
    author           "claude-opus-5-5"

同一 (stock_code, report_type, as_of_date) 重存即覆盖。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _fill_defaults(meta: dict):
    from App.models.data.basic_info import StockInfo
    from App.models.data.StockDaily import StockDaily
    from App.services.stock_report_service import _parse_date

    code = meta['stock_code']
    if not meta.get('stock_name'):
        info = StockInfo.find_stock(code)
        meta['stock_name'] = info.name if info else code
    if meta.get('price_at') is None and meta.get('as_of_date'):
        r = (StockDaily.query
             .filter(StockDaily.stock_code == code,
                     StockDaily.date <= _parse_date(meta['as_of_date']))
             .order_by(StockDaily.date.desc()).first())
        if r and r.close is not None:
            meta['price_at'] = float(r.close)
            print(f'price_at 取 {r.date} 收盘 {r.close}')


def main():
    ap = argparse.ArgumentParser(description='个股分析报告入库')
    ap.add_argument('--file', help='报告正文 Markdown 文件')
    ap.add_argument('--meta', help='元数据 JSON 文件')
    ap.add_argument('--list', metavar='CODE', help='列出某股已入库的报告')
    args = ap.parse_args()

    from App import create_app
    app = create_app()
    with app.app_context():
        if args.list:
            from App.services.stock_report_service import list_for_stock
            for r in list_for_stock(args.list)['reports']:
                print(f"#{r['id']} {r['as_of_date']} [{r['verdict_label'] or '-'}]"
                      f"{' 回溯' if r['is_retrospective'] else ''} {r['title']}"
                      f"  当时 {r['price_at']}  合理 {r['fair_low']}~{r['fair_mid']}~{r['fair_high']}")
            return
        if not (args.file and args.meta):
            ap.error('需要 --file 与 --meta（或用 --list）')

        with open(args.meta, encoding='utf-8') as f:
            meta = json.load(f)
        with open(args.file, encoding='utf-8') as f:
            content = f.read()

        from App.services.stock_report_service import save
        _fill_defaults(meta)
        d = save(meta, content)
        print(f"已保存 #{d['id']} {d['stock_code']} {d['stock_name']} {d['as_of_date']} "
              f"[{d['verdict_label']}] {d['title']}")
        print(f"查看：http://127.0.0.1:5000/stock/live?code={d['stock_code']}")


if __name__ == '__main__':
    main()
