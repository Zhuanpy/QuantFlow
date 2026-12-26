# -*- coding: utf-8 -*-
"""均线止损信号：15m K 线整根跌到三条均线（MA12/MA20/MA30）下方 → 及时卖出，不等下跌趋势确认。

规则（只用**已走完**的 15m K 线）：
  预警 warn    ：连续 WARN_BARS(2) 根「最高价 < 三均线中最低的那条」→ 准备卖
  止损 stop    ：连续 STOP_BARS(3) 根 → 下一根开盘卖，不等反弹
  兜底 confirm ：止损后系统又确认下跌（v2 规则：连续 7 根 high<MA30 且 MACD柱/DIF 转负）→ 无条件清仓
  解除         ：重新确认上涨（连续 7 根 low>MA30 且 MACD柱/DIF 转正）才解除；中途弹回均线不解除
  价格止损     ：现价 <= 盘中页保存的止损价（没保存就不判）

止损状态未解除 = 处在下跌段：空仓时提示不建议买入，持仓时标出哪些是在这种状态下买的。

2026-12 回测（约 900 只 × 2 年、6.3 万次「上涨确认后买入」，未计手续费）：
  各规则平均收益几乎一样（0.2%~0.3%），提前卖不多赚；3 根相对等确认：亏损超 8% 的比例
  1.42%→0.91%，代价是约 12% 会卖早（之后、确认下跌前又创新高）。2~4 根差别不大。

推送：holdings_1m_autofetch 每 5 分钟一轮调 scan_holdings，只扫持仓；同一次触发只推一次
（已推记录落盘，重启不重发）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

WARN_BARS = 2
STOP_BARS = 3
CONFIRM_BARS = 7        # 与 MacdSignalV2 的 n 一致
WARMUP = 30             # MA30 之前的 bar 不判

_lock = threading.Lock()

LEVEL_TEXT = {'ok': '无止损信号', 'warn': '止损预警', 'stop': '止损', 'confirm': '清仓'}


def _streak(cond) -> list:
    out, n = [], 0
    for v in cond:
        n = n + 1 if v else 0
        out.append(n)
    return out


def compute_state(df: pd.DataFrame) -> dict:
    """对（已走完的）15m OHLC 逐根推状态。纯函数，不访问数据库/网络。

    返回 {level, streak, bar_time, close, ma_low, events}；
    events 每项 = 一次止损：{time, price, next_open, confirm_time, clear_time}
    """
    from App.codes.Signals.MacdSignal import calculate_MACD

    out = {'level': 'ok', 'streak': 0, 'streak_start': None, 'bar_time': None,
           'close': None, 'ma_low': None, 'ma12': None, 'events': []}
    if df is None or len(df) <= WARMUP:
        return out
    d = df[['date', 'open', 'high', 'low', 'close']].copy().reset_index(drop=True)
    for c in ('open', 'high', 'low', 'close'):
        d[c] = pd.to_numeric(d[c], errors='coerce').astype(float)
    d = calculate_MACD(d)
    ma_low = d[['EmaShort', 'EmaMid', 'EmaLong']].min(axis=1)

    below = _streak(d['high'] < ma_low)
    dn = _streak(((d['MACD'] < 0) | (d['Dif'] < 0)) & (d['high'] < d['EmaLong']))
    up = _streak(((d['MACD'] > 0) | (d['Dif'] > 0)) & (d['low'] > d['EmaLong']))
    dates, opens, closes = d['date'].tolist(), d['open'].tolist(), d['close'].tolist()

    events, cur = [], None
    for i in range(WARMUP, len(d)):
        if cur is not None and up[i] >= CONFIRM_BARS:
            cur['clear_time'] = dates[i]
            cur = None
        # dn 兜底：极少数情况下没凑够 3 根「全在均线下」就先确认了下跌
        if cur is None and (below[i] >= STOP_BARS or dn[i] >= CONFIRM_BARS):
            cur = {'time': dates[i], 'price': closes[i],
                   'next_open': opens[i + 1] if i + 1 < len(d) else None,
                   'confirm_time': None, 'clear_time': None}
            events.append(cur)
        if cur is not None and cur['confirm_time'] is None and dn[i] >= CONFIRM_BARS:
            cur['confirm_time'] = dates[i]

    n = len(d) - 1
    out.update(streak=below[n], bar_time=dates[n], close=closes[n],
               ma_low=round(float(ma_low.iloc[n]), 3), ma12=float(d['EmaShort'].iloc[n]), events=events)
    if below[n]:
        out['streak_start'] = dates[n - below[n] + 1]
    if cur is not None:
        out['level'] = 'confirm' if cur['confirm_time'] is not None else 'stop'
    elif below[n] >= WARN_BARS:
        out['level'] = 'warn'
    return out


def _open_lots(code: str) -> list:
    """未平仓买入批次（FIFO 对冲卖出）：[{time, price, quantity}]。"""
    from App.models.trade.trade_records import TradeRecord
    recs = (TradeRecord.query
            .filter(TradeRecord.stock_code == code,
                    TradeRecord.status.in_(('executed', 'partial')))
            .order_by(TradeRecord.order_time.asc(), TradeRecord.id.asc()).all())
    return fifo_lots(recs)


def fifo_lots(recs) -> list:
    """按时间升序的成交记录 → 剩余买入批次。没有对应买入的卖出（记录开始前的老仓）直接忽略。"""
    lots = []
    for r in recs:
        q, side = int(r.quantity or 0), (r.trade_type or '').lower()
        if q <= 0:
            continue
        if side in ('buy', 'buy_back', 'cover'):
            lots.append({'time': r.execute_time or r.order_time, 'price': float(r.price or 0), 'quantity': q})
        elif side in ('sell', 'short'):
            while q > 0 and lots:
                take = min(lots[0]['quantity'], q)
                lots[0]['quantity'] -= take
                q -= take
                if lots[0]['quantity'] == 0:
                    lots.pop(0)
    return lots


def _in_stop(events: list, ts) -> bool:
    """ts 时刻是否处在某次止损触发后、解除前。"""
    if ts is None:
        return False
    return any(e['time'] <= ts and (e['clear_time'] is None or ts < e['clear_time']) for e in events)


def _today_1m(code: str, today: pd.Timestamp) -> pd.DataFrame:
    """当天 1m = 盯盘线程存的 data/realtime + 网页拉的 quarters_live（+ 归档）合并。
    两边各自更新、谁新不一定，只读一边会漏：不开个股页时 quarters_live 根本没有当天数据。"""
    from App.codes.MySql.DataBaseStockData1m import StockData1m
    from App.services.realtime_data_service import _intraday_path
    cols = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']
    frames = []
    web = StockData1m.load_1m_for_day(code, today)
    if web is not None and not web.empty:
        frames.append(web)
    p = Path(_intraday_path('1m', today.date(), code))
    if p.exists():
        try:
            frames.append(pd.read_csv(p, parse_dates=['date']))
        except Exception as e:
            logger.warning(f'[ma_stop] {code} 读 {p} 失败: {e}')
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame()
    frames.sort(key=lambda f: f['date'].max())      # 更新的排后面，同一分钟以它为准
    m = pd.concat(frames, ignore_index=True)
    m['money'] = m['money'].fillna(0) if 'money' in m.columns else 0.0
    m = m[m['date'].dt.normalize() == today]
    return m[cols].drop_duplicates('date', keep='last').sort_values('date').reset_index(drop=True)


def _load_bars(code: str, now: pd.Timestamp):
    """(hist, live, done)：本地 15m / 拼上当天的 15m / 其中已走完的。"""
    from App.codes.utils.data_processing import ResampleData
    from App.services.cycle_forecast_service import _load_15m
    from App.utils.market import is_us

    hist = _load_15m(code)
    if hist.empty or is_us(code):
        return hist, hist, hist            # 美股没有盘中源，本地都是走完的
    today = now.normalize()
    m1 = _today_1m(code, today)
    if m1.empty or hist['date'].iloc[-1] >= m1['date'].iloc[-1]:
        return hist, hist, hist[hist['date'] <= now]
    t15 = ResampleData.resample_1m_data(m1, '15m')
    cols = ['date', 'open', 'high', 'low', 'close']
    live = pd.concat([hist.loc[hist['date'] < today, cols], t15[cols]], ignore_index=True)
    # 时间戳是 K 线的结束时刻：时间没到、或 1m 还没拉到那一刻的，都算没走完
    return hist, live, live[live['date'] <= min(now, m1['date'].iloc[-1])]


def _intraday_lag(live: pd.DataFrame, now: pd.Timestamp) -> bool:
    """盘中超过 30 分钟没有新数据（拉取失败 / 停牌）。"""
    from App.services.holdings_1m_autofetch import in_trading_session
    hm = now.strftime('%H:%M')
    if not ('10:15' <= hm <= '11:30' or '13:30' <= hm <= '15:00') or not in_trading_session():
        return False
    from App.routes.data.download_data_route import get_trading_dates
    cal = get_trading_dates()
    if cal and now.date() not in cal:
        return False                       # 工作日休市（节假日）
    return live['date'].iloc[-1] < now - pd.Timedelta(minutes=30)


def _target_state(code, lots, live, price, plan):
    """(目标价, 首次到达时间)。优先用买前检查锁定的目标；没有则用盘中页保存的止盈价（只看现价）。"""
    if not lots:
        return None, None
    try:
        from App.models.trade.trade_rule import TradeRuleCheck
        from App.services.trade_rules_service import ticket_for
        tks = TradeRuleCheck.query.filter_by(stock_code=code).order_by(TradeRuleCheck.created_at).all()
        hits = [(ticket_for(tks, l['time']), l['time']) for l in lots if l['time']]
        tk, since = next(((t, b) for t, b in hits if t), (None, None))      # 最早那批的检查单，加仓不改目标
    except Exception as e:
        from App.exts import db
        db.session.rollback()              # 规则表还没建
        logger.debug(f'[ma_stop] {code} 读检查单失败: {e}')
        tk = None
    if tk:
        # 买入所在的那根 K 线可能含买入前的高点，从下一根算起
        bar_end = pd.Timestamp(since).ceil('15min')
        hit = live[(live['date'] > bar_end) & (live['high'] >= tk.target_price)]
        return tk.target_price, (hit['date'].iloc[0] if len(hit) else None)
    tp = float(plan.take_profit_price) if plan and plan.take_profit_price is not None else None
    return tp, (live['date'].iloc[-1] if tp and price >= tp else None)


def evaluate(code: str, now=None) -> dict:
    """单只股票的止损状态（含持仓批次、价格止损）。需要 app_context。"""
    from App.services.cycle_forecast_service import _hist_is_fresh
    from App.utils.market import is_us

    us = is_us(code)
    now = pd.Timestamp(now or datetime.now())
    hist, live, done = _load_bars(code, now)
    if live.empty:
        return {'code': code, 'ok': False, 'message': '没有 15m 数据'}
    st = compute_state(done)
    price = float(live['close'].iloc[-1])
    hist_ok = bool(_hist_is_fresh(hist, code))
    lag = not us and _intraday_lag(live, now)

    lots = _open_lots(code)
    today = now.date()
    qty = sum(l['quantity'] for l in lots)
    locked = 0 if us else sum(l['quantity'] for l in lots if l['time'] and l['time'].date() == today)
    cost = round(sum(l['quantity'] * l['price'] for l in lots) / qty, 3) if qty else None

    from App.models.trade.trade_plan import TradePlan
    plan = TradePlan.query.filter_by(plan_id=f'MANUAL-{code}').first()
    stop_price = float(plan.stop_loss_price) if plan and plan.stop_loss_price is not None else None

    target, target_at = _target_state(code, lots, live, price, plan)

    return {
        'code': code, 'ok': True, **st, 'level_text': LEVEL_TEXT[st['level']],
        'price': price, 'fresh': hist_ok and not lag,
        'data_end': live['date'].iloc[-1] if hist_ok else hist['date'].iloc[-1],
        'holding': qty > 0, 'quantity': qty, 'locked_today': locked, 'avg_cost': cost,
        'bad_buys': [l for l in lots if _in_stop(st['events'], l['time'])],
        'stop_price': stop_price,
        'price_stop_hit': bool(qty > 0 and stop_price is not None and price <= stop_price),
        'target_price': target, 'target_hit_at': target_at,
        'rule': {'warn': WARN_BARS, 'stop': STOP_BARS, 'confirm': CONFIRM_BARS},
    }


def to_json(r: dict, max_events: int = 200) -> dict:
    """时间统一成字符串，供接口返回。"""
    def f(v):
        if isinstance(v, (datetime, pd.Timestamp)):
            return v.strftime('%Y-%m-%d %H:%M:%S')
        if isinstance(v, dict):
            return {k: f(x) for k, x in v.items()}
        if isinstance(v, list):
            return [f(x) for x in v]
        return v
    return f({**r, 'events': (r.get('events') or [])[-max_events:]})


# ---------------- 扫描 + 推送 ----------------
def _sent_path(name: str = 'ma_stop_sent.json') -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / 'realtime' / name


def _load_sent(name: str = 'ma_stop_sent.json') -> dict:
    try:
        return json.loads(_sent_path(name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f'[ma_stop] 读取已推记录失败，按空处理: {e}')
        return {}


def _save_sent(sent: dict, name: str = 'ma_stop_sent.json'):
    p = _sent_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(sent, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp, p)


def alerts_of(r: dict, name: str = None, today=None) -> list:
    """一只持仓股当前该推的提醒：[(去重键, 文本)]。"""
    if not r.get('ok') or not r.get('holding'):
        return []
    code, out = r['code'], []
    today = today or datetime.now().date()
    who = f'{name or code}({code})'
    pnl = f"，成本 {r['avg_cost']:.2f}（{(r['price'] / r['avg_cost'] - 1) * 100:+.1f}%）" if r.get('avg_cost') else ''
    lock = (f"；其中 {r['locked_today']} 股今天买入，T+1 明天才能卖" if r.get('locked_today') else '')
    if r['price_stop_hit']:
        out.append((f'{code}|price|{r["stop_price"]}|{today}',
                    f"【价格止损】{who} 现价 {r['price']:.2f} 已到止损价 {r['stop_price']:.2f}{pnl}{lock}"))
    if r.get('target_hit_at') is not None:
        out.append((f"{code}|target|{r['target_price']}",
                    f"【止盈】{who} {r['target_hit_at']:%m-%d %H:%M} 已到目标价 {r['target_price']:.2f}，现价 {r['price']:.2f}{pnl}，按规则全部卖出{lock}"))
    if not r['fresh']:
        # 历史缺交易日（均线不准）或盘中断更：不给结论，但要让人知道没在保护
        out.append((f'{code}|stale|{today}',
                    f"【止损无法判断】{who} 15m 数据只到 {r['data_end']:%m-%d %H:%M}，请先「补充数据」"))
        return out
    lv = r['level']
    if lv == 'warn':
        out.append((f"{code}|warn|{r['streak_start']}",
                    f"【止损预警】{who} 连续 {r['streak']} 根 15m 全在均线下方，现价 {r['price']:.2f}{pnl}，准备卖出{lock}"))
    elif lv in ('stop', 'confirm'):
        e = r['events'][-1]
        if lv == 'stop':
            txt = f"【止损】{who} {e['time']:%m-%d %H:%M} 触发均线止损，现价 {r['price']:.2f}{pnl}，建议下一根开盘卖出，不等反弹{lock}"
        else:
            txt = f"【清仓】{who} {e['confirm_time']:%m-%d %H:%M} 已确认下跌趋势（{e['time']:%m-%d %H:%M} 已触发止损），现价 {r['price']:.2f}{pnl}，建议清仓{lock}"
        if r['bad_buys']:
            txt += f"；有 {sum(b['quantity'] for b in r['bad_buys'])} 股是在下跌段里买入的"
        # 在同一次止损期间又买入 → 键里带最近买入时间，会重新提醒一次
        last_bad = max((str(b['time']) for b in r['bad_buys']), default='')
        out.append((f"{code}|{lv}|{e['time']}|{last_bad}", txt))
    return out


def scan_holdings(app) -> list:
    """扫描全部持仓，对新触发的止损/预警推送。返回本轮推送的文本列表。"""
    from App.services.realtime_data_service import get_current_holdings
    with app.app_context():
        fresh = []
        with _lock:
            sent = _load_sent()
            for h in get_current_holdings():
                code = h['stock_code']
                try:
                    for key, txt in alerts_of(evaluate(code), h.get('stock_name')):
                        if key not in sent:
                            fresh.append((key, txt))
                except Exception:
                    logger.exception(f'[ma_stop] {code} 评估失败')
            if not fresh:
                return []
            from App.services.notifier import push
            ok, fail = push(f'持仓卖出提醒 · {len(fresh)} 条', '\n'.join(t for _, t in fresh))
            if fail and not ok:
                logger.warning('[ma_stop] 全部渠道推送失败，下一轮重试')
                return []
            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            sent.update({k: now for k, _ in fresh})
            _save_sent(dict(sorted(sent.items(), key=lambda kv: kv[1])[-500:]))
        return [t for _, t in fresh]
