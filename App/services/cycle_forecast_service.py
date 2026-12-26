"""周期预估的保存 / 状态刷新 / 复盘回填 / 转交易计划。

口径说明见 App/models/evaluation/CycleForecast.py 的 docstring。

段信息从本地 15m parquet 复算（列 `SignalStartIndex` = 段起始时间戳、
`StartPrice` = 段起点价）；盘中再拼上今天 1m 现算的 15m（_load_frames，与 live 页
K 线同一条链）—— 触达/超时按含今天的数据判，「段已走完」要收盘口径也认才判。

对外：
    current_segment(code)              -> dict 当前段信息（判断预估是否还成立）
    create(payload)                    -> dict 新建预估（同段旧的 pending 置 superseded）
    list_for_stock(code, limit)        -> list 该股预估（顺带刷新状态）
    refresh(fc, seg=None, price=None)  -> bool 是否有变更
    review(fc)                         -> bool 段已结束则回填实际值与误差
    convert_to_plan(fc_id, **kw)       -> dict 写一条 TradePlan
    refresh_all(limit)                 -> dict 批量刷新+复盘（给收盘流水线用）
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from App.exts import db
from App.models.evaluation.CycleForecast import (
    CycleForecast, ST_PENDING, ST_REACHED, ST_EXPIRED, ST_INVALIDATED,
    ST_SUPERSEDED, ST_CONVERTED, ST_CANCELLED, LIVE_STATUSES,
)

logger = logging.getLogger(__name__)


def _p15(code: str) -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / '15m' / f'{code}.parquet'


def _load_15m(code: str) -> pd.DataFrame:
    from App.utils.market import us_symbol
    if us_symbol(code):
        # 美股：data/us/15m（美股数据维护页生成，美东时间）
        from App.services.us_15m_service import read_15m
        df = read_15m(us_symbol(code))
        return df.sort_values('date').reset_index(drop=True) if not df.empty else df
    fp = _p15(code)
    if not fp.exists():
        return pd.DataFrame()
    try:
        df = pd.read_parquet(fp)
    except Exception as e:
        logger.warning(f'[forecast] 读取 {fp} 失败: {e}')
        return pd.DataFrame()
    if 'date' not in df.columns:
        return pd.DataFrame()
    df['date'] = pd.to_datetime(df['date'], errors='coerce')
    return df.dropna(subset=['date']).sort_values('date').reset_index(drop=True)


def _prev_trading_day(today=None, code=None):
    """today 之前的最近一个交易日（日历拿不到时按工作日估）。
    美股：最新「已收盘」的美股交易日（美东，读本地日历缓存，不连富途）。"""
    from datetime import date
    from App.utils.market import is_us
    if code and is_us(code):
        from App.services.us_maint_service import load_calendar, latest_complete_day
        d = latest_complete_day(load_calendar()['days'])
        if d:
            return d
    today = today or date.today()
    try:
        from App.routes.data.download_data_route import get_trading_dates
        cal = get_trading_dates()
    except Exception:
        cal = None
    if cal:
        prev = [d for d in cal if d < today]
        if prev:
            return max(prev)
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _load_frames(code: str):
    """(hist, live) 两份 15m：
    - hist：本地 parquet（收盘后口径，段的起止已定型）
    - live：hist + 今天 1m 现拼的 15m（与 live 页 K 线同一条链 _append_live_15m），
      parquet 已含今天时不再拼，live 就是 hist。
    触达/过期用 live（今天冲到目标价要当场算数）；判「段已走完」要两边都认才算
    （见 refresh），因为盘中切出来的段还会翻来覆去。"""
    hist = _load_15m(code)
    if hist.empty:
        return hist, hist
    from App.utils.market import is_us
    if is_us(code):
        return hist, hist                   # 美股没有盘中实时源：live 就是本地 15m
    today = pd.Timestamp.now().normalize()
    if hist['date'].iloc[-1] >= today:
        return hist, hist
    try:
        from App.routes.data.stock_detail_route import _append_live_15m
        live, n = _append_live_15m(hist.copy(), code, today)
    except Exception as e:
        logger.warning(f'[forecast] {code} 拼今日 live 15m 失败，退回仅本地数据: {e}')
        return hist, hist
    if not n:
        return hist, hist
    live = live.copy()
    live['date'] = pd.to_datetime(live['date'], errors='coerce')
    return hist, live.dropna(subset=['date']).reset_index(drop=True)


def _hist_is_fresh(hist: pd.DataFrame, code: str = None) -> bool:
    """本地 15m 是否已更新到上一个交易日（落后时不能据它判「段已走完 / 找不到段」）。"""
    if hist.empty:
        return False
    return hist['date'].iloc[-1].date() >= _prev_trading_day(code=code)


def _segment_of(df: pd.DataFrame, seg_start_at, since=None) -> dict:
    """取指定段（按 SignalStartIndex 匹配）的实际走势。找不到返回 {}。

    since：只统计该时刻**之后**的 bar 的极值（seg_low/seg_high/extreme）。
    触达判定必须带上它 —— 否则"段内最低 170"这种发生在下预估之前的历史极值，
    会让任何高于它的目标价一保存就秒变"已触达"。
    段起点价/总根数/is_active 仍按整段算，不受 since 影响。
    """
    if df.empty or 'SignalStartIndex' not in df.columns:
        return {}
    key = pd.to_datetime(df['SignalStartIndex'], errors='coerce')
    seg = df[key == pd.Timestamp(seg_start_at)]
    if seg.empty:
        # 盘中拼的段：live 页把「这一段第一根 bar 的时间」存成 seg_start_at，但 live 重算的
        # SignalStartIndex 可能指向更早（warmup 窗口里算出的起点），两者对不上。
        # 退一步：找 date == seg_start_at 的那根，取它所在的连续段。
        hit = df.index[df['date'] == pd.Timestamp(seg_start_at)]
        if not len(hit) or pd.isna(key.loc[hit[0]]):
            return {}
        i0, k0 = hit[0], key.loc[hit[0]]
        run = (key.loc[i0:] == k0)
        stop = run[~run].index
        seg = df.loc[i0:(stop[0] - 1) if len(stop) else df.index[-1]]
        if seg.empty:
            return {}
    seg_full = seg
    if since is not None:
        seg_after = seg[seg['date'] >= pd.Timestamp(since)]
    else:
        seg_after = seg
    direction = 0
    if 'Signal' in df.columns:
        v = pd.to_numeric(seg['Signal'], errors='coerce').dropna()
        if len(v):
            direction = 1 if v.iloc[-1] > 0 else (-1 if v.iloc[-1] < 0 else 0)
    start_price = None
    if 'StartPrice' in seg.columns:
        sp = pd.to_numeric(seg['StartPrice'], errors='coerce').dropna()
        if len(sp):
            start_price = float(sp.iloc[0])
    up = direction > 0
    ext_col = 'high' if up else 'low'
    src = seg_after if len(seg_after) else seg_full
    idx = src[ext_col].astype(float).idxmax() if up else src[ext_col].astype(float).idxmin()
    extreme = float(src.loc[idx, ext_col])
    amp = (abs(extreme - start_price) / start_price * 100
           if start_price else None)
    return {
        'seg_start_at': seg_full['date'].iloc[0].to_pydatetime(),
        'direction': 'up' if up else 'down',
        'start_price': start_price,
        'bars': int(len(seg_full)),
        'extreme': round(extreme, 3),
        'extreme_at': src.loc[idx, 'date'].to_pydatetime(),
        'amp_pct': (round(amp, 2) if amp is not None else None),
        'last_close': float(seg_full['close'].iloc[-1]),
        'last_bar_at': seg_full['date'].iloc[-1].to_pydatetime(),
        # 该段是否仍是最后一段（末根就是全表末根）
        'is_active': bool(seg_full.index[-1] == df.index[-1]),
        'seg_low': float(src['low'].astype(float).min()),
        'seg_high': float(src['high'].astype(float).max()),
        'bars_after': int(len(seg_after)),
    }


def current_segment(code: str) -> dict:
    """当前（最后一段）的段信息。"""
    df = _load_15m(code)
    if df.empty or 'SignalStartIndex' not in df.columns:
        return {}
    last_key = pd.to_datetime(df['SignalStartIndex'], errors='coerce').iloc[-1]
    if pd.isna(last_key):
        return {}
    return _segment_of(df, last_key)


# ==================== 新建 ====================
# A股每日 16 根 15m（上午8 + 下午8）。与前端 addTradingBars 用同一套时段口径，
# 否则页面上显示的"预估长度"和库里存的会对不上。
BAR_TIMES = ('09:45', '10:00', '10:15', '10:30', '10:45', '11:00', '11:15', '11:30',
             '13:15', '13:30', '13:45', '14:00', '14:15', '14:30', '14:45', '15:00')


def _bars_between(start, end, code: str = None) -> int:
    """两个时刻之间的 15m 根数（跳周末与午休，不计节假日停牌）。end 早于 start 返回 0。
    美股（code 给美股代码）按 26 根/日（09:45~16:00 美东）。"""
    if not start or not end or end <= start:
        return 0
    from App.utils.market import bar_times
    times = bar_times(code) if code else BAR_TIMES

    def _slot(dt):
        hm = dt.strftime('%H:%M')
        for i, t in enumerate(times):
            if hm <= t:
                return i
        return len(times) - 1

    days = 0
    d = start.date()
    while d < end.date():
        d += timedelta(days=1)
        if d.weekday() < 5:
            days += 1
    return max(0, days * len(times) + _slot(end) - _slot(start))


def _now_for(code):
    from App.utils.market import now_for
    return now_for(code)


def _f(v):
    if v in (None, '', '-'):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v):
    f = _f(v)
    return int(round(f)) if f is not None else None


def _dt(v):
    if not v:
        return None
    if isinstance(v, datetime):
        return v
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S',
                '%Y-%m-%d %H:%M', '%Y-%m-%dT%H:%M', '%Y-%m-%d'):
        try:
            return datetime.strptime(str(v)[:19], fmt)
        except ValueError:
            continue
    return None


def create(payload: dict) -> dict:
    """保存一条预估。同一段里已有的 pending 预估会被置为 superseded（保留修改轨迹）。"""
    from App.utils.empirical_quantile import dump_samples
    CycleForecast.ensure_table()
    code = (payload.get('stock_code') or '').strip()
    seg_start = _dt(payload.get('seg_start_at'))
    target = _f(payload.get('target_price'))
    direction = (payload.get('direction') or '').strip().lower()
    if not code or not seg_start or target is None or direction not in ('up', 'down'):
        raise ValueError('缺少必要字段：stock_code / seg_start_at / target_price / direction')

    # 同段旧的 pending/reached 置为 superseded —— 一段里只保留最新一条在跑，
    # 但历史不删：改过几次 P、每次目标价多少，都是校准 P 表的样本。
    old = (CycleForecast.query
           .filter(CycleForecast.stock_code == code,
                   CycleForecast.timeframe == (payload.get('timeframe') or '15m'),
                   CycleForecast.seg_start_at == seg_start,
                   CycleForecast.status.in_(LIVE_STATUSES))
           .all())
    for o in old:
        o.status = ST_SUPERSEDED
        o.status_note = '被同段新预估覆盖'
        o.updated_at = datetime.utcnow()

    fc = CycleForecast(
        stock_code=code,
        stock_name=(payload.get('stock_name') or '').strip() or None,
        timeframe=(payload.get('timeframe') or '15m'),
        direction=direction,
        signal_name=(payload.get('signal_name') or None),
        seg_start_at=seg_start,
        seg_start_price=_f(payload.get('seg_start_price')),
        forecast_at=_now_for(code),
        price_at=_f(payload.get('price_at')),
        bars_at=_i(payload.get('bars_at')),
        amp_walked_pct=_f(payload.get('amp_walked_pct')),
        amp_p=_i(payload.get('amp_p')),
        amp_p_source=(payload.get('amp_p_source') or 'manual'),
        proj_amp_pct=_f(payload.get('proj_amp_pct')),
        target_price=target,
        amp_fit_mean=_f(payload.get('amp_fit_mean')),
        amp_fit_std=_f(payload.get('amp_fit_std')),
        amp_samples=dump_samples(payload.get('amp_samples')),
        len_p=_i(payload.get('len_p')),
        len_p_source=(payload.get('len_p_source') or 'manual'),
        proj_len_bars=_i(payload.get('proj_len_bars')),
        remaining_bars=_i(payload.get('remaining_bars')),
        proj_end_at=_dt(payload.get('proj_end_at')),
        len_fit_mean=_f(payload.get('len_fit_mean')),
        len_fit_std=_f(payload.get('len_fit_std')),
        len_samples=dump_samples(payload.get('len_samples')),
        status=ST_PENDING,
        note=(payload.get('note') or None),
    )

    # 量能快照：服务端自己算，前端不用传 —— 口径要和 bottom_volume_signal 一致，
    # 放前端算迟早会两边漂。任何一环取不到都只留空，不阻断保存。
    from App.utils.market import is_us
    try:
        if is_us(code):
            fc.vol_note = '美股暂不采集量能（口径依赖 A 股分位快照/板块）'
        else:
            from App.services.forecast_volume_context import collect as _vol
            v = _vol(code, direction)
            for k in ('rvol_15m', 'rvol_base_n', 'v5_dn_pct', 'amp_dn_pct',
                      'vol_board_code', 'vol_board_name', 'board_rvol',
                      'bottom_vol_hit', 'vol_note'):
                setattr(fc, k, v.get(k))
    except Exception as e:
        logger.warning(f'[forecast] {code} 量能快照采集失败（不影响保存）: {e}')

    db.session.add(fc)
    db.session.commit()
    logger.info(f'[forecast] 新建 {code} {direction} 目标 {target} '
                f'(段 {seg_start}, P{fc.amp_p})')

    # 提醒：这个价位在本段里**已经走到过**（发生在下预估之前）。不改状态，
    # 但要让人知道 —— 否则会以为"还没到"，实际上是错过了一次。
    out = fc.to_dict()
    hist = _segment_of(_load_frames(code)[1], seg_start)   # 含今天盘中走过的
    if hist:
        passed = ((hist['seg_low'] <= target) if direction == 'down'
                  else (hist['seg_high'] >= target))
        if passed:
            out['already_passed'] = {
                'extreme': hist['extreme'], 'at': hist['extreme_at'].strftime('%Y-%m-%d %H:%M'),
                'hint': f'本段此前{"最低" if direction == "down" else "最高"}到过 '
                        f'{hist["extreme"]}，已越过该目标价；触达判定只看下预估之后的走势。',
            }
    return out


# ==================== 状态刷新 ====================
# 还值得继续跟踪"到没到价"的状态。
# **converted 必须在内**：转成交易计划之后价格才走到目标，是最需要知道的一件事
# （挂单成交与否全看它），之前把它排除在外，等于转完计划就瞎了。
# expired 也留着：超时之后才到价，事实照样要记，只是不改回 reached。
TRACK_STATUSES = (ST_PENDING, ST_REACHED, ST_EXPIRED, ST_CONVERTED)


# 早期版本只看本地 parquet：parquet 落后几天时，盘中保存的预估一刷新就因「找不到该段」
# 被判作废。这类记录（未复盘、note 以此开头）复核时段若仍在走，就恢复跟踪。
_MISSING_SEG_NOTE = '找不到该段'


def refresh(fc: CycleForecast, df: pd.DataFrame = None, live_price=None,
            hist: pd.DataFrame = None) -> bool:
    """刷新一条预估的状态。返回是否有变更。

    判定顺序（顺序不能换）：
      1. 段翻转 → invalidated：预估的前提没了，此时"价格恰好到过目标"也不算数
      2. 触达目标：下跌看最低价、上涨看最高价（用段内极值，不是收盘价）
      3. 过了预估结束时间还没触达 → expired

    **触达是市场事实，状态是我的流程**，两者正交：任何在跟踪的状态都会记下
    reached_at / reached_price；但只有 pending 会把 status 改成 reached ——
    已转计划的仍是 converted（该看那张计划），超时的仍是 expired（是超时后才到的）。
    """
    reopen = (fc.status == ST_INVALIDATED and fc.reviewed_at is None
              and (fc.status_note or '').startswith(_MISSING_SEG_NOTE))
    if fc.status not in TRACK_STATUSES and not reopen:
        return False
    if df is None:
        hist, df = _load_frames(fc.stock_code)
    elif hist is None:
        hist = df
    # 触达只看下预估之后的 bar；段是否存活、总根数仍按整段判。
    # df = 含今天盘中 bar 的 live 口径（触达/过期当场算数）
    seg = (_segment_of(df, fc.seg_start_at, since=fc.forecast_at)
           if not df.empty else {})

    # 段走完要「盘中 + 收盘后」两边都认：盘中切出来的段会翻来覆去，只凭 live 判了
    # 作废就收不回来；本地 parquet 落后于上一交易日时也不判（找不到段多半只是数据没跟上）。
    if (not seg or not seg.get('is_active')) and hist is not df:
        hseg = _segment_of(hist, fc.seg_start_at, since=fc.forecast_at) if not hist.empty else {}
        if hseg and hseg.get('is_active'):
            seg = seg or hseg               # 收盘口径段还在走 → 先按在走处理，收盘后再定
            seg = {**seg, 'is_active': True}
    if (not seg or not seg.get('is_active')) and not _hist_is_fresh(hist, fc.stock_code):
        return False                        # 数据没跟上，不下「段已走完」的结论（误判作废的也先不动）

    if reopen:
        if not seg or not seg.get('is_active'):
            return False                    # 复核后确实不在了，维持原判
        fc.status = ST_PENDING
        fc.status_note = '复核：该段仍在进行（此前因本地 15m 未更新被误判作废），已恢复跟踪'
        fc.updated_at = datetime.utcnow()
        refresh(fc, df=df, live_price=live_price, hist=hist)   # 接着按正常流程判触达/超时
        return True

    # 1) 段还在不在？
    if not seg or not seg.get('is_active'):
        if fc.status in (ST_REACHED, ST_CONVERTED):
            # 已触达过、或已转成计划的：段结束只是收尾，不改成作废
            return False
        # 段结束了也要先补判一次触达：如果系统停了几天、这条预估到现在才被检查，
        # 直接判作废就会把"其实到过我的价"的样本记成没到过，校准数据就偏了。
        if seg:
            _down = fc.direction == 'down'
            _ext = seg['seg_low'] if _down else seg['seg_high']
            if seg.get('bars_after') and ((_ext <= fc.target_price) if _down
                                          else (_ext >= fc.target_price)):
                fc.status = ST_REACHED
                fc.reached_price = round(float(_ext), 3)
                fc.reached_at = seg.get('extreme_at')
                fc.status_note = (f'段内曾{"跌到" if _down else "涨到"} {fc.reached_price}'
                                  f'（达目标 {fc.target_price}），这一周期现已走完')
                fc.updated_at = datetime.utcnow()
                return True
        fc.status = ST_INVALIDATED
        # 找不到段有一种合理情形：该段收盘后净振幅不足 1%，被弱段合并吸收进了前一段，
        # 它的 SignalStartIndex 就此消失（见 MacdSignalV2._merge_weak_segments）。
        seg_label = fc.signal_name or (fc.seg_start_at.strftime('%m-%d %H:%M')
                                       if fc.seg_start_at else '?')
        fc.status_note = ('这一周期已走完，全程未触达目标 —— 记录保留，'
                          '未触达的样本同样是校准 P 表的证据' if seg else
                          f'{_MISSING_SEG_NOTE}（{seg_label}），可能是弱段被合并或 15m 数据重算')
        fc.updated_at = datetime.utcnow()
        return True

    # 2) 触达没有 —— 用段内极值判定：盘中冲到过就算到过，不必收盘价站上
    down = fc.direction == 'down'
    ext = seg['seg_low'] if down else seg['seg_high']
    if live_price is not None:
        ext = min(ext, float(live_price)) if down else max(ext, float(live_price))
    hit = (ext <= fc.target_price) if down else (ext >= fc.target_price)
    if hit and seg.get('bars_after') and fc.reached_at is None:
        fc.reached_price = round(float(ext), 3)
        fc.reached_at = seg.get('extreme_at') or _now_for(fc.stock_code)
        note = (f'下预估后{"最低" if down else "最高"} {fc.reached_price} '
                f'已达目标 {fc.target_price}')
        if fc.status == ST_PENDING:
            fc.status = ST_REACHED
        elif fc.status == ST_CONVERTED:
            note += f'（计划 {fc.plan_id} 的买点已到）'
        elif fc.status == ST_EXPIRED:
            note += '（超过预估结束时间之后才到）'
        fc.status_note = note
        fc.updated_at = datetime.utcnow()
        return True

    # 3) 过期（段还活着，但已经走过了预估的结束时间）
    if (fc.status == ST_PENDING and fc.proj_end_at
            and seg['last_bar_at'] > fc.proj_end_at):
        fc.status = ST_EXPIRED
        fc.status_note = f'周期比预估的长：已过预估结束时间 {fc.proj_end_at:%Y-%m-%d %H:%M}，段还在走、仍未触达'
        fc.updated_at = datetime.utcnow()
        return True
    return False


def review(fc: CycleForecast, df: pd.DataFrame = None) -> bool:
    """段结束后回填实际值与误差（**不管有没有触达都要回填** —— 没触达的样本
    同样是校准 P 表的证据，只统计成功的会把分位系统性调偏）。"""
    if fc.reviewed_at:
        return False
    if df is None:
        df = _load_15m(fc.stock_code)
    seg = _segment_of(df, fc.seg_start_at) if not df.empty else {}
    if not seg or seg.get('is_active'):
        return False        # 段还没走完，等下次

    fc.actual_extreme = seg['extreme']
    fc.actual_extreme_at = seg['extreme_at']
    fc.actual_amp_pct = seg['amp_pct']
    fc.actual_len_bars = seg['bars']
    if fc.actual_amp_pct is not None and fc.proj_amp_pct is not None:
        fc.amp_err_pct = round(fc.actual_amp_pct - fc.proj_amp_pct, 2)
    if fc.actual_len_bars is not None and fc.proj_len_bars is not None:
        fc.len_err_bars = int(fc.actual_len_bars - fc.proj_len_bars)
    fc.reviewed_at = datetime.utcnow()
    fc.updated_at = datetime.utcnow()
    return True


def list_for_stock(code: str, limit: int = 20, refresh_status: bool = True) -> list:
    """取某股票的预估列表（默认顺带刷新状态 + 回填已结束段的复盘）。"""
    CycleForecast.ensure_table()
    rows = (CycleForecast.query.filter(CycleForecast.stock_code == code)
            .order_by(CycleForecast.id.desc()).limit(limit).all())
    hist, df = _load_frames(code) if rows else (pd.DataFrame(), pd.DataFrame())
    if refresh_status and rows:
        changed = False
        for fc in rows:
            changed |= refresh(fc, df=df, hist=hist)
            changed |= review(fc, df=hist)      # 复盘只认收盘后口径
        if changed:
            db.session.commit()
    out = [r.to_dict() for r in rows]
    # 附上该段整段极值（下跌取最低、上涨取最高）：不再跟踪触达的记录
    # （作废/被替代/段已走完）在「距现价」一栏用它补位，看这一波实际走到哪。
    seg_cache = {}
    for fc, d in zip(rows, out):
        if df.empty or not fc.seg_start_at:
            continue
        key = fc.seg_start_at
        if key not in seg_cache:
            try:
                seg_cache[key] = _segment_of(df, key)
            except Exception as e:
                logger.warning(f'[forecast] {code} 段 {key} 极值计算失败: {e}')
                seg_cache[key] = {}
        seg = seg_cache[key]
        down = fc.direction == 'down'
        if seg:
            d['seg_extreme'] = round(seg['seg_low'] if down else seg['seg_high'], 3)
            d['seg_extreme_at'] = seg['extreme_at'].strftime('%Y-%m-%d %H:%M:%S') if seg.get('extreme_at') else None
            d['seg_active'] = bool(seg.get('is_active'))
            continue
        # 找不到该段（盘中按实时 1m 切的段，本地 15m 还没有 / 弱段被合并）：
        # 从段起点（趋势名里的 #YYMMDD-HHMM 优先，否则 seg_start_at）往后取窗口极值。
        # 下跌段在最低点结束、上涨段在最高点结束，所以窗口极值就是该段的极值。
        start = _start_from_signal_name(fc.signal_name) or fc.seg_start_at
        win = df[df['date'] >= pd.Timestamp(start)]
        if win.empty:
            continue
        col = 'low' if down else 'high'
        vals = win[col].astype(float)
        idx = vals.idxmin() if down else vals.idxmax()
        d['seg_extreme'] = round(float(vals.loc[idx]), 3)
        d['seg_extreme_at'] = win.loc[idx, 'date'].strftime('%Y-%m-%d %H:%M:%S')
        d['seg_active'] = None          # 段对不上，不确定是否走完
        d['seg_extreme_approx'] = True
    # 真实幅度：整段至今的极值 vs 段起点价（与 proj_amp_pct 同口径）。
    # 注意 reached_price 是「首次触达目标」那一刻的价，写入后不再变（校准要的是这个事实），
    # 不能拿它当"走到哪了"——段继续往下走时它会一直停在首触价。
    for fc, d in zip(rows, out):
        if fc.reviewed_at and fc.actual_extreme is not None:
            ext, ext_at = fc.actual_extreme, d.get('actual_extreme_at')
        else:
            ext, ext_at = d.get('seg_extreme'), d.get('seg_extreme_at')
        d['real_extreme'] = ext
        d['real_extreme_at'] = ext_at
        sp = fc.seg_start_price
        d['real_amp_pct'] = (round(abs(ext - sp) / sp * 100, 2)
                             if ext is not None and sp else None)
    return out


def _start_from_signal_name(name):
    """从 ↓跌#261204-1045 这类趋势名解析段起点时间；解析不了返回 None。"""
    import re
    m = re.search(r'#(\d{6})-(\d{4})', name or '')
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), '%y%m%d%H%M')
    except ValueError:
        return None


