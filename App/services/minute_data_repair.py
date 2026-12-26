# -*- coding: utf-8 -*-
"""板块成分股 1 分钟数据「修复」服务（后台运行 + 进度）。

对一批个股逐只执行：
  1) 本地 zip 全量导入：E:/User/Documents/stock/{SH|SZ|BJ}.{code}.zip
     → data/quarters/<年>/Q<季>/<code>.parquet（去重，覆盖到 ~2026-05）
  2) TDX(pytdx) 补近期：下近 ~90 天 1m → 合并进 quarters（补 5 月后缺口）
     TDX K 线接口失效时（2026-10 起）依次兜底：
       2a) TDX 分笔聚合 1m（DlTdxTick，口径与原 TDX 1m 一致；近 120 个交易日内缺 1m /
           新浪口径的日子整天重取覆盖）
       2b) 新浪 1m（约 8 天）+ 新浪 15m 补丁（约 64 天）+ 新浪日K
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
    连上后会先取一根数据验证（见 DlPytdx.connect_tdx），连得上但没数据的服务器直接跳过。
    """
    from App.codes.downloads.DlPytdx import connect_tdx
    return connect_tdx(exclude=exclude)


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
    from App.codes.downloads.DlPytdx import get_market, PROBE_STOCK
    latest = None
    # 先探固定的活跃股：codes 常按「最落后优先」排，排头往往是停牌/退市股，
    # 只探它们会拿不到市场最新日 → 整批退化成全量回溯、且不判「未补齐」
    for code in [PROBE_STOCK[0]] + [c for c in codes[:probe] if c != PROBE_STOCK[0]]:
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


# ============== TDX 分笔 → 1m（K 线接口失效后的主力来源，见 App/codes/downloads/DlTdxTick.py）==============
TICK_WINDOW_DAYS = 120      # 只回看最近这么多个交易日（约半年），更早的断档不在日常修复范围
TICK_POOL_SIZE = 3          # 分笔并行连接数（每台服务器一条）
_NOTRADE_FILE = 'tick_notrade.json'   # data/ 下：分笔确认「当天无成交」的日子（停牌），别每轮重取


def _tick_window(mkt_latest):
    from App.services.stock_1m_health import _expected_days
    end = pd.Timestamp(mkt_latest).date()
    days, _src = _expected_days(end - pd.Timedelta(days=400).to_pytimedelta(), end)
    return days[-TICK_WINDOW_DAYS:]


def _load_notrade(root: Path) -> dict:
    import json
    p = root / 'data' / _NOTRADE_FILE
    try:
        return {k: set(v) for k, v in json.loads(p.read_text(encoding='utf-8')).items()}
    except Exception:
        return {}


def _save_notrade(root: Path, notrade: dict):
    import json
    p = root / 'data' / _NOTRADE_FILE
    try:
        p.write_text(json.dumps({k: sorted(v) for k, v in notrade.items() if v},
                                ensure_ascii=False), encoding='utf-8')
    except Exception:
        logger.exception('[repair] 写 tick_notrade.json 失败')


