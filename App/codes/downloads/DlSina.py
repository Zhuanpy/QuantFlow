"""新浪行情 K 线：TDX / 东财都不可用时的兜底数据源（1m / 15m / 日K）。

为什么需要它
------------
2026-11 起 pytdx 内置 104 台行情服务器全部「连不上或连得上但返回空」（华泰 117.34.114.x 也失效），
东财 push2his 也连不上，全库 1m/15m/日K 停在 2026-10-16。新浪 getKLineData 仍可用，口径实测与本地一致：
  - 价格不复权，成交量单位「股」，成交额「元」
  - 时间标在 K 线结束时刻（1m: 09:31~15:00；15m: 09:45~15:00）
  - 与本地 15m 重叠段：收盘/成交量偏差 < 0.5%；新浪 1m 聚合 15m 与新浪 15m 完全一致

回溯深度（单次最多返回的根数）：1m 1970 根 ≈ 8 个交易日；15m 1023 根 ≈ 64 个交易日；日K 1023 根 ≈ 4 年。
所以 1m 只能接住「最近一周」；更早的断档由 15m 直接补（见 App/services/m15_patch.py）。

差异处理
--------
- 新浪 1m 每天 238 根，缺收盘集合竞价期间的 14:58 / 14:59；本地(TDX) 是平盘近零量占位 → 这里补成平盘零量
- 当天未收盘（15:05 前）的数据不完整，一律丢弃，避免把半天当一整天写进库
- 板块(BK)、非 A 股代码不支持，返回空表

限速：进程内全局最小请求间隔（默认 0.35s，环境变量 SINA_MIN_INTERVAL 可调），批量下载时多线程共享。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, time as dt_time

import pandas as pd
import requests

logger = logging.getLogger(__name__)

_URL = 'https://quotes.sina.cn/cn/api/jsonp_v2.php/x/CN_MarketDataService.getKLineData'
_UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'Referer': 'https://finance.sina.com.cn/'}
_COLS = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']
MAX_LEN = {1: 1970, 15: 1023, 30: 1023, 60: 1023, 240: 1023}

_MIN_INTERVAL = float(os.environ.get('SINA_MIN_INTERVAL', '0.35'))
_rl_lock = threading.Lock()
_last_call = [0.0]


def sina_symbol(code: str):
    """股票代码 → 新浪 symbol；板块/不认识的返回 None。"""
    code = str(code).strip()
    if not code.isdigit() or len(code) != 6:
        return None
    # 北交所 92xxxx 必须先于「9 开头→沪」判断（沪市 9 开头只有 900xxx B 股），
    # 否则 920239 会拼成 sh920239，新浪返回空，北交所个股的兜底全部静默失效
    if code.startswith(('4', '8', '92')):
        return 'bj' + code
    if code.startswith(('6', '9')):
        return 'sh' + code
    if code.startswith(('0', '2', '3')):
        return 'sz' + code
    return None


def _throttle():
    with _rl_lock:
        wait = _MIN_INTERVAL - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _session_done_cutoff():
    """当天 15:05 前，今天的 K 线视为未完成。返回「保留 < 此日期」的日期；收盘后返回 None（全保留）。"""
    now = datetime.now()
    if now.time() < dt_time(15, 5):
        return pd.Timestamp(now.date())
    return None


def fetch_kline(code: str, scale: int, datalen: int | None = None, retries: int = 3,
                keep_today: bool = False) -> pd.DataFrame:
    """拉新浪 K 线。scale: 1/5/15/30/60/240(日)。失败/限流返回空表，不抛。
    keep_today: 盘中也保留今天未收盘的 K 线（只给盘中实时用，别拿去入库）。"""
    sym = sina_symbol(code)
    if not sym:
        return pd.DataFrame(columns=_COLS)
    datalen = datalen or MAX_LEN.get(scale, 1023)
    last_err = None
    for i in range(retries):
        _throttle()
        try:
            r = requests.get(_URL, headers=_UA, timeout=15,
                             params={'symbol': sym, 'scale': scale, 'ma': 'no', 'datalen': datalen})
            t = r.text
            body = t[t.find('(') + 1:t.rfind(')')] if '(' in t else ''
            if not body.strip().startswith('['):
                # null / 空 / 被限流时返回的非 JSON
                last_err = f'非预期响应: {t[:80]!r}'
                if body.strip() in ('null', ''):
                    return pd.DataFrame(columns=_COLS)   # 该代码无数据（停牌/退市/不存在），不必重试
                time.sleep(1.5 * (i + 1))
                continue
            rows = json.loads(body)
            if not rows:
                return pd.DataFrame(columns=_COLS)
            df = pd.DataFrame(rows).rename(columns={'day': 'date', 'amount': 'money'})
            df['date'] = pd.to_datetime(df['date'])
            for c in ('open', 'close', 'high', 'low', 'volume', 'money'):
                df[c] = pd.to_numeric(df.get(c), errors='coerce')
            if 'money' not in df or df['money'].isna().all():
                df['money'] = df['close'] * df['volume']
            df = df[_COLS].dropna(subset=['close']).drop_duplicates('date').sort_values('date')
            cut = None if keep_today else _session_done_cutoff()
            if cut is not None:
                df = df[df['date'] < cut]
            return df.reset_index(drop=True)
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (i + 1))
    logger.warning(f'[新浪] {code} scale={scale} 拉取失败: {last_err}')
    return pd.DataFrame(columns=_COLS)


def _fill_close_auction(df: pd.DataFrame) -> pd.DataFrame:
    """补齐每天缺的分钟（主要是 14:58/14:59 收盘集合竞价）：平盘、零量，价格取上一根收盘。"""
    if df.empty:
        return df
    out = []
    for d, g in df.groupby(df['date'].dt.date):
        day = pd.Timestamp(d)
        grid = pd.DatetimeIndex(
            list(pd.date_range(day + pd.Timedelta(hours=9, minutes=31), day + pd.Timedelta(hours=11, minutes=30), freq='1min'))
            + list(pd.date_range(day + pd.Timedelta(hours=13, minutes=1), day + pd.Timedelta(hours=15), freq='1min')))
        g = g.set_index('date')
        # 只补「当天已开始交易之后、收盘之前」的缺口；开盘前没数据的（停牌/首日半天）不凭空造
        grid = grid[grid >= g.index.min()]
        g = g.reindex(grid)
        missing = g['close'].isna()
        g['close'] = g['close'].ffill()
        for c in ('open', 'high', 'low'):
            g.loc[missing, c] = g.loc[missing, 'close']
        g.loc[missing, ['volume', 'money']] = 0.0
        out.append(g.reset_index().rename(columns={'index': 'date'}))
    return pd.concat(out, ignore_index=True)[_COLS]


def _drop_truncated_first_day(df: pd.DataFrame, first_bar: dt_time) -> pd.DataFrame:
    """按根数截取时，返回的最早一天通常从盘中某根开始（半天）——当成整天写进库会被误判为已补齐，丢掉。"""
    if df.empty:
        return df
    d0 = df['date'].dt.date.min()
    first = df.loc[df['date'].dt.date == d0, 'date'].min().time()
    return df[df['date'].dt.date != d0].reset_index(drop=True) if first > first_bar else df


def sina_1m(code: str) -> pd.DataFrame:
    """最近约 8 个交易日的 1m（已收盘、且从开盘起完整的日子），schema 与 pytdx 1m 一致。"""
    return _fill_close_auction(_drop_truncated_first_day(fetch_kline(code, 1), dt_time(9, 31)))


def sina_1m_today(code: str) -> pd.DataFrame:
    """盘中实时：今天到目前为止的 1m（含正在走的那根），不补收盘竞价、不截断。
    只给 live 页写 quarters_live 用——sina_1m 在 15:05 前会丢掉今天，盘中拿不到当天。"""
    df = fetch_kline(code, 1, 300, keep_today=True)
    if df.empty:
        return df
    return df[df['date'].dt.date == datetime.now().date()].reset_index(drop=True)


def sina_15m(code: str) -> pd.DataFrame:
    """最近约 64 个交易日的 15m（已收盘、且从开盘起完整的日子）。"""
    return _drop_truncated_first_day(fetch_kline(code, 15), dt_time(9, 45))


def sina_daily(code: str, datalen: int = 1023) -> pd.DataFrame:
    """日K（不复权，成交量=股）；date 为纯日期的 Timestamp。"""
    df = fetch_kline(code, 240, datalen)
    if not df.empty:
        df['date'] = df['date'].dt.normalize()
    return df


# ==================== 遗留：新浪财经页面抓 PE（初始提交即有，目前无调用方，原样保留） ====================
# selenium 改为在方法内导入：上面的 K 线兜底被下载主流程 import，不应因此强依赖 selenium。
class DownloadData:  # 新浪财经下载数据

    @classmethod
    def Pe(cls, mk, stock_code):
        from selenium import webdriver
        web = f'https://finance.sina.com.cn/realstock/company/{mk}{stock_code}/nc.shtml'
        driver = webdriver.Chrome()
        driver.get(web)
        pe = driver.find_element_by_xpath('/html/body/div[7]/div[3]/div[1]/div[1]/div[2]/div[2]/table/tbody/tr[4]/td[3]').text
        driver.close()
        return pe