def backfill_volume(limit: int = 500, force: bool = False) -> dict:
    """给量能字段还是空的老记录回补 —— 用**下预估当时**的 15m 与分位快照重建。

    量能是保存那一刻采集的，加这个功能之前存的记录自然是空的。但 15m parquet 与
    stock_dist_snapshot 都有历史，能还原当时看得到的数据（`as_of=forecast_at`），
    所以老记录不必作废。**绝不用今天的量能去解释当时的判断**，那是穿越。
    """
    CycleForecast.ensure_table()
    from App.services.forecast_volume_context import collect as _vol
    q = CycleForecast.query
    if not force:
        q = q.filter(CycleForecast.rvol_15m.is_(None))
    rows = q.order_by(CycleForecast.id.desc()).limit(limit).all()

    ok, empty, failed = 0, 0, []
    from App.utils.market import is_us
    for fc in rows:
        if is_us(fc.stock_code):
            continue
        try:
            v = _vol(fc.stock_code, fc.direction, as_of=fc.forecast_at)
        except Exception as e:
            failed.append({'id': fc.id, 'error': str(e)[:120]})
            continue
        if v.get('rvol_15m') is None and v.get('amp_dn_pct') is None:
            empty += 1          # 那时的 15m/快照都没有，补不出来
            continue
        for k in ('rvol_15m', 'rvol_base_n', 'v5_dn_pct', 'amp_dn_pct',
                  'vol_board_code', 'vol_board_name', 'board_rvol',
                  'bottom_vol_hit', 'vol_note'):
            setattr(fc, k, v.get(k))
        fc.updated_at = datetime.now()
        ok += 1
    if ok:
        db.session.commit()
    logger.info(f'[forecast] 量能回补：成功 {ok}，无数据 {empty}，失败 {len(failed)}')
    return {'checked': len(rows), 'filled': ok, 'no_data': empty, 'failed': failed}


