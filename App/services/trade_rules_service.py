# -*- coding: utf-8 -*-
"""交易规则：买前检查、锁定计划、按规则给每笔成交对账。

系统不连券商，拦不住下单，只能事前检查、事后记账。
买卖状态口径全部复用 ma_stop_signal（15m 均线止损），不另立一套。

规则取值依据（2026-12 回测，约 4000 只、近两年，未计手续费）：
  空间 ≥2 倍止损距离：平均每笔 0.16%，不足 2 倍 -0.08%
  买价高出 MA12 超过 2%：亏超 8% 的比例 1.68%，1% 以内 0.28%
  「首次回踩均线才买」没有改善（0.07% vs 确认后直接买 0.10%），所以不作硬条件
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta

import pandas as pd

from App.exts import db
from App.models.trade.trade_rule import TradeRule, TradeRuleCheck, TradeRuleSetting, ensure_tables

logger = logging.getLogger(__name__)

TICKET_VALID = timedelta(days=3)          # 检查单有效期（自然日，跨周末可用）
GRACE = pd.Timedelta(minutes=15)          # 应卖的那根开盘后，再给一根 15m 的时间

SEED = [
    ('buy', 'trend', '只在上涨趋势里买', '15m 已确认上涨，且没有未解除的止损或预警。下跌段一律不买，「底部放量」提醒只作观察。'),
    ('buy', 'chase', '不追高', '现价高出 MA12 不超过设定比例。'),
    ('buy', 'forecast', '买前先保存看涨预估', '目标价取自盘中页保存的看涨预估，锁定后不能上调。'),
    ('buy', 'rr', '离目标太近不买', '到目标价的空间，至少是到止损价距离的 2 倍。'),
    ('buy', 'risk', '单笔最多亏总资金的 1%', '按止损距离倒推最多能买多少股。'),
    ('buy', 'no_add', '亏损的持仓不加仓', '现价低于持仓成本时，不再买同一只。'),
    ('sell', 'ma_stop', '3 根全在均线下方就卖', '连续 3 根 15m K 线全在 MA12/20/30 下方，下一根开盘卖，不等反弹。'),
    ('sell', 'price_stop', '跌到止损价就清仓', '止损价在买前检查时锁定。'),
    ('sell', 'target', '达到预估涨幅就止盈', '价格达到锁定的目标价，全部卖出；当天买的次日再卖。'),
    ('sell', 'no_rebuy', '卖出后不急着买回', '触发止损后，要重新确认上涨才能再买。'),
]


# ---------------- 规则 / 参数 ----------------
def setup():
    """建表 + 首次写入初始规则，并把已写过的交易感悟导进来。"""
    ensure_tables()
    if TradeRuleSetting.query.get(1) is None:
        db.session.add(TradeRuleSetting(id=1, risk_pct=1.0, min_rr=2.0, max_ext_pct=2.0,
                                        min_risk_dist_pct=5.0, start_date=date.today()))
        for i, (cat, key, title, detail) in enumerate(SEED):
            db.session.add(TradeRule(category=cat, check_key=key, title=title, detail=detail, sort=i))
        from App.models.trade.trade_records import TradeRecord
        for r in (TradeRecord.query.filter(TradeRecord.reason_insight.isnot(None))
                  .order_by(TradeRecord.order_time).all()):
            txt = (r.reason_insight or '').strip()
            if txt:
                side = '买入' if r.trade_type == 'buy' else '卖出'
                db.session.add(TradeRule(category='insight', title=txt[:200], detail=txt if len(txt) > 200 else None,
                                         source=f'{r.stock_name} {r.order_time:%Y-%m-%d} {side}'))
        db.session.commit()


def settings_dict() -> dict:
    s = TradeRuleSetting.query.get(1)
    return {'capital': s.capital, 'risk_pct': s.risk_pct, 'min_rr': s.min_rr, 'max_ext_pct': s.max_ext_pct,
            'min_risk_dist_pct': s.min_risk_dist_pct, 'start_date': s.start_date.isoformat()}


def save_settings(body: dict) -> dict:
    s = TradeRuleSetting.query.get(1)
    limits = {'capital': (1, 1e10), 'risk_pct': (0.1, 5), 'min_rr': (1, 10),
              'max_ext_pct': (0.5, 20), 'min_risk_dist_pct': (0, 30)}
    for k, (lo, hi) in limits.items():
        if k in body:
            try:
                v = float(body[k])
            except (TypeError, ValueError):
                raise ValueError(f'{k} 不是数字')
            if not lo <= v <= hi:
                raise ValueError(f'{k} 应在 {lo:g}~{hi:g} 之间')
            setattr(s, k, v)
    db.session.commit()
    return settings_dict()


def list_rules() -> list:
    return [r.to_dict() for r in TradeRule.query.order_by(TradeRule.sort, TradeRule.id).all()]


def save_rule(body: dict, rule_id: int = None) -> dict:
    r = TradeRule.query.get(rule_id) if rule_id else TradeRule()
    if r is None:
        raise ValueError('规则不存在')
    if 'title' in body or not rule_id:
        title = str(body.get('title') or '').strip()
        if not title:
            raise ValueError('请写规则内容')
        r.title = title[:200]
    if 'detail' in body:
        r.detail = str(body.get('detail') or '').strip() or None
    if 'enabled' in body:
        if r.check_key and r.category == 'sell' and not body['enabled']:
            raise ValueError('自动的卖出规则一直生效，不能停用')
        r.enabled = bool(body['enabled'])
    if not r.check_key and ('category' in body or not rule_id):
        if body.get('category') not in TradeRule.CATEGORIES:
            raise ValueError('分类不对')
        r.category = body['category']
    if not rule_id:
        db.session.add(r)
    db.session.commit()
    return r.to_dict()


def delete_rule(rule_id: int):
    r = TradeRule.query.get(rule_id)
    if r is None:
        raise ValueError('规则不存在')
    if r.check_key:
        raise ValueError('自动检查的规则只能停用，不能删除')
    db.session.delete(r)
    db.session.commit()


# ---------------- 买前检查 ----------------
def _lot_floor(code: str, qty: float) -> int:
    """按最小交易单位向下取整：科创板 200 股起、之后逐股；其余 100 股一手。"""
    q = int(max(qty, 0) + 1e-6)
    if code.startswith(('688', '689')):
        return q if q >= 200 else 0
    return q // 100 * 100


def _up_forecast(code: str):
    """当前可用的看涨预估（最新一条，已到目标/已作废的不算）。"""
    from App.models.evaluation.CycleForecast import CycleForecast, ST_PENDING
    CycleForecast.ensure_table()
    return (CycleForecast.query.filter_by(stock_code=code, direction='up', status=ST_PENDING)
            .order_by(CycleForecast.id.desc()).first())


def _num(v, name):
    if v in (None, ''):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f'{name}不是数字')
    if not 0 < f < 1e9:
        raise ValueError(f'{name}应大于 0')
    return f


def buy_check(code: str, stop=None, quantity=None, confirmed=()) -> dict:
    """逐条检查现在能不能买。stop 不传时用三条均线中最低的一条。"""
    from App.models.data.basic_info import StockInfo
    from App.services.cycle_forecast_service import list_for_stock
    from App.services.ma_stop_signal import evaluate
    from App.utils.market import is_us
    if is_us(code):
        raise ValueError('美股没有实时数据，暂不支持买前检查')
    r = evaluate(code)
    if not r.get('ok'):
        raise ValueError(r.get('message') or '没有行情数据')
    if r['ma12'] is None:
        raise ValueError('15m 数据太少，算不出均线')
    list_for_stock(code)                    # 先刷新预估状态：已到目标/段已翻转的会被结案
    s = settings_dict()
    info = StockInfo.find_stock(code)
    price, ma12 = r['price'], r['ma12']
    stop = _num(stop, '止损价') or (round(r['ma_low'], 2) if r['ma_low'] else None)
    qty = _num(quantity, '股数')
    if qty is not None:
        if qty != int(qty) or _lot_floor(code, qty) != int(qty):
            raise ValueError('股数要是整手（科创板至少 200 股）')
        qty = int(qty)
    fc = _up_forecast(code)
    target = float(fc.target_price) if fc else None

    dist = price - stop if stop else None
    dist_ok = dist is not None and dist > 0
    budget = s['capital'] * s['risk_pct'] / 100 if s['capital'] else None
    max_qty = None
    if budget and dist_ok:
        eff = max(dist, price * s['min_risk_dist_pct'] / 100)
        max_qty = _lot_floor(code, min(budget / eff, s['capital'] / price))

    def res(ok, msg):
        return bool(ok), msg

    def c_trend():
        if not r['fresh']:
            return res(False, f"15m 数据只到 {r['data_end']:%m-%d %H:%M}，无法判断")
        if r['level'] in ('stop', 'confirm'):
            return res(False, f"{r['events'][-1]['time']:%m-%d %H:%M} 触发的止损还没解除，要等重新确认上涨")
        if r['level'] == 'warn':
            return res(False, f"连续 {r['streak']} 根全在均线下方，止损预警中")
        return res(True, '已确认上涨，没有止损信号')

    def c_chase():
        ext = (price / ma12 - 1) * 100
        return res(ext <= s['max_ext_pct'], f"现价比 MA12（{ma12:.2f}）{'高' if ext >= 0 else '低'} {abs(ext):.1f}%，上限 {s['max_ext_pct']:g}%")

    def c_forecast():
        if not fc:
            return res(False, '没有等待中的看涨预估，请先到盘中页保存')
        return res(target > price, f'目标价 {target:.2f}（预估 #{fc.id}，{(target / price - 1) * 100:+.1f}%）')

    def c_rr():
        if not dist_ok:
            return res(False, '止损价要低于现价')
        if not target:
            return res(False, '没有目标价，算不出空间')
        rr = (target - price) / dist
        return res(rr >= s['min_rr'], f"到目标 {target - price:.2f} 元，到止损 {dist:.2f} 元，{rr:.1f} 倍，要求至少 {s['min_rr']:g} 倍")

    def c_risk():
        if not budget:
            return res(False, '请先在下方填写账户总资金')
        if not dist_ok:
            return res(False, '止损价要低于现价')
        lim = f'单笔最多亏 {budget:.0f} 元，最多买 {max_qty} 股'
        if not max_qty:
            return res(False, f'单笔最多亏 {budget:.0f} 元，不够买一手，这只不做')
        if not qty:
            return res(False, f'{lim}，请填股数')
        return res(qty <= max_qty, f'{lim}，计划买 {qty} 股')

    def c_no_add():
        if not r['holding']:
            return res(True, '目前没有持仓')
        return res(price >= r['avg_cost'], f"已持有 {r['quantity']} 股，成本 {r['avg_cost']:.2f}，现价 {(price / r['avg_cost'] - 1) * 100:+.1f}%")

    checks = {'trend': c_trend, 'chase': c_chase, 'forecast': c_forecast, 'rr': c_rr, 'risk': c_risk, 'no_add': c_no_add}
    confirmed = {int(x) for x in confirmed}
    items = []
    for rule in (TradeRule.query.filter_by(category='buy', enabled=True).order_by(TradeRule.sort, TradeRule.id).all()):
        if rule.check_key in checks:
            ok, msg = checks[rule.check_key]()
        elif rule.check_key:
            continue
        else:
            ok, msg = rule.id in confirmed, '需要你自己确认'
        items.append({'rule_id': rule.id, 'title': rule.title, 'auto': bool(rule.check_key), 'ok': ok, 'message': msg})
    # 锁定计划离不开这三个数，即使对应规则被停用也必须有
    complete = bool(dist_ok and target and target > price and qty)
    return {'code': code, 'name': info.name if info else code, 'price': price, 'data_end': f"{r['data_end']:%m-%d %H:%M}",
            'stop': stop, 'target': target, 'quantity': qty, 'max_quantity': max_qty, 'forecast_id': fc.id if fc else None,
            'holding': r['holding'], 'items': items, 'passed': complete and all(i['ok'] for i in items)}


def lock_ticket(code: str, stop, quantity, confirmed=()) -> dict:
    """服务端重新检查一遍，全部通过才锁定；同时写进 MANUAL-<code>，盘中页和价格止损直接可用。"""
    from App.models.trade.trade_plan import TradePlan
    c = buy_check(code, stop, quantity, confirmed)
    if not c['passed']:
        bad = '、'.join(i['title'] for i in c['items'] if not i['ok'])
        raise ValueError(f'没有全部通过，不能锁定：{bad or "止损价、目标价、股数不完整"}')
    t = TradeRuleCheck(stock_code=code, stock_name=c['name'], price=c['price'], stop_price=c['stop'],
                       target_price=c['target'], quantity=c['quantity'], max_quantity=c['max_quantity'],
                       forecast_id=c['forecast_id'], results=json.dumps(c['items'], ensure_ascii=False))
    db.session.add(t)
    pid = f'MANUAL-{code}'
    plan = TradePlan.query.filter_by(plan_id=pid).first()
    if plan is None:
        plan = TradePlan(plan_id=pid, stock_code=code, stock_name=c['name'], trade_mode=TradePlan.MODE_REAL,
                         direction=TradePlan.DIRECTION_LONG, status=TradePlan.STATUS_PLANNING, entry_price=c['price'])
        db.session.add(plan)
    if c['holding']:
        # 盈利加仓：止损只能上移，原来锁定的目标不动
        plan.stop_loss_price = max(float(plan.stop_loss_price or 0), c['stop'])
        plan.take_profit_price = plan.take_profit_price or c['target']
    else:
        plan.entry_price, plan.stop_loss_price, plan.take_profit_price = c['price'], c['stop'], c['target']
    db.session.commit()
    return t.to_dict()


def list_tickets(limit: int = 20) -> list:
    now = datetime.now()
    return [{**t.to_dict(), 'valid': now - t.created_at <= TICKET_VALID}
            for t in TradeRuleCheck.query.order_by(TradeRuleCheck.id.desc()).limit(limit).all()]


def ticket_for(tickets: list, buy_time):
    """某次买入对应的检查单：买入前 3 天内最近的一张。tickets 按时间升序。"""
    hit = [t for t in tickets if t.created_at <= buy_time <= t.created_at + TICKET_VALID]
    return hit[-1] if hit else None


# ---------------- 执行记录 ----------------
_state_cache: dict = {}


def _bars_and_events(code: str):
    from App.services.ma_stop_signal import _load_bars, compute_state
    _, _, done = _load_bars(code, pd.Timestamp(datetime.now()))
    if done.empty:
        return done, []
    done = done.reset_index(drop=True)
    key = (len(done), done['date'].iloc[-1], float(done['close'].iloc[-1]))
    hit = _state_cache.get(code)
    if hit is None or hit[0] != key:
        hit = _state_cache[code] = (key, compute_state(done)['events'])
    return done, hit[1]


def _due_exit(bars, events, buy_time, ticket):
    """按规则最早该在什么时候、什么价卖：(原因, 时间, 价格)；没有触发返回 None。考虑 T+1。"""
    day = pd.Timestamp(buy_time).normalize()
    sellable = bars[bars['date'].dt.normalize() > day]
    if sellable.empty:
        return None
    out = []
    ev = next((e for e in events if e['time'] > buy_time), None)
    if ev:
        nx = sellable[sellable['date'] > ev['time']]
        if len(nx):
            out.append((nx['date'].iloc[0], 0, '均线止损', float(nx['open'].iloc[0])))
    if ticket:
        lo = sellable[sellable['low'] <= ticket.stop_price]
        if len(lo):
            out.append((lo['date'].iloc[0], 1, '价格止损', min(ticket.stop_price, float(lo['open'].iloc[0]))))
        hi = sellable[sellable['high'] >= ticket.target_price]
        if len(hi):
            out.append((hi['date'].iloc[0], 2, '止盈', max(ticket.target_price, float(hi['open'].iloc[0]))))
    if not out:
        return None
    t, _, why, px = min(out)
    return why, t, px


def _audit_stock(code: str, recs: list, tickets: list, start: date) -> list:
    from App.services.ma_stop_signal import _in_stop
    try:
        bars, events = _bars_and_events(code)
    except Exception:
        logger.exception(f'[rules] {code} 取行情失败')
        bars, events = pd.DataFrame(), []
    last_close = float(bars['close'].iloc[-1]) if len(bars) else None
    last_time = bars['date'].iloc[-1] if len(bars) else None

    lots, rows, used = [], [], defaultdict(int)
    for r in recs:
        t, q, p = r.execute_time or r.order_time, int(r.quantity or 0), float(r.price or 0)
        if q <= 0 or p <= 0:
            continue
        side = (r.trade_type or '').lower()
        if side in ('buy', 'buy_back', 'cover'):
            row = {'id': r.id, 'code': code, 'name': r.stock_name, 'time': t, 'price': p, 'quantity': q,
                   'left': q, 'exits': [], 'violations': [], 'checkable': False}
            if len(bars) > 60 and bars['date'].iloc[60] <= t:
                dd = bars[bars['date'].dt.normalize() == pd.Timestamp(t).normalize()]
                # 价格对不上当天 K 线（复权/数据缺失）就不评判，免得误判
                row['checkable'] = bool(len(dd) and dd['low'].min() * .98 <= p <= dd['high'].max() * 1.02)
            tk = ticket_for(tickets, t)
            row['_ticket'] = tk
            held = sum(l['left'] for l in lots)
            if row['checkable']:
                if _in_stop(events, t):
                    row['violations'].append('下跌段买入')
                if held and p < sum(l['left'] * l['price'] for l in lots) / held:
                    row['violations'].append('亏损加仓')
            if t.date() >= start:
                if tk is None:
                    row['violations'].append('没有买前检查')
                else:
                    used[tk.id] += q
                    if used[tk.id] > tk.quantity:
                        row['violations'].append('超出计划股数')
            lots.append(row)
            rows.append(row)
        elif side in ('sell', 'short'):
            while q > 0 and lots:
                k = min(q, lots[0]['left'])
                lots[0]['exits'].append((t, p, k))
                lots[0]['left'] -= k
                q -= k
                if not lots[0]['left']:
                    lots.pop(0)

    for row in rows:
        ex = row['exits'] + ([(None, last_close, row['left'])] if row['left'] and last_close else [])
        row['pnl'] = round(sum((p - row['price']) * k for _, p, k in ex), 2)
        row['extra'] = 0.0
        row['due'] = None
        if row['checkable']:
            due = _due_exit(bars, events, row['time'], row['_ticket'])
            if due:
                why, dt, px = due
                late = [(p, k) for t, p, k in ex if (t if t is not None else last_time) > dt + GRACE]
                if late:
                    row['violations'].append('到止盈没卖' if why == '止盈' else '触发止损没卖')
                    row['extra'] = round(sum((p - px) * k for p, k in late), 2)
                    row['due'] = {'why': why, 'time': f'{dt:%Y-%m-%d %H:%M}', 'price': round(px, 2)}
    return rows


def audit(scope: str = 'all') -> dict:
    """每笔买入对照规则。scope: all | since（只看规则生效日之后）。"""
    from App.models.trade.trade_records import TradeRecord
    start = TradeRuleSetting.query.get(1).start_date
    by, tk = defaultdict(list), defaultdict(list)
    for r in (TradeRecord.query.filter(TradeRecord.status.in_(('executed', 'partial')))
              .order_by(TradeRecord.order_time, TradeRecord.id).all()):
        by[r.stock_code].append(r)
    for t in TradeRuleCheck.query.order_by(TradeRuleCheck.created_at).all():
        tk[t.stock_code].append(t)
    rows = [x for c, rs in by.items() for x in _audit_stock(c, rs, tk[c], start)]
    if scope == 'since':
        rows = [x for x in rows if x['time'].date() >= start]
    # 无法对照行情、又没有其他违规的，不计入统计
    judged = [x for x in rows if x['checkable'] or x['violations']]
    good, bad = [x for x in judged if not x['violations']], [x for x in judged if x['violations']]
    kinds = {}
    for x in bad:
        for v in x['violations']:
            k = kinds.setdefault(v, {'name': v, 'count': 0, 'pnl': 0.0, 'extra': 0.0})
            k['count'] += 1
            k['pnl'] = round(k['pnl'] + x['pnl'], 2)
            if v in ('触发止损没卖', '到止盈没卖'):
                k['extra'] = round(k['extra'] + x['extra'], 2)
    out = []
    for x in sorted(rows, key=lambda x: x['time'], reverse=True):
        sold = [e[0] for e in x['exits']]
        out.append({'id': x['id'], 'code': x['code'], 'name': x['name'], 'time': f"{x['time']:%Y-%m-%d %H:%M}",
                    'price': x['price'], 'quantity': x['quantity'], 'left': x['left'],
                    'sell_time': f'{max(sold):%Y-%m-%d %H:%M}' if sold else None,
                    'sell_price': round(sum(p * k for _, p, k in x['exits']) / sum(k for *_, k in x['exits']), 2) if sold else None,
                    'pnl': x['pnl'], 'extra': x['extra'], 'due': x['due'],
                    'violations': x['violations'], 'checkable': x['checkable']})
    return {'start_date': start.isoformat(), 'rows': out,
            'summary': {'total': len(rows), 'judged': len(judged), 'good': len(good),
                        'good_pnl': round(sum(x['pnl'] for x in good), 2), 'bad': len(bad),
                        'bad_pnl': round(sum(x['pnl'] for x in bad), 2),
                        'kinds': sorted(kinds.values(), key=lambda k: -k['count'])}}
