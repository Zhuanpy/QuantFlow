# -*- coding: utf-8 -*-
"""触及预估底部提醒：下跌段里价格第一次跌到预估底部 → 推送，**只观察、不是买点**。

预估底部取哪个价：
  - 当前这一段有保存的下跌预估 → 用它的目标价（以用户的判断为准）
  - 没有 → 起点价 ×(1 − 历史下跌振幅的实际 P90)，最近 60 段

为什么只观察（2026-12 回测，约 4700 只、1.9 万次触及 P90）：触底后买入持有 10 天平均 -1.37%、
胜率 41%，跑输市场约 1%；一半的情况本段还要再跌 4.4% 以上，四分之一再跌 9% 以上。

由 holdings_1m_autofetch 每 5 分钟一轮调用；同一段同一个价只推一次（落盘，重启不重发）；
只推今天发生的触底，不翻旧账。
"""
from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

logger = logging.getLogger(__name__)

AUTO_P = 90
SEG_BARS = 2500          # 分段只需最近这些根（约 150 天），与全量结果一致
_SENT_FILE = 'bottom_touch_sent.json'


def _segment(live: pd.DataFrame):
    """当前这一段（含盘中）的 K 线与 (方向, 起点价)。"""
    from App.codes.Signals.MacdSignalV2 import compute_v2_signals_pipeline
    from App.codes.Signals.StatisticsMacd import StatisticsMACD
    d = live[['date', 'open', 'high', 'low', 'close']].tail(SEG_BARS).reset_index(drop=True)
    d = compute_v2_signals_pipeline(d, n=7)
    d['Daily1mVolMax5'] = pd.NA
    d = StatisticsMACD.s_StartEndIndex(d)
    key = d['SignalStartIndex'].iloc[-1]
    if pd.isna(key):
        return None, 0, None
    seg = d[d['SignalStartIndex'] == key]
    sig = pd.to_numeric(seg['Signal'], errors='coerce').dropna()
    sp = pd.to_numeric(seg['StartPrice'], errors='coerce').dropna()
    if sig.empty or sp.empty:
        return None, 0, None
    return seg, (1 if sig.iloc[-1] > 0 else -1), float(sp.iloc[0])


def _saved_forecast(code: str, start_price: float):
    """这一段里还在跟踪的下跌预估。盘中切段的起始时间会漂，用段起点价来认是不是同一段。"""
    from App.models.evaluation.CycleForecast import CycleForecast
    from App.services.cycle_forecast_service import TRACK_STATUSES
    fc = (CycleForecast.query
          .filter(CycleForecast.stock_code == code, CycleForecast.direction == 'down',
                  CycleForecast.status.in_(TRACK_STATUSES))
          .order_by(CycleForecast.id.desc()).first())
    if fc and fc.seg_start_price and abs(fc.seg_start_price / start_price - 1) < 0.005:
        return fc
    return None


def decide(seg: pd.DataFrame, target: float, today, since=None):
    """今天是不是第一次跌到 target。返回触及那根的时间，否则 None。纯函数。"""
    s = seg if since is None else seg[seg['date'] >= pd.Timestamp(since)]
    hit = s[s['low'].astype(float) <= target]
    if hit.empty:
        return None
    at = pd.Timestamp(hit['date'].iloc[0])
    return at if at.date() == today else None


