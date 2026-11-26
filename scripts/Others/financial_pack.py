#!/usr/bin/env python3
"""估值分析的数据底稿：一只股票的多期财报 + 现价 + 历史 PE/PB 分位，输出 Markdown。

Claude 做「分析 XX 某期财报的估值」时先跑它，拿到同一套口径的本地数据，再结合财报原文写报告，
写完按 valuation_report_template.md 的结构用 save_stock_report.py 入库（meta 带 report_period）。

用法：
    python scripts/Others/financial_pack.py 002812                 # 截至最新
    python scripts/Others/financial_pack.py 002812 --as-of 2026-10-28   # 回溯：只用当天及之前的财报与价格
    python scripts/Others/financial_pack.py 002812 --refresh       # 先强制重抓财报

口径说明（会印在输出里）：
- 指标来自东财「业绩报表」，累计口径；单季 = 本期累计 − 同年上期累计
- TTM EPS = 本期累计 + 上年年报 − 上年同期；价格为本地日K**不复权**收盘
- 历史 PE/PB：每个交易日用「当天已公告的最新一期」TTM EPS / 每股净资产，分位只在 EPS>0 的日子里算
"""
from __future__ import annotations

import argparse
import bisect
import os
import sys
from datetime import date, datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _yi(v):
    return '—' if v is None else f'{v / 1e8:.2f}'


def _p(v, d=1):
    return '—' if v is None else f'{v:+.{d}f}%'


def _n(v, d=2):
    return '—' if v is None else f'{v:.{d}f}'


