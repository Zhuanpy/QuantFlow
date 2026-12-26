# -*- coding: utf-8 -*-
"""TDX 历史逐笔成交 → 1m K 线：TDX K 线接口失效后的 1m 主力来源。

为什么需要它
------------
2026-10 中起 TDX 公共服务器对 K 线 / 实时报价请求一律返回空，但「历史分笔成交」
(get_history_transaction_data) 仍正常，沪深北都有，可回溯到 2025 年以前。
分笔是约 3 秒一次的成交快照（时间精确到分钟），按分钟聚合即可还原 1m K 线。

口径（2026-11-29 单只验证，对照本地原 TDX 1m，600000/000001/300750/688981/920152）
----------------------------------------------------------------------------------
- 开盘/收盘、逐分钟成交量：沪深 100% 一致，全天量 0 差、额 ≤0.01%
- 最高/最低：95~100% 一致，差的都是 1 档——快照之间的瞬时极值会漏，数据源上限
- 北交所：个别分钟量在相邻分钟间错开，全天量一致
- 新浪 1m 的分钟边界与 TDX 不同（逐分钟量仅 2.5% 一致），所以本口径优先于新浪

聚合规则（与 TDX 原生 1m 对齐）
- 分笔时间 HH:MM 归入 HH:MM+1 那根（K 线时间标在结束时刻，09:31~11:30 / 13:01~15:00）
- 09:25 集合竞价并入 09:31；11:30、15:00 那一刻的成交并入 11:30、15:00 本根
- 量为 0 的分笔是收盘集合竞价（14:57~15:00）的虚拟撮合价，不是成交，不参与 OHLC
- 无成交的分钟：上一根收盘价平盘、零量（TDX 原生也是这样）；当天首笔成交前不造 K 线
- 15:00 之后（盘后固定价格 / 大宗）丢弃
- 成交量：分笔 vol 单位是手 → ×100 成「股」，与库内一致；成交额 = Σ price×vol×100
"""
from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pandas as pd

from App.codes.downloads.DlPytdx import AVAILABLE_SERVERS, get_market

logger = logging.getLogger(__name__)

M1_COLS = ['open', 'close', 'high', 'low', 'volume', 'money',
           'year', 'month', 'day', 'hour', 'minute', 'date']
_PAGE = 2000
_GRID = list(range(9 * 60 + 31, 11 * 60 + 31)) + list(range(13 * 60 + 1, 15 * 60 + 1))


def _label(t: str):
    """分笔 'HH:MM' → 所属 1m 的结束分钟数；None = 丢弃。"""
    try:
        h, m = map(int, t.split(':')[:2])
    except Exception:
        return None
    x = h * 60 + m
    if x < 9 * 60 + 30:
        return 9 * 60 + 31
    if x < 11 * 60 + 30:
        return x + 1
    if x == 11 * 60 + 30:
        return x
    if x < 13 * 60:
        return None
    if x < 15 * 60:
        return x + 1
    if x == 15 * 60:
        return x
    return None


def ticks_to_1m(ticks: pd.DataFrame, day: date) -> pd.DataFrame:
    """一天的分笔 → 1m（schema = quarters parquet）。无有效成交返回空表。"""
    if ticks is None or ticks.empty:
        return pd.DataFrame(columns=M1_COLS)
    df = ticks.copy()
    df['lab'] = df['time'].map(_label)
    df = df.dropna(subset=['lab'])
    df = df[df['vol'] > 0]
    if df.empty:
        return pd.DataFrame(columns=M1_COLS)
    df['amt'] = df['price'] * df['vol'] * 100
    g = df.groupby('lab')
    bars = pd.DataFrame({
        'open': g['price'].first(), 'high': g['price'].max(), 'low': g['price'].min(),
        'close': g['price'].last(), 'volume': g['vol'].sum() * 100.0, 'money': g['amt'].sum(),
    }).reindex(_GRID)
    first = bars['close'].first_valid_index()
    bars = bars.loc[first:]
    miss = bars['close'].isna()
    bars['close'] = bars['close'].ffill()
    for c in ('open', 'high', 'low'):
        bars.loc[miss, c] = bars.loc[miss, 'close']
    bars.loc[miss, ['volume', 'money']] = 0.0
    base = datetime(day.year, day.month, day.day)
    bars.index = [base + timedelta(minutes=int(x)) for x in bars.index]
    bars = bars.rename_axis('date').reset_index()
    for c in ('year', 'month', 'day', 'hour', 'minute'):
        bars[c] = getattr(bars['date'].dt, c)
    return bars[M1_COLS]


