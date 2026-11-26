#!/usr/bin/env python3
"""把 data_stock_daily 个股成交量统一为「股」。

背景（2026-11-26 排查）
----------------------
日K两路数据源单位不同：pytdx `vol` = 股；AKShare `成交量` = 手，且此前原样落库。
pytdx 失败回退 AKShare 的股票、以及日线查看器「补充日K数据」按钮写入的行都是「手」，
导致同一张表、同一天里两种单位并存（约 92 万行为手），量能/量比/换手类计算全部失真。

判定（仅个股，BK 板块是指数点位、各板块单位自洽，不动）
    r = money / (volume * close)        ≈100 → 手；≈1 → 股（均价/收盘价偏差 < 涨跌停幅度，区间不会交叠）
    money 正常：    50 ≤ r ≤ 200        → 手，volume ×100
    money 被截断：  money == 2147483647（2021-01~2024-03 旧 INT 列遗留，真实成交额更大，r 只会偏小）
                    手行观测 r ≥ 2.1（除非单日成交额 >1070 亿），股行观测 r ≤ 1
                    → 1.5 < r ≤ 200 判为手
    其余无法判定的行原样保留并列出。

安全
    默认 dry-run，只统计；--apply 才写库。写库前把待改行 (stock_code, date, volume) 备份到
    data_stock_daily_volfix_bak_<YYYYMMDD>，可用 --restore <表名> 原样恢复。按年分批 UPDATE。

用法
    python scripts/Others/fix_daily_volume_units.py            # dry-run
    python scripts/Others/fix_daily_volume_units.py --apply
    python scripts/Others/fix_daily_volume_units.py --restore data_stock_daily_volfix_bak_20261126
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

INT32_MAX = 2147483647

# 待改行条件（个股 + 判为「手」）
COND = f"""
    stock_code NOT LIKE 'BK%%'
    AND volume > 0 AND close > 0 AND money > 0
    AND (
        (money <> {INT32_MAX} AND money / (volume * close) BETWEEN 50 AND 200)
     OR (money =  {INT32_MAX} AND money / (volume * close) > 1.5 AND money / (volume * close) <= 200)
    )
"""

# 无法判定的个股行（既不像手也不像股）
UNDECIDED = f"""
    stock_code NOT LIKE 'BK%%'
    AND volume > 0 AND close > 0 AND money > 0
    AND NOT (money <> {INT32_MAX} AND money / (volume * close) BETWEEN 50 AND 200)
    AND NOT (money <> {INT32_MAX} AND money / (volume * close) BETWEEN 0.5 AND 2)
    AND NOT (money =  {INT32_MAX} AND money / (volume * close) <= 200)
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='实际写库（默认只统计）')
    ap.add_argument('--restore', metavar='BACKUP_TABLE', help='从备份表恢复 volume')
    args = ap.parse_args()

    from sqlalchemy import text
    from App import create_app
    from App.exts import db

    app = create_app()
    with app.app_context():
        eng = db.engines['quanttradingsystem']

        if args.restore:
            with eng.begin() as c:
                n = c.execute(text(f"""
                    UPDATE data_stock_daily d JOIN `{args.restore}` b
                      ON d.stock_code = b.stock_code AND d.date = b.date
                    SET d.volume = b.volume""")).rowcount
            print(f'已从 {args.restore} 恢复 {n} 行')
            return

        with eng.connect() as c:
            by_year = c.execute(text(f"""
                SELECT YEAR(date) y, COUNT(*), COUNT(DISTINCT stock_code)
                FROM data_stock_daily WHERE {COND} GROUP BY y ORDER BY y""")).fetchall()
            total = sum(r[1] for r in by_year)
            print('待改为「股」（volume ×100）的行：')
            for y, n, s in by_year:
                print(f'  {y}: {n:>8} 行  {s:>5} 只')
            print(f'  合计 {total} 行')

            und = c.execute(text(f"""
                SELECT stock_code, date, close, volume, money, ROUND(money/(volume*close), 3)
                FROM data_stock_daily WHERE {UNDECIDED} ORDER BY stock_code, date""")).fetchall()
            print(f'\n无法判定、保持原样的个股行：{len(und)}')
            for r in und:
                print('  ', r)

        if not args.apply:
            print('\n(dry-run) 加 --apply 执行')
            return
        if total == 0:
            print('无需修改')
            return

        bak = f'data_stock_daily_volfix_bak_{date.today():%Y%m%d}'
        with eng.begin() as c:
            c.execute(text(f"DROP TABLE IF EXISTS `{bak}`"))
            c.execute(text(f"""
                CREATE TABLE `{bak}` (
                    stock_code VARCHAR(10) NOT NULL, date DATE NOT NULL, volume BIGINT,
                    PRIMARY KEY (stock_code, date))
                SELECT stock_code, date, volume FROM data_stock_daily WHERE {COND}"""))
            nb = c.execute(text(f"SELECT COUNT(*) FROM `{bak}`")).scalar()
        print(f'\n已备份 {nb} 行 → {bak}')
        if nb != total:
            print(f'备份行数 {nb} ≠ 待改行数 {total}，中止')
            return

        done = 0
        for y, n, _ in by_year:
            t = time.time()
            with eng.begin() as c:
                k = c.execute(text(f"""
                    UPDATE data_stock_daily SET volume = volume * 100
                    WHERE date BETWEEN :a AND :b AND {COND}"""),
                    {'a': f'{y}-01-01', 'b': f'{y}-12-31'}).rowcount
            done += k
            print(f'  {y}: 更新 {k} 行（预计 {n}）{time.time() - t:.1f}s')
        print(f'完成：共更新 {done} 行。恢复：--restore {bak}')

        with eng.connect() as c:
            left = c.execute(text(f"SELECT COUNT(*) FROM data_stock_daily WHERE {COND}")).scalar()
        print(f'复查：仍判为「手」的行 {left}')


if __name__ == '__main__':
    main()
