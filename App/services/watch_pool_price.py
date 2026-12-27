# -*- coding: utf-8 -*-
"""观察池「更新现价」：手动触发，一次刷新全部在池公司的现价 / PE / 距52周高点，并重算估值。

主数据源是腾讯行情 qt.gtimg.cn：一个接口同时覆盖美股、港股、A 股，且带 PE 和 52 周最高
（2026-12-27 与 Excel 96 家逐一核对，价格、52 周高点全部一致，PE 只有 Excel 特意留空的 SpaceX 不同）。
取不到的用本地最新收盘价兜底，本地也没有更新的就保留旧价。

字段下标（~ 分隔）：3 现价，6 成交量，30 时间（当地），39 PE(TTM，亏损为负)，
52 周最高：美股/港股 48，A 股 67（A 股的 47/48 是涨跌停价，别用错）。
"""
import logging
import re
from datetime import datetime, time, timedelta, timezone

import requests

from App.exts import db
from App.models.evaluation.WatchPool import WatchPool, ensure_tables
from App.services.watch_pool_service import _local_quote, revalue

logger = logging.getLogger(__name__)

_URL = 'https://qt.gtimg.cn/q='
_BATCH = 60
_CLOSE = {'沪深A股': time(15, 5), '港股': time(16, 10), '美股': time(16, 5)}   # 留几分钟给收盘竞价


def _first(stock_code):
    """A+H 只取第一个（A 股）代码，与 Excel 口径一致。"""
    return stock_code.split('/')[0].strip()


def quote_symbol(market, stock_code) -> str:
    code = _first(stock_code)
    if market == '美股':
        return 'us' + code
    num, _, ex = code.partition('.')
    return 'hk' + num.zfill(5) if market == '港股' else ex.lower() + num


def _market_now(market) -> datetime:
    if market == '美股':
        from App.services.us_maint_service import now_et
        return now_et().replace(tzinfo=None)
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def fetch_quotes(symbols) -> dict:
    """→ {symbol: 字段列表}。某一批失败只影响那一批，不抛。"""
    out = {}
    for i in range(0, len(symbols), _BATCH):
        try:
            r = requests.get(_URL + ','.join(symbols[i:i + _BATCH]), timeout=10)
            r.raise_for_status()
            for m in re.finditer(r'v_([\w.]+)="([^"]*)"', r.content.decode('gbk', 'replace')):
                out[m.group(1)] = m.group(2).split('~')
        except requests.RequestException as e:
            logger.warning(f'[watch_pool] 腾讯行情第 {i // _BATCH + 1} 批失败: {e}')
    return out


def parse_quote(market, f, now) -> dict:
    """字段列表 → 价格 dict；数据不可用抛 ValueError（给用户看的原因）。"""
    try:
        price, volume = float(f[3]), float(f[6])
        at = datetime.strptime(re.sub(r'\D', '', f[30])[:14], '%Y%m%d%H%M%S')
        pe, high = float(f[39] or 0), float(f[67 if market == '沪深A股' else 48] or 0)
    except (IndexError, ValueError):
        raise ValueError('行情格式不对')
    if price <= 0:
        raise ValueError('没有报价')
    today = at.date() == now.date()
    if today and volume <= 0:                      # 开盘前 / 停牌：价格其实是昨收，不能记成今天的
        raise ValueError('今天还没有成交')
    return {'price': price, 'price_date': at.date(),
            'price_note': f'盘中 {at:%H:%M}' if today and now.time() < _CLOSE[market] else None,
            'pe_ttm': '亏损' if pe < 0 else f'{round(pe, 1):g}' if pe else None,
            'from_high': round(min(price / high - 1, 0), 4) if high > 0 else None}


def _from_local(r: WatchPool):
    """本地最新收盘价；比现有的新才用。PE、距高点按股价比例推算。"""
    _, close, day = _local_quote(r.market, _first(r.stock_code))
    if not close or not day or (r.price_date and day <= r.price_date):
        return None
    close, k = float(close), float(close) / r.price if r.price else None
    q = {'price': close, 'price_date': day, 'price_note': None, 'pe_ttm': r.pe_ttm, 'from_high': r.from_high}
    if k:
        try:
            q['pe_ttm'] = f'{round(float(r.pe_ttm) * k, 1):g}'
        except (TypeError, ValueError):
            pass                                   # 空 / 亏损
        if r.from_high is not None:
            q['from_high'] = round(min((1 + r.from_high) * k - 1, 0), 4)
    return q


def refresh_prices() -> dict:
    ensure_tables()
    rows = WatchPool.query.filter(WatchPool.deleted_at.is_(None)).order_by(WatchPool.seq).all()
    if not rows:
        raise ValueError('观察池里没有公司')
    sym = {r.id: quote_symbol(r.market, r.stock_code) for r in rows}
    quotes = fetch_quotes(list(sym.values()))
    now = {m: _market_now(m) for m in {r.market for r in rows}}
    res = {'updated': 0, 'same': 0, 'local': [], 'failed': [], 'intraday': [], 'jumps': [], 'verdicts': []}
    for r in rows:
        try:
            if sym[r.id] not in quotes:
                raise ValueError('行情源没有返回')
            q = parse_quote(r.market, quotes[sym[r.id]], now[r.market])
        except ValueError as e:
            try:
                q = _from_local(r)
            except Exception:
                logger.exception(f'[watch_pool] {r.stock_code} 读取本地日线失败')
                q = None
            if q is None:
                res['failed'].append(f'{r.company}（{e}）')
                continue
            res['local'].append(r.company)
        if q['price_note']:
            res['intraday'].append(r.company)
        if r.price_date and q['price_date'] < r.price_date:
            res['same'] += 1                       # 手动填的价比行情新，不倒退
            continue
        if q['pe_ttm'] is None or (r.source == 'excel' and r.pe_ttm is None):
            q['pe_ttm'] = r.pe_ttm                 # Excel 特意留空的（如 SpaceX「PE 无参考意义」）不填
        if q['from_high'] is None:
            q['from_high'] = r.from_high
        if r.price and abs(q['price'] / r.price - 1) > 0.3:
            res['jumps'].append(f'{r.company}（{r.price:g} → {q["price"]:g}）')
        moved = q['price'] != r.price or q['price_date'] != r.price_date or q['price_note'] != r.price_note
        res['updated' if moved else 'same'] += 1
        before = r.verdict
        d = {'fair_value': r.fair_value, 'buy_high': r.buy_high, 'verdict': r.verdict, **q}
        revalue(d)
        for k in (*q, 'mos', 'verdict'):
            setattr(r, k, d[k])
        if before != r.verdict:
            res['verdicts'].append(f'{r.company} {before or "无"} → {r.verdict or "无"}')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return res
