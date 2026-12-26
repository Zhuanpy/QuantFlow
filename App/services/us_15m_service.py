# -*- coding: utf-8 -*-
"""美股 15m 生成：data/us/quarters 的 1m → data/us/15m/<SYM>.parquet，并算 v2 趋势信号 + 周期统计。

口径（全部美东时间，与富途 time_key 一致，K 线标在**结束**时间）：
  - 1m 09:31~16:00 共 390 根 → 15m 09:45~16:00 共 26 根；半日市 09:31~13:00 → 14 根
  - 分桶：结束时间向上取整到 15 分钟（09:31~09:45 → 09:45 那根）
  - 信号：与 A 股完全同一套（compute_v2_signals_pipeline 混合方向条件 + StatisticsMACD 周期统计），
    口径一致才能在盘中页 / 预估里复用同一套分布与 P 表逻辑
  - A 股 15m 里依赖 1m 量能的列（Daily1mVolMax* 等）这里留空：那几列只用于 A 股底部放量信号

整表重算而非增量：美股只有几十只，单只几秒；增量拼接在段边界上容易算错起点（A 股踩过）。
"""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

BARS_PER_DAY = 26
BAR_TIMES = tuple(f'{h:02d}:{m:02d}' for h, m in
                  [(9, 45)] + [(h, m) for h in range(10, 16) for m in (0, 15, 30, 45)] + [(16, 0)])
assert len(BAR_TIMES) == BARS_PER_DAY


def us_15m_dir() -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / 'us' / '15m'


def path_15m(symbol: str) -> Path:
    return us_15m_dir() / f'{symbol}.parquet'


def load_1m(symbol: str) -> pd.DataFrame:
    from App.services.us_data_futu import us_quarters_dir
    parts = sorted(us_quarters_dir().rglob(f'{symbol}.parquet'))
    frames = []
    for p in parts:
        try:
            frames.append(pd.read_parquet(p, columns=['date', 'open', 'high', 'low', 'close', 'volume', 'money']))
        except Exception:
            logger.exception(f'[us15m] 读取失败 {p}')
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    df['date'] = pd.to_datetime(df['date'])
    return (df.dropna(subset=['date', 'open', 'close'])
              .drop_duplicates('date', keep='last').sort_values('date').reset_index(drop=True))


def resample_15m(m1: pd.DataFrame) -> pd.DataFrame:
    if m1.empty:
        return pd.DataFrame()
    b = m1.assign(bucket=m1['date'].dt.ceil('15min'))
    g = b.groupby('bucket', sort=True)
    out = pd.DataFrame({
        'open': g['open'].first(), 'close': g['close'].last(),
        'high': g['high'].max(), 'low': g['low'].min(),
        'volume': g['volume'].sum(), 'money': g['money'].sum(min_count=1),
    }).reset_index().rename(columns={'bucket': 'date'})
    # 只留常规时段的桶（1m 已过滤到 09:31~16:00，这里是保险）
    hhmm = out['date'].dt.strftime('%H:%M')
    return out[(hhmm >= '09:45') & (hhmm <= '16:00')].reset_index(drop=True)


def _signals(df15: pd.DataFrame) -> pd.DataFrame:
    """与 backfill_v2._process_one 同一流程。"""
    from App.codes.Signals.MacdSignalV2 import compute_v2_signals_pipeline
    from App.codes.Signals.StatisticsMacd import StatisticsMACD
    df = compute_v2_signals_pipeline(df15.copy(), n=7)
    if 'Daily1mVolMax5' not in df.columns:
        df['Daily1mVolMax5'] = pd.NA            # s_StartEndIndex 会读它；美股不算 1m 量能
    df = StatisticsMACD.s_StartEndIndex(df)
    df = StatisticsMACD.s_CycleAmplitude(df)
    df = StatisticsMACD.s_CycleLength(df)
    return df


def build_15m(symbol: str) -> dict:
    """整表重建该股的 15m。返回 {symbol, bars, days, start, end, last_trend, last_trend_start}。"""
    m1 = load_1m(symbol)
    if m1.empty:
        raise RuntimeError('本地没有 1m 数据')
    df15 = resample_15m(m1)
    if len(df15) < 40:
        raise RuntimeError(f'15m 只有 {len(df15)} 根，样本太少算不了趋势')
    df = _signals(df15)
    out = path_15m(symbol)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.tmp.parquet')
    df.to_parquet(tmp, index=False)
    tmp.replace(out)                           # 原子替换：页面读到的永远是完整文件
    sig = pd.to_numeric(df.get('Signal'), errors='coerce').dropna()
    last_sig = int(sig.iloc[-1]) if len(sig) else 0
    sidx = df['SignalStartIndex'].dropna() if 'SignalStartIndex' in df.columns else pd.Series(dtype=object)
    return {
        'symbol': symbol, 'bars': int(len(df)),
        'days': int(df['date'].dt.normalize().nunique()),
        'start': df['date'].iloc[0].strftime('%Y-%m-%d'),
        'end': df['date'].iloc[-1].strftime('%Y-%m-%d %H:%M'),
        'last_trend': 'up' if last_sig > 0 else ('down' if last_sig < 0 else None),
        'last_trend_start': pd.Timestamp(sidx.iloc[-1]).strftime('%Y-%m-%d %H:%M') if len(sidx) else None,
    }


def read_15m(symbol: str) -> pd.DataFrame:
    p = path_15m(symbol)
    if not p.exists():
        return pd.DataFrame()
    df = pd.read_parquet(p)
    df['date'] = pd.to_datetime(df['date'])
    return df


def info_15m(symbol: str):
    """15m 文件概况（不读全表：只读 date 列）。没有返回 None。"""
    p = path_15m(symbol)
    if not p.exists():
        return None
    try:
        d = pd.to_datetime(pd.read_parquet(p, columns=['date'])['date'])
    except Exception:
        return None
    if d.empty:
        return None
    import datetime as _dt
    return {'bars': int(len(d)), 'start': d.min().strftime('%Y-%m-%d'),
            'end': d.max().strftime('%Y-%m-%d %H:%M'),
            'built_at': _dt.datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M')}
