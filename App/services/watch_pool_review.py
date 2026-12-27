# -*- coding: utf-8 -*-
"""观察池估值复核：估值历史、财报公布日、「待重估」判断。

- 估值历史（eval_watch_pool_valuation）只追加：改合理价值/买入价记「估值」，确认不用改记「复核」，
  Excel 带进来的记「导入」。最新一条的 val_date 就是页面上的「估值日期」。
- 财报公布日（eval_watch_pool_report）每家只存最近一次。美股、港股优先富途（公布当天就有），
  东财补漏（OpenD 没开、富途缺一季）；
  东财的美股、港股日期常是正式文件提交日，会晚 1–4 周。A 股用东财公告日。
- 两张表都按第一个代码（A+H 取 A 股）关联，重新导入 Excel 重建主表不影响它们。
"""
import logging
import threading
from datetime import date, datetime, timedelta

import requests

from App.exts import db
from App.models.evaluation.WatchPool import (WatchPool, WatchPoolReport, WatchPoolValuation, ensure_tables)

logger = logging.getLogger(__name__)

_CHECK_EVERY = timedelta(hours=20)       # 每家每天查一次
_RETRY = timedelta(minutes=10)           # 刚查过（含失败）就不再查
_STALE = timedelta(days=14)              # 这么久没查成功，就不再相信「没有新财报」，改按天数提醒
_AGE = {'美股': 100, '沪深A股': 100, '港股': 190}
_DRIFT = timedelta(days=45)              # 同一份财报，东财的日期可比富途晚几周（实测最多 29 天）
_FUTU_BATCH = 30                         # 富途每 30 秒最多查 30 家，超出的下次打开页面再查
_NUMS = ('fair_value', 'buy_high', 'buy_low')
_OLD_NOTE = '旧笔记，须先重估'

_lock = threading.Lock()
_tried = {'at': None, 'codes': set()}


def key(stock_code) -> str:
    return stock_code.split('/')[0].strip().upper()


# ---------------------------------------------------------------- 估值历史

def _latest() -> dict:
    """{代码: 最新一条}"""
    return {v.code: v for v in WatchPoolValuation.query.order_by(WatchPoolValuation.id).all()}


def record(row, kind, val_date=None) -> WatchPoolValuation:
    """给一家公司追加一条估值记录（不提交，跟调用方同一事务）。"""
    rep = db.session.get(WatchPoolReport, key(row.stock_code))
    v = WatchPoolValuation(code=key(row.stock_code), kind=kind, val_date=val_date or date.today(),
                           price=row.price, notes=row.notes, created_at=datetime.now(),
                           report_date=rep and rep.release_date, report_label=rep and rep.label,
                           **{k: getattr(row, k) for k in _NUMS})
    db.session.add(v)
    return v


def record_changed(rows, imported: date = None) -> list:
    """数字与最近一条记录不同的补一条「导入」。→ 公司名列表（不提交）。"""
    last, out = _latest(), []
    for r in rows:
        if not r.fair_value or r.deleted_at:
            continue
        v = last.get(key(r.stock_code))
        if v and all(abs((getattr(v, k) or 0) - (getattr(r, k) or 0)) < 1e-6 for k in _NUMS):
            continue
        day = imported or date.today()
        record(r, '导入', min(day, r.price_date) if r.price_date and v is None else day)
        out.append(r.company)
    return out


def _get(row_id) -> WatchPool:
    ensure_tables()
    row = db.session.get(WatchPool, row_id)
    if row is None or row.deleted_at:
        raise ValueError('这条记录已不存在或已删除，请刷新页面')
    return row


def history(row_id) -> dict:
    r = _get(row_id)
    rep = db.session.get(WatchPoolReport, key(r.stock_code))
    q = WatchPoolValuation.query.filter_by(code=key(r.stock_code)).order_by(WatchPoolValuation.id.desc())
    return {'id': r.id, 'company': r.company, 'fair_value': r.fair_value,
            'due': due(r, q.first(), rep), 'report': rep and rep.to_dict(),
            'items': [v.to_dict() for v in q.all()]}


def confirm(row_id) -> dict:
    """看过新财报、数字不用改：估值日期改成今天。"""
    from App.services.watch_pool_service import valuation
    r = _get(row_id)
    if not r.fair_value:
        raise ValueError('这家公司还没有估值，先在「编辑」里填合理价值')
    v = record(r, '复核')
    v.old_verdict = r.verdict if r.verdict == _OLD_NOTE else None
    if v.old_verdict:
        r.verdict = valuation(r.fair_value, r.price, r.buy_high)[1]
    db.session.commit()
    return {'company': r.company, 'history_id': v.id}


