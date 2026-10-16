# -*- coding: utf-8 -*-
"""板块成分股 1 分钟数据「修复」服务（后台运行 + 进度）。

对一批个股逐只执行：
  1) 本地 zip 全量导入：E:/User/Documents/stock/{SH|SZ|BJ}.{code}.zip
     → data/quarters/<年>/Q<季>/<code>.parquet（去重，覆盖到 ~2026-05）
  2) TDX(pytdx) 补近期：下近 ~90 天 1m → 合并进 quarters（补 5 月后缺口）
  3) 重生成 15m：data/15m/<code>.parquet（重采样 + MACD 信号）

全程幂等：按 date 去重，重复跑不会重复累加。复用 import_minute_zips 的三个 helper。
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import pandas as pd
from sqlalchemy import text

from App.exts import db

logger = logging.getLogger(__name__)

DEFAULT_ZIP_DIR = 'E:/User/Documents/stock'

# 进度状态（单任务串行；同一时间只允许一个修复任务）
_state = {
    'running': False, 'board': None, 'done': 0, 'total': 0, 'skipped': 0,
    'ok': 0, 'fail': 0, 'zip_added': 0, 'tdx_added': 0, 'daily_added': 0,
    'cur': None, 'error': None, 'failed': [], 'started': None,
    'paused': False, 'stopped': False,
    'cur_board': None, 'board_idx': 0, 'board_total': 0,   # 全部板块修复：板块级进度
    'cur_board_total': 0, 'cur_board_done': 0,             # 当前板块待更新数 / 已处理数
}
_lock = threading.Lock()
_pause = threading.Event()   # set = 暂停
_stop = threading.Event()    # set = 请求停止


def pause_repair():
    _pause.set()
    with _lock:
        _state['paused'] = True
    return True, '已暂停（当前这只处理完即停）'


def resume_repair():
    _pause.clear()
    with _lock:
        _state['paused'] = False
    return True, '已继续'


def stop_repair():
    _stop.set()
    _pause.clear()   # 若在暂停中，解除以便循环退出
    return True, '已请求停止'


def get_status() -> dict:
    with _lock:
        return dict(_state)


def _find_zip(code: str, zip_dir: Path):
    """zip 文件名是 {SH|SZ|BJ}.{code}.zip，逐个前缀试，命中即返回。"""
    for pfx in ('SH', 'SZ', 'BJ'):
        p = zip_dir / f'{pfx}.{code}.zip'
        if p.exists():
            return p
    return None


def _connect_tdx(exclude=()):
    """连一个可用的 TDX 行情服务器，返回 (api, 'ip:port')；都连不上返回 (None, None)。

    exclude: 跳过这些 'ip:port'——某台服务器刚刚对某只股票返回空，再连它没有意义。
    """
    from App.codes.downloads.DlPytdx import AVAILABLE_SERVERS
    from pytdx.hq import TdxHq_API
    for ip, port in AVAILABLE_SERVERS:
        addr = f'{ip}:{port}'
        if addr in exclude:
            continue
        try:
            a = TdxHq_API()
            if a.connect(ip, port, time_out=5):
                logger.info(f'[repair] TDX 已连接 {addr}')
                return a, addr
        except Exception:
            continue
    return None, None


def _tdx_recent_df(api, code: str, m1_cols, max_batches: int = 40, since=None, reconnect=None):
    """用 pytdx 翻页取近期 1m，转成 _M1_COLS schema 的 df。

    since: 已有数据的最新日期(date/Timestamp)。给定时只增量下载——翻到该日之前即停，
    最终只保留 >= since 当天的新数据，避免重复下载、减少对 TDX 服务器的流量。
    since=None 时取全部可回溯范围(约 90 交易日)。
    reconnect: 取数报错时用来换一条连接的回调，返回新 api 或 None。

    返回 (df, err, api)。
    err 非 None = 「这批数据不可信」，和「这只股票确实没有新数据」是两回事，分三种：
      1) 取数抛异常（网络/服务器故障）
      2) 换了服务器仍一根都取不到
      3) 取到了，但没能回溯到 since —— 中间有缺口
    以前这里是 `except Exception: break` + 空结果直接认输，把服务器问题吞掉当成"没数据"，
    页面上报「可能停牌/退市，或 TDX 缺此股数据」。实测同一只股票在 60.191.117.167 返回空、
    在 115.238.90.165 有完整数据——公共 TDX 服务器各自的数据覆盖并不一致，
    而 _connect_tdx 永远挑第一台可用的，于是这些股票每轮都失败。必须换服务器重试再下结论。
    第 3 种尤其要报：以前只看「最新日期够不够新」，服务器只给了最近 4 天也算补齐，
    结果 end_date 记成最新、中间十几个交易日是空的，还标了 success（600025 就是这么坏的）。
    api 一并返回，是因为换服务器后调用方要继续用新连接，不然后面每只都拿着坏/瞎的连接。
    """
    from App.codes.downloads.DlPytdx import get_market
    market = get_market(code)
    since_ts = pd.Timestamp(since).normalize() if since is not None else None

    def _page(_api, bars):
        """在一台服务器上翻页，把结果并进 bars。返回 (异常信息 or None)。"""
        prev_min = None
        i = 0
        while i < max_batches:
            try:
                data = _api.get_security_bars(8, market, code, i * 800, 800)  # 8=1分钟
            except Exception as e:
                return f'TDX 取数出错({type(e).__name__}: {e})'
            if not data:
                break
            for b in data:
                bars[b['datetime']] = b
            cmin = min(b['datetime'] for b in data)
            # 已翻到 since 当天或更早 → 需要的增量都拿到了，停
            if since_ts is not None and pd.Timestamp(cmin) <= since_ts:
                break
            if prev_min is not None and cmin >= prev_min:
                break
            prev_min = cmin
            if len(data) < 800:
                break
            i += 1
            time.sleep(0.03)
        return None

    def _short(bars):
        """这批数据是不是没回溯到 since（空 或 最早一根仍晚于 since）。"""
        if not bars:
            return True
        return since_ts is not None and pd.Timestamp(min(bars)) > since_ts

    bars = {}
    err = _page(api, bars)
    # 空 / 有缺口 / 报错 → 换一台没用过的服务器重来一遍，两台的结果取并集
    if (err or _short(bars)) and reconnect is not None:
        new_api = reconnect()
        if new_api is not None:
            api = new_api
            err2 = _page(api, bars)
            err = None if not _short(bars) else (err2 or err)
    if err is None and _short(bars):
        if not bars:
            err = 'TDX 换服务器后仍一根未取到（该股在公共行情服务器上无数据）'
        else:
            err = (f'数据不完整：最早只取到 {pd.Timestamp(min(bars)):%Y-%m-%d}，'
                   f'未回溯到本地最新 {since_ts:%Y-%m-%d}，中间存在缺口')
    if not bars:
        return None, err, api
    df = pd.DataFrame(list(bars.values())).rename(
        columns={'datetime': 'date', 'vol': 'volume', 'amount': 'money'})
    df['date'] = pd.to_datetime(df['date'])
    if since_ts is not None:
        df = df[df['date'] >= since_ts]   # 只留 since 当天起的新数据(当天重抓以补全)
        if df.empty:
            return None, err, api
    df['year'] = df['date'].dt.year
    df['month'] = df['date'].dt.month
    df['day'] = df['date'].dt.day
    df['hour'] = df['date'].dt.hour
    df['minute'] = df['date'].dt.minute
    for c in ('open', 'close', 'high', 'low', 'volume', 'money'):
        df[c] = pd.to_numeric(df[c], errors='coerce')
    return df[m1_cols], err, api


def _tdx_market_latest_date(api, codes, probe=5):
    """探一次「市场最新交易日」：取前 probe 只各自最新 1 根 1m，取其中最大日期。

    用于跳过本地已到该日的股票（不必再逐只翻页下载）。返回 Timestamp(归一到日) 或 None。
    只要有一只在正常交易，就能拿到市场最新交易日；多探几只是为兜底停牌股。
    """
    from App.codes.downloads.DlPytdx import get_market
    latest = None
    for code in codes[:probe]:
        try:
            data = api.get_security_bars(8, get_market(code), code, 0, 1)  # 8=1分钟，取最新1根
        except Exception:
            continue
        if data:
            d = pd.Timestamp(data[-1]['datetime']).normalize()
            if latest is None or d > latest:
                latest = d
    return latest


def _code_date_range(code, qdirs):
    """从已有 quarters 取该 code 的(最早, 最新)1m 日期。qdirs 为 year/Q 目录列表(新→旧)。"""
    latest = earliest = None
    for qd in qdirs:               # 新→旧：第一个含该 code 的季度即最新
        p = qd / f'{code}.parquet'
        if p.exists():
            try:
                latest = pd.to_datetime(pd.read_parquet(p, columns=['date'])['date']).max()
            except Exception:
                pass
            break
    for qd in reversed(qdirs):      # 旧→新：第一个含该 code 的季度即最早
        p = qd / f'{code}.parquet'
        if p.exists():
            try:
                earliest = pd.to_datetime(pd.read_parquet(p, columns=['date'])['date']).min()
            except Exception:
                pass
            break
    return earliest, latest


def _resample_daily(code: str, dq: Path):
    """读该 code 所有季度 1m → 按交易日聚合成日 K（OHLCV）。返回 df 或 None。"""
    parts = sorted(dq.rglob(f'{code}.parquet'))
    if not parts:
        return None
    pieces = []
    for p in parts:
        try:
            d = pd.read_parquet(p, columns=['date', 'open', 'high', 'low', 'close', 'volume', 'money'])
            pieces.append(d)
        except Exception:
            continue
    if not pieces:
        return None
    df = pd.concat(pieces, ignore_index=True)
    df['date'] = pd.to_datetime(df['date'])
    df = df.dropna(subset=['date']).sort_values('date')
    df['d'] = df['date'].dt.date
    g = df.groupby('d')
    daily = pd.DataFrame({
        'open': g['open'].first(), 'high': g['high'].max(),
        'low': g['low'].min(), 'close': g['close'].last(),
        'volume': g['volume'].sum(), 'money': g['money'].sum(),
    }).reset_index().rename(columns={'d': 'date'})
    return daily


def _upsert_daily(eng, code: str, daily) -> int:
    """把日 K 写入 data_stock_daily，仅插入缺失日期(不动已有行)。返回新增行数。"""
    if daily is None or daily.empty:
        return 0
    with eng.begin() as conn:
        existing = {r[0] for r in conn.execute(
            text('SELECT date FROM data_stock_daily WHERE stock_code = :c'), {'c': code}).fetchall()}
        new_rows = []
        for r in daily.itertuples(index=False):
            if r.date in existing:
                continue
            new_rows.append({'c': code, 'd': r.date,
                             'o': float(r.open), 'cl': float(r.close),
                             'h': float(r.high), 'l': float(r.low),
                             'v': float(r.volume) if pd.notna(r.volume) else None,
                             'm': float(r.money) if pd.notna(r.money) else None})
        if new_rows:
            conn.execute(text(
                'INSERT INTO data_stock_daily (stock_code,date,open,close,high,low,volume,money) '
                'VALUES (:c,:d,:o,:cl,:h,:l,:v,:m)'), new_rows)
    return len(new_rows)


def _code_record_ids(code):
    """一个股票代码对应的全部 stock_code_id。

    为什么是复数：data_stock_info 里有 17 个代码存在重复行（历史脏数据，名字里带全角/空格，
    如 '万科A' 与 '万  科Ａ'），每个 id 各自挂着一条 data_download_records。
    以前状态只用 .first() 写一行，另一行就永远停在 pending——一键修复整批入队后，
    这些"影子行"每次都被「筛 pending 续修」重新捞出来，队列永远清不空。
    同一代码的 1m 数据只有一份事实，所以状态要落到它的每一行上。"""
    from App.models.data.basic_info import StockInfo
    return [r[0] for r in StockInfo.query.filter(StockInfo.code == code)
            .with_entities(StockInfo.id).all()]


def _upsert_download_record(code, m1_last, fail_reason=None):
    """把该股 1m 最新日期回写 data_download_records（1m 下载账本）。缺行则建。
    m1_last: Timestamp/date/None。
    fail_reason: 非空表示「流程跑完了但没把数据补齐」，记 repair_status='failed' 并写进
      repair_error；为空才算真成功。没有它的话，TDX 连不上或该股取不到新数据这类
      静默空转也会被记成 success，页面上就是「success + 结束日期停在一个月前」。

    写入范围：end_date（数据事实，与盘后下载共用）+ repair_*（本流程的任务状态）。
    不碰 download_status/error_message/last_download_time —— 那是盘后下载的状态，
    修复去改会覆盖它当天的下载结果，并让 download_file() 误判「全池已是最新」。"""
    from datetime import datetime as _dt, date as _date
    from App.models.data.basic_info import StockInfo
    from App.models.data.Stock1m import DownloadRecord
    if m1_last is None:
        # 一根 1m 都没有：以前直接 return，记录会永远停在 processing，既不成功也不失败
        _set_record_status(code, 'failed',
                           error=fail_reason or '本轮未取到任何 1m 数据（本地无历史且下载为空）')
        return
    d = m1_last if isinstance(m1_last, _date) and not isinstance(m1_last, _dt) else pd.Timestamp(m1_last).date()
    sids = _code_record_ids(code)
    if not sids:
        return
    now = _dt.utcnow()
    status = 'failed' if fail_reason else 'success'
    err = fail_reason[:500] if fail_reason else None
    recs = DownloadRecord.query.filter(DownloadRecord.stock_code_id.in_(sids)).all()
    if not recs:
        # 新建行：download_* 记 pending（这只股票从没走过盘后下载流程），
        # record_date 必须给值，否则 record_date != '2050-01-01' 这类过滤会把 NULL 行滤掉
        db.session.add(DownloadRecord(
            stock_code_id=sids[0], download_status='pending', download_progress=0.0,
            repair_status=status, repair_progress=100.0, repair_error=err, repair_time=now,
            start_date=d, end_date=d, record_date=d,
            created_at=now, updated_at=now))
    else:
        # 同一代码的所有账本行一起写：同一只股票的 1m 数据只有一份事实，
        # 结论必须落到它每一行上（见 _code_record_ids 说明的重码影子行）
        for rec in recs:
            if rec.end_date is None or d > rec.end_date:
                rec.end_date = d
            rec.repair_status = status
            rec.repair_progress = 100.0
            rec.repair_error = err
            rec.repair_time = now
            rec.updated_at = now
    db.session.commit()


def mark_batch_repair_status(codes, status='pending', progress=0.0, error=None):
    """整批改 repair_status。只写 repair_*（download_* 是盘后下载那条流水线的账，不碰）。

    有了它修复页列表读起来就是个队列：pending → processing → success/failed/skipped。
    'pending' 是整个「中断可续」机制的支点——一键修复点下去先把整批标 pending，
    中途关页面/重启后，没修完的仍是 pending，筛「修复状态=pending」就是剩余队列。
    'skipped' 给预筛剔除的（本地已最新、没活干）：必须落终态，否则它们会永远停在
    pending，每次续修都被重新捞回来，队列永远清不空。

    返回实际改动的记录数。"""
    from datetime import datetime as _dt
    from App.models.data.basic_info import StockInfo
    from App.models.data.Stock1m import DownloadRecord
    if not codes:
        return 0
    now = _dt.utcnow()
    vals = {'repair_status': status, 'repair_progress': progress,
            'repair_error': (str(error)[:500] if error else None), 'updated_at': now}
    # repair_time 记「这轮处理完的时间」，只在终态写。pending 是入队、还没处理，
    # 写了会把上一轮真正修复的时间冲掉，列表上看不出这只股票上次是什么时候补的数。
    if status != 'pending':
        vals['repair_time'] = now
    n = 0
    for i in range(0, len(codes), 1000):          # 分批，避免 IN 子句过长
        chunk = codes[i:i + 1000]
        ids = [r.id for r in StockInfo.query.filter(StockInfo.code.in_(chunk))
               .with_entities(StockInfo.id).all()]
        if not ids:
            continue
        n += DownloadRecord.query.filter(DownloadRecord.stock_code_id.in_(ids)).update(
            vals, synchronize_session=False)
    db.session.commit()
    return n


def _set_record_status(code, status, error=None):
    """把该股的修复状态改成 processing/failed 等（列表实时显示动态）。缺行则忽略。
    只写 repair_*，理由同 _upsert_download_record；写该代码的所有行，理由见 _code_record_ids。"""
    from datetime import datetime as _dt
    from App.models.data.Stock1m import DownloadRecord
    sids = _code_record_ids(code)
    if not sids:
        return
    now = _dt.utcnow()
    DownloadRecord.query.filter(DownloadRecord.stock_code_id.in_(sids)).update(
        {'repair_status': status,
         'repair_error': (str(error)[:500] if error is not None else None),
         'repair_time': now, 'updated_at': now}, synchronize_session=False)
    db.session.commit()


def _write_quarters(df, code, dq, write_quarter):
    """按季度切分写 quarters parquet，返回新增分钟数。"""
    added = 0
    g = df.assign(_q=((df['month'] - 1) // 3 + 1))
    for (y, q), part in g.groupby(['year', '_q']):
        part = part.drop(columns=['_q'])
        out = dq / str(int(y)) / f'Q{int(q)}' / f'{code}.parquet'
        added += write_quarter(part, out, False)['added']
    return added


def _run(app, board_code, codes, zip_dir, tdx_days, then_trend=False, board_map=None):
    from config import Config
    # 复用 import_minute_zips 的解析/写入/重采样逻辑
    from scripts.Others.import_minute_zips import (
        _read_zip_csv, _write_quarter_parquet, _regen_15m, _M1_COLS)
    from App.codes.utils.Normal import ResampleData
    from App.codes.Signals.StatisticsMacd import SignalMethod

    root = Path(Config.get_project_root())
    dq = root / 'data' / 'quarters'
    d15 = root / 'data' / '15m'
    zdir = Path(zip_dir)
    # 「全量回溯」批次上限：仅用于本地完全无数据的股票(latest is None)时。
    # 每交易日~240根1m、每批800根 → tdx_days 天约需 tdx_days*240/800 批，+2 余量。
    fallback_batches = max(3, min(60, (tdx_days * 240 // 800) + 2))
    # year/Q 目录(新→旧)，用于增量判断已有数据日期范围；只扫一次
    qdirs = sorted([d for y in dq.iterdir() if y.is_dir()
                    for d in y.iterdir() if d.is_dir()],
                   key=lambda d: (d.parent.name, d.name), reverse=True) if dq.exists() else []
    ZIP_COVERED_BEFORE = pd.Timestamp('2025-06-01')  # 已有数据早于此 → 视 zip 已导入，跳过

    # 连一个 TDX 服务器（整批共用）。取数为空/有缺口/报错时，_tdx_recent_df 会调 _reconnect
    # 换一台**没用过的**再取——各公共服务器的数据覆盖不一致，同一只股票这台空、那台全。
    api, _addr = _connect_tdx()
    _tdx_tried = {_addr} if _addr else set()

    def _reconnect():
        new_api, new_addr = _connect_tdx(exclude=_tdx_tried)
        if new_api is None:            # 都轮过一遍了 → 清空重来，至少拿回一条能用的连接
            _tdx_tried.clear()
            new_api, new_addr = _connect_tdx()
        if new_addr:
            _tdx_tried.add(new_addr)
        return new_api

    # 探一次市场最新交易日：本地已到该日的股票整批筛掉，不进循环
    mkt_latest = _tdx_market_latest_date(api, codes) if api is not None else None
    if mkt_latest is not None:
        logger.info(f'[repair] 市场最新交易日 {mkt_latest:%Y-%m-%d}')

    # 预筛：逐只判断「到底有没有活要干」，没活的直接剔除（不计入 total、不进循环）。
    # 有活 = 缺早期历史待导 zip / 1m 落后市场最新日 / 15m 文件缺失。
    todo, skipped = [], []
    for code in codes:
        earliest, latest = _code_date_range(code, qdirs)
        need_zip = ((earliest is None or earliest > ZIP_COVERED_BEFORE)
                    and _find_zip(code, zdir) is not None)
        up_to_date = (mkt_latest is not None and latest is not None
                      and pd.Timestamp(latest).normalize() >= mkt_latest)
        need_tdx = (api is not None) and not up_to_date
        need_15m = not (d15 / f'{code}.parquet').exists()
        (todo if (need_zip or need_tdx or need_15m) else skipped).append((code, earliest, latest))
    # 每个板块实际待更新数（用精筛后的 todo 统计，供进度显示「本板块 X/Y」）
    board_counts = {}
    if board_map:
        for c, _e, _l in todo:
            b = board_map.get(c)
            if b:
                board_counts[b] = board_counts.get(b, 0) + 1
    with _lock:
        _state['total'] = len(todo)
        _state['skipped'] = len(skipped)
    logger.info(f'[repair] 预筛：{len(skipped)} 只已最新剔除，实修 {len(todo)} 只'
                + (f'（市场最新 {mkt_latest:%Y-%m-%d}）' if mkt_latest is not None else '（TDX 不可用，仅本地补全）'))

    try:
        with app.app_context():
            # 整批先入队：列表立刻能看出「这些股票排在本次修复里」
            try:
                mark_batch_repair_status([c for c, _e, _l in todo], 'pending')
            except Exception:
                db.session.rollback()
                logger.exception('[repair] 批量标记 pending 失败（不影响修复继续）')
            # 预筛剔除的（本地已最新、没活干）落终态 'skipped'。不写的话它们会停在
            # 一键修复入队时标的 pending 上，下次「筛 pending 续修」又被捞回来，永远清不空。
            #
            # 但只在 mkt_latest 探到时才写：TDX 连不上时 need_tdx 恒为 False，几乎整批都会掉进
            # skipped——那不是"已最新"，是"根本没比对过"。这时写终态等于假装修完了，
            # 用户筛 pending 会得到空队列。所以 TDX 不可用就让它们留在 pending，等下次再修。
            if mkt_latest is not None:
                try:
                    mark_batch_repair_status([c for c, _e, _l in skipped], 'skipped',
                                             progress=100.0)
                except Exception:
                    db.session.rollback()
                    logger.exception('[repair] 批量标记 skipped 失败（不影响修复继续）')
            elif skipped:
                logger.warning(f'[repair] TDX 不可用，{len(skipped)} 只预筛剔除的不写 skipped，'
                               f'保持 pending 等下次续修')
            for code, earliest, latest in todo:
                # 暂停：卡在这只之前等待，直到继续或停止
                while _pause.is_set() and not _stop.is_set():
                    with _lock:
                        _state['cur'] = '(已暂停)'
                    time.sleep(0.5)
                if _stop.is_set():
                    with _lock:
                        _state['stopped'] = True
                    logger.info('[repair] 已按请求停止')
                    break
                # 板块级进度：进入新板块时推进 cur_board / board_idx，并设本板块待更新数
                if board_map:
                    b = board_map.get(code)
                    if b and b != _state.get('cur_board'):
                        with _lock:
                            _state['cur_board'] = b
                            _state['board_idx'] += 1
                            _state['cur_board_total'] = board_counts.get(b, 0)
                            _state['cur_board_done'] = 0
                with _lock:
                    _state['cur'] = code
                try:
                    try:
                        _set_record_status(code, 'processing')  # 列表实时显示"正在下载"
                    except Exception:
                        pass
                    added_any = False   # 本轮是否真有新 1m 落地（决定要不要重算 15m/日K）
                    tdx_err = None      # 本轮 TDX 取数是否报错（区分"服务器故障"与"确实没数据"）
                    # 1) 本地 zip —— 仅在缺早期历史时导(避免每次重读 5MB + 去重)
                    if earliest is None or earliest > ZIP_COVERED_BEFORE:
                        zp = _find_zip(code, zdir)
                        if zp:
                            zdf = _read_zip_csv(zp)
                            if zdf is not None and not zdf.empty:
                                n = _write_quarters(zdf, code, dq, _write_quarter_parquet)
                                zdates = pd.to_datetime(zdf['date'])
                                zmin, zmax = zdates.min(), zdates.max()
                                latest = zmax if latest is None else max(latest, zmax)
                                added_any = added_any or n > 0
                                logger.info(
                                    f'[repair] {code} 本地zip {zmin:%Y-%m-%d}~{zmax:%Y-%m-%d}，去重后新增 {n} 根 1m')
                                with _lock:
                                    _state['zip_added'] += n
                    # 2) TDX —— 本地已到市场最新交易日则跳过；否则只下 latest 之后的增量
                    if api is not None:
                        up_to_date = (mkt_latest is not None and latest is not None
                                      and pd.Timestamp(latest).normalize() >= mkt_latest)
                        if up_to_date:
                            logger.info(
                                f'[repair] {code} 跳过TDX：本地已最新到 {pd.Timestamp(latest):%Y-%m-%d}'
                                f'（=市场最新 {mkt_latest:%Y-%m-%d}）')
                        else:
                            # 增量补齐：按该股「本地最后日期 → 市场最新交易日」的实际缺口算批次，
                            # 只下这段增量（_tdx_recent_df 翻页翻到 latest 当天即停）。
                            # 本地完全无数据(latest is None)或探不到市场最新日时，才全量回溯。
                            if latest is None or mkt_latest is None:
                                batches = fallback_batches
                            else:
                                gap_days = max(1, (mkt_latest.normalize()
                                                   - pd.Timestamp(latest).normalize()).days)
                                batches = min(60, (gap_days * 240 // 800) + 2)
                            tdf, tdx_err, api = _tdx_recent_df(
                                api, code, _M1_COLS, batches, since=latest,
                                reconnect=_reconnect)
                            if tdx_err:
                                logger.warning(f'[repair] {code} {tdx_err}')
                            if tdf is not None and not tdf.empty:
                                n = _write_quarters(tdf, code, dq, _write_quarter_parquet)
                                tdates = pd.to_datetime(tdf['date'])
                                tmin, tmax = tdates.min(), tdates.max()
                                latest = tmax if latest is None else max(latest, tmax)
                                added_any = added_any or n > 0
                                logger.info(
                                    f'[repair] {code} TDX下载 {tmin:%Y-%m-%d}~{tmax:%Y-%m-%d}，去重后新增 {n} 根 1m'
                                    + (f'（此前最新到 {pd.Timestamp(latest):%Y-%m-%d}）' if latest is not None else '（全量回溯）'))
                                with _lock:
                                    _state['tdx_added'] += n
                            else:
                                logger.info(
                                    f'[repair] {code} TDX无新增，已最新到 '
                                    + (f'{pd.Timestamp(latest):%Y-%m-%d}' if latest is not None else '（无历史）'))
                    # 3/4) 无新 1m 且 15m 已存在 → 15m/日K 都是无操作，直接跳过省时
                    p15 = d15 / f'{code}.parquet'
                    if added_any or not p15.exists():
                        _regen_15m(code, dq, d15, False, ResampleData, SignalMethod)  # 重生成 15m
                        try:
                            eng = db.engines['quanttradingsystem']
                            n = _upsert_daily(eng, code, _resample_daily(code, dq))   # 补日K（仅插缺失日期）
                            with _lock:
                                _state['daily_added'] += n
                        except Exception:
                            logger.exception(f'[repair] {code} 补日K失败')
                    # 判成败：跑完 ≠ 补齐。1m 没推进到市场最新交易日就算失败，
                    # 并把原因写进 repair_error，页面才看得出「为什么还停在 07-10」。
                    fail_reason = None
                    if api is None:
                        fail_reason = ('TDX 不可用（未连上任何行情服务器），本轮只做了本地 zip/15m 补全，'
                                       '未联网补数')
                    elif mkt_latest is not None and (
                            latest is None or pd.Timestamp(latest).normalize() < mkt_latest):
                        got = f'{pd.Timestamp(latest):%Y-%m-%d}' if latest is not None else '无数据'
                        fail_reason = f'未补齐：1m 最新到 {got}，仍落后市场最新交易日 {mkt_latest:%Y-%m-%d}'
                        if tdx_err:
                            # 行情服务器问题：跟个股本身无关，别写成"可能停牌退市"把人带偏
                            fail_reason += f'；{tdx_err}'
                        elif not added_any:
                            fail_reason += '；本轮无任何新增（可能停牌/退市，或 TDX 缺此股数据）'
                    elif tdx_err:
                        # 最新日期够新，但这批数据本身有问题——典型是服务器只给了最近几天，
                        # 中间十几个交易日空着。以前这种直接判 success、end_date 记成最新，
                        # 缺口就被永久掩盖了（600025 就是这么坏的），必须判失败留在队列里。
                        fail_reason = tdx_err

                    # 回写 1m 账本 data_download_records：end_date=该股 1m 最新日期，
                    # 让日常下载/板块页/后续修复都能查表判断缺口（缺行则建）。
                    try:
                        _upsert_download_record(code, latest, fail_reason=fail_reason)
                    except Exception:
                        logger.exception(f'[repair] {code} 回写下载账本失败')
                    with _lock:
                        if fail_reason:
                            _state['fail'] += 1
                            _state['failed'].append(code)
                        else:
                            _state['ok'] += 1
                except Exception as e:
                    logger.exception(f'[repair] {code} 失败')
                    try:
                        db.session.rollback()          # 清掉失败事务再单独回写状态
                        _set_record_status(code, 'failed', error=e)  # 列表显示 failed
                    except Exception:
                        pass
                    with _lock:
                        _state['fail'] += 1
                        _state['failed'].append(code)
                finally:
                    with _lock:
                        _state['done'] += 1
                        _state['cur_board_done'] += 1
            # 修复完自动接力：重算趋势打分 + 分布快照（另起线程，前端接着轮询）
            if then_trend and codes:
                start_trend_recompute(app, board_code, codes)
    except Exception as e:
        logger.exception('[repair] 任务异常')
        with _lock:
            _state['error'] = str(e)
    finally:
        if api is not None:
            try:
                api.disconnect()
            except Exception:
                pass
        with _lock:
            _state['running'] = False
            _state['cur'] = None


# ============== 重算趋势阶段 / 分布快照（数据修复后用）==============
_tstate = {
    'running': False, 'board': None, 'phase': None, 'done': 0, 'total': 0,
    'ts_ok': 0, 'ts_fail': 0, 'snap_ok': 0, 'snap_fail': 0,
    'cur': None, 'error': None, 'started': None,
}
_tlock = threading.Lock()


def get_trend_status() -> dict:
    with _tlock:
        return dict(_tstate)


def _run_trend(app, board_code, codes):
    with app.app_context():
        from datetime import date as _date
        from App.services.stock_trend_score_service import compute_and_persist
        from App.services.dist_snapshot_service import compute_dist_snapshot
        today = _date.today()
        try:
            # 1) 个股趋势打分 StockTrendScore（成分股页的 趋势阶段/信号/分）— 批量一次
            with _tlock:
                _tstate['phase'] = '趋势打分(StockTrendScore)'
            res = compute_and_persist(codes, today)
            with _tlock:
                _tstate['ts_ok'] = res.get('ok', 0)
                _tstate['ts_fail'] = res.get('fail', 0)
                _tstate['phase'] = '分布快照(15m 趋势/目标价)'
            # 2) 分布快照 stock_dist_snapshot（screener/股票池的 15m 趋势 + 预估目标价）— 逐只
            for code in codes:
                with _tlock:
                    _tstate['cur'] = code
                try:
                    compute_dist_snapshot(code, snapshot_date=today, commit=True, merge_below=0)
                    with _tlock:
                        _tstate['snap_ok'] += 1
                except Exception:
                    logger.exception(f'[trend] {code} 分布快照失败')
                    with _tlock:
                        _tstate['snap_fail'] += 1
                finally:
                    with _tlock:
                        _tstate['done'] += 1
        except Exception as e:
            logger.exception('[trend] 重算任务异常')
            with _tlock:
                _tstate['error'] = str(e)
        finally:
            with _tlock:
                _tstate['running'] = False
                _tstate['cur'] = None


def start_trend_recompute(app, board_code, codes):
    """启动后台重算：个股趋势打分 + 分布快照。返回 (ok, message)。"""
    codes = [c for c in codes if c]
    with _tlock:
        if _tstate['running']:
            return False, '已有重算任务在进行中'
        _tstate.update({'running': True, 'board': board_code, 'phase': None,
                        'done': 0, 'total': len(codes), 'ts_ok': 0, 'ts_fail': 0,
                        'snap_ok': 0, 'snap_fail': 0, 'cur': None, 'error': None,
                        'started': time.strftime('%H:%M:%S')})
    if not codes:
        with _tlock:
            _tstate['running'] = False
        return False, '该板块没有成分股'
    threading.Thread(target=_run_trend, args=(app, board_code, codes), daemon=True).start()
    return True, f'已开始重算 {board_code} 的 {len(codes)} 只成分股趋势/分布'


def start_repair(app, board_code, codes, zip_dir=DEFAULT_ZIP_DIR, tdx_days=90, then_trend=False,
                 board_map=None, board_total=0):
    """启动后台修复。返回 (ok, message)。已有任务在跑则拒绝。

    then_trend=True 时，修复循环跑完会自动接力 start_trend_recompute（趋势打分+分布快照），
    实现「下载更新最新数据 + 重算趋势/分布」一步到位。
    board_map: {code: 板块名}（全部板块修复时用，按板块顺序处理并展示板块级进度）。
    """
    codes = [c for c in codes if c]
    _pause.clear()
    _stop.clear()
    with _lock:
        if _state['running']:
            return False, '已有修复任务在进行中'
        _state.update({'running': True, 'board': board_code, 'done': 0,
                       'total': len(codes), 'skipped': 0, 'ok': 0, 'fail': 0,
                       'zip_added': 0, 'tdx_added': 0, 'daily_added': 0, 'cur': None,
                       'error': None, 'failed': [], 'started': time.strftime('%H:%M:%S'),
                       'paused': False, 'stopped': False,
                       'cur_board': None, 'board_idx': 0, 'board_total': board_total,
                       'cur_board_total': 0, 'cur_board_done': 0})
    if not codes:
        with _lock:
            _state['running'] = False
        return False, '该板块没有成分股可修复'
    threading.Thread(target=_run,
                     args=(app, board_code, codes, zip_dir, tdx_days, then_trend, board_map),
                     daemon=True).start()
    tail = '（完成后自动重算趋势/分布）' if then_trend else ''
    return True, f'已开始修复 {board_code} 的 {len(codes)} 只成分股{tail}'


# ============== 补齐/更新分布快照（四象图缺数据时用）==============
_fstate = {'running': False, 'board': None, 'done': 0, 'total': 0,
           'ok': 0, 'fail': 0, 'cur': None, 'error': None, 'started': None}
_flock = threading.Lock()


def get_fill_status() -> dict:
    with _flock:
        return dict(_fstate)


def _run_fill(app, board_code, codes, snapshot_date):
    with app.app_context():
        from App.services.dist_snapshot_service import compute_dist_snapshot
        try:
            for code in codes:
                with _flock:
                    _fstate['cur'] = code
                try:
                    # snapshot_date 为历史日时，compute_dist_snapshot 会把 15m 截到该日(防未来泄漏)
                    compute_dist_snapshot(code, snapshot_date=snapshot_date, commit=True, merge_below=0)
                    with _flock:
                        _fstate['ok'] += 1
                except Exception:
                    logger.exception(f'[fill_dist] {code} 分布快照失败')
                    with _flock:
                        _fstate['fail'] += 1
                finally:
                    with _flock:
                        _fstate['done'] += 1
        except Exception as e:
            logger.exception('[fill_dist] 任务异常')
            with _flock:
                _fstate['error'] = str(e)
        finally:
            with _flock:
                _fstate['running'] = False
                _fstate['cur'] = None


def start_fill_dist(app, board_code, codes, snapshot_date=None):
    """给定成分股逐只算/更新分布快照（默认今天；给历史日则 as-of 该日重算）。返回 (ok, message)。"""
    from datetime import date as _date
    snapshot_date = snapshot_date or _date.today()
    codes = [c for c in codes if c]
    with _flock:
        if _fstate['running']:
            return False, '已有补齐任务在进行中'
        _fstate.update({'running': True, 'board': board_code, 'done': 0, 'total': len(codes),
                        'ok': 0, 'fail': 0, 'cur': None, 'error': None,
                        'started': time.strftime('%H:%M:%S')})
    if not codes:
        with _flock:
            _fstate['running'] = False
        return False, '没有需要补齐的成分股（该日都已有快照）'
    threading.Thread(target=_run_fill, args=(app, board_code, codes, snapshot_date),
                     daemon=True).start()
    return True, f'已开始补齐 {len(codes)} 只成分股 {snapshot_date} 的分布快照'
