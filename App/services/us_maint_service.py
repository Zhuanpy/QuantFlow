# -*- coding: utf-8 -*-
"""美股数据维护（对应 A 股「盘后数据下载」页）：状态总表 + 一键更新 / 修复 / 重建 15m。

设计：
  * 状态全部从本地文件现扫（1m 季度 parquet、15m parquet），不建账本 —— 只有 us_data_run 存
    「上次跑的结果 / 失败原因」这种文件里看不出来的东西。
  * 美股交易日历缓存在 data/us/calendar.json：富途 request_trading_days 不耗额度，但要 FutuOpenD；
    缓存后 OpenD 没开也能算「落后几天 / 缺哪天」。
  * 「最新完整交易日」按美东时间算：今天是交易日且已过收盘（全天 16:00 / 半日 13:00）+5 分钟才算今天。
  * 跑任务复用 us_data_futu 的下载状态机（_state/_lock/_stop），保证同一时间只有一个富途下载任务，
    进度/日志/停止接口也就是现成的 /api/us_data/status、/api/us_data/stop。

模式：
  update      更新到最新：无数据 → 拉满 8 年；有数据 → 从本地最后一天拉到今天（最后一天重拉，补盘中半截）
  repair      修复缺口：从最早的缺失/根数不足交易日拉到今天（额度按只计，区间长短不影响）
  rebuild15m  只用本地 1m 重建 15m，不连富途
每只拉完都自动重建 15m。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

ET = 'America/New_York'
CAL_MAX_AGE_H = 12
MODES = ('update', 'repair', 'rebuild15m')
MODE_LABEL = {'update': '更新到最新', 'repair': '修复缺口', 'rebuild15m': '重建 15m'}


# ---------------------------------------------------------------- 美东时间 / 日历

def now_et() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(ET)).replace(tzinfo=None)


def _cal_path() -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / 'us' / 'calendar.json'


def load_calendar() -> dict:
    """{'fetched_at': str|None, 'days': {date: 'WHOLE'|'MORNING'}}"""
    p = _cal_path()
    if not p.exists():
        return {'fetched_at': None, 'days': {}}
    try:
        raw = json.loads(p.read_text(encoding='utf-8'))
        return {'fetched_at': raw.get('fetched_at'),
                'days': {date.fromisoformat(k): v for k, v in (raw.get('days') or {}).items()}}
    except Exception:
        logger.exception('[us_maint] 日历缓存损坏，忽略')
        return {'fetched_at': None, 'days': {}}


def refresh_calendar(ctx, since: date = None) -> dict:
    """从富途拉美股交易日（按年分段，不耗额度）并写缓存。"""
    from App.services.us_data_futu import _trading_days, MAX_YEARS
    old = load_calendar()['days']
    end = now_et().date()
    start = since or (min(old) if old else end - timedelta(days=int(365.25 * MAX_YEARS) + 7))
    days = dict(old)
    cur = start
    while cur <= end:
        seg_end = min(end, cur + timedelta(days=364))
        days.update(_trading_days(ctx, cur, seg_end))
        cur = seg_end + timedelta(days=1)
    p = _cal_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {'fetched_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
               'days': {d.isoformat(): t for d, t in sorted(days.items())}}
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return {'fetched_at': payload['fetched_at'], 'days': days}


def _cal_stale(cal: dict) -> bool:
    if not cal['days'] or not cal['fetched_at']:
        return True
    try:
        age = datetime.now() - datetime.strptime(cal['fetched_at'], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return True
    return age > timedelta(hours=CAL_MAX_AGE_H)


def opend_up() -> bool:
    import socket
    from App.services.us_data_futu import OPEND_HOST, OPEND_PORT
    try:
        with socket.create_connection((OPEND_HOST, OPEND_PORT), timeout=1.0):
            return True
    except OSError:
        return False


def ensure_calendar() -> dict:
    """缓存过期且 OpenD 在线 → 刷新；否则用缓存（可能为空）。"""
    cal = load_calendar()
    if _cal_stale(cal) and opend_up():
        try:
            from App.services.us_data_futu import _Quote
            with _Quote() as ctx:
                cal = refresh_calendar(ctx, since=(max(cal['days']) - timedelta(days=10)) if cal['days'] else None)
        except Exception as e:
            logger.warning(f'[us_maint] 刷新日历失败，沿用缓存: {e}')
    return cal


def latest_complete_day(days: dict):
    """最新「已收盘」的美股交易日（美东）。日历为空时按工作日估。"""
    n = now_et()
    today = n.date()
    if days:
        t = days.get(today)
        close = '13:05' if t == 'MORNING' else '16:05'
        if t and n.strftime('%H:%M') >= close:
            return today
        prev = [d for d in days if d < today]
        return max(prev) if prev else None
    d = today if n.strftime('%H:%M') >= '16:05' else today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


# ---------------------------------------------------------------- 状态

def _expected(t: str) -> int:
    from App.services.us_data_futu import expected_bars
    return expected_bars(t)


def stock_status(stock: dict, days: dict, latest) -> dict:
    """单只状态。stock = UsStock.to_dict()。"""
    from App.services.us_data_futu import _read_local
    from App.services.us_15m_service import info_15m
    sym = stock['symbol']
    st = {'symbol': sym, 'futu_code': stock['futu_code'], 'name': stock.get('name'),
          'kind': stock.get('kind'), 'kind_label': stock.get('kind_label'),
          'm1': None, 'behind': None, 'missing': [], 'short': [], 'm15': None, 'state': 'nodata'}
    local = _read_local(sym)
    if len(local):
        d = local['date']
        per_day = d.dt.normalize().value_counts()
        have = {k.date(): int(v) for k, v in per_day.items()}
        first, last = min(have), max(have)
        st['m1'] = {'start': first.isoformat(), 'end': last.isoformat(),
                    'end_time': d.max().strftime('%H:%M'), 'days': len(have), 'bars': int(len(d))}
        if days:
            for day, t in sorted(days.items()):
                if day < first or day > last:
                    continue
                got, exp = have.get(day, 0), _expected(t)
                if got == 0:
                    st['missing'].append(day.isoformat())
                elif got < exp:
                    st['short'].append({'date': day.isoformat(), 'got': got, 'expect': exp})
            st['behind'] = (sum(1 for day in days if last < day <= latest) if latest else None)
        elif latest:
            st['behind'] = max(0, len(pd.bdate_range(last + timedelta(days=1), latest)))
    m15 = info_15m(sym)
    st['m15'] = m15
    if st['m1']:
        m15_stale = (m15 is None) or (m15['end'][:10] < st['m1']['end'])
        st['m15_stale'] = m15_stale
        if st['behind']:
            st['state'] = 'behind'
        elif st['missing']:
            st['state'] = 'gap'
        elif m15_stale:
            st['state'] = 'm15'
        else:
            st['state'] = 'ok'
    return st


def maint_status() -> dict:
    from App.services.us_stock_service import list_stocks
    from App.models.data.UsStock import UsDataRun
    # 先建表再开任何查询：MySQL 在已开启的事务快照里读刚建的表会报 1412 Table definition has changed
    UsDataRun.ensure_table()
    cal = ensure_calendar()
    days = cal['days']
    latest = latest_complete_day(days)
    stocks = [s for s in list_stocks(with_local=False) if s['is_active']]
    runs = {r.symbol: r.to_dict() for r in UsDataRun.query.all()}
    rows = []
    for s in stocks:
        try:
            r = stock_status(s, days, latest)
        except Exception as e:
            logger.exception(f'[us_maint] {s["symbol"]} 状态计算失败')
            r = {'symbol': s['symbol'], 'futu_code': s['futu_code'], 'name': s.get('name'),
                 'kind': s.get('kind'), 'kind_label': s.get('kind_label'),
                 'state': 'error', 'error': str(e), 'missing': [], 'short': []}
        r['last_run'] = runs.get(s['symbol'])
        rows.append(r)
    summ = {k: sum(1 for r in rows if r['state'] == k) for k in ('ok', 'behind', 'gap', 'm15', 'nodata', 'error')}
    summ['total'] = len(rows)
    summ['failed_last'] = sum(1 for r in rows if (r.get('last_run') or {}).get('result') == 'fail')
    n = now_et()
    return {
        'now_et': n.strftime('%Y-%m-%d %H:%M'),
        'latest_day': latest.isoformat() if latest else None,
        'calendar': {'cached_days': len(days), 'fetched_at': cal['fetched_at'],
                     'source': 'futu' if days else 'weekday-estimate'},
        'opend_up': opend_up(),
        'summary': summ,
        'stocks': rows,
    }


# ---------------------------------------------------------------- 任务

def _record(symbol, mode, result, message, added=None):
    from App.exts import db
    from App.models.data.UsStock import UsDataRun
    r = db.session.get(UsDataRun, symbol) or UsDataRun(symbol=symbol)
    r.run_at, r.mode, r.result, r.message, r.added = datetime.now(), mode, result, (message or '')[:500], added
    db.session.merge(r)
    db.session.commit()


def default_targets(mode: str, status: dict) -> list:
    """不指定股票时，各模式默认处理哪些。"""
    rows = status['stocks']
    if mode == 'update':
        return [r['symbol'] for r in rows if r['state'] in ('nodata', 'behind', 'm15')]
    if mode == 'repair':
        return [r['symbol'] for r in rows if r.get('missing') or r.get('short')]
    return [r['symbol'] for r in rows if r.get('m1')]


def _plan_start(mode, st) -> date:
    from App.services.us_data_futu import MAX_YEARS
    full = now_et().date() - timedelta(days=int(365.25 * MAX_YEARS))
    if not st.get('m1'):
        return full
    if mode == 'repair':
        cand = list(st.get('missing') or []) + [x['date'] for x in (st.get('short') or [])]
        if cand:
            return date.fromisoformat(min(cand))
    return date.fromisoformat(st['m1']['end'])


def _run(app, mode, symbols, plans):
    from App.services import us_data_futu as F
    from App.services.us_15m_service import build_15m
    S, L = F._state, F._lock
    with app.app_context():
        try:
            ctx_cm = F._Quote() if mode != 'rebuild15m' else None
            ctx = ctx_cm.__enter__() if ctx_cm else None
            try:
                if ctx is not None:
                    try:
                        refresh_calendar(ctx, since=now_et().date() - timedelta(days=30))
                    except Exception as e:
                        F._push_log(f'日历刷新失败（不影响下载）：{e}')
                end = now_et().date()
                for sym in symbols:
                    if F._stop.is_set():
                        with L:
                            S['stopped'] = True
                        F._push_log('已按请求停止')
                        break
                    plan = plans[sym]
                    with L:
                        S['cur'], S['cur_pages'], S['cur_bars'] = sym, 0, 0
                    added = None
                    try:
                        if mode != 'rebuild15m':
                            F._push_log(f'{sym} {MODE_LABEL[mode]}：{plan["start"]} ~ 今天')
                            raw, pages = F._fetch_all(ctx, plan['futu_code'], plan['start'], end)
                            if F._stop.is_set() and raw.empty:
                                raise RuntimeError('已停止')
                            if raw.empty:
                                raise RuntimeError('富途未返回数据（代码不对 / 无该标的 1m 权限 / 区间内无交易）')
                            clean = F._to_schema(raw)
                            added = F._write(clean, sym)
                            with L:
                                S['added'] += added
                            F._push_log(f'{sym} 1m：{pages} 页 / {len(clean)} 根，新增 {added}')
                        info = build_15m(sym)
                        trend = {'up': '↑涨', 'down': '↓跌'}.get(info['last_trend'], '—')
                        msg = (f'15m {info["bars"]} 根（{info["start"]} ~ {info["end"]}），'
                               f'当前 {trend} 自 {info["last_trend_start"] or "—"}')
                        F._push_log(f'{sym} {msg}')
                        _record(sym, mode, 'ok', (f'1m 新增 {added}；' if added is not None else '') + msg, added)
                        with L:
                            S['ok'] += 1
                    except Exception as e:
                        logger.exception(f'[us_maint] {sym} 失败')
                        F._push_log(f'{sym} 失败：{e}')
                        try:
                            _record(sym, mode, 'fail', str(e), added)
                        except Exception:
                            from App.exts import db
                            db.session.rollback()
                        with L:
                            S['fail'] += 1
                            S['failed'].append(sym)
                    finally:
                        with L:
                            S['done'] += 1
            finally:
                if ctx_cm:
                    ctx_cm.__exit__(None, None, None)
        except Exception as e:
            logger.exception('[us_maint] 任务异常')
            with L:
                S['error'] = str(e)
            F._push_log(f'任务异常：{e}')
        finally:
            with L:
                S['running'] = False
                S['cur'] = None


_EMPTY_MSG = {'update': '没有需要更新的股票（都已是最新）',
              'repair': '没有需要修复的缺口',
              'rebuild15m': '没有可重建的股票（本地无 1m）'}


def _resolve(mode, symbols, status):
    by_sym = {r['symbol']: r for r in status['stocks']}
    targets = [s for s in (symbols or default_targets(mode, status)) if s in by_sym]
    if mode == 'rebuild15m':
        targets = [s for s in targets if by_sym[s].get('m1')]
    plans = {s: {'futu_code': by_sym[s]['futu_code'], 'start': _plan_start(mode, by_sym[s])} for s in targets}
    return targets, plans


def plan_job(mode: str, symbols: list = None) -> dict:
    """启动前预览：要处理哪些、各自从哪天拉、哪些会占用新的历史K线额度（最近 7 天内没拉过的）。"""
    if mode not in MODES:
        raise ValueError(f'未知模式 {mode}')
    status = maint_status()
    targets, plans = _resolve(mode, symbols, status)
    out = {'mode': mode, 'mode_label': MODE_LABEL[mode], 'targets': [
        {'symbol': s, 'futu_code': plans[s]['futu_code'], 'start': plans[s]['start'].isoformat()} for s in targets],
        'quota': None, 'new_quota': None, 'opend_up': status['opend_up']}
    if mode != 'rebuild15m' and targets and status['opend_up']:
        try:
            from App.services.us_data_futu import get_quota
            q = get_quota()
            used = {d['code'] for d in q['detail']}
            out['quota'] = {k: q[k] for k in ('used', 'remain', 'total')}
            out['new_quota'] = [t['symbol'] for t in out['targets'] if t['futu_code'] not in used]
        except Exception as e:
            out['quota_error'] = str(e)
    if not targets:
        out['message'] = _EMPTY_MSG[mode]
    return out


def start_job(app, mode: str, symbols: list = None) -> tuple:
    """启动后台维护任务。symbols 为空 → 按模式取默认目标。返回 (ok, message, symbols)。"""
    from App.services import us_data_futu as F
    if mode not in MODES:
        return False, f'未知模式 {mode}', []
    if mode != 'rebuild15m' and not opend_up():
        return False, 'FutuOpenD 未运行（127.0.0.1:11111 连不上），请先启动并登录牛牛号', []
    status = maint_status()
    targets, plans = _resolve(mode, symbols, status)
    if not targets:
        return False, _EMPTY_MSG[mode], []
    with F._lock:
        if F._state['running']:
            return False, '已有美股下载/维护任务在进行中', []
        F._state.update({
            'running': True, 'total': len(targets), 'done': 0, 'ok': 0, 'fail': 0,
            'cur': None, 'cur_pages': 0, 'cur_bars': 0, 'added': 0,
            'failed': [], 'error': None, 'stopped': False, 'mode': mode,
            'started': time.strftime('%H:%M:%S'), 'log': [],
        })
    F._stop.clear()
    threading.Thread(target=_run, args=(app, mode, targets, plans), daemon=True).start()
    return True, f'已开始{MODE_LABEL[mode]}：{len(targets)} 只', targets