def undo_confirm(row_id, history_id) -> dict:
    """撤销刚点的「复核」；只能撤最新一条，估值记录不能删。"""
    r = _get(row_id)
    v = _latest().get(key(r.stock_code))
    if v is None or v.id != history_id or v.kind != '复核':
        raise ValueError('只能撤销最近一次复核')
    if v.old_verdict:
        r.verdict = v.old_verdict
    db.session.delete(v)
    db.session.commit()
    return {'company': r.company}


# ---------------------------------------------------------------- 待重估

def _same_report(label_a, day_a, label_b, day_b) -> bool:
    """同一来源看是不是同一期；来源不同（富途写财季、东财写截至月份）只能看公布日是否接近。"""
    if label_a.startswith('截至') == label_b.startswith('截至'):
        return label_a == label_b
    return abs(day_a - day_b) <= _DRIFT


def due(r, v, rep, today=None):
    """→ 待重估的原因；不用重估或没有估值时 None。"""
    today = today or date.today()
    if not r.fair_value:
        return None
    if r.verdict == _OLD_NOTE:
        return '旧笔记里的估值，还没有重新核对'
    if v is None:
        return '没有估值日期'
    if rep and rep.release_date and rep.release_date >= v.val_date:
        covered = v.report_date and _same_report(rep.label, rep.release_date, v.report_label, v.report_date)
        # 同一天：估值时还不知道这份财报才算；没有对照时按已看过处理
        if not covered and (rep.release_date > v.val_date or v.report_date):
            return f'估值之后出了新财报：{rep.label}，{rep.release_date} 公布'
    if (rep is None or not rep.release_date or datetime.now() - rep.ok_at > _STALE) \
            and (today - v.val_date).days > _AGE.get(r.market, 100):
        return f'查不到最新财报日期，估值已超过 {_AGE.get(r.market, 100)} 天'
    return None


def annotate(rows) -> dict:
    """{行 id: 页面要用的估值日期 / 待重估原因}"""
    last, reps = _latest(), {p.code: p for p in WatchPoolReport.query.all()}
    out = {}
    for r in rows:
        v = last.get(key(r.stock_code))
        out[r.id] = {'val_date': v.val_date.isoformat() if v and r.fair_value else None,
                     'due': due(r, v, reps.get(key(r.stock_code)))}
    return out


# ---------------------------------------------------------------- 财报公布日

def _futu_dates(items, today) -> dict:
    """[(市场, 代码)] → {代码: (公布日, 财季)}；OpenD 没开返回空。"""
    from futu import RET_OK

    from App.services.us_data_futu import _Quote
    from App.services.watch_pool_kline import futu_code
    out = {}
    try:
        with _Quote() as ctx:
            for market, code in items:
                ret, d = ctx.get_financials_earnings_price_history(futu_code(market, code))
                if ret != RET_OK:
                    logger.warning(f'[watch_pool] 富途财报日 {code}: {d}')
                    if '频率' in str(d):           # 限流后面的也会失败，剩下的走东财
                        break
                    continue
                if not len(d):
                    continue
                # 表里还有预计的下次财报日，只取已经公布的
                past = [(date.fromisoformat(str(a)[:10]), str(b)) for a, b in zip(d['pub_trading_day_str'], d['period_text'])
                        if a and str(a)[:10] <= today.isoformat()]
                if past:
                    day, q = max(past)
                    out[code] = (day, q.replace('/', ' '))
    except Exception as e:                     # OpenD 没开 / 中途断开：剩下的走东财
        logger.warning(f'[watch_pool] 富途财报日不可用: {e}')
    return out


_EM = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
# 东财按行业分表：G 一般企业，B 银行，I 保险与资管
_EM_REPORTS = {'美股': [f'RPT_USF10_FN_{x}MAININDICATOR' for x in 'GBI'],
               '港股': [f'RPT_HKF10_FN_{x}MAININDICATOR' for x in 'GBI'], '沪深A股': ['RPT_LICO_FN_CPD']}


def _em_code(market, code):
    num = code.split('.')[0]
    return code.replace('.', '_') if market == '美股' else num.zfill(5) if market == '港股' else num


