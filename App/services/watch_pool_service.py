# -*- coding: utf-8 -*-
"""长期研究观察池：Excel 导入、手动增删与页面读取。口径见 models/evaluation/WatchPool.py。"""
import json
import math
import os
import re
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


EXPORT_MARK = '估值日期'              # 只有本页下载的文件主表里有这一列
HISTORY_SHEET = '估值历史'            # 下载时附带，上传时忽略


def parse_workbook(path, with_kind=False):
    """→ (主表行 list[dict], 附表 list[dict][, 是否本页下载的文件])。格式不对直接抛 ValueError，不导入半份。"""
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)

    pool, pool_name, sheets, exported = None, None, [], False
    for ws in wb.worksheets:
        intro, rows = _split_intro(_grid(ws))
        if pool is None and rows and {'市场', '股票代码', '总分(100)'} <= set(rows[0]):
            missing = [h for h in HEADERS if h not in rows[0]]
            if missing:
                raise ValueError(f'工作表「{ws.title}」缺列：{"、".join(missing)}')
            idx = {f: rows[0].index(h) for h, f in HEADERS.items()}
            pool = [{f: r[i] for f, i in idx.items()} for r in rows[1:]]
            pool_name, exported = ws.title, EXPORT_MARK in rows[0]
            sheets.append({'name': ws.title, 'intro': intro, 'rows': [], 'main': True})
        else:
            sheets.append({'name': ws.title, 'intro': intro, 'rows': rows, 'main': False})
    if exported:
        sheets = [s for s in sheets if s['name'] != HISTORY_SHEET]
    if not pool:
        raise ValueError('没找到观察池主表（表头需含 市场 / 股票代码 / 总分(100)）')

    seen = set()
    for r in pool:
        who = r['company'] or r['stock_code'] or '?'
        if not (r['market'] and r['company'] and r['stock_code']):
            raise ValueError(f'「{pool_name}」{who}：市场/公司/股票代码不能为空')
        for k in ('company', 'stock_code', 'industry', 'research_status', *_LONG_TEXT):
            r[k] = None if r[k] is None else str(r[k])
        if r['market'] not in MARKETS:
            raise ValueError(f'{who}：市场只能是 {"、".join(MARKETS)}')
        if '/' not in r['stock_code']:             # A+H 写成「A / H」，原样保留
            try:
                r['stock_code'] = normalize_code(r['market'], r['stock_code'])
            except ValueError as e:
                raise ValueError(f'{who}：{e}')
        if r['stock_code'] in seen:
            raise ValueError(f'股票代码重复：{r["stock_code"]}')
        seen.add(r['stock_code'])
        for k in _NUMERIC:
            if r[k] is not None and not isinstance(r[k], (int, float)):
                raise ValueError(f'{who} 的 {k} 不是数字：{r[k]!r}')
        r['pe_ttm'] = None if r['pe_ttm'] is None else str(r['pe_ttm'])
        if isinstance(r['price_date'], datetime):
            r['price_date'] = r['price_date'].date()
        elif isinstance(r['price_date'], str):
            try:
                r['price_date'] = date.fromisoformat(r['price_date'].replace('/', '-'))
            except ValueError:
                raise ValueError(f'{who} 的最近更新日期看不懂：{r["price_date"]}（应写成 2026-12-24）')
        if r['price'] and not r['price_date']:
            r['price_date'] = date.today()
        try:
            for h, f in HEADERS.items():
                if f in _SCORE_MAX:
                    _number(r, f, h, 0, _SCORE_MAX[f])
                elif f in ('fair_value', 'price', 'buy_high', 'buy_low'):
                    _number(r, f, h, 1e-6)
                elif f in _TEXT_MAX or f in _LONG_TEXT:
                    if len(r[f] or '') > _TEXT_MAX.get(f, 2000):
                        raise ValueError(f'{h}太长（最多 {_TEXT_MAX.get(f, 2000)} 字）')
            _check_buy(r)
        except ValueError as e:
            raise ValueError(f'{who}：{e}')
    sheets.sort(key=lambda s: not s['main'])     # 主表放第一个，其余保持原顺序
    return (pool, sheets, exported) if with_kind else (pool, sheets)


