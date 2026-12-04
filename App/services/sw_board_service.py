# -*- coding: utf-8 -*-
"""申万行业（一级 31 / 二级 124（另 7 个已停更不导入））→ 板块主表 eval_board + 日 K。

- 板块代码：'SW' + 申万指数代码（SW801010），避免与 A 股 6 位代码（北交所 8 开头）撞号
- 主表字段：classification='行业板块'、source='sw'、sw_level=1/2、parent_code=二级所属一级
- 日 K：akshare.index_hist_sw（申万官方指数），写 data_stock_daily(stock_code='SW801010')
  官方单位 成交量=亿股、成交额=亿元 → 统一换成 股 / 元
- 新导入默认 enabled=False：申万指数只有日 K、没有 1m/15m，还没接入 v1-mtf 趋势打分，
  先不进入趋势计算 / 预览，避免整批评分出错。需要时在页面上单独启用。

akshare 的申万接口是纯 requests（不走 V8），可在后台线程调用。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

import pandas as pd
from sqlalchemy import text

from App.exts import db

logger = logging.getLogger(__name__)

# 申万仍在清单里、但官方指数 2024-06-17 起停更的二级行业：同步时跳过（2026-11-30 用户要求删除）
DISCONTINUED = {'SW801011', 'SW801019', 'SW801117', 'SW801207', 'SW801216', 'SW801961', 'SW801983'}

_lock = threading.Lock()
_state = {'running': False, 'stage': '', 'done': 0, 'total': 0, 'created': 0, 'updated': 0,
          'daily_rows': 0, 'failed': [], 'message': '', 'started_at': None, 'finished_at': None}


def sw_code(raw: str) -> str:
    """'801010.SI' / '801010' → 'SW801010'。"""
    return 'SW' + str(raw).split('.')[0].strip()


def get_status() -> dict:
    with _lock:
        return dict(_state, failed=list(_state['failed']))


def _set(**kw):
    with _lock:
        _state.update(kw)


def fetch_sw_list() -> list[dict]:
    """拉申万一级 + 二级清单。返回 [{board_code, board_name, sw_level, parent_code, member_count}]。"""
    import akshare as ak
    l1 = ak.sw_index_first_info()
    l2 = ak.sw_index_second_info()
    name2code = {str(r['行业名称']).strip(): sw_code(r['行业代码']) for _, r in l1.iterrows()}
    out = []
    for _, r in l1.iterrows():
        out.append({'board_code': sw_code(r['行业代码']), 'board_name': str(r['行业名称']).strip(),
                    'sw_level': 1, 'parent_code': None,
                    'member_count': int(r['成份个数']) if pd.notna(r['成份个数']) else None})
    for _, r in l2.iterrows():
        parent = name2code.get(str(r['上级行业']).strip())
        if parent is None:
            logger.warning(f"[申万] 二级 {r['行业名称']} 的上级「{r['上级行业']}」不在一级清单里")
        if sw_code(r['行业代码']) in DISCONTINUED:
            continue
        out.append({'board_code': sw_code(r['行业代码']), 'board_name': str(r['行业名称']).strip(),
                    'sw_level': 2, 'parent_code': parent,
                    'member_count': int(r['成份个数']) if pd.notna(r['成份个数']) else None})
    return out


def upsert_sw_boards(items: list[dict]) -> tuple[int, int]:
    """写主表。已有的只更新名称/层级/上级/成分数，不动 enabled/notes 等手工设置。"""
    from App.models.evaluation.Board import Board
    existing = {b.board_code: b for b in
                Board.query.filter(Board.board_code.in_([i['board_code'] for i in items])).all()}
    created = updated = 0
    now = datetime.utcnow()
    for it in items:
        b = existing.get(it['board_code'])
        if b is None:
            db.session.add(Board(board_code=it['board_code'], board_name=it['board_name'],
                                 classification='行业板块', source='sw', enabled=False,
                                 sw_level=it['sw_level'], parent_code=it['parent_code'],
                                 member_count=it['member_count'],
                                 notes='申万一级行业' if it['sw_level'] == 1 else '申万二级行业'))
            created += 1
        else:
            b.board_name = it['board_name']
            b.source = 'sw'
            b.sw_level = it['sw_level']
            b.parent_code = it['parent_code']
            b.member_count = it['member_count']
            b.updated_at = now
            updated += 1
    db.session.commit()
    return created, updated


def _latest_daily_map(conn, codes) -> dict:
    rows = conn.execute(text(
        "SELECT stock_code, MAX(date) FROM data_stock_daily WHERE stock_code IN :c GROUP BY stock_code"),
        {'c': tuple(codes)}).fetchall()
    return {r[0]: r[1] for r in rows}


def sync_sw_daily(board_code: str, since=None) -> int:
    """单个申万指数日 K 增量写入（只写 > since 的日子）。返回写入行数。"""
    import akshare as ak
    df = ak.index_hist_sw(symbol=board_code[2:], period='day')
    if df is None or df.empty:
        return 0
    df = df.rename(columns={'日期': 'date', '开盘': 'open', '收盘': 'close', '最高': 'high',
                            '最低': 'low', '成交量': 'volume', '成交额': 'money'})
    df['date'] = pd.to_datetime(df['date']).dt.date
    if since is not None:
        df = df[df['date'] > since]
    df = df.dropna(subset=['open', 'close', 'high', 'low'])
    if df.empty:
        return 0
    rows = [{'c': board_code, 'd': r.date, 'o': float(r.open), 'cl': float(r.close),
             'h': float(r.high), 'l': float(r.low),
             'v': int(round(float(r.volume or 0) * 1e8)),       # 亿股 → 股
             'm': int(round(float(r.money or 0) * 1e8))}         # 亿元 → 元
            for r in df.itertuples()]
    eng = db.engines['quanttradingsystem']
    with eng.begin() as conn:
        for i in range(0, len(rows), 1000):
            conn.execute(text(
                "INSERT INTO data_stock_daily (stock_code, date, open, close, high, low, volume, money) "
                "VALUES (:c, :d, :o, :cl, :h, :l, :v, :m) "
                "ON DUPLICATE KEY UPDATE open=VALUES(open), close=VALUES(close), high=VALUES(high), "
                "low=VALUES(low), volume=VALUES(volume), money=VALUES(money)"), rows[i:i + 1000])
    return len(rows)


def _run(app, with_daily: bool):
    from App.models.evaluation.Board import Board
    try:
        with app.app_context():
            Board.ensure_table()
            _set(stage='拉取申万一级/二级清单')
            items = fetch_sw_list()
            created, updated = upsert_sw_boards(items)
            _set(created=created, updated=updated, total=len(items) if with_daily else 0)
            logger.info(f'[申万] 清单入表 {len(items)} 个（新建 {created} / 更新 {updated}）')
            if not with_daily:
                _set(message=f'清单同步完成：{len(items)} 个（新建 {created} / 更新 {updated}）')
                return
            codes = [i['board_code'] for i in items]
            eng = db.engines['quanttradingsystem']
            with eng.connect() as conn:
                latest = _latest_daily_map(conn, codes)
            _set(stage='下载日K')
            total_rows, failed, have = 0, [], set()
            for n, code in enumerate(codes, 1):
                try:
                    total_rows += sync_sw_daily(code, latest.get(code))
                    have.add(code)
                except Exception as e:
                    logger.warning(f'[申万] {code} 日K 失败: {e}')
                    failed.append(code)
                    if latest.get(code):
                        have.add(code)
                _set(done=n, daily_rows=total_rows, failed=failed)
                time.sleep(0.2)
            if have:
                Board.query.filter(Board.board_code.in_(list(have))).update(
                    {'has_daily_data': True}, synchronize_session=False)
                db.session.commit()
            _set(message=f'完成：{len(items)} 个申万行业（新建 {created}），日K 写入 {total_rows} 行'
                         + (f'，失败 {len(failed)} 个' if failed else ''))
            logger.info(f'[申万] {_state["message"]}')
    except Exception as e:
        logger.exception('[申万] 同步失败')
        try:
            db.session.rollback()
        except Exception:
            pass
        _set(message=f'同步失败：{e}')
    finally:
        _set(running=False, stage='', finished_at=datetime.now().strftime('%H:%M:%S'))


def start_sync(app, with_daily: bool = True) -> tuple[bool, str]:
    with _lock:
        if _state['running']:
            return False, '申万同步正在进行中'
        _state.update(running=True, stage='启动', done=0, total=0, created=0, updated=0,
                      daily_rows=0, failed=[], message='',
                      started_at=datetime.now().strftime('%H:%M:%S'), finished_at=None)
    threading.Thread(target=_run, args=(app, with_daily), daemon=True, name='sw-sync').start()
    return True, '已开始同步申万行业'
