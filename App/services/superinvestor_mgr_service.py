# -*- coding: utf-8 -*-
"""大佬持仓 ——「以大佬为主体」的全量数据：Dataroma 首页 83 位大佬 → 各自持仓 / 历年增减持。

抓取
----
  home.php                     名单 + 每人「Updated 日期」（变了才重抓这个人）
  holdings.php?m=X[&L=n]       当季完整持仓（每页 100 只，分页）
  hist/p_hist.php?f=X          历年组合市值 + 前 20 大占比（一页 ~28 季度，每次同步顺带抓）
  m_activity.php?m=X&typ=a     历年增减持（分页，新→旧，最多 10 页/1000 行）；首次回补 HISTORY_QUARTERS 个季度，之后只抓第 1 页

调度（由 superinvestor_service 的后台线程每 6 小时调一次 auto_check）
----
  * 库里还没有大佬 → 全量回补（约 80×(1~3+1~2) 次请求，间隔 REQ_GAP 秒，后台跑几分钟）
  * 13F 申报窗口内（季末 ~ 截止日+3 天）→ 抓首页，对比 Updated 日期，只重抓变化的人
  * 窗口外 → 每 7 天看一次首页（兜底：迟交、修正）
  * 重点大佬（is_key）披露了新季度 → 推送一条摘要；其他人不推

个股视角（local_inputs）由这些表在本地聚合，供 superinvestor_service.analyze 使用。
"""
from __future__ import annotations

import html
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

logger = logging.getLogger(__name__)

BASE = 'https://www.dataroma.com/m/'
HOME_URL = BASE + 'home.php'
HOLD_URL = BASE + 'holdings.php?m={code}'
ACT_URL = BASE + 'm_activity.php?m={code}&typ=a'
PHIST_URL = BASE + 'hist/p_hist.php?f={code}'
REQ_GAP = 1.2                 # 两次请求间隔（秒），对 Dataroma 客气点
HISTORY_QUARTERS = 12         # 首次回补多少个季度的增减持（3 年）
MAX_PAGES = 15                # 持仓分页上限（每页 ~200 只）
ACT_MAX_PAGES = 10            # Dataroma 增减持流水最多 10 页
OFF_WINDOW_RECHECK_DAYS = 7
DEFAULT_KEY = ('Warren Buffett', 'Li Lu', 'Duan Yongping', 'Bill Ackman')

SIGN = {'Buy': 1, 'Add': 1, 'Reduce': -1, 'Sell': -1}
LABEL = {'Buy': '新建仓', 'Add': '增持', 'Reduce': '减持', 'Sell': '清仓'}
MONTHS = {m: i for i, m in enumerate(
    ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], 1)}


# ================================================================ 小工具

def _q(qs: str) -> str:
    """'Q3 2026' → '2026Q3'"""
    m = re.search(r'Q([1-4])\D+(\d{4})', qs)
    return f'{m.group(2)}Q{m.group(1)}' if m else None


def q_add(q: str, n: int) -> str:
    y, k = int(q[:4]), int(q[-1])
    i = y * 4 + (k - 1) + n
    return f'{i // 4}Q{i % 4 + 1}'


def _date(s: str):
    m = re.search(r'(\d{1,2})\s+([A-Z][a-z]{2})\s+(\d{4})', s or '')
    if not m or m.group(2) not in MONTHS:
        return None
    return date(int(m.group(3)), MONTHS[m.group(2)], int(m.group(1)))


def _txt(s: str) -> str:
    t = html.unescape(re.sub(r'<[^>]+>', ' ', s)).replace('\xa0', ' ')
    return re.sub(r'\s+', ' ', t).strip()


def _num(s: str) -> float:
    try:
        return float(re.sub(r'[,$%\s]', '', s))
    except (ValueError, TypeError):
        return 0.0


_sess = None
_last_req = [0.0]


def _fetch(url: str) -> str:
    global _sess
    import requests
    from App.services.superinvestor_service import UA
    if _sess is None:
        _sess = requests.Session()
        _sess.headers['User-Agent'] = UA
    wait = REQ_GAP - (time.time() - _last_req[0])
    if wait > 0:
        time.sleep(wait)
    try:
        r = _sess.get(url, timeout=30)
        r.raise_for_status()
        return r.text
    finally:
        _last_req[0] = time.time()