def import_workbook(path, name=None, dry_run=False) -> dict:
    """导入 Excel（同一事务，失败则保留旧数据）。path 可以是文件对象，这时用 name 作文件名。

    - 文件里没有的 Excel 公司移到「已删除」，可恢复；手动添加的始终保留；删除过的仍保持删除。
    - 页面上更新过的现价如果比文件里的日期新，保留新的，不会被旧价盖回去。
    - 新版 Excel：页面上改过的字段，文件里这一格没变就保留页面的，文件也改了则以文件为准。
    - 本页下载的文件（带「估值日期」列）：里面已经是页面上的值，一律以文件为准，等于批量编辑。
    - dry_run：跑完整个流程再回滚，只返回会改什么。
    """
    from App.services import watch_pool_review as review
    pool, sheets, exported = parse_workbook(path, with_kind=True)
    ensure_tables()
    fname, now = (name or os.path.basename(path))[-200:], datetime.now()
    rows = WatchPool.query.order_by(WatchPool.seq).all()
    in_file = {c for r in pool for c in _codes(r['stock_code'])}
    matched = [r for r in rows if _codes(r.stock_code) & in_file]
    missing = [r for r in rows if r.source == 'excel' and r not in matched]
    removed = [r.company for r in missing if not r.deleted_at]
    kept = [r for r in rows if r.source == 'manual' and r not in matched]
    old = {c: r for r in matched for c in _codes(r.stock_code)}
    res = {k: [] for k in ('added', 'manual_replaced', 'still_deleted', 'price_kept', 'edit_kept', 'edit_replaced', 'changes')}

    new_rows = []
    for i, r in enumerate(pool):
        was = next((old[c] for c in sorted(_codes(r['stock_code'])) if c in old), None)
        before = json.loads(was.edits or '{}') if was and was.source == 'excel' else {}
        source, edits = 'excel', {}
        if exported:
            source = was.source if was else 'manual'
            if source == 'excel':                   # 与页面编辑同一套记法：{字段: 最初 Excel 的值}
                for f in EDITABLE:
                    if f not in ('price', 'pe_ttm'):
                        orig = before.get(f, getattr(was, f))
                        if not _same(r[f], orig):
                            edits[f] = orig
        elif before:
            edits = {f: v for f, v in before.items() if _same(r[f], v)}
            if any(not _same(r[f], getattr(was, f)) for f in set(before) - set(edits)):
                res['edit_replaced'].append(r['company'])
            if edits:
                res['edit_kept'].append(r['company'])
                r.update({f: getattr(was, f) for f in edits})
        r['price_note'] = None
        if was and was.price and was.price_date and r['price_date']:
            if was.price_date > r['price_date']:
                r.update({k: getattr(was, k) for k in ('price', 'price_date', 'price_note', 'from_high')},
                         pe_ttm=was.pe_ttm if r['pe_ttm'] else None)     # Excel 特意留空的 PE 仍留空
                res['price_kept'].append(r['company'])
            elif was.price_date == r['price_date'] and _same(was.price, r['price']):
                r['price_note'] = was.price_note
        # 公式列重新算：在 Excel 里改了数字也不用管旁边的公式
        # 人工写的结论（旧笔记，须先重估）：估值没变就看页面，复核过的不会又变回去；估值变了看新 Excel
        verdict = r['verdict']
        _derive(r)
        if was and _same(was.fair_value, r['fair_value']) and _same(was.buy_high, r['buy_high']):
            verdict = was.verdict
        elif was and exported:
            verdict = None                          # 下载的文件里改了估值，就是重估过了
        if verdict and verdict not in _AUTO_VERDICTS:
            r['verdict'] = verdict

        if was is None:
            res['added'].append(r['company'])
        else:
            if was.deleted_at:
                res['still_deleted'].append(r['company'])
            elif was.source == 'manual' and source == 'excel':
                res['manual_replaced'].append(was.company)
            diff = [{'label': h, 'old': _text(getattr(was, f)), 'new': _text(r[f])} for h, f in HEADERS.items()
                    if f not in ('total_score', 'rank_all', 'rank_market', 'priority', 'mos') and not _same(getattr(was, f), r[f])]
            if diff and not was.deleted_at:
                res['changes'].append({'company': r['company'], 'diff': diff})
        new_rows.append(WatchPool(seq=i, source=source, deleted_at=was.deleted_at if was else None,
                                  edits=json.dumps(edits, ensure_ascii=False) if edits else None, **r))
    manual_kept = [r.company for r in kept if not r.deleted_at]
    try:
        for r in matched:
            db.session.delete(r)
        db.session.flush()                         # 先删后插，避免撞 stock_code 唯一键
        db.session.add_all(new_rows)
        for i, r in enumerate([*kept, *missing]):
            r.seq = len(pool) + i
        for r in missing:
            r.deleted_at = r.deleted_at or now
        WatchPoolSheet.query.delete()
        for i, s in enumerate(sheets):
            db.session.add(WatchPoolSheet(
                seq=i, name=s['name'], source_file=fname, imported_at=now,
                intro=json.dumps(s['intro'], ensure_ascii=False, default=_json_default),
                rows_json=json.dumps(s['rows'], ensure_ascii=False, default=_json_default)))
        revalued = review.record_changed(new_rows, now.date())
        db.session.flush()
        db.session.rollback() if dry_run else db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return {'count': len(pool), 'sheets': [s['name'] for s in sheets], 'removed': removed,
            'manual_kept': manual_kept, 'revalued': revalued, **res}


