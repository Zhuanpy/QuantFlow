# -*- coding: utf-8 -*-
"""长期研究观察池：Excel 导入与页面读取。口径见 models/evaluation/WatchPool.py。"""
import json
import os
from datetime import date, datetime

from App.exts import db
from App.models.evaluation.WatchPool import WatchPool, WatchPoolSheet, ensure_tables

# Excel 表头 → 字段。按表头名取列，不依赖列的位置。
HEADERS = {
    '市场': 'market', '行业/板块': 'industry', '公司': 'company', '股票代码': 'stock_code',
    '总分(100)': 'total_score', '总排名': 'rank_all', '市场内排名': 'rank_market', '研究优先级': 'priority',
    '核心护城河/竞争优势': 'moat', '长期增长观察点': 'growth_watch', '主要研究风险/待验证事项': 'risks',
    '护城河(25)': 'score_moat', '企业文化(20)': 'score_culture', '未来增长(20)': 'score_growth',
    '财务质量(20)': 'score_finance', '品牌价值(15)': 'score_brand', '研究状态': 'research_status',
    '合理价值/股': 'fair_value', '现价': 'price', '安全边际': 'mos', '买入价上限': 'buy_high',
    '买入价下限': 'buy_low', '估值结论': 'verdict', 'PE(TTM)': 'pe_ttm', '距52周高点': 'from_high',
    '最近更新日期': 'price_date', '个人研究备注': 'notes', '名单分类': 'list_type',
}
_SCORES = ('score_moat', 'score_culture', 'score_growth', 'score_finance', 'score_brand')
_NUMERIC = _SCORES + ('total_score', 'rank_all', 'rank_market', 'fair_value', 'price', 'mos',
                      'buy_high', 'buy_low', 'from_high')


def _clean(v):
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, float):
        return round(v, 6)          # 去掉 399.59999999999997 这类浮点尾巴
    return v


def _grid(ws):
    """工作表 → 二维列表，去掉尾部空列与全空行。"""
    rows = [[_clean(v) for v in r] for r in ws.iter_rows(values_only=True)]
    rows = [r for r in rows if any(v is not None for v in r)]
    width = max((i + 1 for r in rows for i, v in enumerate(r) if v is not None), default=0)
    return [r[:width] for r in rows]


def _split_intro(rows):
    """表头前只有一格有内容的行是标题/说明。"""
    i = 0
    while i < len(rows) and sum(v is not None for v in rows[i]) == 1:
        i += 1
    return [next(v for v in r if v is not None) for r in rows[:i]], rows[i:]


def _json_default(v):
    if isinstance(v, (datetime, date)):
        return v.strftime('%Y-%m-%d')
    raise TypeError(f'无法序列化 {type(v)}')


def parse_workbook(path):
    """→ (主表行 list[dict], 附表 list[dict])。格式不对直接抛 ValueError，不导入半份。"""
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)

    pool, pool_name, sheets = None, None, []
    for ws in wb.worksheets:
        intro, rows = _split_intro(_grid(ws))
        if pool is None and rows and {'市场', '股票代码', '总分(100)'} <= set(rows[0]):
            missing = [h for h in HEADERS if h not in rows[0]]
            if missing:
                raise ValueError(f'工作表「{ws.title}」缺列：{"、".join(missing)}')
            idx = {f: rows[0].index(h) for h, f in HEADERS.items()}
            pool = [{f: r[i] for f, i in idx.items()} for r in rows[1:]]
            pool_name = ws.title
            sheets.append({'name': ws.title, 'intro': intro, 'rows': [], 'main': True})
        else:
            sheets.append({'name': ws.title, 'intro': intro, 'rows': rows, 'main': False})
    if not pool:
        raise ValueError('没找到观察池主表（表头需含 市场 / 股票代码 / 总分(100)）')

    seen = set()
    for r in pool:
        who = r['company'] or r['stock_code'] or '?'
        if not (r['market'] and r['company'] and r['stock_code']):
            raise ValueError(f'「{pool_name}」{who}：市场/公司/股票代码不能为空')
        r['stock_code'] = str(r['stock_code'])
        if r['stock_code'] in seen:
            raise ValueError(f'股票代码重复：{r["stock_code"]}')
        seen.add(r['stock_code'])
        for k in _NUMERIC:
            if r[k] is not None and not isinstance(r[k], (int, float)):
                raise ValueError(f'{who} 的 {k} 不是数字：{r[k]!r}')
        # 公式列靠 Excel 存下的计算结果；用程序改过又没在 Excel 里重新保存时会是空的
        if r['total_score'] is None and all(r[k] is not None for k in _SCORES):
            raise ValueError(f'{who} 五项评分齐全但总分为空：公式没有计算结果，请用 Excel 打开保存一次再导入')
        r['pe_ttm'] = None if r['pe_ttm'] is None else str(r['pe_ttm'])
        if isinstance(r['price_date'], datetime):
            r['price_date'] = r['price_date'].date()
    sheets.sort(key=lambda s: not s['main'])     # 主表放第一个，其余保持原顺序
    return pool, sheets


def import_workbook(path) -> dict:
    """整份替换（同一事务，失败则保留旧数据）。"""
    pool, sheets = parse_workbook(path)
    ensure_tables()
    fname, now = os.path.basename(path), datetime.now()
    old = {c for (c,) in db.session.query(WatchPool.stock_code).all()}
    try:
        WatchPool.query.delete()
        WatchPoolSheet.query.delete()
        for i, r in enumerate(pool):
            db.session.add(WatchPool(seq=i, **r))
        for i, s in enumerate(sheets):
            db.session.add(WatchPoolSheet(
                seq=i, name=s['name'], source_file=fname, imported_at=now,
                intro=json.dumps(s['intro'], ensure_ascii=False, default=_json_default),
                rows_json=json.dumps(s['rows'], ensure_ascii=False, default=_json_default)))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    new = {r['stock_code'] for r in pool}
    return {'count': len(pool), 'sheets': [s['name'] for s in sheets],
            'added': sorted(new - old), 'removed': sorted(old - new)}


def _live_code(row, us_active):
    """能打开 /stock/live 的代码：A 股取 6 位代码；美股只限本地已维护的；港股没有数据。"""
    first = row.stock_code.split('/')[0].strip()
    if row.market == '沪深A股':
        return first.split('.')[0]
    if row.market == '美股' and first in us_active:
        return first
    return None


def load_page() -> dict:
    ensure_tables()
    from App.models.data.UsStock import UsStock
    UsStock.ensure_table()
    us_active = {s for (s,) in db.session.query(UsStock.symbol).filter(UsStock.is_active.is_(True)).all()}
    rows = [dict(r.to_dict(), live_code=_live_code(r, us_active))
            for r in WatchPool.query.order_by(WatchPool.seq).all()]
    sheets = WatchPoolSheet.query.order_by(WatchPoolSheet.seq).all()
    meta = {'source_file': sheets[0].source_file,
            'imported_at': sheets[0].imported_at.strftime('%Y-%m-%d %H:%M')} if sheets else None
    return {'rows': rows, 'meta': meta, 'sheets': [s.to_dict() for s in sheets]}
