# -*- coding: utf-8 -*-
"""美股维护清单：EBK 导入 / 管理 / 本地数据概况。

EBK（通达信自选股导出）格式：UTF-8(带 BOM) 或 GBK，每行 `市场#代码`。
  - 31（部分版本 74）= 美股；指数带点：31#.SPX / 31#.IXIC / 31#.DJI
  - 其它市场（0/1/2 沪深北等）忽略并在预览里列出，不静默吞掉
导入分两步：先 preview 看「新增 / 已有 / 重新启用 / 文件里没有」，确认后 apply。
  - merge（合并）：只新增、重新启用，不动文件里没有的
  - sync（同步）：另把文件里没有的停用 —— 只停用不删，已下载的数据和备注都保留
"""
from __future__ import annotations

import logging
from datetime import datetime

from App.exts import db
from App.models.data.UsStock import UsStock, KIND_INDEX, KIND_STOCK

logger = logging.getLogger(__name__)

US_MARKETS = {'31', '74'}


# ---------------------------------------------------------------- 解析

def _decode(raw: bytes) -> str:
    for enc in ('utf-8-sig', 'gbk', 'utf-16'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def futu_code_of(symbol: str) -> str:
    from App.services.us_data_futu import normalize
    return normalize(symbol)


def parse_ebk(raw) -> dict:
    """返回 {items:[{symbol, futu_code, kind}], ignored:[{line, reason}]}，按文件顺序、去重。"""
    text = _decode(raw) if isinstance(raw, (bytes, bytearray)) else str(raw or '')
    items, ignored, seen = [], [], set()
    for ln in text.splitlines():
        line = ln.strip().lstrip('﻿')
        if not line:
            continue
        if '#' in line:
            mkt, sym = line.split('#', 1)
            mkt, sym = mkt.strip(), sym.strip().upper()
            if mkt not in US_MARKETS:
                ignored.append({'line': line, 'reason': f'市场代码 {mkt} 不是美股（美股为 31）'})
                continue
        else:
            sym = line.upper()             # 也接受直接粘贴的纯代码
        if not sym or any(c.isspace() for c in sym):
            ignored.append({'line': line, 'reason': '代码为空或含空格'})
            continue
        if sym in seen:
            ignored.append({'line': line, 'reason': '文件内重复'})
            continue
        seen.add(sym)
        items.append({'symbol': sym, 'futu_code': futu_code_of(sym),
                      'kind': KIND_INDEX if sym.startswith('.') else KIND_STOCK})
    return {'items': items, 'ignored': ignored}


# ---------------------------------------------------------------- 导入

def preview(items: list) -> dict:
    UsStock.ensure_table()
    exist = {s.symbol: s for s in UsStock.query.all()}
    in_file = {it['symbol'] for it in items}
    new, keep, reactivate = [], [], []
    for it in items:
        s = exist.get(it['symbol'])
        if s is None:
            new.append(it)
        elif s.is_active:
            keep.append(s.to_dict())
        else:
            reactivate.append(s.to_dict())
    missing = [s.to_dict() for sym, s in exist.items() if sym not in in_file and s.is_active]
    return {'new': new, 'keep': keep, 'reactivate': reactivate, 'missing': missing}


def apply_import(items: list, mode: str = 'merge', filename: str = None) -> dict:
    UsStock.ensure_table()
    pv = preview(items)
    now = datetime.now()
    for it in pv['new']:
        db.session.add(UsStock(symbol=it['symbol'], futu_code=it['futu_code'], kind=it['kind'],
                               is_active=True, source='ebk', source_file=filename,
                               added_at=now, updated_at=now))
    react_syms = {d['symbol'] for d in pv['reactivate']}
    keep_syms = {d['symbol'] for d in pv['keep']}
    for s in UsStock.query.filter(UsStock.symbol.in_(react_syms | keep_syms)).all() if (react_syms | keep_syms) else []:
        s.is_active = True
        s.source_file = filename or s.source_file
    deactivated = []
    if mode == 'sync' and pv['missing']:
        miss = {d['symbol'] for d in pv['missing']}
        for s in UsStock.query.filter(UsStock.symbol.in_(miss)).all():
            s.is_active = False
            deactivated.append(s.symbol)
    db.session.commit()
    named = {}
    if pv['new']:
        try:
            named = fill_names([it['symbol'] for it in pv['new']])
        except Exception as e:                       # FutuOpenD 没开不影响导入
            named = {'error': str(e)}
    return {'added': [it['symbol'] for it in pv['new']], 'reactivated': sorted(react_syms),
            'deactivated': deactivated, 'unchanged': sorted(keep_syms), 'names': named}


# ---------------------------------------------------------------- 名称（富途）

def fill_names(symbols: list = None, overwrite: bool = False) -> dict:
    """从富途基础信息补名称（不消耗K线额度）。symbols 为空 = 全部缺名称的。
    返回 {filled: n, not_found: [...]}；连不上 FutuOpenD 抛 RuntimeError。"""
    from futu import RET_OK, Market, SecurityType
    from App.services.us_data_futu import _Quote
    UsStock.ensure_table()
    q = UsStock.query
    if symbols:
        q = q.filter(UsStock.symbol.in_(symbols))
    rows = [s for s in q.all() if overwrite or not s.name]
    if not rows:
        return {'filled': 0, 'not_found': []}
    names = {}
    with _Quote() as ctx:
        for kind, stype in ((KIND_STOCK, SecurityType.STOCK), (KIND_INDEX, SecurityType.IDX)):
            codes = [s.futu_code for s in rows if s.kind == kind]
            if not codes:
                continue
            ret, data = ctx.get_stock_basicinfo(Market.US, stype, codes)
            if ret != RET_OK:
                # 一只不认识会让整批失败 → 逐只重试，把认识的先填上
                for c in codes:
                    r1, d1 = ctx.get_stock_basicinfo(Market.US, stype, [c])
                    if r1 == RET_OK and len(d1):
                        names[c] = d1.iloc[0]['name']
                continue
            for _, r in data.iterrows():
                names[r['code']] = r['name']
    filled, not_found = 0, []
    for s in rows:
        if names.get(s.futu_code):
            s.name = names[s.futu_code]
            filled += 1
        else:
            not_found.append(s.symbol)
    db.session.commit()
    return {'filled': filled, 'not_found': not_found}


# ---------------------------------------------------------------- 管理

def list_stocks(with_local: bool = True) -> list:
    UsStock.ensure_table()
    rows = UsStock.query.order_by(UsStock.is_active.desc(), UsStock.kind.desc(), UsStock.symbol).all()
    out = [r.to_dict() for r in rows]
    if with_local:
        from App.services.us_data_futu import _read_local
        for d in out:
            try:
                loc = _read_local(d['symbol'])
            except Exception as e:
                logger.warning(f'[us_stock] 读本地 {d["symbol"]} 失败: {e}')
                loc = None
            if loc is not None and len(loc):
                dt = loc['date']
                d['local'] = {'start': dt.min().strftime('%Y-%m-%d'), 'end': dt.max().strftime('%Y-%m-%d'),
                              'days': int(dt.dt.normalize().nunique()), 'bars': int(len(dt))}
            else:
                d['local'] = None
    return out


EDITABLE = {'name', 'notes', 'is_active', 'sec_watch'}


def update(stock_id: int, fields: dict) -> dict:
    s = db.session.get(UsStock, stock_id)
    if not s:
        raise ValueError('不存在')
    for k, v in (fields or {}).items():
        if k not in EDITABLE:
            continue
        if k in ('is_active', 'sec_watch'):
            v = bool(v)
        elif isinstance(v, str):
            v = v.strip() or None
        setattr(s, k, v)
    db.session.commit()
    return s.to_dict()


def add_manual(symbol: str) -> dict:
    UsStock.ensure_table()
    p = parse_ebk(symbol)
    if not p['items']:
        raise ValueError('代码无效')
    it = p['items'][0]
    s = UsStock.query.filter_by(symbol=it['symbol']).first()
    if s:
        s.is_active = True
    else:
        s = UsStock(symbol=it['symbol'], futu_code=it['futu_code'], kind=it['kind'],
                    is_active=True, source='manual')
        db.session.add(s)
    db.session.commit()
    try:
        fill_names([s.symbol])
    except Exception:
        pass
    return s.to_dict()


def delete(stock_id: int) -> dict:
    """从清单删除（不删本地 parquet —— 数据重下要花额度）。"""
    s = db.session.get(UsStock, stock_id)
    if not s:
        raise ValueError('不存在')
    d = s.to_dict()
    db.session.delete(s)
    db.session.commit()
    return d


def active_futu_codes(include_index: bool = True) -> list:
    UsStock.ensure_table()
    q = UsStock.query.filter(UsStock.is_active.is_(True))
    if not include_index:
        q = q.filter(UsStock.kind == KIND_STOCK)
    return [s.futu_code for s in q.order_by(UsStock.symbol).all()]


def sec_watch_symbols() -> list:
    """清单里勾了 SEC 监控的个股（需在 app context 内调用）。"""
    try:
        UsStock.ensure_table()
        return [s.symbol for s in UsStock.query.filter(UsStock.sec_watch.is_(True),
                                                       UsStock.kind == KIND_STOCK).all()]
    except Exception as e:
        logger.warning(f'[us_stock] 读 SEC 关注失败: {e}')
        return []
