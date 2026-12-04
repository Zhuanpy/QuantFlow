# -*- coding: utf-8 -*-
"""美股「大佬持仓」跟踪：抓 Dataroma → 入库 → 季度对比分析。

数据节奏
--------
大佬持仓来自 13F，**每季度披露一次**，截止日 = 季末 + 45 天（约 2/14、5/15、8/14、11/14）。
所以月度抓取毫无意义；后台线程按下面的规则自己判断要不要抓：

  * 库里没有「应已完整」的最新季度（截止日 + 3 天已过）→ 立即抓
  * 处在申报窗口（季末 ~ 截止日 + 3 天）内，距上次抓取 ≥ 7 天 → 再抓一次（有人提前交）
  * 其余时间不动

跟踪名单 = 环境变量 SUPERINV_WATCH（默认 PDD）∪ 库里已有的股票（页面上「添加」过的）。
新季度数据入库时走 notifier 推送一条摘要。

另有「以大佬为主体」的全量数据（83 位大佬的完整持仓 + 历年增减持），见 superinvestor_mgr_service；
它入库后 analyze() 改读本地聚合（source='managers'），任何股票都能分析，不必逐只抓。

分析口径（为什么不只数人头）
--------------------------
「几人增持 / 几人减持」容易被小仓位噪音误导。这里额外给：
  * 加权情绪分 = Σ(±该笔交易占其组合的百分点)。重仓者的大动作权重自然更高。
  * 新建仓 / 清仓单列（强信号）。
  * 持有人数趋势：已存快照优先，缺失的季度按 Buy(+1)/Sell(-1) 从最新值倒推（近似）。
"""
from __future__ import annotations

import html
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta

logger = logging.getLogger(__name__)

DEFAULT_WATCH = ['PDD']
CHECK_INTERVAL_SEC = 6 * 3600
REFETCH_IN_WINDOW_DAYS = 7
STOCK_URL = 'https://www.dataroma.com/m/stock.php?sym={sym}'
ACTIVITY_URL = 'https://www.dataroma.com/m/activity.php?sym={sym}&typ=a'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/124.0 Safari/537.36')

SIGN = {'Buy': 1, 'Add': 1, 'Reduce': -1, 'Sell': -1}


# ================================================================ 季度日历

def _q_end(y: int, q: int) -> date:
    return {1: date(y, 3, 31), 2: date(y, 6, 30), 3: date(y, 9, 30), 4: date(y, 12, 31)}[q]


def _prev_q(y: int, q: int):
    return (y - 1, 4) if q == 1 else (y, q - 1)


def _last_ended_quarter(today: date):
    y, q = today.year, (today.month - 1) // 3 + 1
    return _prev_q(y, q)


def expected_quarter(today: date | None = None) -> str:
    """截止日 + 3 天已过、数据应已完整的最新季度，如 '2026Q3'。"""
    today = today or date.today()
    y, q = _last_ended_quarter(today)
    if today <= _q_end(y, q) + timedelta(days=48):
        y, q = _prev_q(y, q)
    return f'{y}Q{q}'


def filing_window(today: date | None = None):
    """当前是否在申报窗口，返回 (bool, 窗口对应季度, 截止日)。"""
    today = today or date.today()
    y, q = _last_ended_quarter(today)
    deadline = _q_end(y, q) + timedelta(days=45)
    return today <= deadline + timedelta(days=3), f'{y}Q{q}', deadline


# ================================================================ 抓取与解析

def _fetch(url: str) -> str:
    import requests
    r = requests.get(url, headers={'User-Agent': UA}, timeout=30)
    r.raise_for_status()
    return r.text


def _cells(row: str) -> list:
    out = []
    for c in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S):
        t = html.unescape(re.sub(r'<[^>]+>', ' ', c)).replace('\xa0', ' ')
        t = re.sub(r'\s+', ' ', t).strip()
        if t and t != '≡':
            out.append(t)
    return out


def _num(s: str) -> float:
    try:
        return float(s.replace(',', '').replace('$', '').replace('%', '').strip())
    except (ValueError, AttributeError):
        return 0.0


def parse_stock_page(page: str) -> dict:
    holds = []
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', page, re.S):
        c = _cells(tr)
        if len(c) >= 5 and re.fullmatch(r'[\d.]+', c[1]):
            holds.append({'manager': c[0], 'pct_portfolio': _num(c[1]), 'recent': c[2][:40],
                          'shares': int(_num(c[3])), 'value': int(_num(c[4]))})
    text = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', page)))
    hp = re.search(r'Hold Price\s*\*?\s*:\s*\$([\d.,]+)', text)
    name = re.search(r'id="st_name"[^>]*>([^<]*?)\s*\([A-Z.]{1,10}\)\s*<', page)
    return {'holdings': holds, 'hold_price': _num(hp.group(1)) if hp else None,
            'name': html.unescape(name.group(1)).strip()[:100] if name else None}


