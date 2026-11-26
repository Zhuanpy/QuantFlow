"""A 股定期报告：抓取（东财指标 + 巨潮原文）→ data_stock_financial_report，并派生分析用数据。

- sync(code)        按需刷新（无数据或超过 MAX_AGE 才抓）；抓取失败返回库里旧数据，不抛
- build(code)       日线查看器用：每期指标 + 单季值 + 发布后股价反应 + TTM EPS / PE / PB + 关联的估值报告
- 只用 requests 直连 HTTP，不经 akshare（akshare 不能在请求线程初始化，见 memory akshare-v8-mainthread-only）
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta

import requests

from App.exts import db
from App.models.data.FinancialReport import FinancialReport, REPORT_TYPES, REPORT_TYPE_LABEL

logger = logging.getLogger(__name__)

MAX_AGE = timedelta(hours=24)
_UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
_EM_URL = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
_CN_QUERY = 'http://www.cninfo.com.cn/new/hisAnnouncement/query'
_CN_ORGMAP = 'http://www.cninfo.com.cn/new/data/szse_stock.json'
_CN_STATIC = 'http://static.cninfo.com.cn/'
_CN_CATS = 'category_ndbg_szsh;category_bndbg_szsh;category_yjdbg_szsh;category_sjdbg_szsh'

_sync_locks: dict[str, threading.Lock] = {}
_orgmap = {'at': 0.0, 'map': None}


# ==================== 抓取 ====================

def _f(v):
    try:
        return None if v is None or v == '' else float(v)
    except (TypeError, ValueError):
        return None


def _d(v):
    return datetime.strptime(str(v)[:10], '%Y-%m-%d').date() if v else None


def fetch_eastmoney(code: str) -> list[dict]:
    """业绩报表全历史（每个报告期一行，累计口径）。"""
    rows, page = [], 1
    while True:
        r = requests.get(_EM_URL, headers=_UA, timeout=12, params={
            'reportName': 'RPT_LICO_FN_CPD', 'columns': 'ALL',
            'filter': f'(SECURITY_CODE="{code}")', 'sortColumns': 'REPORTDATE', 'sortTypes': '-1',
            'pageSize': 100, 'pageNumber': page})
        r.encoding = 'utf-8'
        j = r.json()
        res = j.get('result') or {}
        data = res.get('data') or []
        rows += data
        if page >= (res.get('pages') or 1) or not data:
            break
        page += 1
    out = []
    for x in rows:
        period = _d(x.get('REPORTDATE'))
        if not period:
            continue
        out.append({
            'report_period': period,
            'report_type': REPORT_TYPES.get(period.strftime('%m-%d')),
            'notice_date': _d(x.get('NOTICE_DATE')),
            'revenue': _f(x.get('TOTAL_OPERATE_INCOME')), 'revenue_yoy': _f(x.get('YSTZ')),
            'revenue_qoq': _f(x.get('YSHZ')),
            'net_profit': _f(x.get('PARENT_NETPROFIT')), 'net_profit_yoy': _f(x.get('SJLTZ')),
            'net_profit_qoq': _f(x.get('SJLHZ')),
            'eps': _f(x.get('BASIC_EPS')), 'roe': _f(x.get('WEIGHTAVG_ROE')),
            'gross_margin': _f(x.get('XSMLL')), 'bps': _f(x.get('BPS')), 'ocf_ps': _f(x.get('MGJYXJJE')),
            'dividend_plan': (x.get('ASSIGNDSCRPT') or None),
        })
    return out


def _cninfo_orgid(code: str):
    """股票代码 → 巨潮 orgId。映射表约 6000 条，进程内缓存 7 天。"""
    if _orgmap['map'] is None or time.time() - _orgmap['at'] > 7 * 86400:
        j = requests.get(_CN_ORGMAP, headers=_UA, timeout=20).json()
        _orgmap.update(at=time.time(), map={x['code']: x['orgId'] for x in j.get('stockList', [])})
    return _orgmap['map'].get(code)


_TITLE_RE = re.compile(r'(\d{4})\s*年\s*(年度|半年度|第一季度|一季度|第三季度|三季度)')
_TITLE_PERIOD = {'年度': '12-31', '半年度': '06-30', '第一季度': '03-31', '一季度': '03-31',
                 '第三季度': '09-30', '三季度': '09-30'}


def fetch_cninfo(code: str, since_year: int) -> dict:
    """{report_period: {title, pdf_url, summary_pdf_url}}。同一期有更正/修订版时取最新一份正文。"""
    org = _cninfo_orgid(code)
    if not org:
        return {}
    column = 'sse' if code.startswith('6') else 'szse'
    anns, page = [], 1
    while page <= 10:
        r = requests.post(_CN_QUERY, headers=_UA, timeout=15, data={
            'pageNum': page, 'pageSize': 30, 'column': column, 'tabName': 'fulltext',
            'stock': f'{code},{org}', 'category': _CN_CATS,
            'seDate': f'{since_year}-01-01~{date.today():%Y-%m-%d}'})
        j = r.json()
        batch = j.get('announcements') or []
        anns += batch
        if not j.get('hasMore') or not batch:
            break
        page += 1

    out = {}
    for a in sorted(anns, key=lambda a: a.get('announcementTime') or 0):   # 旧→新，后者覆盖
        title = re.sub(r'<[^>]+>', '', a.get('announcementTitle') or '')
        if '英文' in title or '取消' in title:
            continue
        m = _TITLE_RE.search(title)
        if not m:
            continue
        period = _d(f'{m.group(1)}-{_TITLE_PERIOD[m.group(2)]}')
        url = _CN_STATIC + (a.get('adjunctUrl') or '')
        slot = out.setdefault(period, {})
        if '摘要' in title:
            slot['summary_pdf_url'] = url
        else:
            slot['title'] = title
            slot['pdf_url'] = url
    return out


def sync(code: str, force: bool = False) -> dict:
    """按需刷新。返回 {'fetched': bool, 'error': str|None}。同一股票并发请求只抓一次。"""
    FinancialReport.ensure_table()
    lock = _sync_locks.setdefault(code, threading.Lock())
    with lock:
        last = db.session.query(db.func.max(FinancialReport.fetched_at)).filter(
            FinancialReport.stock_code == code).scalar()
        if not force and last and datetime.utcnow() - last < MAX_AGE:
            return {'fetched': False, 'error': None}
        try:
            em = fetch_eastmoney(code)
        except Exception as e:
            logger.warning(f'[财报] {code} 东财抓取失败: {e}')
            return {'fetched': False, 'error': f'东财指标抓取失败: {e}'}
        try:
            since = min((r['report_period'].year for r in em), default=date.today().year - 5)
            cn = fetch_cninfo(code, max(since, date.today().year - 8))
        except Exception as e:
            logger.warning(f'[财报] {code} 巨潮抓取失败（只存指标）: {e}')
            cn = {}

        now = datetime.utcnow()
        existing = {r.report_period: r for r in FinancialReport.query.filter_by(stock_code=code)}
        for rec in em:
            row = existing.get(rec['report_period']) or FinancialReport(stock_code=code)
            for k, v in rec.items():
                setattr(row, k, v)
            for k, v in cn.get(rec['report_period'], {}).items():
                setattr(row, k, v)
            row.fetched_at = now
            db.session.add(row)
        # 东财没有、但该股已有行的，也刷新抓取时间，避免反复重抓
        for p, row in existing.items():
            row.fetched_at = now
        db.session.commit()
        return {'fetched': True, 'error': None}


# ==================== 派生 ====================

def _single_quarter(rows: list[FinancialReport]) -> dict:
    """累计 → 单季：Q1 即本身；其余 = 本期累计 − 同年上一期累计（缺上一期则为 None）。"""
    by = {r.report_period: r for r in rows}
    prev_end = {'H1': (3, 31), 'Q3': (6, 30), 'FY': (9, 30)}
    out = {}
    for r in rows:
        if r.report_type == 'Q1':
            out[r.report_period] = (r.revenue, r.net_profit)
            continue
        pe = prev_end.get(r.report_type)
        p = by.get(date(r.report_period.year, *pe)) if pe else None
        if p is None:
            out[r.report_period] = (None, None)
            continue
        sub = lambda a, b: (a - b) if (a is not None and b is not None) else None
        out[r.report_period] = (sub(r.revenue, p.revenue), sub(r.net_profit, p.net_profit))
    return out


def _ttm_eps(rows: list[FinancialReport]) -> dict:
    """TTM EPS = 本期累计 + 上年年报 − 上年同期累计（年报即本身）。"""
    by = {r.report_period: r for r in rows}
    out = {}
    for r in rows:
        if r.eps is None:
            continue
        if r.report_type == 'FY':
            out[r.report_period] = r.eps
            continue
        fy = by.get(date(r.report_period.year - 1, 12, 31))
        same = by.get(date(r.report_period.year - 1, r.report_period.month, r.report_period.day))
        if fy and same and fy.eps is not None and same.eps is not None:
            out[r.report_period] = r.eps + fy.eps - same.eps
    return out


def build(code: str) -> dict:
    """日线查看器 / 估值分析底稿用的完整视图。"""
    from App.models.data.StockDaily import StockDaily
    from App.models.evaluation.StockReport import StockReport

    st = sync(code)
    rows = (FinancialReport.query.filter_by(stock_code=code)
            .order_by(FinancialReport.report_period).all())

    px = db.session.query(StockDaily.date, StockDaily.close).filter(
        StockDaily.stock_code == code).order_by(StockDaily.date).all()
    dates = [d for d, _ in px]
    closes = [float(c) for _, c in px]
    first_local = dates[0] if dates else None

    def bar_on_or_after(d):
        """公告日当天或之后的第一个交易日下标（A 股定期报告多在盘后/盘前发布，反应落在这一天）。"""
        if not d or not dates:
            return None
        import bisect
        i = bisect.bisect_left(dates, d)
        return i if i < len(dates) else None

    sq = _single_quarter(rows)
    ttm = _ttm_eps(rows)

    reports = []
    for r in rows:
        d = r.to_dict()
        d['revenue_q'], d['net_profit_q'] = sq.get(r.report_period, (None, None))
        d['eps_ttm'] = ttm.get(r.report_period)
        i = bar_on_or_after(r.notice_date)
        d['react_date'] = dates[i].isoformat() if i is not None else None
        if i is not None and i > 0:
            base = closes[i - 1]
            d['price_before'] = base
            for n, key in ((1, 'r1'), (5, 'r5'), (20, 'r20')):
                j = i + n - 1
                d[key] = round((closes[j] / base - 1) * 100, 2) if j < len(closes) else None
            d['pe_ttm_at'] = round(base / d['eps_ttm'], 2) if d['eps_ttm'] and d['eps_ttm'] > 0 else None
            d['pb_at'] = round(base / r.bps, 2) if r.bps else None
        reports.append(d)

    # 估值报告（eval_stock_report），按 report_period 关联到财报
    try:
        StockReport.ensure_table()
        vals = (StockReport.query.filter_by(stock_code=code, report_type='valuation')
                .order_by(StockReport.as_of_date).all())
        valuations = [v.to_dict(with_content=False) for v in vals]
    except Exception as e:
        logger.warning(f'[财报] {code} 读取估值报告失败: {e}')
        db.session.rollback()
        valuations = []
    by_period = {}
    for v in valuations:
        if v.get('report_period'):
            by_period[v['report_period']] = v          # 同一期多份取最新（按 as_of 升序，后者覆盖）
    for d in reports:
        d['valuation'] = by_period.get(d['period'])

    latest_close = closes[-1] if closes else None
    latest = reports[-1] if reports else None
    return {
        'code': code, 'reports': reports, 'valuations': valuations,
        'latest_close': latest_close, 'latest_date': dates[-1].isoformat() if dates else None,
        'local_first_date': first_local.isoformat() if first_local else None,
        'latest_eps_ttm': latest.get('eps_ttm') if latest else None,
        'latest_bps': latest.get('bps') if latest else None,
        'sync_error': st.get('error'),
    }