def _em_dates(items, today) -> dict:
    out = {}
    for market in {m for m, _ in items}:
        codes = {_em_code(m, c): c for m, c in items if m == market}
        period = 'REPORTDATE' if market == '沪深A股' else 'REPORT_DATE'
        cond = 'SECURITY_CODE in (' + ','.join(f'"{c}"' for c in codes) + ')'
        found = {}                                       # (代码, 报告期) → 最早公告日；同一期会有季报、年报几行
        for name in _EM_REPORTS[market]:
            try:
                r = requests.get(_EM, timeout=12, headers={'User-Agent': 'Mozilla/5.0'}, params={
                    'reportName': name, 'columns': f'SECURITY_CODE,NOTICE_DATE,{period}', 'pageSize': 500, 'pageNumber': 1,
                    'filter': f"({cond})({period}>='{today - timedelta(days=300)}')", 'sortColumns': period, 'sortTypes': -1})
                r.raise_for_status()
                data = (r.json().get('result') or {}).get('data') or []
            except (requests.RequestException, ValueError) as e:
                logger.warning(f'[watch_pool] 东财财报日 {name} 失败: {e}')
                continue
            for x in data:
                if x['NOTICE_DATE'] and x['NOTICE_DATE'][:10] <= today.isoformat():
                    k = x['SECURITY_CODE'], x[period][:10]
                    found[k] = min(found.get(k, '9'), x['NOTICE_DATE'][:10])
        for (c, p), day in sorted(found.items()):        # 按报告期升序，最后留下最新一期
            if c in codes:
                out[codes[c]] = (date.fromisoformat(day), f'截至 {p[:7]} 的报告')
    return out


def check_reports() -> dict:
    """查有估值的公司最近一次财报公布日；每天每家一次，页面打开时在后台触发。"""
    ensure_tables()
    if not _lock.acquire(blocking=False):
        return {'checked': 0, 'changed': False, 'failed': []}
    try:
        now = datetime.now()
        rows = {key(r.stock_code): r for r in WatchPool.query.filter(
            WatchPool.deleted_at.is_(None), WatchPool.fair_value.isnot(None)).all()}
        have = {p.code: p for p in WatchPoolReport.query.all()}
        if _tried['at'] is None or now - _tried['at'] > _RETRY:
            _tried.update(at=now, codes=set())
        todo = {c: r for c, r in rows.items() if c not in _tried['codes']
                and (c not in have or now - have[c].ok_at > _CHECK_EVERY)}
        if not todo:
            return {'checked': 0, 'changed': False, 'failed': []}
        far = sorted((c for c, r in todo.items() if r.market != '沪深A股'),
                     key=lambda c: have[c].ok_at if c in have else datetime.min)
        todo = {c: r for c, r in todo.items() if c not in far[_FUTU_BATCH:]}
        _tried['codes'] |= set(todo)
        old = {i: a['due'] for i, a in annotate(rows.values()).items()}
        market = {c: r.market for c, r in todo.items()}
        names = {c: r.company for c, r in todo.items()}
        ids = [r.id for r in rows.values()]
        db.session.commit()                              # 下面要等网络，先放掉数据库连接

        overseas = [(m, c) for c, m in market.items() if m != '沪深A股']
        got = {c: (*v, '富途') for c, v in (_futu_dates(overseas, now.date()) if overseas else {}).items()}
        for c, v in _em_dates([(m, c) for c, m in market.items()], now.date()).items():
            if c not in got or v[0] > got[c][0] + _DRIFT:    # 富途没有，或富途漏了一季（如 CDNS 2026 Q3）
                got[c] = (*v, '东财')

        for c, (day, label, source) in got.items():
            p = db.session.get(WatchPoolReport, c)
            if p is None:
                p = WatchPoolReport(code=c)
                db.session.add(p)
            elif source == '东财' and p.source == '富途' and day <= p.release_date + _DRIFT:
                p.ok_at = now                            # 同一份财报，富途的日期更准，不改
                continue
            p.release_date, p.label, p.source, p.ok_at = day, label, source, now
        db.session.commit()
        new = {i: a['due'] for i, a in annotate(WatchPool.query.filter(WatchPool.id.in_(ids)).all()).items()}
        return {'checked': len(todo), 'changed': new != old, 'failed': [names[c] for c in todo if c not in got]}
    except Exception:
        db.session.rollback()
        raise
    finally:
        _lock.release()