def list_all(status_group: str = 'open', code: str = None, direction: str = None,
             limit: int = 300, do_refresh: bool = True) -> dict:
    """跨股票列出预估 + 校准统计。给「我的预估」总表页用。

    status_group: open 未结案(pending/reached/expired) / all 全部 / reviewed 已复盘 /
                  具体状态值也可直接传。
    每只股票的 15m 只读一次（既用来刷新状态，也用来取现价），别在循环里反复读盘。
    """
    CycleForecast.ensure_table()
    q = CycleForecast.query
    if code:
        q = q.filter(CycleForecast.stock_code == code.strip())
    if direction in ('up', 'down'):
        q = q.filter(CycleForecast.direction == direction)
    if status_group == 'open':
        q = q.filter(CycleForecast.status.in_(
            [ST_PENDING, ST_REACHED, ST_EXPIRED]))
    elif status_group == 'reviewed':
        q = q.filter(CycleForecast.reviewed_at.isnot(None))
    elif status_group and status_group != 'all':
        q = q.filter(CycleForecast.status == status_group)
    rows = q.order_by(CycleForecast.id.desc()).limit(limit).all()

    # 按股票分组：15m 只读一次
    by_code = {}
    for fc in rows:
        by_code.setdefault(fc.stock_code, []).append(fc)
    last_close, changed = {}, False
    for c, lst in by_code.items():
        hist, df = _load_frames(c)
        if df.empty:
            continue
        try:
            last_close[c] = round(float(df['close'].iloc[-1]), 3)
        except Exception:
            pass
        if do_refresh:
            for fc in lst:
                changed |= refresh(fc, df=df, hist=hist)
                changed |= review(fc, df=hist)
    if changed:
        db.session.commit()

    out = []
    for fc in rows:
        d = fc.to_dict()
        cur = last_close.get(fc.stock_code)
        d['last_close'] = cur
        # 距目标还有多远（只对还在等的有意义）
        if cur and fc.target_price and fc.status in TRACK_STATUSES:
            gap = ((cur - fc.target_price) / cur * 100 if fc.direction == 'down'
                   else (fc.target_price - cur) / cur * 100)
            d['gap_pct'] = round(gap, 2)
        else:
            d['gap_pct'] = None
        out.append(d)
    return {'rows': out, 'summary': _summary(), 'count': len(out)}