def _text(v):
    if isinstance(v, date):
        return v.isoformat()
    return f'{v:.10g}' if isinstance(v, float) else v


# ---------------------------------------------------------------- 手动添加 / 删除 / 恢复

MARKETS = ('美股', '港股', '沪深A股')
_SCORE_MAX = dict(zip(_SCORES, (25, 20, 20, 20, 15)))
_TEXT_MAX = {'industry': 50, 'company': 100, 'research_status': 20, 'pe_ttm': 20}
_LONG_TEXT = ('moat', 'growth_watch', 'risks', 'notes')


def _codes(stock_code) -> set:
    """'300750.SZ / 3750.HK' → {'300750.SZ', '3750.HK'}，用来判断是不是同一家。"""
    return {c.strip().upper() for c in stock_code.split('/') if c.strip()}


def normalize_code(market, raw) -> str:
    """按市场规整成与 Excel 一致的写法：600519.SH / 0700.HK / BRK.B。"""
    s = str(raw or '').strip().upper()
    if market == '沪深A股':
        m = re.fullmatch(r'(?:SH|SZ|BJ)?(\d{6})(?:\.(?:SH|SZ|BJ))?', s)
        if not m:
            raise ValueError('A 股代码应为 6 位数字，如 600519')
        c = m.group(1)
        suffix = {'6': 'SH', '0': 'SZ', '3': 'SZ', '4': 'BJ', '8': 'BJ', '9': 'BJ'}.get(c[0])
        if not suffix:
            raise ValueError(f'{c} 不是 A 股股票代码')
        return f'{c}.{suffix}'
    if market == '港股':
        m = re.fullmatch(r'(?:HK\.?)?(\d{1,5})(?:\.HK)?', s)
        if not m or not int(m.group(1)):
            raise ValueError('港股代码应为数字，如 0700')
        return f'{int(m.group(1)):04d}.HK'
    if market == '美股':
        from App.utils.market import us_symbol
        sym = us_symbol(s)
        if not sym or sym.startswith('.'):
            raise ValueError('美股代码应为字母，如 MSFT 或 BRK.B')
        return sym
    raise ValueError(f'市场只能是 {"、".join(MARKETS)}')


