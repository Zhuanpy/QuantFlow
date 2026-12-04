"""下预估那一刻的**量能快照** —— 给 eval_cycle_forecast 记录用。

为什么要单独记
--------------
"底部放量 → 反弹概率增加"目前还是个**未经验证的假设**。预估表本来就是为验证这类
假设造的（它已经在记 分位P → 实际误差），把量能一并记下来，攒够样本后就能做
"放量组 vs 非放量组"的触达率对比，验证成立了才谈得上让它影响预估。
所以这里只**采集**，不参与任何判定，也不改变现有预估逻辑。

三个层次的量（都存原始值，同时记是否命中现有阈值）：
  个股相对量 rvol_15m   最新一根 15m 量 / 前 RVOL_N 根均量（与 bottom_volume_signal
                        完全同口径；盘中最后一根没走完时用 volume_projection 外推整根，
                        否则刚开盘那几分钟的量会把 RVOL 压到极低）
  周期量能分位 v5_dn_pct 本波最大分钟量在**历史下跌周期**中的经验分位，
                        与振幅分位 amp_dn_pct 同源同口径（都来自 stock_dist_snapshot）
  板块相对量 board_rvol 所属板块 15m 的同口径 RVOL —— 个股放量若有板块共振，
                        才像是资金在做这条主线，而不是单票异动

板块取不到就留空，不阻断保存：个股→板块映射走 industry_eastmoney，它只覆盖
86 个一级行业 + L1 池内概念，其余股票查不到板块（data_stock_daily.ss_board_code 是空的）。
统计时按"有板块量 / 无板块量"分开看即可。
"""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd
from sqlalchemy import text

from App.exts import db

logger = logging.getLogger(__name__)

# 直接复用底部放量信号的阈值，避免两套口径各说各话
try:
    from App.services.bottom_volume_signal import (
        AMP_DN_MIN, RVOL_N, RVOL_MIN,
    )
except Exception:      # 该模块不可用时的兜底，保持本模块可独立工作
    AMP_DN_MIN, RVOL_N, RVOL_MIN = 0.90, 20, 2.0


def _p15(code: str) -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / '15m' / f'{code}.parquet'


def _load(code: str, as_of=None) -> pd.DataFrame:
    """读 15m。as_of 给定时只保留该时刻及之前的 bar —— 用于给老记录回补当时的量能。"""
    fp = _p15(code)
    if not fp.exists():
        return pd.DataFrame()
    try:
        df = pd.read_parquet(fp)
    except Exception as e:
        logger.debug(f'[vol] 读取 {fp} 失败: {e}')
        return pd.DataFrame()
    if 'date' not in df.columns or 'volume' not in df.columns:
        return pd.DataFrame()
    df['date'] = pd.to_datetime(df['date'], errors='coerce')
    df = df.dropna(subset=['date']).sort_values('date').reset_index(drop=True)
    if as_of is not None:
        df = df[df['date'] <= pd.Timestamp(as_of)].reset_index(drop=True)
    return df


def _rvol(df: pd.DataFrame, project_forming: bool = True) -> dict:
    """最新一根的相对量。返回 {rvol, last_vol, base_avg, projected, last_bar_at}。"""
    out = {'rvol': None, 'last_vol': None, 'base_avg': None,
           'projected': False, 'last_bar_at': None}
    if df.empty or len(df) < RVOL_N + 1:
        return out
    vol = pd.to_numeric(df['volume'], errors='coerce')
    base = float(vol.iloc[-(RVOL_N + 1):-1].mean())
    cur = float(vol.iloc[-1]) if pd.notna(vol.iloc[-1]) else None
    last_ts = df['date'].iloc[-1]
    out['last_bar_at'] = last_ts.to_pydatetime()
    if cur is None or not base or base <= 0:
        return out

    # 盘中最后一根还没走完时按已走时间外推整根，否则 RVOL 会被系统性低估
    if project_forming:
        try:
            from App.services.volume_projection import current_bar_projection
            proj = current_bar_projection(last_ts, cur, base_avg=base)
            if proj.get('is_forming') and proj.get('projected_vol'):
                cur = float(proj['projected_vol'])
                out['projected'] = True
        except Exception as e:
            logger.debug(f'[vol] 外推当根失败，用原始量: {e}')

    out['last_vol'] = round(cur, 0)
    out['base_avg'] = round(base, 0)
    out['rvol'] = round(cur / base, 2)
    return out