# ================================================================ 解析

def parse_home(page: str) -> list:
    out, seen = [], set()
    for code, name, upd in re.findall(
            r'href="/m/holdings\.php\?m=([^"&]+)">(.*?)<span class="portb">\s*Updated\s*([^<]*)</span>', page, re.S):
        if code in seen:
            continue
        seen.add(code)
        out.append({'code': code, 'name': _txt(name)[:160], 'updated': _date(upd)})
    return out


def _row_stock(chunk: str):
    m = re.search(r'stock\.php\?sym=([^"&]+)"[^>]*>(.*?)</a>', chunk, re.S)
    if not m:
        return None, None, None
    sym = html.unescape(m.group(1)).strip().upper()
    nm = re.search(r'<span>\s*-\s*(.*?)</span>', m.group(2), re.S)
    tds = [_txt(t) for t in re.findall(r'<td[^>]*>(.*?)</td>', chunk, re.S)]
    i = next((k for k, t in enumerate(tds) if t.startswith(sym)), None)
    return sym, (_txt(nm.group(1))[:120] if nm else None), (tds[i + 1:] if i is not None else [])


def parse_holdings_page(page: str) -> dict:
    info = {}
    fn = re.search(r'<div id="f_name">(.*?)</div>', page, re.S)
    p2 = re.search(r'<p id="p2">(.*?)</p>', page, re.S)
    if fn:
        info['name'] = _txt(fn.group(1))[:160]
    if p2:
        t = _txt(p2.group(1))
        m = re.search(r'Period:\s*(Q[1-4] \d{4})', t)
        info['period'] = _q(m.group(1)) if m else None
        m = re.search(r'Portfolio date:\s*(\d{1,2} \w{3} \d{4})', t)
        info['portfolio_date'] = _date(m.group(1)) if m else None
        m = re.search(r'No\. of stocks:\s*([\d,]+)', t)
        info['n_stocks'] = int(_num(m.group(1))) if m else None
        m = re.search(r'Portfolio value:\s*\$([\d,]+)', t)
        info['portfolio_value'] = int(_num(m.group(1))) if m else None
    rows = []
    for chunk in page.split('</tr>'):
        sym, name, rest = _row_stock(chunk)
        if not sym or len(rest) < 5:
            continue
        rows.append({'symbol': sym, 'stock_name': name, 'pct': _num(rest[0]), 'recent': rest[1][:40],
                     'shares': int(_num(rest[2])), 'price': _num(rest[3]) or None, 'value': int(_num(rest[4]))})
    info['rows'] = rows
    return info


def parse_activity(page: str) -> dict:
    """{'2026Q3': [{symbol, stock_name, action, change_pct, share_change, port_change}], ...} 新→旧"""
    hist, cur = {}, None
    for chunk in page.split('</tr>'):
        if 'q_chg' in chunk:
            cur = _q(_txt(chunk[chunk.index('q_chg'):]))
            if cur:
                hist.setdefault(cur, [])
            continue
        if not cur:
            continue
        sym, name, rest = _row_stock(chunk)
        if not sym or len(rest) < 3:
            continue
        act = (rest[0].split() or [''])[0]
        if act not in SIGN:
            continue
        p = re.search(r'([\d.]+)%', rest[0])
        hist[cur].append({'symbol': sym, 'stock_name': name, 'action': act,
                          'change_pct': float(p.group(1)) if p and act != 'Buy' else None,
                          'share_change': int(_num(rest[1])), 'port_change': _num(rest[2])})
    return hist


def _money(s: str):
    m = re.search(r'\$\s*([\d.,]+)\s*([KMBT]?)', s or '')
    if not m:
        return None
    return int(_num(m.group(1)) * {'': 1, 'K': 1e3, 'M': 1e6, 'B': 1e9, 'T': 1e12}[m.group(2)])


