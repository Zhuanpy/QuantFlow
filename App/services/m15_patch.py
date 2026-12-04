"""15m 补丁：1m 补不回来的日子，用新浪 15m 直接补成 15m K 线。

背景：TDX 失效后，1m 只能从新浪拿到最近约 8 个交易日；更早的断档（如 2026-10-19 起的 20 天）
没有任何免费 1m 源。新浪 15m 能回溯约 64 个交易日，口径与本地一致，所以用它补 15m。

存放：data/15m_patch/<code>.parquet，列 = date/open/close/high/low/volume/money（与 1m 重采样出的 15m 同 schema）。
与 data/15m 分开存：data/15m 是「1m 重采样 + 信号」的结果，每次重生成会覆盖；补丁是原料，要能反复合并。

合并规则（merge_into）：在**算信号之前**把补丁 K 线插进 1m 重采样出的 15m 序列——只补「这一天完全没有 1m」的日子，
有 1m 的日子永远以 1m 为准。这样 MACD/趋势分段是连续的，不会跨过断档直接相连。
代价：补丁日没有 1m，`Daily1mVolMax*` / `Bar1mVolMax*` / `Cycle1mVolMax*` 等 1m 量能字段为空
（StatisticsMacd.s_Daily1mMax 已按日分组填充，不会把前一天的值顺延过来）。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

_COLS = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']


def _dir() -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / '15m_patch'


def patch_path(code: str) -> Path:
    return _dir() / f'{code}.parquet'


def load_patch(code: str) -> pd.DataFrame:
    p = patch_path(code)
    if not p.exists():
        return pd.DataFrame(columns=_COLS)
    df = pd.read_parquet(p)
    df['date'] = pd.to_datetime(df['date'])
    return df[_COLS]


def patch_days(code: str) -> list[date]:
    df = load_patch(code)
    return sorted(set(df['date'].dt.date)) if not df.empty else []


def save_patch(code: str, df15: pd.DataFrame) -> int:
    """合并写入补丁，返回新增的天数。"""
    if df15 is None or df15.empty:
        return 0
    old = load_patch(code)
    before = set(old['date'].dt.date) if not old.empty else set()
    df15 = df15[_COLS].copy()
    df15['date'] = pd.to_datetime(df15['date'])
    merged = pd.concat([old, df15], ignore_index=True) if not old.empty else df15
    merged['date'] = pd.to_datetime(merged['date'])    # 与空表 concat 会把 date 退化成 object
    merged = merged.drop_duplicates('date', keep='last').sort_values('date').reset_index(drop=True)
    p = patch_path(code)
    p.parent.mkdir(parents=True, exist_ok=True)
    merged.to_parquet(p, index=False)
    return len(set(merged['date'].dt.date) - before)


def fill_days(code: str, days) -> dict:
    """用新浪 15m 补这些日子（只写新浪那天有完整 16 根的）。返回 {'days': [...], 'bars': n}。"""
    want = set(days)
    if not want:
        return {'days': [], 'bars': 0}
    from App.codes.downloads.DlSina import sina_15m
    df = sina_15m(code)
    if df.empty:
        return {'days': [], 'bars': 0, 'error': '新浪 15m 无数据（限流/停牌/代码不支持）'}
    df = df[df['date'].dt.date.isin(want)]
    cnt = df.groupby(df['date'].dt.date).size()
    full = set(cnt[cnt >= 16].index)          # 半天/停牌日不补，留给后续
    df = df[df['date'].dt.date.isin(full)]
    save_patch(code, df)
    return {'days': sorted(full), 'bars': len(df)}


def merge_into(code: str, df_15m: pd.DataFrame, df_1m: pd.DataFrame | None) -> pd.DataFrame:
    """把补丁插进 1m 重采样得到的 15m（算信号之前调用）。只补完全没有 1m 的日子，且不早于 1m 序列起点。"""
    patch = load_patch(code)
    if patch.empty:
        return df_15m
    have = set()
    start = None
    if df_1m is not None and not df_1m.empty:
        d1 = pd.to_datetime(df_1m['date'])
        have = set(d1.dt.date)
        start = d1.min()
    if df_15m is not None and not df_15m.empty:
        have |= set(pd.to_datetime(df_15m['date']).dt.date)
    patch = patch[~patch['date'].dt.date.isin(have)]
    if start is not None:
        patch = patch[patch['date'] >= start.normalize()]
    if patch.empty:
        return df_15m
    base = df_15m if df_15m is not None else pd.DataFrame(columns=_COLS)
    out = pd.concat([base, patch.astype({c: 'float64' for c in _COLS[1:]})], ignore_index=True)
    out['date'] = pd.to_datetime(out['date'])
    logger.info(f'[15m补丁] {code} 合并 {patch["date"].dt.date.nunique()} 天 / {len(patch)} 根（无 1m，来自新浪 15m）')
    return out.sort_values('date').reset_index(drop=True)