def _dist_pct(code: str, as_of=None) -> dict:
    """从 stock_dist_snapshot 取振幅/量能经验分位（原始口径 merge_below=0）。

    as_of 给定时取**该日或之前**最近的一份 —— 回补老记录要用当时看得到的快照，
    拿今天的分位去解释当时的判断是穿越。
    """
    out = {'amp_dn_pct': None, 'v5_dn_pct': None, 'snapshot_date': None}
    try:
        eng = db.engines['quanttradingsystem']
        cond, params = '', {'c': code}
        if as_of is not None:
            cond = 'AND snapshot_date <= :d '
            params['d'] = as_of.date() if hasattr(as_of, 'date') else as_of
        with eng.connect() as conn:
            row = conn.execute(text(
                'SELECT snapshot_date, amp_dn_pct, v5_dn_pct FROM stock_dist_snapshot '
                'WHERE stock_code = :c AND merge_below = 0 ' + cond +
                'ORDER BY snapshot_date DESC LIMIT 1'), params).fetchone()
        if row:
            out['snapshot_date'] = row[0]
            out['amp_dn_pct'] = float(row[1]) if row[1] is not None else None
            out['v5_dn_pct'] = float(row[2]) if row[2] is not None else None
    except Exception as e:
        logger.debug(f'[vol] 读 {code} 分布快照失败: {e}')
    return out


def board_of(code: str) -> dict:
    """个股所属板块（industry_eastmoney 最新一份成分表反查）。查不到返回空。"""
    try:
        eng = db.engines['quanttradingsystem']
        with eng.connect() as conn:
            row = conn.execute(text("""
                SELECT ie.board_code, ie.board_name
                  FROM industry_eastmoney ie
                  JOIN (SELECT board_code, MAX(date) d FROM industry_eastmoney
                         GROUP BY board_code) m
                    ON ie.board_code = m.board_code AND ie.date = m.d
                 WHERE ie.stock_code = :c
                 LIMIT 1
            """), {'c': code}).fetchone()
        if row:
            return {'board_code': row[0], 'board_name': row[1]}
    except Exception as e:
        logger.debug(f'[vol] 反查 {code} 所属板块失败: {e}')
    return {'board_code': None, 'board_name': None}


def collect(code: str, direction: str = None, as_of=None) -> dict:
    """采集一份量能快照。任何一环取不到都只是留空，绝不抛错打断保存预估。

    as_of=None 表示"此刻"（保存预估时用）；给定时点则重建**当时**的量能，
    用于给量能字段还是空的老记录回补 —— 15m 与分位快照都有历史，能还原。
    """
    df = _load(code, as_of=as_of)
    # 历史时点的那根 bar 早就走完了，不能再按"未走完"外推
    rv = _rvol(df, project_forming=(as_of is None))
    dist = _dist_pct(code, as_of=as_of)
    bd = board_of(code)

    # 板块 15m：本地板块 parquet（东财原始 BKxxxx 或自建合成 BKxxxxS 都可）
    board_rvol = None
    if bd.get('board_code'):
        bdf = _load(bd['board_code'], as_of=as_of)
        if bdf.empty:
            bdf = _load(f"{bd['board_code']}S", as_of=as_of)
        if not bdf.empty:
            board_rvol = _rvol(bdf, project_forming=(as_of is None)).get('rvol')

    # 止跌确认（与 bottom_volume_signal 第③条同口径）
    stabilize = None
    if len(df) >= 2:
        last, prev = df.iloc[-1], df.iloc[-2]
        try:
            stabilize = bool(last['close'] >= last['open'] or last['close'] > prev['close'])
        except Exception:
            stabilize = None

    # 是否命中现有「底部放量」三条件 —— 只对下跌段有意义
    bottom = (dist['amp_dn_pct'] is not None and dist['amp_dn_pct'] >= AMP_DN_MIN)
    vol_up = (rv['rvol'] is not None and rv['rvol'] >= RVOL_MIN)
    hit = bool(direction == 'down' and bottom and vol_up and stabilize)

    # 记清楚差在哪一条，事后翻记录不用重新推断
    miss = []
    if direction == 'down':
        if not bottom:
            miss.append(f"底部区未到(振幅分位 {dist['amp_dn_pct']}"
                        f"<{AMP_DN_MIN})" if dist['amp_dn_pct'] is not None else '底部区未知')
        if not vol_up:
            miss.append(f"未放量(RVOL {rv['rvol']}<{RVOL_MIN})"
                        if rv['rvol'] is not None else '相对量未知')
        if not stabilize:
            miss.append('未见止跌')
    note = ('命中底部放量' if hit else ('；'.join(miss) if miss else '非下跌段，不适用'))
    if as_of is not None:
        note = f'[回补 {pd.Timestamp(as_of):%m-%d %H:%M}] ' + note

    return {
        'rvol_15m': rv['rvol'],
        'rvol_base_n': RVOL_N,
        'rvol_projected': rv['projected'],
        'v5_dn_pct': dist['v5_dn_pct'],
        'amp_dn_pct': dist['amp_dn_pct'],
        'vol_board_code': bd['board_code'],
        'vol_board_name': bd['board_name'],
        'board_rvol': board_rvol,
        'bottom_vol_hit': hit,
        'vol_note': note[:200],
        'thresholds': {'amp_dn_min': AMP_DN_MIN, 'rvol_min': RVOL_MIN, 'rvol_n': RVOL_N},
    }