def parse_activity_page(page: str) -> dict:
    """返回 {'2026Q3': [ {manager, action, change_pct, share_change, port_change} ], ...}（新→旧）"""
    hist, cur = {}, None
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', page, re.S):
        c = _cells(tr)
        q = re.fullmatch(r'Q([1-4])\s*(\d{4})', ' '.join(c)) if len(c) <= 2 else None
        if q:
            cur = f'{q.group(2)}Q{q.group(1)}'
            hist.setdefault(cur, [])
            continue
        if cur and len(c) >= 4:
            act = c[1].split()[0]
            if act not in SIGN:
                continue
            p = re.search(r'([\d.]+)%', c[1])
            hist[cur].append({'manager': c[0], 'action': act,
                              'change_pct': float(p.group(1)) if p and act != 'Buy' else None,
                              'share_change': int(_num(c[2])), 'port_change': _num(c[3])})
    return hist


# ================================================================ 入库

def sync_symbol(symbol: str, push: bool = True) -> dict:
    """抓一只并 upsert。需在 app_context 内。返回 {symbol, quarter, new_quarter, ...}"""
    from App.exts import db
    from App.models.data.SuperInvestor import UsSiStock, UsSiHolding, UsSiActivity

    for m in (UsSiStock, UsSiHolding, UsSiActivity):
        m.ensure_table()
    symbol = symbol.strip().upper()
    sp = parse_stock_page(_fetch(STOCK_URL.format(sym=symbol)))
    hist = parse_activity_page(_fetch(ACTIVITY_URL.format(sym=symbol)))
    if not hist and not sp['holdings']:
        raise RuntimeError(f'Dataroma 上没有 {symbol} 的大佬持仓数据（代码不对，或没有被跟踪的大佬持有）')

    latest = next(iter(hist), None) or expected_quarter()
    had_before = UsSiStock.query.filter_by(symbol=symbol).first() is not None
    is_new_q = UsSiStock.query.filter_by(symbol=symbol, quarter=latest).first() is None

    st = UsSiStock.query.filter_by(symbol=symbol, quarter=latest).first() or UsSiStock(symbol=symbol, quarter=latest)
    st.name, st.holder_count, st.hold_price = sp['name'], len(sp['holdings']), sp['hold_price']
    st.fetched_at = datetime.now()
    db.session.add(st)

    UsSiHolding.query.filter_by(symbol=symbol, quarter=latest).delete()
    for h in sp['holdings']:
        db.session.add(UsSiHolding(symbol=symbol, quarter=latest, **h))

    for q, acts in hist.items():
        existing = {a.manager: a for a in UsSiActivity.query.filter_by(symbol=symbol, quarter=q)}
        for a in acts:
            row = existing.get(a['manager']) or UsSiActivity(symbol=symbol, quarter=q, manager=a['manager'])
            row.action, row.change_pct = a['action'], a['change_pct']
            row.share_change, row.port_change = a['share_change'], a['port_change']
            db.session.add(row)
    db.session.commit()

    if push and had_before and is_new_q:
        _notify_new_quarter(symbol)
    return {'symbol': symbol, 'quarter': latest, 'holders': len(sp['holdings']),
            'quarters': len(hist), 'new_quarter': is_new_q}


def _notify_new_quarter(symbol: str):
    try:
        from App.services.notifier import push
        a = analyze(symbol)
        s = a['current']
        if not s:
            return
        lines = [f"{x['manager'].split(' - ')[0]}：{x['label']}"
                 + (f" {x['change_pct']:.1f}%" if x['change_pct'] else '') for x in s['actions']]
        push(f"[{symbol}] 大佬持仓 {s['quarter']}：{s['verdict']}",
             f"增持/新建 {s['ups']} 人，减持/清仓 {s['downs']} 人，加权情绪分 {s['score']:+.2f}pp\n"
             + '\n'.join(lines))
    except Exception:
        logger.exception(f'[superinv] {symbol} 推送失败')


# ================================================================ 分析

def _verdict(score: float, ups: int, downs: int) -> str:
    if score > 1 and ups > downs:
        return '偏看好'
    if score < -1 and downs > ups:
        return '偏看淡'
    return '分歧/中性'


def tracked_symbols() -> list:
    from App.exts import db
    from App.models.data.SuperInvestor import UsSiStock
    raw = os.environ.get('SUPERINV_WATCH')
    syms = [s.strip().upper() for s in (raw or ','.join(DEFAULT_WATCH)).replace(' ', ',').split(',') if s.strip()]
    try:
        UsSiStock.ensure_table()
        for (s,) in db.session.query(UsSiStock.symbol).distinct():
            if s not in syms:
                syms.append(s)
    except Exception:
        logger.exception('[superinv] 读取已跟踪股票失败')
    return syms