def _summary() -> dict:
    """全量汇总 + 按分位 P 分档的误差统计。

    这张统计表才是当初把 P / 拟合均值σ 一起存下来的目的：攒够样本后就能回答
    "P 该取多少"，把 live 页那张硬编码的 MTF_P_TABLE 从拍脑袋换成有据可依。
    未触达的样本同样计入 —— 只统计成功的会把分位系统性调偏。
    """
    all_rows = CycleForecast.query.all()
    st = {}
    for r in all_rows:
        st[r.status] = st.get(r.status, 0) + 1

    reviewed = [r for r in all_rows if r.reviewed_at and r.amp_err_pct is not None]

    def _avg(vals):
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 2) if vals else None

    buckets = [('P≤60', 0, 60), ('P61-75', 61, 75), ('P76-85', 76, 85), ('P86+', 86, 100)]
    by_p = []
    for label, lo, hi in buckets:
        grp = [r for r in reviewed if r.amp_p is not None and lo <= r.amp_p <= hi]
        if not grp:
            by_p.append({'label': label, 'n': 0})
            continue
        hit = sum(1 for r in grp if r.status == ST_REACHED or r.reached_at)
        # 分位偏差才是能直接改 MTF_P_TABLE 的量：pt 差受个股振幅量级影响没法横向汇总，
        # "预估 P65 → 实际平均 P82" 就是"这一档定低了 17 分位"，可以直接照着调。
        amp_pa = [r.amp_p_actual for r in grp if r.amp_p_actual is not None]
        len_pa = [r.len_p_actual for r in grp if r.len_p_actual is not None]
        amp_pd = [r.amp_p_actual - r.amp_p for r in grp
                  if r.amp_p_actual is not None and r.amp_p is not None]
        len_pd = [r.len_p_actual - r.len_p for r in grp
                  if r.len_p_actual is not None and r.len_p is not None]
        by_p.append({
            'label': label, 'n': len(grp),
            'amp_err_avg': _avg([r.amp_err_pct for r in grp]),
            'len_err_avg': _avg([r.len_err_bars for r in grp]),
            # 触达率：预估的目标价实际有没有走到
            'hit_rate': round(hit / len(grp) * 100, 1),
            'amp_p_actual_avg': _avg(amp_pa), 'len_p_actual_avg': _avg(len_pa),
            # 正 = 这一档定低了（实际走得比预估的分位更远），可上调
            'amp_p_bias': _avg(amp_pd), 'len_p_bias': _avg(len_pd),
        })

    # 放量分组 —— 这就是当初把量能一起存下来的目的：验证"底部放量→反弹概率增加"
    # 到底成不成立。**未触达的样本同样计入**，只统计成功的会把结论抬高。
    def _grp(rows_, label):
        if not rows_:
            return {'label': label, 'n': 0}
        hit = sum(1 for r in rows_ if r.reached_at)
        rv = [r for r in rows_ if r.reviewed_at and r.amp_err_pct is not None]
        return {'label': label, 'n': len(rows_),
                'hit_rate': round(hit / len(rows_) * 100, 1),
                'reviewed': len(rv),
                'amp_err_avg': _avg([r.amp_err_pct for r in rv])}

    scored = [r for r in all_rows if r.bottom_vol_hit is not None]
    by_vol = [_grp([r for r in scored if r.bottom_vol_hit], '底部放量命中'),
              _grp([r for r in scored if not r.bottom_vol_hit], '未命中')]
    # 板块共振：个股与板块同时放量
    withb = [r for r in all_rows if r.board_rvol is not None and r.rvol_15m is not None]
    by_board = [_grp([r for r in withb if r.board_rvol >= 1.5 and r.rvol_15m >= 1.5], '个股+板块同时放量'),
                _grp([r for r in withb if not (r.board_rvol >= 1.5 and r.rvol_15m >= 1.5)], '其余'),
                {'label': '无板块数据', 'n': len(all_rows) - len(withb)}]

    return {
        'total': len(all_rows),
        'by_status': st,
        'by_volume': by_vol,
        'by_board_resonance': by_board,
        'open': st.get(ST_PENDING, 0) + st.get(ST_REACHED, 0) + st.get(ST_EXPIRED, 0),
        'reviewed': len(reviewed),
        'amp_err_avg': _avg([r.amp_err_pct for r in reviewed]),
        'len_err_avg': _avg([r.len_err_bars for r in reviewed]),
        # 正=实际比预估走得更远/更久，负=预估偏乐观
        'amp_err_abs_avg': _avg([abs(r.amp_err_pct) for r in reviewed
                                 if r.amp_err_pct is not None]),
        # 全样本的分位偏差：整体是把 P 定低了还是定高了
        'amp_p_bias': _avg([r.amp_p_actual - r.amp_p for r in reviewed
                            if r.amp_p_actual is not None and r.amp_p is not None]),
        'len_p_bias': _avg([r.len_p_actual - r.len_p for r in reviewed
                            if r.len_p_actual is not None and r.len_p is not None]),
        'by_p': by_p,
        'min_samples_hint': 20,   # 少于这么多条，分档统计只能看看，别当结论
    }