def _fetch_ticks(api, code: str, day: date) -> pd.DataFrame:
    """分页取全天分笔（start=0 是当天最后一页，往前翻）。连接异常向上抛。"""
    mkt = get_market(code)
    d = int(day.strftime('%Y%m%d'))
    pages, start = [], 0
    while True:
        x = api.get_history_transaction_data(mkt, code, start, _PAGE, d)
        if x is None:
            raise ConnectionError('分笔请求无响应')
        pages.insert(0, x)
        if len(x) < _PAGE:
            break
        start += _PAGE
        if start > 200 * _PAGE:          # 保险：异常数据防死循环
            break
    rows = [r for p in pages for r in p]
    return pd.DataFrame(rows, columns=['time', 'price', 'vol', 'buyorsell']) if rows \
        else pd.DataFrame(columns=['time', 'price', 'vol', 'buyorsell'])


def _connect_one(probe_day: date, exclude=()):
    """连一台「分笔取得到数据」的服务器。返回 (api, addr) 或 (None, None)。"""
    from pytdx.hq import TdxHq_API
    for ip, port in AVAILABLE_SERVERS:
        addr = f'{ip}:{port}'
        if addr in exclude:
            continue
        api = TdxHq_API(raise_exception=False)
        try:
            if not api.connect(ip, port, time_out=5):
                continue
            ok = api.get_history_transaction_data(0, '000001', 0, 1, int(probe_day.strftime('%Y%m%d')))
            if ok:
                return api, addr
        except Exception as e:
            logger.debug(f'[分笔] {addr} 不可用: {e}')
        try:
            api.disconnect()
        except Exception:
            pass
    return None, None


class TickPool:
    """N 条分笔连接（每条只被一个线程同时使用），按股票的多个交易日并行取。

    用法：
        pool = TickPool(probe_day, size=3)
        if pool.ok: res = pool.fetch_1m_days('600000', [date(...), ...])
        pool.close()
    """

    def __init__(self, probe_day: date, size: int = 3):
        self.probe_day = probe_day
        self._q: queue.Queue = queue.Queue()
        self._addrs = set()
        self._lock = threading.Lock()
        # 并发探全部服务器取前 size 台（以前串行连 3 条要 ~17s）；不够分再复用同一台
        from App.codes.downloads.DlPytdx import probe_servers_parallel
        d = int(probe_day.strftime('%Y%m%d'))
        got = probe_servers_parallel(
            AVAILABLE_SERVERS, lambda a: bool(a.get_history_transaction_data(0, '000001', 0, 1, d)),
            want=size)
        for api, addr in got:
            self._addrs.add(addr)
            self._q.put((api, addr))
        while got and self._q.qsize() < size:
            api, addr = _connect_one(probe_day)
            if api is None:
                break
            self._q.put((api, addr))
        self.size = self._q.qsize()
        self.ok = self.size > 0
        if self.ok:
            logger.info(f'[分笔] 已连接 {self.size} 条：{sorted(self._addrs)}')
        else:
            logger.error('[分笔] 没有可用的分笔服务器')

    def _reconnect(self, bad_addr):
        api, addr = _connect_one(self.probe_day, exclude={bad_addr})
        if api is None:
            api, addr = _connect_one(self.probe_day)
        return api, addr

    def _one(self, code: str, day: date):
        try:
            api, addr = self._q.get(timeout=180)   # 连接全断时别永远卡住
        except queue.Empty:
            return day, None, '没有可用的分笔连接'
        try:
            for attempt in range(3):
                try:
                    tk = _fetch_ticks(api, code, day)
                    return day, ticks_to_1m(tk, day), None
                except Exception as e:
                    logger.warning(f'[分笔] {code} {day} {addr} 失败({e})，换服务器重试')
                    try:
                        api.disconnect()
                    except Exception:
                        pass
                    new_api, new_addr = self._reconnect(addr)
                    if new_api is None:
                        api = None
                        return day, None, '分笔服务器全部不可用'
                    api, addr = new_api, new_addr
            return day, None, '分笔取数连续失败'
        finally:
            if api is not None:
                self._q.put((api, addr))
            else:
                with self._lock:
                    self.size -= 1
                    self.ok = self.size > 0

    def fetch_1m_days(self, code: str, days) -> dict:
        """返回 {day: df_1m}；df 为空 = 当天无成交（停牌）；None = 取数失败。"""
        days = sorted(set(days))
        if not days or not self.ok:
            return {}
        with ThreadPoolExecutor(max_workers=max(1, self.size)) as ex:
            res = list(ex.map(lambda d: self._one(code, d), days))
        return {d: (df if err is None else None) for d, df, err in res}

    def close(self):
        while not self._q.empty():
            api, _ = self._q.get_nowait()
            try:
                api.disconnect()
            except Exception:
                pass