def _legacy_inputs(symbol: str):
    """旧口径：逐只抓 stock.php / activity.php 入库的三张表。"""
    from App.models.data.SuperInvestor import UsSiStock, UsSiHolding, UsSiActivity
    for m in (UsSiStock, UsSiHolding, UsSiActivity):
        m.ensure_table()
    stocks = {s.quarter: s for s in UsSiStock.query.filter_by(symbol=symbol)}
    acts = {}
    for a in UsSiActivity.query.filter_by(symbol=symbol):
        acts.setdefault(a.quarter, []).append(a)
    holdings = []
    if stocks:
        holdings = [h.to_dict() for h in UsSiHolding.query.filter_by(symbol=symbol, quarter=max(stocks))
                    .order_by(UsSiHolding.pct_portfolio.desc())]
    return stocks, acts, holdings


def analyze(symbol: str, n_quarters: int = 8) -> dict:
    from App.services import superinvestor_mgr_service as mgr
    symbol = symbol.upper()
    source = 'managers' if mgr.has_data() else 'stock_page'
    if source == 'managers':
        stocks, acts, holdings = mgr.local_inputs(symbol)
        if not acts and not holdings:
            return {'symbol': symbol, 'empty': True, 'source': source}
    else:
        stocks, acts, holdings = _legacy_inputs(symbol)
    if not stocks and not acts:
        return {'symbol': symbol, 'empty': True, 'source': source}

    quarters = sorted(set(acts) | set(stocks), reverse=True)
    latest = max(stocks) if stocks else quarters[0]
    snap = stocks.get(latest)
    pct_of = {h['manager']: h['pct_portfolio'] for h in holdings}
    last_price = snap.hold_price if snap else None

    # 持有人数：有快照用快照，否则从后一季度倒推
    counts, c = {}, (snap.holder_count if snap else None)
    for q in quarters:
        if q in stocks:
            c = stocks[q].holder_count
        counts[q] = c
        if c is not None:
            aa = acts.get(q, [])
            c = c - sum(a.action == 'Buy' for a in aa) + sum(a.action == 'Sell' for a in aa)

    summaries = []
    for q in quarters[:n_quarters]:
        aa = sorted(acts.get(q, []), key=lambda a: -a.sign * (a.port_change or 0))
        price = stocks[q].hold_price if q in stocks and stocks[q].hold_price else last_price
        ups = sum(a.sign > 0 for a in aa)
        score = sum(a.sign * (a.port_change or 0) for a in aa)
        net_sh = sum(a.sign * (a.share_change or 0) for a in aa)
        items = []
        for a in aa:
            d = a.to_dict()
            d['amount'] = d['share_change'] * price if price else None
            d['pct_now'] = pct_of.get(a.manager) if q == latest else None
            items.append(d)
        summaries.append({
            'quarter': q, 'holders': counts.get(q), 'holders_exact': q in stocks,
            'ups': ups, 'downs': len(aa) - ups, 'score': round(score, 2),
            'net_shares': net_sh, 'net_amount': net_sh * price if price else None,
            'price_used': price, 'verdict': _verdict(score, ups, len(aa) - ups),
            'new_positions': [a.manager for a in aa if a.action == 'Buy'],
            'sold_out': [a.manager for a in aa if a.action == 'Sell'],
            'actions': items,
        })

    window, wq, deadline = filing_window()
    return {
        'symbol': symbol, 'empty': False, 'source': source, 'name': snap.name if snap else None,
        'latest_quarter': latest, 'hold_price': last_price,
        'fetched_at': snap.fetched_at.strftime('%Y-%m-%d %H:%M') if snap and snap.fetched_at else None,
        'holdings': holdings,
        'current': summaries[0] if summaries else None,
        'quarters': summaries,
        'holder_trend': [{'quarter': q, 'holders': counts[q], 'exact': q in stocks}
                         for q in reversed(quarters[:n_quarters])],
        'calendar': {'expected_quarter': expected_quarter(), 'in_window': window,
                     'window_quarter': wq, 'deadline': deadline.isoformat()},
    }


