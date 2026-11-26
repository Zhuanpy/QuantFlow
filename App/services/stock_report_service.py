"""个股分析报告的读写。口径见 models/evaluation/StockReport.py。

写：scripts/Others/save_stock_report.py → save()
读：/stock/api/<code>/reports → list_for_stock()
"""
import json
from datetime import date, datetime

from App.exts import db
from App.models.data.StockDaily import StockDaily
from App.models.evaluation.StockReport import StockReport, REPORT_TYPES, VERDICTS

_FLOAT_FIELDS = ('price_at', 'fair_low', 'fair_mid', 'fair_high', 'mos_required', 'buy_below')


def _parse_date(v):
    if isinstance(v, date):
        return v
    return datetime.strptime(str(v).strip()[:10], '%Y-%m-%d').date()


def save(meta: dict, content_md: str) -> dict:
    """新增或覆盖一份报告。同一 (stock_code, report_type, as_of_date) 视为同一份，重存即更新。"""
    StockReport.ensure_table()
    code = (meta.get('stock_code') or '').strip()
    if not code:
        raise ValueError('缺 stock_code')
    if not (content_md or '').strip():
        raise ValueError('报告正文为空')
    if not meta.get('title'):
        raise ValueError('缺 title')
    rtype = meta.get('report_type') or 'valuation'
    if rtype not in REPORT_TYPES:
        raise ValueError(f'report_type 只能是 {REPORT_TYPES}')
    verdict = meta.get('verdict')
    if verdict is not None and verdict not in VERDICTS:
        raise ValueError(f'verdict 只能是 {VERDICTS}')
    as_of = _parse_date(meta.get('as_of_date') or date.today())

    row = (StockReport.query
           .filter_by(stock_code=code, report_type=rtype, as_of_date=as_of)
           .first())
    if row is None:
        row = StockReport(stock_code=code, report_type=rtype, as_of_date=as_of)
        db.session.add(row)

    row.stock_name = meta.get('stock_name') or row.stock_name or code
    row.title = meta['title']
    row.basis_report = meta.get('basis_report')
    row.report_period = _parse_date(meta['report_period']) if meta.get('report_period') else None
    row.mos_reason = meta.get('mos_reason')
    for k in _FLOAT_FIELDS:
        v = meta.get(k)
        setattr(row, k, float(v) if v is not None else None)
    # 买入价上限：没给就按 fair_mid × (1 − mos_required) 推出
    if row.buy_below is None and row.fair_mid and row.mos_required is not None:
        row.buy_below = round(row.fair_mid * (1 - row.mos_required), 2)
    if row.mos_required is not None and not (0 <= row.mos_required < 1):
        raise ValueError('mos_required 应在 0~1 之间（如 0.3 表示 30%）')
    row.verdict = verdict
    row.is_retrospective = bool(meta.get('is_retrospective'))
    row.summary = meta.get('summary')
    row.sources = json.dumps(meta.get('sources') or [], ensure_ascii=False)
    row.author = meta.get('author')
    row.content_md = content_md
    db.session.commit()
    return row.to_dict(with_content=False)


def _latest_close(code, until=None):
    """最新收盘价（replay 视角传 until，取那天及之前的最后一根）。"""
    q = StockDaily.query.filter(StockDaily.stock_code == code)
    if until is not None:
        q = q.filter(StockDaily.date <= until)
    r = q.order_by(StockDaily.date.desc()).first()
    return (float(r.close), r.date.isoformat()) if r and r.close is not None else (None, None)


def list_for_stock(code: str, as_of=None) -> dict:
    """该股全部报告（as_of_date 倒序）+ 现价，用于算「当时判断 vs 现在价格」。

    as_of：回放视角的日期，只返回那天及之前做的分析 —— 时光机里不该看到未来的报告。
    """
    StockReport.ensure_table()
    q = StockReport.query.filter(StockReport.stock_code == code)
    until = _parse_date(as_of) if as_of else None
    if until is not None:
        q = q.filter(StockReport.as_of_date <= until)
    rows = q.order_by(StockReport.as_of_date.desc(), StockReport.id.desc()).all()
    price, price_date = _latest_close(code, until)
    return {'current_price': price, 'price_date': price_date,
            'prices': _price_series(code, rows[-1].as_of_date if rows else None, until),
            'reports': [r.to_dict() for r in rows]}


def _price_series(code, first_as_of, until=None, lead_days=90):
    """图表用日收盘：从最早一份报告前 lead_days 天起，看清判断前后的走势。"""
    if first_as_of is None:
        return []
    from datetime import timedelta
    q = StockDaily.query.filter(StockDaily.stock_code == code,
                                StockDaily.date >= first_as_of - timedelta(days=lead_days))
    if until is not None:
        q = q.filter(StockDaily.date <= until)
    return [{'date': r.date.isoformat(), 'close': float(r.close)}
            for r in q.order_by(StockDaily.date.asc()).all() if r.close is not None]