def _number(data, key, label, lo=None, hi=None):
    v = data.get(key)
    if v is None or str(v).strip() == '':
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError(f'{label}要填数字')
    if not math.isfinite(v) or (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ValueError(f'{label}超出范围' + (f'（{lo}–{hi}）' if hi is not None else '，应大于 0'))
    return v


def _local_quote(market, code):
    """本地已有的 (名称, 最新收盘, 日期)；没有的项为 None。"""
    if market == '沪深A股':
        from App.models.data.StockDaily import StockDaily
        from App.models.data.basic_info import StockInfo
        c = code.split('.')[0]
        info = StockInfo.query.filter_by(code=c).first()
        d = StockDaily.query.filter_by(stock_code=c).order_by(StockDaily.date.desc()).first()
        return info and info.name, d and d.close, d and d.date
    if market == '美股':
        from App.models.data.UsStock import UsStock
        from App.services.us_profile_service import load_daily
        UsStock.ensure_table()
        s = UsStock.query.filter_by(symbol=code).first()
        d = load_daily(code)
        if d.empty:
            return s and s.name, None, None
        return s and s.name, float(d.iloc[-1]['close']), d.iloc[-1]['day']
    return None, None, None


def _derive(r: dict):
    """公式列，与 Excel 主表的公式一致。"""
    scores = [r[k] for k in _SCORES]
    t = r['total_score'] = sum(scores) if None not in scores else None
    r['priority'] = ('待评估' if t is None else '核心研究' if t >= 85 else '重点跟踪' if t >= 75
                     else '普通观察' if t >= 65 else '降低优先级')
    r['mos'], r['verdict'] = valuation(r['fair_value'], r['price'], r['buy_high'])


def _same(a, b) -> bool:
    if isinstance(a, str) and isinstance(b, str):      # Excel 会把换行统一成 \n
        return a.replace('\r\n', '\n') == b.replace('\r\n', '\n')
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 1e-6
    return (a or None) == (b or None) if not isinstance(a, (int, float)) and not isinstance(b, (int, float)) else False


def _recalc(r: dict, changed: set):
    """改了哪些字段就重算哪些公式列；没动估值时，人工写的估值结论保留。"""
    mos, verdict = r['mos'], r['verdict']
    if changed & set(_SCORES):
        _derive(r)
        r['mos'], r['verdict'] = mos, verdict
    if changed & {'fair_value', 'buy_high'}:
        r['mos'], r['verdict'] = valuation(r['fair_value'], r['price'], r['buy_high'])
    elif 'price' in changed:
        revalue(r)


def valuation(fair, price, buy, high=None):
    """→ (安全边际, 估值结论)。high = 乐观价值，只有核心估值附表用，超过即「高估」。"""
    mos = 1 - price / fair if fair and price else None
    if not (fair and price and buy):
        return mos, None
    return mos, ('进入买入区' if price <= buy else '接近买入区' if price <= buy * 1.1
                 else '合理，等待' if price <= fair * 1.05
                 else '偏贵' if high is None or price <= high else '高估')


_AUTO_VERDICTS = ('进入买入区', '接近买入区', '合理，等待', '偏贵')


def revalue(r: dict):
    """现价变了以后重算；「旧笔记，须先重估」这类人工写的结论保留。"""
    mos, verdict = valuation(r['fair_value'], r['price'], r['buy_high'])
    r['mos'] = mos
    if r['verdict'] is None or r['verdict'] in _AUTO_VERDICTS:
        r['verdict'] = verdict


EDITABLE = (*_TEXT_MAX, *_LONG_TEXT, *_SCORES, 'fair_value', 'price', 'buy_high', 'buy_low')


def _parse(data, k):
    if k in _TEXT_MAX or k in _LONG_TEXT:
        v = str(data.get(k) or '').strip() or None
        if v and len(v) > _TEXT_MAX.get(k, 2000):
            raise ValueError(f'内容太长（最多 {_TEXT_MAX.get(k, 2000)} 字）：{v[:20]}…')
        return v
    label = next(h for h, f in HEADERS.items() if f == k)
    return _number(data, k, label, 0, _SCORE_MAX[k]) if k in _SCORE_MAX else _number(data, k, label, 1e-6)


def _check_buy(r):
    if r['buy_high'] and r['buy_low'] and r['buy_low'] > r['buy_high']:
        raise ValueError('买入价下限不能高于上限')
    if r['fair_value'] and r['buy_high'] and r['buy_high'] > r['fair_value']:
        raise ValueError('买入价上限不能高于合理价值')


def update_row(row_id: int, data: dict) -> dict:
    """修改一家公司，只处理 data 里带的字段。市场和代码不能改（删掉重新添加）。"""
    ensure_tables()
    row = db.session.get(WatchPool, row_id)
    if row is None or row.deleted_at:
        raise ValueError('这条记录已不存在或已删除，请刷新页面')
    bad = set(data) - set(EDITABLE)
    if bad:
        raise ValueError(f'不能修改：{"、".join(sorted(bad))}')
    new = {k: _parse(data, k) for k in data}
    new = {k: v for k, v in new.items() if not _same(v, getattr(row, k))}
    if not new:
        return row.to_dict()
    if 'company' in new and not new['company']:
        raise ValueError('公司名不能为空')
    if 'price' in new and not new['price']:
        raise ValueError('现价不能清空')
    r = {k: getattr(row, k) for k in WatchPool.FIELDS}
    r.update(new)
    if set(new) & {'fair_value', 'buy_high', 'buy_low'}:
        _check_buy(r)
    if 'price' in new:
        r['price_date'], row.price_note = date.today(), None
    _recalc(r, set(new))
    if row.source == 'excel':                      # 现价 / PE 按日期决定谁新，不记在这里
        before = json.loads(row.edits or '{}')
        for k in set(new) - {'price', 'pe_ttm'}:
            before.setdefault(k, getattr(row, k))
            if _same(new[k], before[k]):           # 又改回 Excel 的值，不算改过
                del before[k]
        row.edits = json.dumps(before, ensure_ascii=False) if before else None
    for k, v in r.items():
        setattr(row, k, v)
    if set(new) & {'fair_value', 'buy_high', 'buy_low'} and row.fair_value:
        from App.services.watch_pool_review import record
        record(row, '估值')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return row.to_dict()


def add_manual(data: dict) -> dict:
    ensure_tables()
    market = data.get('market')
    code = normalize_code(market, data.get('stock_code'))
    row = None
    for x in WatchPool.query.all():
        if code not in _codes(x.stock_code):
            continue
        if not x.deleted_at:
            raise ValueError(f'{x.company}（{x.stock_code}）已经在观察池里')
        if x.source == 'excel':
            raise ValueError(f'{x.company}（{x.stock_code}）之前被删除过，请到「已删除」里恢复')
        row = x                                    # 删过的手动记录：用这次填的内容覆盖

    r = {k: None for k in WatchPool.FIELDS}
    r.update(market=market, stock_code=code, list_type='手动添加')
    r.update({k: _parse(data, k) for k in EDITABLE})
    _check_buy(r)
    r['price_date'] = date.today() if r['price'] else None
    if not r['company'] or not r['price']:
        name, close, day = _local_quote(market, code)
        r['company'] = r['company'] or name
        if not r['price'] and close:
            r['price'], r['price_date'] = float(close), day
    if not r['company']:
        raise ValueError('本地没有这只股票的名称，请填写公司名')
    r['research_status'] = r['research_status'] or '未开始'
    _derive(r)

    if row is None:
        row = WatchPool()
        db.session.add(row)
    for k, v in r.items():
        setattr(row, k, v)
    row.source, row.deleted_at = 'manual', None
    with db.session.no_autoflush:
        row.seq = (db.session.query(db.func.max(WatchPool.seq)).scalar() or 0) + 1
    if row.fair_value:
        from App.services.watch_pool_review import record
        record(row, '估值')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return row.to_dict()


def set_deleted(row_id: int, deleted: bool) -> dict:
    ensure_tables()
    row = db.session.get(WatchPool, row_id)
    if row is None:
        raise ValueError('这条记录已不存在，请刷新页面')
    if bool(row.deleted_at) != deleted:
        row.deleted_at = datetime.now() if deleted else None
        db.session.commit()
    return row.to_dict()


def _rank(rows):
    """按总分现算排名（同分同名次，与 Excel RANK 一致），增删后不会断号。"""
    for r in rows:
        t = r['total_score']
        better = [x for x in rows if t is not None and x['total_score'] is not None and x['total_score'] > t]
        r['rank_all'] = None if t is None else len(better) + 1
        r['rank_market'] = None if t is None else sum(x['market'] == r['market'] for x in better) + 1


def _live_code(row, us_active):
    """能打开 /stock/live 的代码：A 股取 6 位代码；美股只限本地已维护的；港股没有数据。"""
    first = row.stock_code.split('/')[0].strip()
    if row.market == '沪深A股':
        return first.split('.')[0]
    if row.market == '美股' and first in us_active:
        return first
    return None


def _sync_sheet(sheet: dict, price: dict) -> dict:
    """「核心14家估值」附表里由现价算出来的列，跟着主表的现价走（公式同 Excel）。"""
    head = sheet['rows'][0] if sheet['rows'] else []
    need = ('代码', '现价', '现价对应PE', '合理价值(中性)', '乐观价值', '买入价上限', '安全边际', '距买入价上限', '结论')
    if not all(h in head for h in need):
        return sheet
    code, px, pe, fair, high, buy, mos, dist, verdict = (head.index(h) for h in need)
    for r in sheet['rows'][1:]:
        new, old = price.get(r[code]), r[px]
        if not new or not old or new == old:
            continue
        r[px] = new
        if r[pe]:
            r[pe] *= new / old
        r[mos], r[verdict] = valuation(r[fair], new, r[buy], r[high])
        r[dist] = r[buy] / new - 1 if r[buy] else None
    return sheet


def load_page() -> dict:
    ensure_tables()
    from App.models.data.UsStock import UsStock
    UsStock.ensure_table()
    us_active = {s for (s,) in db.session.query(UsStock.symbol).filter(UsStock.is_active.is_(True)).all()}
    from App.services.watch_pool_review import annotate
    recs = WatchPool.query.order_by(WatchPool.seq, WatchPool.id).all()
    extra = annotate(recs)
    rows = [dict(r.to_dict(), live_code=_live_code(r, us_active), **extra[r.id]) for r in recs]
    price = {r['stock_code']: r['price'] for r in rows}
    deleted = [r for r in rows if r['deleted_at']]
    rows = [r for r in rows if not r['deleted_at']]
    _rank(rows)
    sheets = WatchPoolSheet.query.order_by(WatchPoolSheet.seq).all()
    meta = {'source_file': sheets[0].source_file,
            'imported_at': sheets[0].imported_at.strftime('%Y-%m-%d %H:%M')} if sheets else None
    return {'rows': rows, 'deleted': deleted, 'meta': meta, 'sheets': [_sync_sheet(s.to_dict(), price) for s in sheets]}
