# -*- coding: utf-8 -*-
"""单只个股「补历史 1m」（个股页 📜 按钮）：用 TDX 历史分笔聚合 1m，回补最近 MAX_YEARS 年。

背景：2026-11 起 TDX K 线接口全空，但历史分笔(get_history_transaction_data)仍可取、可回溯多年；
分笔聚合 1m 与原 TDX 1m 口径一致（App/codes/downloads/DlTdxTick.py）。
「补充数据 / 1m 体检」只补本地第一天之后的缺口，这里补第一天之前的历史以及区间内的任意断档。

- 应有交易日：新浪日K（天然排除停牌、上市前）；取不到退回交易日历
- 已有：quarters parquet ∪ data/years/<Y>/1m 旧存档 ∪ tick_notrade.json 停牌日 → 不重取
- 从新往旧，每 CHUNK 天写一次 quarters（_replace_days 整天覆盖）→ 中断后再点只补剩下的
- 结束后重生成一次 15m（只读 quarters）、日 K 只插缺失日期；不动 years 旧存档、不动下载账本
- 全局同时只跑一只；与板块批量修复、该股体检修复互斥
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

MAX_YEARS = 3
CHUNK = 20
SEC_PER_DAY = 1.2          # 单连接取一天分笔约 1.2s（实测）

_state: dict = {}
_lock = threading.Lock()
_cancel = threading.Event()
_sina_cache: dict = {}      # code -> (ts, 新浪日K)，覆盖统计 / 启动时复用 10 分钟


def earliest_allowed() -> date:
    t = date.today()
    try:
        return t.replace(year=t.year - MAX_YEARS)
    except ValueError:                       # 2 月 29 日
        return t.replace(year=t.year - MAX_YEARS, day=28)


def _trade_days(code: str, start: date, end: date):
    """[start, end] 内该股应有交易日。优先新浪日K（停牌/上市前天然不在内），否则交易日历。"""
    try:
        from App.codes.downloads.DlSina import sina_daily
        hit = _sina_cache.get(code)
        if hit and time.time() - hit[0] < 600:
            sd = hit[1]
        else:
            sd = sina_daily(code, 1023)
            if not sd.empty:
                _sina_cache[code] = (time.time(), sd)
        if not sd.empty:
            ds = sorted({d.date() for d in sd['date']})
            # 新浪日K最多 1023 根（约 4 年），覆盖不到 start 时前面那段用日历补
            if ds[0] > start and len(ds) >= 1023:
                from App.services.stock_1m_health import _expected_days
                head, _ = _expected_days(start, ds[0] - timedelta(days=1))
                ds = head + ds
            listed = ds[0] if len(sd) < 1023 else None
            return [d for d in ds if start <= d <= end], 'sina', listed
    except Exception:
        logger.exception(f'[1m-backfill] {code} 新浪日K取交易日失败，改用交易日历')
    from App.services.stock_1m_health import _expected_days
    days, src = _expected_days(start, end)
    return days, src, None


def coverage(code: str, start: date | None = None, end: date | None = None) -> dict:
    """按月统计区间内覆盖情况：应有 / quarters / years 存档 / 停牌 / 缺。"""
    from App.routes.data.download_data_route import get_latest_trading_date
    from App.services.stock_1m_health import quarter_days, years_archive_days, notrade_days
    last_trading, _ = get_latest_trading_date()
    lo = earliest_allowed()
    start = max(start or lo, lo)
    end = min(end or last_trading, last_trading)
    if start > end:
        return {'start': start.isoformat(), 'end': end.isoformat(), 'error': '起始日晚于截止日'}
    days, src, listed = _trade_days(code, start, end)
    qd, yd, nt = quarter_days(code), years_archive_days(code), notrade_days(code)
    months: dict[str, dict] = {}
    missing = 0
    for d in days:
        m = months.setdefault(d.strftime('%Y-%m'), {'month': d.strftime('%Y-%m'), 'expected': 0,
                                                   'quarters': 0, 'years': 0, 'notrade': 0, 'missing': 0})
        m['expected'] += 1
        if d in qd:
            m['quarters'] += 1
        elif d in yd:
            m['years'] += 1
        elif d in nt:
            m['notrade'] += 1
        else:
            m['missing'] += 1
            missing += 1
    from App.services.minute_data_repair import TICK_POOL_SIZE
    return {
        'start': start.isoformat(), 'end': end.isoformat(), 'min_start': lo.isoformat(),
        'max_end': last_trading.isoformat(), 'days_source': src,
        'listed': listed.isoformat() if listed else None,
        'expected': len(days), 'missing': missing,
        'est_seconds': int(missing * SEC_PER_DAY / TICK_POOL_SIZE) + (5 if missing else 0),
        'months': list(months.values()),
    }


def _set(**kw):
    with _lock:
        _state.update(kw)


def _run(app, code: str, start: date, end: date):
    from scripts.Others.import_minute_zips import _regen_15m
    from App.codes.utils.Normal import ResampleData
    from App.codes.Signals.StatisticsMacd import SignalMethod
    from App.codes.downloads.DlTdxTick import TickPool
    from App.services import minute_data_repair as mdr
    from App.services.stock_1m_health import (
        _dirs, quarter_days, years_archive_days, notrade_days, tick_fetch_write)
    from App.exts import db

    dq, d15 = _dirs()
    root = dq.parent.parent
    log = []

    def step(msg):
        log.append(f'{time.strftime("%H:%M:%S")} {msg}')
        logger.info(f'[1m-backfill] {code} {msg}')
        _set(log=list(log), phase=msg)

    pool = None
    written = 0
    try:
        with app.app_context():
            step(f'计算 {start} ~ {end} 应有交易日…')
            days, src, listed = _trade_days(code, start, end)
            have = quarter_days(code, dq) | years_archive_days(code) | notrade_days(code)
            todo = sorted((d for d in days if d not in have), reverse=True)   # 新 → 旧
            step(f'应有 {len(days)} 个交易日（{"新浪日K" if src == "sina" else "交易日历"}'
                 f'{"，上市 " + listed.isoformat() if listed else ""}），待补 {len(todo)} 天')
            _set(total=len(todo), done=0)
            if not todo:
                step('区间内没有缺的日子')
            else:
                from App.routes.data.download_data_route import get_latest_trading_date
                last_trading = get_latest_trading_date()[0]      # 分笔连接的探针日
                step('连接 TDX 分笔服务器…')
                pool = TickPool(last_trading, size=mdr.TICK_POOL_SIZE)
                if not pool.ok:
                    raise RuntimeError('没有可用的 TDX 分笔服务器')
                step(f'已连接 {pool.size} 条，开始从新往旧补')
                done = notrade = 0
                failed = []
                for i in range(0, len(todo), CHUNK):
                    if _cancel.is_set():
                        step('已取消（已补的数据保留，再点一次会接着补）')
                        break
                    chunk = todo[i:i + CHUNK]
                    r = tick_fetch_write(pool, code, chunk, dq, root)
                    written += r['written']
                    notrade += len(r['notrade'])
                    failed += r['failed']
                    done += len(chunk)
                    _set(done=done)
                    step(f'{chunk[0]} ~ {chunk[-1]}：补入 {r["written"]} 天'
                         + (f'，停牌 {len(r["notrade"])} 天' if r['notrade'] else '')
                         + (f'，失败 {len(r["failed"])} 天' if r['failed'] else '')
                         + f'（进度 {done}/{len(todo)}）')
                    if not pool.ok:
                        step('分笔连接全部断开，停止（已补的数据保留）')
                        break
                step(f'分笔共补入 {written} 天，停牌 {notrade} 天'
                     + (f'，失败 {len(failed)} 天（再点一次重试）' if failed else ''))

            if written:
                step('重生成 15m…')
                _regen_15m(code, dq, d15, False, ResampleData, SignalMethod)
                try:
                    eng = db.engines['quanttradingsystem']
                    nd = mdr._upsert_daily(eng, code, mdr._resample_daily(code, dq))
                    if nd:
                        step(f'日 K 补入 {nd} 天')
                except Exception:
                    logger.exception(f'[1m-backfill] {code} 补日K失败')
                    step('补日 K 失败（看后端日志），15m 已更新')
            _set(result=coverage(code, start, end), changed=written > 0)
            step('完成' if not _cancel.is_set() else '已取消')
    except Exception as e:
        logger.exception(f'[1m-backfill] {code} 异常')
        _set(error=str(e), changed=written > 0)
        step(f'异常：{e}')
    finally:
        if pool is not None:
            pool.close()
        _set(running=False)


def start(app, code: str, start_d: date, end_d: date):
    from App.services.minute_data_repair import get_status as board_status
    from App.services.stock_1m_health import get_status as health_status
    lo = earliest_allowed()
    if start_d < lo:
        start_d = lo
    if start_d > end_d:
        return False, '起始日晚于截止日'
    if board_status().get('running'):
        return False, '板块批量修复正在运行，等它结束再补（两者会写同一批文件）'
    if health_status(code).get('running'):
        return False, '该股「补充数据 / 体检修复」正在运行，等它结束再补'
    with _lock:
        if _state.get('running'):
            return False, f'{_state.get("code")} 正在补历史 1m，同时只跑一只'
        _state.clear()
        _state.update({'running': True, 'code': code, 'start': start_d.isoformat(), 'end': end_d.isoformat(),
                       'started': time.strftime('%H:%M:%S'), 'phase': '准备中', 'log': [],
                       'total': 0, 'done': 0, 'error': None, 'result': None, 'changed': False})
    _cancel.clear()
    threading.Thread(target=_run, args=(app, code, start_d, end_d), daemon=True).start()
    return True, '已开始'


def cancel(code: str):
    with _lock:
        if not (_state.get('running') and _state.get('code') == code):
            return False, '该股没有在补历史 1m'
    _cancel.set()
    return True, '正在取消（当前这批 20 天取完就停）'


def get_status(code: str) -> dict:
    with _lock:
        if _state.get('code') == code:
            return dict(_state)
        if _state.get('running'):
            return {'running': False, 'busy_other': _state.get('code')}
        return {'running': False}