def refresh_all(limit: int = 500) -> dict:
    """批量刷新所有未结案的预估 + 回填可复盘的（给收盘流水线用）。"""
    CycleForecast.ensure_table()
    rows = (CycleForecast.query
            .filter(db.or_(CycleForecast.status.in_(TRACK_STATUSES),
                           CycleForecast.reviewed_at.is_(None)))   # 含待复核的误判作废
            .order_by(CycleForecast.id.desc()).limit(limit).all())
    by_code = {}
    for fc in rows:
        by_code.setdefault(fc.stock_code, []).append(fc)

    stat = {'checked': len(rows), 'status_changed': 0, 'reviewed': 0, 'stocks': len(by_code)}
    for code, lst in by_code.items():
        hist, df = _load_frames(code)
        if df.empty:
            continue
        for fc in lst:
            if refresh(fc, df=df, hist=hist):
                stat['status_changed'] += 1
            if review(fc, df=hist):
                stat['reviewed'] += 1
    db.session.commit()
    return stat


# ==================== 转交易计划 ====================
def convert_to_plan(fc_id: int, quantity: int = 100, trade_mode: str = 'simulate',
                    stop_loss_price=None, note: str = None) -> dict:
    """把预估转成一条 TradePlan：目标价即计划买入价。

    预估表管"我怎么判断"，TradePlan 管"我打算怎么交易"，两边各司其职、互不污染。
    """
    from App.models.trade.trade_plan import TradePlan
    fc = CycleForecast.query.get(fc_id)
    if not fc:
        raise ValueError(f'预估 {fc_id} 不存在')
    if fc.plan_id:
        return {'plan_id': fc.plan_id, 'already': True}
    from App.utils.market import is_us
    if is_us(fc.stock_code):
        raise ValueError('美股暂不支持转交易计划（交易计划/持仓目前只有 A 股）')

    plan_id = f'FC{fc.id}-{fc.stock_code}-{datetime.now():%Y%m%d%H%M%S}'
    reason = (f'周期预估：{fc.direction} 段（起 {fc.seg_start_at:%Y-%m-%d %H:%M}，'
              f'起点价 {fc.seg_start_price}），振幅 P{fc.amp_p} → 预估整段 '
              f'{fc.proj_amp_pct}%，目标 {fc.target_price}；'
              f'长度 P{fc.len_p} → 预估 {fc.proj_len_bars} 根，'
              f'预估结束 {fc.proj_end_at:%Y-%m-%d %H:%M}' if fc.proj_end_at else '')
    plan = TradePlan(
        plan_id=plan_id,
        stock_code=fc.stock_code,
        stock_name=fc.stock_name or fc.stock_code,
        trade_mode=trade_mode,
        direction='long',
        status=TradePlan.STATUS_PENDING,
        entry_price=fc.target_price,
        target_price=None,
        stop_loss_price=stop_loss_price,
        current_price=fc.price_at,
        quantity=quantity,
        plan_time=datetime.utcnow(),
        expire_time=fc.proj_end_at,
        entry_reason=reason,
        strategy_name='cycle_forecast',
        notes=note or fc.note,
    )
    db.session.add(plan)
    fc.plan_id = plan_id
    fc.status = ST_CONVERTED
    fc.status_note = f'已转为交易计划 {plan_id}'
    fc.updated_at = datetime.utcnow()
    db.session.commit()
    logger.info(f'[forecast] {fc.stock_code} 预估 {fc.id} → 交易计划 {plan_id}')
    return {'plan_id': plan_id, 'entry_price': float(fc.target_price)}