def evaluate(code: str, name: str = None, now=None):
    """一只股票现在该不该提醒：{key, text, ...} 或 None。需要 app_context。"""
    from App.services.cycle_forecast_service import _hist_is_fresh
    from App.services.dist_snapshot_service import MAX_HIST, MIN_FIT, _build_cycles
    from App.services.ma_stop_signal import _load_bars
    from App.utils.empirical_quantile import quantile_at

    now = pd.Timestamp(now or datetime.now())
    hist, live, _ = _load_bars(code, now)
    if live.empty or live['date'].iloc[-1].date() != now.date() or not _hist_is_fresh(hist, code):
        return None                              # 没有今天的数据，或历史缺天数：均线和分段都不可信
    seg, direction, start = _segment(live)
    if direction >= 0 or not start:
        return None

    amps = [c['amplitude_max'] for c in _build_cycles(hist, None)
            if c['direction'] == -1 and c['completed'] is True][-MAX_HIST:]
    amps = [a for a in amps if a is not None]
    p90 = start * (1 - quantile_at(amps, AUTO_P / 100)) if len(amps) >= MIN_FIT else None

    fc = _saved_forecast(code, start)
    if fc:
        target, p, since = float(fc.target_price), fc.amp_p, fc.forecast_at
        src, key = '我保存的预估', f'{code}|fc|{fc.id}'
    elif p90:
        target, p, since = p90, AUTO_P, None
        src, key = f'近 {len(amps)} 段下跌的实际分位', f'{code}|auto|{start:.2f}'
    else:
        return None
    at = decide(seg, target, now.date(), since)
    if at is None:
        return None

    price, low = float(live['close'].iloc[-1]), float(seg['low'].min())
    txt = (f"【触及预估底部】{name or code}({code}) {at:%H:%M} 跌到 {target:.2f}"
           f"（{f'P{p}，' if p else ''}{src}），现价 {price:.2f}，本段最低 {low:.2f}，"
           f"自 {start:.2f} 起已跌 {(1 - low / start) * 100:.1f}%")
    if fc and p90 and p90 < target * 0.995:
        txt += f"；P{AUTO_P} 底部在 {p90:.2f}"
    return {'code': code, 'key': key, 'text': txt, 'target': target, 'at': at, 'p90': p90}


def _codes() -> dict:
    """{代码: 名称}：持仓 + 关注（本轮 1m 已拉好）+ 存了下跌预估的其他 A 股（现拉）。"""
    from App.models.evaluation.CycleForecast import CycleForecast
    from App.services.cycle_forecast_service import TRACK_STATUSES
    from App.services.realtime_data_service import fetch_today_1m, get_focus_stocks
    from App.utils.market import is_us
    out = {x['stock_code']: x.get('stock_name') for x in get_focus_stocks()
           if x.get('kind') in ('holding', 'watching')}
    since = datetime.now() - pd.Timedelta(days=30)
    for fc in (CycleForecast.query
               .filter(CycleForecast.direction == 'down', CycleForecast.forecast_at >= since,
                       CycleForecast.status.in_(TRACK_STATUSES)).all()):
        if fc.stock_code in out or is_us(fc.stock_code):
            continue
        out[fc.stock_code] = fc.stock_name
        fetch_today_1m(fc.stock_code, save=True)
    return {c: n for c, n in out.items() if not is_us(c)}


def scan(app) -> list:
    """扫描一轮，对新触底的推送。返回本轮推送的文本列表。"""
    from App.services import ma_stop_signal as ms
    with app.app_context():
        from App.models.evaluation.CycleForecast import CycleForecast
        CycleForecast.ensure_table()
        sent, fresh = ms._load_sent(_SENT_FILE), []
        for code, name in _codes().items():
            try:
                r = evaluate(code, name)
                if r and r['key'] not in sent:
                    fresh.append(r)
            except Exception:
                logger.exception(f'[bottom_touch] {code} 评估失败')
        if not fresh:
            return []
        from App.services.notifier import push
        tip = ('只观察，不是买点：历史上触及 P90 后，一半的情况本段还要再跌 4% 以上，四分之一再跌 9% 以上。'
               '等 15m 重新确认上涨，并通过买前检查（交易规则页）再考虑。')
        ok, fail = push(f'触及预估底部（只观察）· {len(fresh)} 只', '\n'.join([r['text'] for r in fresh] + [tip]))
        if fail and not ok:
            logger.warning('[bottom_touch] 全部渠道推送失败，下一轮重试')
            return []
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        sent.update({r['key']: now for r in fresh})
        ms._save_sent(dict(sorted(sent.items(), key=lambda kv: kv[1])[-500:]), _SENT_FILE)
        return [r['text'] for r in fresh]