def parse_phist(page: str) -> list:
    """[{quarter, portfolio_value, top: [{symbol, name, pct}]}]，新→旧"""
    out = []
    body = page[page.find('<tbody'):] if '<tbody' in page else page
    for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', body, re.S):
        per = re.search(r'<td class="period">(.*?)</td>', tr, re.S)
        if not per:
            continue
        m = re.search(r'(\d{4})\D+Q([1-4])', _txt(per.group(1)))
        if not m:
            continue
        val = re.search(r'</td>\s*<td>(.*?)</td>', tr[per.end() - 5:], re.S)
        top = []
        for sym, name, pct in re.findall(
                r'stock\.php\?sym=([^"&]+)"[^>]*>.*?</a>\s*<div><b>(.*?)</b>.*?([\d.]+)% of portfolio', tr, re.S):
            top.append({'symbol': html.unescape(sym).strip().upper(), 'name': _txt(name)[:120], 'pct': float(pct)})
        out.append({'quarter': f'{m.group(1)}Q{m.group(2)}',
                    'portfolio_value': _money(_txt(val.group(1))) if val else None, 'top': top})
    return out


# ================================================================ 入库

def _tables():
    from App.models.data.SuperInvestor import (UsSiManager, UsSiMgrQuarter, UsSiMgrHolding, UsSiMgrActivity,
                                               UsSiMgrHist)
    for m in (UsSiManager, UsSiMgrQuarter, UsSiMgrHolding, UsSiMgrActivity, UsSiMgrHist):
        m.ensure_table()
    return UsSiManager, UsSiMgrQuarter, UsSiMgrHolding, UsSiMgrActivity


def sync_manager(code: str, history: bool = False) -> dict:
    """抓一位大佬的当季持仓 + 增减持（history=True 时翻页回补 HISTORY_QUARTERS 个季度）。需在 app_context 内。"""
    from App.exts import db
    Mgr, MQ, MH, MA = _tables()

    first = parse_holdings_page(_fetch(HOLD_URL.format(code=code)))
    if not first.get('period'):
        raise RuntimeError(f'{code}: 持仓页解析失败（没有 Period）')
    rows, pages = list(first['rows']), _max_page_from_first(code, first)
    for n in range(2, min(pages, MAX_PAGES) + 1):
        rows += parse_holdings_page(_fetch(HOLD_URL.format(code=code) + f'&L={n}'))['rows']

    act_page = _fetch(ACT_URL.format(code=code))
    hist = parse_activity(act_page)
    if history and hist:
        # Dataroma 的流水最多 10 页（1000 行），L>10 会回绕到第 1 页；交易很频繁的大佬回补深度会不足 HISTORY_QUARTERS
        cutoff = q_add(first['period'], -(HISTORY_QUARTERS - 1))
        n, truncated = 2, False
        while min(hist) >= cutoff:
            if n > ACT_MAX_PAGES:
                truncated = True
                break
            page = parse_activity(_fetch(ACT_URL.format(code=code) + f'&L={n}'))
            if not page or max(page) > min(hist):       # 空页 / 回绕到第 1 页
                break
            for q, aa in page.items():
                hist.setdefault(q, []).extend(aa)
            n += 1
        oldest = min(hist)
        hist = {q: aa for q, aa in hist.items() if q >= cutoff and not (truncated and q == oldest)}

    m = Mgr.query.filter_by(code=code).first()
    if m is None:
        nm = first.get('name') or code
        m = Mgr(code=code, name=nm, is_key=_default_key(nm))
    old_period = m.period
    m.name = first.get('name') or m.name
    m.period, m.portfolio_date = first['period'], first.get('portfolio_date')
    m.n_stocks, m.portfolio_value = first.get('n_stocks'), first.get('portfolio_value')
    m.fetched_at, m.active = datetime.now(), True
    if history:
        m.history_synced = True
    db.session.add(m)

    q = first['period']
    snap = MQ.query.filter_by(code=code, quarter=q).first() or MQ(code=code, quarter=q)
    snap.portfolio_date, snap.n_stocks, snap.portfolio_value = m.portfolio_date, m.n_stocks, m.portfolio_value
    snap.fetched_at = datetime.now()
    db.session.add(snap)

    MH.query.filter_by(code=code, quarter=q).delete()
    seen = set()
    for r in rows:
        if r['symbol'] in seen:
            continue
        seen.add(r['symbol'])
        db.session.add(MH(code=code, quarter=q, **r))

    n_act = 0
    for qq, aa in hist.items():
        existing = {a.symbol: a for a in MA.query.filter_by(code=code, quarter=qq)}
        for a in aa:
            row = existing.get(a['symbol']) or MA(code=code, quarter=qq, symbol=a['symbol'])
            row.stock_name, row.action, row.change_pct = a['stock_name'], a['action'], a['change_pct']
            row.share_change, row.port_change = a['share_change'], a['port_change']
            existing[a['symbol']] = row
            db.session.add(row)
            n_act += 1
    db.session.commit()
    try:
        n_hist = sync_phist(code)
    except Exception as e:          # 历史页失败不影响主数据
        db.session.rollback()
        logger.warning(f'[superinv-mgr] {code} p_hist 失败: {e}')
        n_hist = None
    return {'code': code, 'period': q, 'new_period': old_period != q, 'old_period': old_period,
            'holdings': len(seen), 'activity_rows': n_act, 'quarters': len(hist), 'hist_quarters': n_hist}