def overview() -> list:
    """所有跟踪股票的最新季度一览。"""
    out = []
    for s in tracked_symbols():
        try:
            a = analyze(s, n_quarters=2)
        except Exception as e:
            out.append({'symbol': s, 'error': str(e)})
            continue
        if a.get('empty'):
            out.append({'symbol': s, 'empty': True})
            continue
        c = a['current'] or {}
        prev = a['quarters'][1] if len(a['quarters']) > 1 else {}
        h_diff = (c['holders'] - prev['holders']
                  if c.get('holders') is not None and prev.get('holders') is not None else None)
        out.append({'symbol': s, 'name': a['name'], 'quarter': a['latest_quarter'],
                    'holders': c.get('holders'), 'holders_diff': h_diff,
                    'ups': c.get('ups'), 'downs': c.get('downs'),
                    'score': c.get('score'), 'net_amount': c.get('net_amount'),
                    'verdict': c.get('verdict'), 'fetched_at': a['fetched_at']})
    return out


# ================================================================ 后台调度（与 us_sec_watch 同模式）

_state = {'running': False, 'started': None, 'last_check': None, 'next_check': None,
          'last_result': {}, 'last_error': None}
_lock = threading.Lock()
_stop = threading.Event()
_ever_started = False


def _needs_sync(symbol: str, today: date) -> str | None:
    from App.exts import db
    from App.models.data.SuperInvestor import UsSiStock
    UsSiStock.ensure_table()
    latest = db.session.query(db.func.max(UsSiStock.quarter)).filter_by(symbol=symbol).scalar()
    if latest is None or latest < expected_quarter(today):
        return '缺最新季度'
    in_window, _, _ = filing_window(today)
    if in_window:
        last = db.session.query(db.func.max(UsSiStock.fetched_at)).filter_by(symbol=symbol).scalar()
        if last is None or datetime.now() - last >= timedelta(days=REFETCH_IN_WINDOW_DAYS):
            return '申报窗口内例行复查'
    return None


def check_and_sync(app, force: bool = False) -> dict:
    out = {}
    with app.app_context():
        from App.exts import db
        today = date.today()
        for sym in tracked_symbols():
            try:
                reason = '手动' if force else _needs_sync(sym, today)
                if not reason:
                    out[sym] = {'skipped': True}
                    continue
                res = sync_symbol(sym)
                res['reason'] = reason
                out[sym] = res
            except Exception as e:
                db.session.rollback()
                logger.exception(f'[superinv] {sym} 同步失败')
                out[sym] = {'error': str(e)}
    return out


def _run(app):
    try:
        while not _stop.is_set():
            errs = []
            try:
                from App.services.superinvestor_mgr_service import auto_check, job_status
                did = auto_check(app)
                if did and job_status().get('last_error'):
                    errs.append(f"大佬名单: {job_status()['last_error']}")
            except Exception as e:
                logger.exception('[superinv] 大佬数据检查失败')
                errs.append(f'大佬名单: {e}')
            res = check_and_sync(app)
            errs += [f"{k}: {v['error']}" for k, v in res.items() if 'error' in v]
            with _lock:
                _state['last_check'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                _state['last_result'] = res
                _state['last_error'] = '; '.join(errs) or None
                _state['next_check'] = (datetime.now() + timedelta(seconds=CHECK_INTERVAL_SEC)).strftime('%Y-%m-%d %H:%M:%S')
            _stop.wait(CHECK_INTERVAL_SEC)
    finally:
        with _lock:
            _state['running'] = False
            _state['next_check'] = None


def start_watch(app):
    global _ever_started
    with _lock:
        if _state['running']:
            return False, '已在运行'
        _stop.clear()
        _state.update(running=True, started=datetime.now().strftime('%Y-%m-%d %H:%M:%S'), last_error=None)
        _ever_started = True
    threading.Thread(target=_run, args=(app,), name='superinv-watch', daemon=True).start()
    return True, f'已启动（每 {CHECK_INTERVAL_SEC // 3600} 小时检查是否需要抓取）'


def stop_watch():
    if not _state['running']:
        return False, '未在运行'
    _stop.set()
    return True, '已请求停止'


def ensure_started(app):
    if _ever_started or _state['running']:
        return False, '已启动过'
    return start_watch(app)


def get_status() -> dict:
    with _lock:
        st = dict(_state)
    st['ever_started'] = _ever_started
    from App.services.superinvestor_mgr_service import job_status
    job = job_status()
    job['last_home_check'] = job['last_home_check'].strftime('%Y-%m-%d %H:%M:%S') if job['last_home_check'] else None
    st['mgr_job'] = job
    today = date.today()
    win, wq, deadline = filing_window(today)
    y, q = today.year, (today.month - 1) // 3 + 1
    next_deadline = _q_end(y, q) + timedelta(days=45)
    st['calendar'] = {'expected_quarter': expected_quarter(today), 'in_window': win,
                      'window_quarter': wq, 'deadline': deadline.isoformat(),
                      'next_quarter': f'{y}Q{q}', 'next_deadline': next_deadline.isoformat()}
    return st