# 可编辑字段。**分位 P 不在其中**：proj_amp_pct/target_price 是由 P 经正态拟合
# 算出来的，单独改 P 而不重算目标价，这条记录就自相矛盾（P 写 80、目标价却来自 P65），
# 校准统计会被这种脏样本带偏。想换 P 就回盘中页拖滑块重新保存 —— 同段旧记录会自动
# 置为 superseded，修改轨迹照样留着。
EDITABLE = ('target_price', 'proj_end_at', 'proj_len_bars', 'note')

# 已结案的不给改：段翻转后前提已不成立，已转计划的应该去改那张计划
EDITABLE_STATUSES = (ST_PENDING, ST_REACHED, ST_EXPIRED)


def update(fc_id: int, fields: dict) -> dict:
    """编辑一条预估。返回更新后的 dict。

    改了目标价会**同步重算 proj_amp_pct**（= |目标价 − 段起点价| / 段起点价），
    否则"振幅 20.41%"和"目标价 158"会对不上，图上那条线的纵向跨度也不再等于振幅。
    改完按新目标价重新判定触达状态（原来判过的 reached 要按新价重来）。
    """
    fc = CycleForecast.query.get(fc_id)
    if not fc:
        raise ValueError(f'预估 {fc_id} 不存在')

    # 备注不参与任何计算、也不进校准统计，所以任何状态都能改（写复盘心得常常正是
    # 段结束之后的事）。目标价/结束时间才受状态限制——它们一改，触达判定与校准
    # 样本都要跟着变，对已翻转/已转计划的记录改这些没有意义。
    locks = [k for k in ('target_price', 'proj_end_at', 'proj_len_bars') if k in fields]
    if locks and fc.status not in EDITABLE_STATUSES:
        hint = ('已转成交易计划：想改目标价请先「撤销转计划」，'
                f'或直接去交易管理改 {fc.plan_id}' if fc.status == ST_CONVERTED
                else '段已翻转/已作废，预估的前提不在了，改目标价没有意义')
        raise ValueError(f'这条预估的 {"、".join(locks)} 不可改（{hint}）；备注仍可编辑')

    changed = []
    if 'target_price' in fields:
        v = _f(fields.get('target_price'))
        if v is None or v <= 0:
            raise ValueError('目标价必须是正数')
        if fc.seg_start_price:
            # 方向要对得上：下跌段的目标价必须低于段起点，上涨段必须高于
            if fc.direction == 'down' and v >= fc.seg_start_price:
                raise ValueError(f'下跌段的目标价应低于段起点价 {fc.seg_start_price}')
            if fc.direction == 'up' and v <= fc.seg_start_price:
                raise ValueError(f'上涨段的目标价应高于段起点价 {fc.seg_start_price}')
        if v != fc.target_price:
            changed.append(f'目标价 {fc.target_price}→{v}')
            fc.target_price = v
            if fc.seg_start_price:
                fc.proj_amp_pct = round(
                    abs(v - fc.seg_start_price) / fc.seg_start_price * 100, 2)
            # 目标价变了，这条不再对应原来那个分位
            fc.amp_p_source = 'edited'

    if 'proj_end_at' in fields:
        v = _dt(fields.get('proj_end_at'))
        if v != fc.proj_end_at:
            changed.append(f'预估结束 {fc.proj_end_at:%m-%d %H:%M}→'
                           f'{v:%m-%d %H:%M}' if (fc.proj_end_at and v) else '预估结束时间')
            fc.proj_end_at = v
            fc.len_p_source = 'edited'
            # 长度必须跟着结束时间走，否则"139根"与新的结束时间对不上，
            # 图上那条线的横向跨度也不再等于 proj_len_bars
            if v and fc.seg_start_at:
                # +1：段长度含首尾两根（与 bars_in_trend 口径一致，段只有1根时=1），
                # 而 _bars_between 给的是两点之间的间距
                nb = _bars_between(fc.seg_start_at, v, fc.stock_code) + 1
                if nb > 1:
                    changed.append(f'预估长度 {fc.proj_len_bars}→{nb} 根')
                    fc.proj_len_bars = nb

    if 'proj_len_bars' in fields:
        v = _i(fields.get('proj_len_bars'))
        if v and v != fc.proj_len_bars:
            changed.append(f'预估长度 {fc.proj_len_bars}→{v} 根')
            fc.proj_len_bars = v

    if 'note' in fields:
        fc.note = (fields.get('note') or '').strip() or None

    if changed:
        # 目标价/结束时间变了，触达与过期都要按新值重判，所以先回到 pending
        fc.status = ST_PENDING
        fc.reached_at = None
        fc.reached_price = None
        fc.status_note = '已编辑：' + '；'.join(changed)
    fc.updated_at = datetime.now()
    db.session.commit()

    # 立刻按新参数刷一次状态（可能马上就是已触达）
    refresh(fc)
    db.session.commit()
    logger.info(f'[forecast] 编辑 {fc.stock_code} #{fc.id}: {changed or "仅备注"}')
    return fc.to_dict()