def _pct_rank(xs, x):
    if not xs or x is None:
        return None
    s = sorted(xs)
    return bisect.bisect_left(s, x) / len(s) * 100


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('code')
    ap.add_argument('--as-of', help='回溯日期 YYYY-MM-DD：只用当天及之前公告的财报与价格')
    ap.add_argument('--refresh', action='store_true')
    ap.add_argument('--periods', type=int, default=12)
    args = ap.parse_args()

    from App import create_app
    from App.exts import db
    from App.models.data.StockDaily import StockDaily
    from App.models.data.basic_info import StockInfo
    from App.services.financial_report_service import build, sync

    app = create_app()
    with app.app_context():
        code = args.code
        if args.refresh:
            print(sync(code, force=True))
        v = build(code)
        as_of = datetime.strptime(args.as_of, '%Y-%m-%d').date() if args.as_of else None
        reps = [r for r in v['reports'] if r['notice_date'] and (as_of is None or r['notice_date'] <= as_of.isoformat())]
        info = StockInfo.query.filter_by(code=code).first()
        name = info.name if info else code

        q = StockDaily.query.filter(StockDaily.stock_code == code)
        if as_of:
            q = q.filter(StockDaily.date <= as_of)
        px = [(r.date, float(r.close)) for r in q.order_by(StockDaily.date).all()]
        if not px:
            print('无本地日K'); return
        last_d, last_c = px[-1]

        # 回溯时不能看「未来」：发布后反应只用截至 as_of 的价格重算，窗口没走完的留空
        if as_of:
            pd_idx = {d.isoformat(): i for i, (d, _) in enumerate(px)}
            for r in reps:
                i = pd_idx.get(r.get('react_date') or '')
                for n, key in ((1, 'r1'), (5, 'r5'), (20, 'r20')):
                    j = (i + n - 1) if i is not None else None
                    r[key] = (round((px[j][1] / px[i - 1][1] - 1) * 100, 2)
                              if (i and j is not None and j < len(px)) else None)

        # 每日 PE/PB（当天已公告的最新一期）
        rep_by_notice = sorted(((date.fromisoformat(r['notice_date']), r) for r in reps), key=lambda t: t[0])
        notices = [t[0] for t in rep_by_notice]
        pes, pbs = [], []
        for d, c in px:
            k = bisect.bisect_right(notices, d) - 1
            if k < 0:
                continue
            r = rep_by_notice[k][1]
            if r.get('eps_ttm') and r['eps_ttm'] > 0:
                pes.append(c / r['eps_ttm'])
            if r.get('bps'):
                pbs.append(c / r['bps'])
        cur = rep_by_notice[-1][1] if rep_by_notice else None
        pe_now = last_c / cur['eps_ttm'] if cur and cur.get('eps_ttm') and cur['eps_ttm'] > 0 else None
        pb_now = last_c / cur['bps'] if cur and cur.get('bps') else None

        print(f'# {name}（{code}）估值底稿')
        print(f'\n- 截至：{last_d}{"（回溯 --as-of）" if as_of else ""}，收盘 **{last_c:.2f}**（本地日K，不复权）')
        if cur:
            print(f'- 最新已公告财报：**{cur["name"]}**（{cur["notice_date"]} 发布，报告期 {cur["period"]}）')
            print(f'- TTM EPS {_n(cur.get("eps_ttm"), 3)} · 每股净资产 {_n(cur.get("bps"))} · '
                  f'PE(TTM) {_n(pe_now) if pe_now else "亏损/无"} · PB {_n(pb_now)}')
        if pes:
            s = sorted(pes)
            print(f'- PE(TTM) 历史（{px[0][0]}~{last_d}，EPS>0 的 {len(pes)} 天）：'
                  f'10%={s[len(s)//10]:.1f} 中位={s[len(s)//2]:.1f} 90%={s[len(s)*9//10]:.1f}，'
                  f'当前分位 {_n(_pct_rank(pes, pe_now), 0) if pe_now else "—"}%')
        if pbs:
            s = sorted(pbs)
            print(f'- PB 历史：10%={s[len(s)//10]:.2f} 中位={s[len(s)//2]:.2f} 90%={s[len(s)*9//10]:.2f}，'
                  f'当前分位 {_n(_pct_rank(pbs, pb_now), 0)}%')

        print(f'\n## 近 {args.periods} 期（单位：亿元；累计口径，单季为推算）\n')
        print('| 报告期 | 发布日 | 营收 | 同比 | 单季营收 | 归母净利 | 同比 | 单季净利 | EPS | TTM EPS | ROE | 毛利率 | 每股净资产 | 每股经营现金 | 发布前PE | 首日/5日/20日 |')
        print('|' + '---|' * 16)
        for r in reps[-args.periods:]:
            print(f"| {r['name']} | {r['notice_date']} | {_yi(r['revenue'])} | {_p(r['revenue_yoy'])} | {_yi(r['revenue_q'])} "
                  f"| {_yi(r['net_profit'])} | {_p(r['net_profit_yoy'])} | {_yi(r['net_profit_q'])} | {_n(r['eps'], 3)} "
                  f"| {_n(r.get('eps_ttm'), 3)} | {_n(r['roe'])}% | {_n(r['gross_margin'])}% | {_n(r['bps'])} | {_n(r['ocf_ps'])} "
                  f"| {_n(r.get('pe_ttm_at'))} | {_p(r.get('r1'))}/{_p(r.get('r5'))}/{_p(r.get('r20'))} |")
        if cur and cur.get('pdf_url'):
            print(f"\n最新一期原文：{cur['pdf_url']}" + (f"\n摘要：{cur['summary_pdf_url']}" if cur.get('summary_pdf_url') else ''))
        vals = [x for x in v['valuations'] if as_of is None or x['as_of_date'] <= as_of.isoformat()]
        if vals:
            print('\n## 已有估值报告')
            for x in vals:
                print(f"- {x['as_of_date']} {x['title']}：{x['fair_low']}~{x['fair_mid']}~{x['fair_high']}"
                      f"，买入≤{x.get('buy_below')}（边际 {x.get('mos_required')}）依据 {x.get('report_period') or x.get('basis_report')}")
        print('\n> 口径：东财业绩报表（累计）；单季=本期−同年上期；TTM EPS=本期+上年年报−上年同期；价格不复权。')


if __name__ == '__main__':
    main()