def _tick_todo_days(code, dq, earliest, window, notrade_days):
    """窗口内需要用分笔(重)取的交易日：没有 1m 的（含只有 15m 补丁的）、新浪口径的。

    新浪 1m 的识别：成交量是精确股数（有不是 100 整数倍的分钟）；TDX 原生 / 分笔聚合
    都是「手×100」。新浪分钟边界与 TDX 不同，所以这些天要换成分笔口径。
    """
    if not window:
        return []
    e = pd.Timestamp(earliest).date() if earliest is not None else window[0]
    days = [d for d in window if d >= e and d.isoformat() not in notrade_days]
    if not days:
        return []
    present, sina = set(), set()
    for y, q in sorted({(d.year, (d.month - 1) // 3 + 1) for d in days}):
        p = dq / str(y) / f'Q{q}' / f'{code}.parquet'
        if not p.exists():
            continue
        try:
            x = pd.read_parquet(p, columns=['date', 'volume'])
        except Exception:
            continue
        dd = pd.to_datetime(x['date']).dt.date
        present.update(dd.unique())
        v = x['volume'].fillna(0)
        # TDX 原生 14:58/14:59 的量是 5.9e-39 这类浮点零占位，不能算「非整百」
        odd = (v >= 1) & ((v.round() % 100) != 0)
        sina.update(dd[odd].unique())
    # 只有 15m 补丁的日子本身就「没有 1m」；已有 1m 的补丁日 merge_into 会以 1m 为准，不必重取
    return [d for d in days if d not in present or d in sina]


def _replace_days(df, code, dq):
    """把 df 覆盖的整天写进 quarters：先删掉这些天的旧行（新浪/残缺），再写入。返回写入根数。"""
    from App.codes.downloads.DlTdxTick import M1_COLS
    df = df.copy()
    df['date'] = pd.to_datetime(df['date'])
    days = set(df['date'].dt.date)
    n = 0
    for (y, q), part in df.groupby([df['date'].dt.year, (df['date'].dt.month - 1) // 3 + 1]):
        out = dq / str(int(y)) / f'Q{int(q)}' / f'{code}.parquet'
        part = part[M1_COLS]
        if out.exists():
            old = pd.read_parquet(out)
            old['date'] = pd.to_datetime(old['date'])
            old = old[~old['date'].dt.date.isin(days)]
            merged = pd.concat([old[[c for c in M1_COLS if c in old.columns]], part], ignore_index=True)
        else:
            merged = part
        out.parent.mkdir(parents=True, exist_ok=True)
        merged.sort_values('date').reset_index(drop=True).to_parquet(out, index=False)
        n += len(part)
    return n


def _sina_fill(code, latest, mkt_latest, dq, write_quarter, m1_cols):
    """TDX 补不到最新时的新浪兜底（与个股页「补充数据」stock_1m_health 同一条链）：
      a) 新浪 1m：只有最近约 8 个交易日，写 latest 之后的日子进 quarters；
      b) 更早的断档（latest → 新浪 1m 最早日之间）1m 补不回，用新浪 15m 直接补成
         15m 补丁（data/15m_patch，约 64 个交易日，_regen_15m 会合并进来）。
    返回 (new_latest, changed, gap_left, note)：gap_left=仍未补回的交易日列表。"""
    from App.codes.downloads.DlSina import sina_1m
    from App.services.m15_patch import fill_days, patch_days
    from App.services.stock_1m_health import _expected_days

    changed = False
    notes = []
    last_day = pd.Timestamp(latest).date() if latest is not None else None

    sdf = sina_1m(code)
    sina_days = set()
    if sdf.empty:
        notes.append('新浪 1m 无数据（停牌/退市/限流）')
    else:
        sdf = sdf.copy()
        if last_day is not None:
            sdf = sdf[sdf['date'].dt.date > last_day]
        if not sdf.empty:
            for c in ('year', 'month', 'day', 'hour', 'minute'):
                sdf[c] = getattr(sdf['date'].dt, c)
            n = _write_quarters(sdf[m1_cols], code, dq, write_quarter)
            sina_days = set(sdf['date'].dt.date)
            changed = changed or n > 0
            smax = sdf['date'].max()
            latest = smax if latest is None else max(pd.Timestamp(latest), smax)
            logger.info(f'[repair] {code} 新浪1m {min(sina_days)}~{max(sina_days)}，新增 {n} 根')
            with _lock:
                _state['tdx_added'] += n

    # 断档：本地原最新日之后、市场最新日之前，新浪 1m 没覆盖、也还没有 15m 补丁的交易日
    gap_left = []
    if last_day is not None:
        want, _src = _expected_days(last_day + pd.Timedelta(days=1).to_pytimedelta(), mkt_latest.date())
        have = sina_days | set(patch_days(code))
        gap = [d for d in want if d not in have]
        if gap:
            res = fill_days(code, gap)
            got = set(res.get('days') or [])
            if got:
                changed = True
                logger.info(f'[repair] {code} 新浪15m补丁 {min(got)}~{max(got)} 共 {len(got)} 天')
            elif res.get('error'):
                notes.append(res['error'])
            gap_left = [d for d in gap if d not in got]
    return latest, changed, gap_left, '；'.join(notes) or None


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

    # TDX K 线连接（整批共用）改为**按需懒连**：缺口都在分笔窗口内的股票直接走分笔，
    # 不碰 K 线接口（2026-11 起全挂，一探 ~5s）；只有板块码 / 缺口早于分笔窗口的才连。
    # 取数为空/有缺口/报错时，_tdx_recent_df 会调 _reconnect 换一台**没用过的**再取。
    api = None
    _tdx_tried = set()
    _api_tried = [False]

    def _get_api():
        nonlocal api
        if api is None and not _api_tried[0]:
            _api_tried[0] = True
            api, _addr = _connect_tdx()
            if _addr:
                _tdx_tried.add(_addr)
        return api

    def _reconnect():
        new_api, new_addr = _connect_tdx(exclude=_tdx_tried)
        if new_api is None:            # 都轮过一遍了 → 清空重来，至少拿回一条能用的连接
            _tdx_tried.clear()
            new_api, new_addr = _connect_tdx()
        if new_addr:
            _tdx_tried.add(new_addr)
        return new_api

    # 市场最新交易日：先按交易日历（15:00 前取上一交易日，盘中不会把半天当整天补），
    # 日历取不到才连 TDX K 线探。以前反过来先探 TDX，K 线全挂后每批白等 ~5s。
    mkt_latest = None
    try:
        from App.routes.data.download_data_route import get_latest_trading_date
        _ltd, _ = get_latest_trading_date()
        mkt_latest = pd.Timestamp(_ltd)
        logger.info(f'[repair] 市场最新交易日（交易日历）{mkt_latest:%Y-%m-%d}')
    except Exception:
        logger.exception('[repair] 交易日历取最新交易日失败，改探 TDX')
        if _get_api() is not None:
            mkt_latest = _tdx_market_latest_date(api, codes)
            if mkt_latest is not None:
                logger.info(f'[repair] 市场最新交易日（TDX）{mkt_latest:%Y-%m-%d}')

    # 预筛：逐只判断「到底有没有活要干」，没活的直接剔除（不计入 total、不进循环）。
    # 有活 = 缺早期历史待导 zip / 1m 落后市场最新日 / 15m 文件缺失。
    # 分笔聚合 1m（沪深北都有，口径与原 TDX 1m 一致）优先于 K 线：缺口在分笔窗口内的不连 K 线。
    # 分笔要做的日子 = 窗口内缺 1m / 新浪口径 / 只有 15m 补丁的日子——已到最新的股票也可能有活。
    tick_pool, tick_window, tick_todo = None, [], {}
    notrade = _load_notrade(root)
    if mkt_latest is not None and any(not c.startswith('BK') for c in codes):
        try:
            from App.codes.downloads.DlTdxTick import TickPool
            tick_window = _tick_window(mkt_latest)
            tick_pool = TickPool(mkt_latest.date(), size=TICK_POOL_SIZE)
            if not tick_pool.ok:
                tick_pool = None
        except Exception:
            logger.exception('[repair] 分笔连接初始化失败，改走新浪')
            tick_pool = None

    todo, skipped = [], []
    for code in codes:
        earliest, latest = _code_date_range(code, qdirs)
        need_zip = ((earliest is None or earliest > ZIP_COVERED_BEFORE)
                    and _find_zip(code, zdir) is not None)
        up_to_date = (mkt_latest is not None and latest is not None
                      and pd.Timestamp(latest).normalize() >= mkt_latest)
        # 联网补数：TDX 或新浪兜底都算——只要探得到市场最新日且本地落后就有活
        need_net = (mkt_latest is not None) and not up_to_date
        need_15m = not (d15 / f'{code}.parquet').exists()
        need_tick = False
        if tick_pool is not None and not code.startswith('BK'):
            td = _tick_todo_days(code, dq, earliest, tick_window, notrade.get(code, set()))
            if td:
                tick_todo[code] = td
                need_tick = True
        (todo if (need_zip or need_net or need_15m or need_tick) else skipped).append((code, earliest, latest))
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
                + (f'（市场最新 {mkt_latest:%Y-%m-%d}' + ('，分笔可用' if tick_pool is not None else '') + '）'
                   if mkt_latest is not None else '（TDX 不可用且取不到交易日历，仅本地补全）'))

    def _tick_covers(code, latest):
        """这只的 1m 缺口（latest 之后 → 市场最新）是否全在分笔窗口内，能交给 2a 分笔补。"""
        return (tick_pool is not None and bool(tick_window) and not code.startswith('BK')
                and latest is not None and pd.Timestamp(latest).date() >= tick_window[0])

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
                    # 2) TDX K 线 —— 本地已到市场最新交易日、或缺口全在分笔窗口内则跳过；否则只下 latest 之后的增量
                    up_to_date = (mkt_latest is not None and latest is not None
                                  and pd.Timestamp(latest).normalize() >= mkt_latest)
                    if up_to_date:
                        logger.info(
                            f'[repair] {code} 跳过TDX：本地已最新到 {pd.Timestamp(latest):%Y-%m-%d}'
                            f'（=市场最新 {mkt_latest:%Y-%m-%d}）')
                    elif _tick_covers(code, latest):
                        logger.info(f'[repair] {code} 跳过TDX K线：缺口（{pd.Timestamp(latest):%Y-%m-%d} 之后）'
                                    f'都在分笔窗口内，走分笔')
                    elif _get_api() is not None:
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
                    # 2a) TDX 分笔 → 1m：补缺失日 + 把新浪口径/15m 补丁日换成与历史一致的分笔口径
                    tick_left = []
                    tdays = tick_todo.get(code) or []
                    if tick_pool is not None and tick_pool.ok and tdays:
                        res = tick_pool.fetch_1m_days(code, tdays)
                        good = [df for df in res.values() if df is not None and not df.empty]
                        nt = {d.isoformat() for d, df in res.items() if df is not None and df.empty}
                        tick_left = sorted(d for d, df in res.items() if df is None)
                        if nt:
                            notrade.setdefault(code, set()).update(nt)
                            _save_notrade(root, notrade)
                        if good:
                            allg = pd.concat(good, ignore_index=True)
                            n = _replace_days(allg, code, dq)
                            added_any = True
                            tmax = allg['date'].max()
                            latest = tmax if latest is None else max(pd.Timestamp(latest), tmax)
                            logger.info(f'[repair] {code} 分笔1m {len(good)} 天 / {n} 根'
                                        f'（{allg["date"].min():%Y-%m-%d}~{tmax:%Y-%m-%d}）'
                                        + (f'，无成交 {len(nt)} 天' if nt else '')
                                        + (f'，失败 {len(tick_left)} 天' if tick_left else ''))
                            with _lock:
                                _state['tdx_added'] += n
                        elif nt or tick_left:
                            logger.info(f'[repair] {code} 分笔无新增：无成交 {len(nt)} 天，失败 {len(tick_left)} 天')
                    # 2b) 新浪兜底：TDX/分笔都没补到最新时（板块码新浪不支持）
                    sina_used, sina_note, gap_left = False, None, []
                    if (mkt_latest is not None and not code.startswith('BK')
                            and (latest is None or pd.Timestamp(latest).normalize() < mkt_latest)):
                        sina_used = True
                        latest, s_changed, gap_left, sina_note = _sina_fill(
                            code, latest, mkt_latest, dq, _write_quarter_parquet, _M1_COLS)
                        added_any = added_any or s_changed
                    # 3/4) 无新 1m 且 15m 已存在 → 15m/日K 都是无操作，直接跳过省时
                    p15 = d15 / f'{code}.parquet'
                    if added_any or not p15.exists():
                        _regen_15m(code, dq, d15, False, ResampleData, SignalMethod)  # 重生成 15m（含 15m 补丁）
                        try:
                            eng = db.engines['quanttradingsystem']
                            n = _upsert_daily(eng, code, _resample_daily(code, dq))   # 补日K（仅插缺失日期）
                            if sina_used:
                                # 15m 补丁日没有 1m，聚合不出日K → 用新浪日K补（只插缺失日期）
                                from App.codes.downloads.DlSina import sina_daily
                                sd = sina_daily(code, 120)
                                if not sd.empty:
                                    n += _upsert_daily(eng, code, sd.assign(date=sd['date'].dt.date))
                            with _lock:
                                _state['daily_added'] += n
                        except Exception:
                            logger.exception(f'[repair] {code} 补日K失败')
                    # 判成败：跑完 ≠ 补齐。1m 没推进到市场最新交易日就算失败，
                    # 并把原因写进 repair_error，页面才看得出「为什么还停在 07-10」。
                    fail_reason = None
                    if mkt_latest is None:
                        fail_reason = ('TDX 不可用且取不到交易日历，本轮只做了本地 zip/15m 补全，'
                                       '未联网补数')
                    elif latest is None or pd.Timestamp(latest).normalize() < mkt_latest:
                        got = f'{pd.Timestamp(latest):%Y-%m-%d}' if latest is not None else '无数据'
                        fail_reason = f'未补齐：1m 最新到 {got}，仍落后市场最新交易日 {mkt_latest:%Y-%m-%d}'
                        if sina_note:
                            fail_reason += f'；{sina_note}'
                        if tdx_err:
                            # 行情服务器问题：跟个股本身无关，别写成"可能停牌退市"把人带偏
                            fail_reason += f'；{tdx_err}'
                        elif not added_any and not sina_note:
                            fail_reason += '；本轮无任何新增（可能停牌/退市）'
                    elif tick_left:
                        fail_reason = (f'1m 已到最新，但 {len(tick_left)} 个交易日分笔取数失败'
                                       f'（{tick_left[0]}~{tick_left[-1]}），下次修复会重试')
                    elif gap_left:
                        # 1m 已到最新（新浪最近一周），但中间断档 1m/15m 都没补回
                        fail_reason = (f'1m 已到最新，但中间 {len(gap_left)} 个交易日没补回'
                                       f'（{gap_left[0]}~{gap_left[-1]}，超出新浪 15m 约 64 个交易日的回溯范围或当天停牌）')
                    elif tdx_err and not sina_used:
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
        if tick_pool is not None:
            tick_pool.close()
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