def sync_phist(code: str) -> int:
    """抓 p_hist（组合市值 + 前 20 大占比的多年历史）并 upsert。返回季度数。"""
    import json
    from App.exts import db
    from App.models.data.SuperInvestor import UsSiMgrHist
    UsSiMgrHist.ensure_table()
    rows = parse_phist(_fetch(PHIST_URL.format(code=code)))
    existing = {h.quarter: h for h in UsSiMgrHist.query.filter_by(code=code)}
    for r in rows:
        h = existing.get(r['quarter']) or UsSiMgrHist(code=code, quarter=r['quarter'])
        h.portfolio_value = r['portfolio_value']
        h.top_json = json.dumps(r['top'], ensure_ascii=False)
        h.fetched_at = datetime.now()
        db.session.add(h)
    db.session.commit()
    return len(rows)


def _max_page_from_first(code, first) -> int:
    n = first.get('n_stocks') or len(first['rows'])
    per = len(first['rows']) or 100
    return max(1, -(-n // per))


def _notify_key(code: str, res: dict):
    try:
        from App.services.notifier import push
        d = manager_detail(code)
        cur = next((x for x in d['quarters'] if x['quarter'] == res['period']), None)
        if not cur:
            push(f"[大佬持仓] {d['name']} 披露 {res['period']}", '本季无增减持变动')
            return
        lines = [f"{LABEL[a['action']]} {a['symbol']} {a['stock_name'] or ''}"
                 + (f" {a['change_pct']:.1f}%" if a['change_pct'] else '') + f"（组合 {a['port_change']:+.2f}pp）"
                 for a in cur['actions'][:15]]
        push(f"[大佬持仓] {d['name']} 披露 {res['period']}",
             f"新建仓 {cur['n_buy']}、增持 {cur['n_add']}、减持 {cur['n_reduce']}、清仓 {cur['n_sell']}\n"
             f"组合 {d['n_stocks']} 只，市值 ${(d['portfolio_value'] or 0) / 1e9:.2f}B\n" + '\n'.join(lines))
    except Exception:
        logger.exception(f'[superinv-mgr] {code} 推送失败')


def refresh(full: bool = False, push: bool = True, progress=None) -> dict:
    """抓首页 → 决定要重抓谁 → 逐个同步。需在 app_context 内。"""
    from App.exts import db
    Mgr = _tables()[0]
    lst = parse_home(_fetch(HOME_URL))
    if len(lst) < 20:
        raise RuntimeError(f'首页只解析到 {len(lst)} 位大佬，页面结构可能变了')
    have = {m.code: m for m in Mgr.query}
    first_run = not have
    todo = []
    for it in lst:
        m = have.get(it['code'])
        if m is None:
            m = Mgr(code=it['code'], name=it['name'], is_key=_default_key(it['name']))
            db.session.add(m)
            have[it['code']] = m
        changed = m.dr_updated != it['updated']
        m.name, m.active = it['name'], True
        if full or changed or not m.period or not m.history_synced:
            todo.append((it['code'], it['updated'], m.dr_updated))
    listed = {it['code'] for it in lst}
    for c, m in have.items():
        if c not in listed:
            m.active = False
    db.session.commit()

    out = {'managers': len(lst), 'todo': len(todo), 'synced': [], 'errors': {}}
    for i, (code, upd, prev_upd) in enumerate(todo):
        if progress:
            progress(i, len(todo), code)
        try:
            m = Mgr.query.filter_by(code=code).first()
            res = sync_manager(code, history=full or not m.history_synced)
            m = Mgr.query.filter_by(code=code).first()
            m.dr_updated = upd           # 抓成功才记日期，失败下次会重试
            # 页面「更新提醒」：首次入库不算；新季度优先，否则 Dataroma 日期变了算数据修订
            if res['new_period'] and res['old_period']:
                m.updated_at, m.update_note = datetime.now(), f"新季度 {res['period']}"
            elif prev_upd is not None and upd != prev_upd:
                m.updated_at, m.update_note = datetime.now(), f"数据修订 {res['period']}"
            db.session.commit()
            out['synced'].append(res)
            if push and not first_run and m.is_key and res['new_period'] and res['old_period']:
                _notify_key(code, res)
        except Exception as e:
            db.session.rollback()
            logger.exception(f'[superinv-mgr] {code} 同步失败')
            out['errors'][code] = str(e)[:200]
    # 历史页（p_hist）缺的人补抓：首次上线后的回补、以及上面没轮到的人
    from App.models.data.SuperInvestor import UsSiMgrHist
    has_hist = {c for (c,) in db.session.query(UsSiMgrHist.code).distinct()}
    done = {r['code'] for r in out['synced']}
    miss = [c for c in listed if c not in has_hist and c not in done]
    for i, code in enumerate(miss):
        if progress:
            progress(i, len(miss), f'{code} 历史')
        try:
            sync_phist(code)
        except Exception as e:
            db.session.rollback()
            logger.exception(f'[superinv-mgr] {code} p_hist 失败')
            out['errors'][code] = f'p_hist: {str(e)[:150]}'
    out['hist_backfilled'] = len(miss)
    if progress:
        progress(len(todo), len(todo), None)
    return out


# ================================================================ 后台任务（手动触发 / 调度共用）

_job = {'running': False, 'mode': None, 'done': 0, 'total': 0, 'current': None,
        'started': None, 'finished': None, 'last_error': None, 'last_summary': None, 'last_home_check': None}
_job_lock = threading.Lock()


def job_status() -> dict:
    return dict(_job)


def _run_job(app, full: bool, push: bool):
    def prog(i, n, code):
        _job.update(done=i, total=n, current=code)
    try:
        with app.app_context():
            res = refresh(full=full, push=push, progress=prog)
        _job['last_summary'] = (f"名单 {res['managers']} 人，同步 {len(res['synced'])} 人"
                                + (f"，失败 {len(res['errors'])}：{', '.join(res['errors'])}" if res['errors'] else ''))
        _job['last_error'] = None
    except Exception as e:
        logger.exception('[superinv-mgr] 同步任务失败')
        _job['last_error'] = str(e)[:300]
    finally:
        _job.update(running=False, current=None, finished=datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                    last_home_check=datetime.now())


def start_job(app, full: bool = False, push: bool = True, wait: bool = False):
    with _job_lock:
        if _job['running']:
            return False, '已有同步任务在跑'
        _job.update(running=True, mode='全量' if full else '增量', done=0, total=0, current=None,
                    started=datetime.now().strftime('%Y-%m-%d %H:%M:%S'), finished=None)
    if wait:
        _run_job(app, full, push)
    else:
        threading.Thread(target=_run_job, args=(app, full, push), name='superinv-mgr-sync', daemon=True).start()
    return True, '已开始'


def auto_check(app) -> str | None:
    """后台线程调用：按日历判断要不要抓首页。返回执行的动作描述。"""
    from App.services.superinvestor_service import filing_window
    with app.app_context():
        has = _tables()[0].query.first() is not None
    if not has:
        start_job(app, full=False, wait=True)       # 首次：refresh 对未回补的人会自动带历史
        return '首次全量回补'
    in_window, _, _ = filing_window()
    last = _job['last_home_check']
    if in_window or last is None or datetime.now() - last >= timedelta(days=OFF_WINDOW_RECHECK_DAYS):
        start_job(app, full=False, wait=True)
        return '检查首页更新'
    return None


# ================================================================ 查询 / 聚合

def has_data() -> bool:
    try:
        Mgr = _tables()[0]
        return Mgr.query.filter(Mgr.period.isnot(None)).first() is not None
    except Exception:
        return False


def _default_key(name: str) -> bool:
    return any(k.lower() in (name or '').lower() for k in DEFAULT_KEY)


def _short(name: str) -> str:
    return (name or '').split(' - ')[0]


def managers_list() -> dict:
    from App.services.superinvestor_service import filing_window, expected_quarter
    Mgr, MQ, MH, MA = _tables()
    ms = Mgr.query.filter_by(active=True).all()
    acts = {}
    pairs = {(m.code, m.period) for m in ms if m.period}
    for a in MA.query.filter(MA.quarter.in_({p for _, p in pairs} or {''})):
        if (a.code, a.quarter) in pairs:
            d = acts.setdefault(a.code, {'Buy': 0, 'Add': 0, 'Reduce': 0, 'Sell': 0})
            d[a.action] = d.get(a.action, 0) + 1
    in_win, wq, deadline = filing_window()
    items = []
    for m in ms:
        c = acts.get(m.code, {})
        items.append({'code': m.code, 'name': m.name, 'short': _short(m.name),
                      'firm': m.name.split(' - ', 1)[1] if ' - ' in m.name else '',
                      'period': m.period, 'n_stocks': m.n_stocks, 'portfolio_value': m.portfolio_value,
                      'dr_updated': m.dr_updated.isoformat() if m.dr_updated else None,
                      'fetched_at': m.fetched_at.strftime('%Y-%m-%d %H:%M') if m.fetched_at else None,
                      'is_key': bool(m.is_key), 'n_buy': c.get('Buy', 0), 'n_add': c.get('Add', 0),
                      'n_reduce': c.get('Reduce', 0), 'n_sell': c.get('Sell', 0),
                      'unread': _unread(m), 'update_note': m.update_note,
                      'updated_at': m.updated_at.strftime('%Y-%m-%d %H:%M') if m.updated_at else None})
    items.sort(key=lambda x: (not x['unread'], not x['is_key'], -(x['portfolio_value'] or 0)))
    periods = {}
    for it in items:
        if it['period']:
            periods[it['period']] = periods.get(it['period'], 0) + 1
    return {'items': items, 'periods': dict(sorted(periods.items(), reverse=True)),
            'window_quarter': wq, 'in_window': in_win, 'expected_quarter': expected_quarter()}


def manager_detail(code: str, n_quarters: int = HISTORY_QUARTERS) -> dict:
    Mgr, MQ, MH, MA = _tables()
    m = Mgr.query.filter_by(code=code).first()
    if not m:
        raise ValueError(f'没有这位大佬：{code}')
    holds = [{'symbol': h.symbol, 'stock_name': h.stock_name, 'pct': h.pct, 'recent': h.recent,
              'shares': h.shares, 'price': h.price, 'value': h.value}
             for h in MH.query.filter_by(code=code, quarter=m.period).order_by(MH.pct.desc())] if m.period else []
    pct_now = {h['symbol']: h['pct'] for h in holds}
    by_q = {}
    for a in MA.query.filter_by(code=code):
        by_q.setdefault(a.quarter, []).append(a)
    quarters = []
    for q in sorted(by_q, reverse=True)[:n_quarters]:
        aa = sorted(by_q[q], key=lambda a: -a.sign * (a.port_change or 0))
        cnt = {k: sum(a.action == k for a in aa) for k in SIGN}
        quarters.append({
            'quarter': q, 'n_buy': cnt['Buy'], 'n_add': cnt['Add'], 'n_reduce': cnt['Reduce'], 'n_sell': cnt['Sell'],
            'turnover': round(sum(a.port_change or 0 for a in aa), 2),
            'actions': [{'symbol': a.symbol, 'stock_name': a.stock_name, 'action': a.action, 'label': LABEL[a.action],
                         'change_pct': a.change_pct, 'share_change': a.sign * (a.share_change or 0),
                         'port_change': a.sign * (a.port_change or 0),
                         'pct_now': pct_now.get(a.symbol) if q == m.period else None} for a in aa],
        })
    snaps = [{'quarter': s.quarter, 'n_stocks': s.n_stocks, 'portfolio_value': s.portfolio_value}
             for s in MQ.query.filter_by(code=code).order_by(MQ.quarter)]
    import json
    from App.models.data.SuperInvestor import UsSiMgrHist
    history = [{'quarter': h.quarter, 'portfolio_value': h.portfolio_value, 'top': json.loads(h.top_json or '[]')}
               for h in UsSiMgrHist.query.filter_by(code=code).order_by(UsSiMgrHist.quarter)]
    top10 = sum(h['pct'] or 0 for h in holds[:10])
    return {'code': m.code, 'name': m.name, 'short': _short(m.name), 'period': m.period,
            'portfolio_date': m.portfolio_date.isoformat() if m.portfolio_date else None,
            'n_stocks': m.n_stocks, 'portfolio_value': m.portfolio_value, 'is_key': bool(m.is_key),
            'dr_updated': m.dr_updated.isoformat() if m.dr_updated else None,
            'fetched_at': m.fetched_at.strftime('%Y-%m-%d %H:%M') if m.fetched_at else None,
            'top10_pct': round(top10, 2), 'holdings': holds, 'quarters': quarters, 'snapshots': snaps,
            'history': history}


def _unread(m) -> bool:
    return bool(m.updated_at and (m.seen_at is None or m.seen_at < m.updated_at))


def mark_seen(codes=None) -> int:
    """把更新提醒标为已读；codes 为空 = 全部。返回标记的人数。"""
    from App.exts import db
    Mgr = _tables()[0]
    q = Mgr.query.filter(Mgr.updated_at.isnot(None))
    if codes:
        q = q.filter(Mgr.code.in_(list(codes)))
    n = 0
    for m in q:
        if _unread(m):
            m.seen_at = datetime.now()
            n += 1
    db.session.commit()
    return n


def toggle_key(code: str) -> bool:
    from App.exts import db
    Mgr = _tables()[0]
    m = Mgr.query.filter_by(code=code).first()
    if not m:
        raise ValueError(f'没有这位大佬：{code}')
    m.is_key = not m.is_key
    db.session.commit()
    return bool(m.is_key)


def _current_holdings(symbol: str | None = None):
    """每位大佬「最新已入库季度」的持仓行（披露期内各人季度可能不同）。返回 [(mgr, holding)]"""
    Mgr, MQ, MH, MA = _tables()
    ms = {m.code: m for m in Mgr.query.filter_by(active=True) if m.period}
    q = MH.query.filter(MH.quarter.in_({m.period for m in ms.values()} or {''}))
    if symbol:
        q = q.filter_by(symbol=symbol)
    return [(ms[h.code], h) for h in q if h.code in ms and ms[h.code].period == h.quarter]


def default_quarter() -> str | None:
    """共识视图默认季度：已有过半大佬披露的最新季度。"""
    per = managers_list()['periods']
    total = sum(per.values())
    acc = 0
    for q, n in sorted(per.items(), reverse=True):
        acc += n
        if acc * 2 >= total:
            return q
    return next(iter(per), None)


def consensus(quarter: str | None = None) -> dict:
    Mgr, MQ, MH, MA = _tables()
    ml = managers_list()
    quarter = quarter or default_quarter()
    agg = {}

    def row(sym, name):
        r = agg.get(sym)
        if r is None:
            r = agg[sym] = {'symbol': sym, 'name': name, 'holders': 0, 'value': 0, 'max_pct': 0.0, 'pct_sum': 0.0,
                            'n_buy': 0, 'n_add': 0, 'n_reduce': 0, 'n_sell': 0, 'score': 0.0, 'key_holders': []}
        if name and not r['name']:
            r['name'] = name
        return r

    for m, h in _current_holdings():
        r = row(h.symbol, h.stock_name)
        r['holders'] += 1
        r['value'] += h.value or 0
        r['pct_sum'] += h.pct or 0
        r['max_pct'] = max(r['max_pct'], h.pct or 0)
        if m.is_key:
            r['key_holders'].append(_short(m.name))
    filed = 0
    if quarter:
        active = {m['code'] for m in ml['items']}
        for a in MA.query.filter_by(quarter=quarter):
            if a.code not in active:
                continue
            r = row(a.symbol, a.stock_name)
            r['n_' + a.action.lower()] += 1
            r['score'] += a.sign * (a.port_change or 0)
        filed = sum(1 for it in ml['items'] if it['period'] and it['period'] >= quarter)
    items = []
    for r in agg.values():
        r['score'] = round(r['score'], 2)
        r['avg_pct'] = round(r['pct_sum'] / r['holders'], 2) if r['holders'] else None
        r['max_pct'] = round(r['max_pct'], 2)
        r['net_new'] = r['n_buy'] - r['n_sell']
        r['ups'], r['downs'] = r['n_buy'] + r['n_add'], r['n_reduce'] + r['n_sell']
        del r['pct_sum']
        items.append(r)
    items.sort(key=lambda x: (-x['holders'], -x['value']))
    return {'quarter': quarter, 'filed': filed, 'total_managers': len(ml['items']),
            'quarters': list(ml['periods']), 'items': items}


# ---------------------------------------------------------------- 个股视角（给 analyze 用）

class _Act:
    __slots__ = ('manager', 'code', 'action', 'change_pct', 'share_change', 'port_change')

    def __init__(self, manager, a):
        self.manager, self.code, self.action, self.change_pct = manager, a.code, a.action, a.change_pct
        self.share_change, self.port_change = a.share_change, a.port_change

    @property
    def sign(self):
        return SIGN.get(self.action, 0)

    def to_dict(self):
        return {'manager': self.manager, 'code': self.code, 'action': self.action, 'label': LABEL.get(self.action, self.action),
                'change_pct': self.change_pct, 'sign': self.sign,
                'share_change': self.sign * (self.share_change or 0),
                'port_change': self.sign * (self.port_change or 0)}


class _Snap:
    def __init__(self, holder_count, hold_price, name, fetched_at):
        self.holder_count, self.hold_price, self.name, self.fetched_at = holder_count, hold_price, name, fetched_at


def local_inputs(symbol: str):
    """返回 (stocks{q:_Snap}, acts{q:[_Act]}, holdings[dict])，口径与 stock.php 版一致。

    持有人数：对每个已入库快照季度 q，数「截至 q 的最新快照里持有该股」的大佬（结转口径，披露期内未交的人沿用上季）；
    早于所有人首个快照的季度留给 analyze 用增减持流水倒推。
    """
    Mgr, MQ, MH, MA = _tables()
    names = {m.code: m.name for m in Mgr.query}
    active = {m.code for m in Mgr.query.filter_by(active=True)}
    acts, stock_name = {}, None
    for a in MA.query.filter_by(symbol=symbol):
        if a.code in active:
            acts.setdefault(a.quarter, []).append(_Act(names.get(a.code, a.code), a))
            stock_name = stock_name or a.stock_name

    snaps_by_mgr = {}
    for s in MQ.query.filter(MQ.code.in_(active or {''})):
        snaps_by_mgr.setdefault(s.code, []).append(s.quarter)
    held, price_q = set(), {}
    for h in MH.query.filter_by(symbol=symbol):
        held.add((h.code, h.quarter))
        if h.price:
            price_q.setdefault(h.quarter, h.price)
        stock_name = h.stock_name or stock_name

    stocks = {}
    if snaps_by_mgr:
        q0 = max(min(v) for v in snaps_by_mgr.values())
        fetched = max((m.fetched_at for m in Mgr.query if m.fetched_at), default=None)
        for q in sorted({q for v in snaps_by_mgr.values() for q in v if q >= q0}):
            n = 0
            for code, qs in snaps_by_mgr.items():
                last = max((x for x in qs if x <= q), default=None)
                if last and (code, last) in held:
                    n += 1
            stocks[q] = _Snap(n, price_q.get(q), stock_name, fetched)

    holdings = [{'manager': m.name, 'pct_portfolio': h.pct, 'recent': h.recent, 'shares': h.shares,
                 'value': h.value, 'code': m.code, 'quarter': h.quarter}
                for m, h in sorted(_current_holdings(symbol), key=lambda x: -(x[1].pct or 0))]
    return stocks, acts, holdings