def unconvert(fc_id: int) -> dict:
    """撤销「转计划」：预估退回 pending 并解除与 TradePlan 的关联，从而可以再编辑。

    **不删那张 TradePlan** —— 它可能已经在执行了。只是断开引用，需要的话去交易管理
    自己处理；这里把 plan_id 留在 status_note 里，免得回头找不到是哪一张。
    """
    fc = CycleForecast.query.get(fc_id)
    if not fc:
        raise ValueError(f'预估 {fc_id} 不存在')
    if fc.status != ST_CONVERTED:
        raise ValueError(f'只有已转计划的才能撤销，当前状态：{fc.status}')
    old_plan = fc.plan_id
    fc.plan_id = None
    fc.status = ST_PENDING
    fc.status_note = f'已撤销转计划（原计划 {old_plan} 未删除，如不需要请去交易管理处理）'
    fc.updated_at = datetime.now()
    db.session.commit()
    refresh(fc)
    db.session.commit()
    logger.info(f'[forecast] {fc.stock_code} #{fc.id} 撤销转计划，原 {old_plan}')
    return {**fc.to_dict(), 'released_plan_id': old_plan}


def delete(fc_id: int) -> dict:
    """彻底删除一条预估。

    与 cancel 的区别：cancel 只改状态、记录留着（仍是校准 P 表的样本），
    delete 是真删。所以只在"这条纯属误操作/没意义"时用，别拿它清理正常的历史。
    已转成的 TradePlan 不动 —— 那是独立的交易计划，可能正在执行中。
    """
    fc = CycleForecast.query.get(fc_id)
    if not fc:
        raise ValueError(f'预估 {fc_id} 不存在')
    info = {'id': fc.id, 'stock_code': fc.stock_code, 'signal_name': fc.signal_name,
            'target_price': fc.target_price, 'status': fc.status,
            'plan_id': fc.plan_id, 'reviewed': bool(fc.reviewed_at)}
    db.session.delete(fc)
    db.session.commit()
    logger.info(f'[forecast] 删除预估 {info}')
    return info


def cancel(fc_id: int, reason: str = None) -> dict:
    fc = CycleForecast.query.get(fc_id)
    if not fc:
        raise ValueError(f'预估 {fc_id} 不存在')
    fc.status = ST_CANCELLED
    fc.status_note = reason or '手工作废'
    fc.updated_at = datetime.utcnow()
    db.session.commit()
    return fc.to_dict()
