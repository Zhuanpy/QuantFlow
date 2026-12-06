# -*- coding: utf-8 -*-
"""单只个股 1m 历史数据「体检 + 修复」（个股详情页用）。

体检（scan）——以交易日历为准，不用日 K 表（日 K 也是从 1m 重采样来的，1m 断了它跟着断，
拿它当"应有交易日"就永远看不出尾部缺口）：
  - 尾部缺失：本地 1m 最后一天 → 最近交易日
  - 中间断档：首日之后、末日之前整天没有 1m 的交易日，合并成连续区间
  - 不足日：有数据但根数 < 238
  - 跨季度错放：季度文件里混进了别的季度的行（如 Q3 文件里有 6 月数据），
    同一天就会在两个文件各存一份——按季度去重的写入逻辑永远去不掉它

修复（start_repair，后台线程 + 轮询）：
  1) 错放行归位：每个季度文件只留本季度的行；错放行并入正确季度（正确文件已有的以它为准）
  2) 缺口先找本地 zip（只取缺的那几天），剩下的用 TDX 从最早缺口翻页补到最新；
     TDX K 线不可用时 → TDX 历史分笔聚合 1m（近 120 个交易日）→ 新浪 1m（约 8 天）→ 新浪 15m 补丁
  3) 有变化 → 重生成 15m、补日 K、回写 1m 下载账本
  4) 复检，把仍未补上的日子列出来（TDX 1m 只能回溯约 100 个交易日，更早的补不回）

批量修复（minute_data_repair）只看「最后一天」做增量，中间断档与错放都看不见，这里专补这两类。
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

FULL_MIN_BARS = 238          # 与 /1m/completeness 同口径：≥ 此值视为完整
BARS_PER_DAY = 240

_states: dict[str, dict] = {}
_lock = threading.Lock()


def _dirs():
    from config import Config
    root = Path(Config.get_project_root())
    return root / 'data' / 'quarters', root / 'data' / '15m'


def _quarter_files(code: str, dq: Path):
    """[(year, q, path)]，按时间升序。"""
    out = []
    if not dq.exists():
        return out
    for ydir in dq.iterdir():
        if not (ydir.is_dir() and ydir.name.isdigit()):
            continue
        for q in (1, 2, 3, 4):
            p = ydir / f'Q{q}' / f'{code}.parquet'
            if p.exists():
                out.append((int(ydir.name), q, p))
    return sorted(out)


def quarter_days(code: str, dq: Path | None = None) -> set:
    """quarters parquet 里该股已有 1m 的交易日。"""
    dq = dq or _dirs()[0]
    out = set()
    for _y, _q, p in _quarter_files(code, dq):
        try:
            out.update(pd.to_datetime(pd.read_parquet(p, columns=['date'])['date']).dt.date.unique())
        except Exception as e:
            logger.warning(f'[1m-health] 读 {p} 失败: {e}')
    return out


# data/years/<Y>/1m/<code>.csv：2020~2024 年的旧 1m 存档（约 380 只自维护股）。
# 15m 重生成 / 体检都只认 quarters，但判断「这天有没有 1m」时它也算数，避免重复下载或误报断档。
_years_cache: dict = {}


def years_archive_days(code: str, years=None) -> set:
    from config import Config
    root = Path(Config.get_project_root()) / 'data' / 'years'
    out = set()
    if not root.exists():
        return out
    for ydir in root.iterdir():
        if not (ydir.is_dir() and ydir.name.isdigit()):
            continue
        if years is not None and int(ydir.name) not in years:
            continue
        p = ydir / '1m' / f'{code}.csv'
        if not p.exists():
            continue
        key = (str(p), p.stat().st_mtime)
        if key not in _years_cache:
            try:
                d = pd.read_csv(p, usecols=['date'], encoding='utf-8-sig')
                _years_cache[key] = set(pd.to_datetime(d['date'], errors='coerce').dropna().dt.date.unique())
            except Exception as e:
                logger.warning(f'[1m-health] 读 {p} 失败: {e}')
                _years_cache[key] = set()
        out |= _years_cache[key]
    return out


def notrade_days(code: str) -> set:
    """分笔确认「当天无成交」（停牌）的日子，data/tick_notrade.json。"""
    from config import Config
    from App.services.minute_data_repair import _load_notrade
    return {date.fromisoformat(x) for x in
            _load_notrade(Path(Config.get_project_root())).get(code, set())}


def _expected_days(first: date, last_trading: date):
    """[first, last_trading] 内应有交易日。日历拿不到时回退工作日（节假日会被误报）。"""
    from App.routes.data.download_data_route import get_trading_dates
    cal = get_trading_dates()
    if cal:
        return sorted(d for d in cal if first <= d <= last_trading), 'calendar'
    days, d = [], first
    while d <= last_trading:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days, 'weekday_fallback'


def _group_ranges(days, expected):
    """把缺失日按「应有交易日序列里是否相邻」合并成区间。"""
    idx = {d: i for i, d in enumerate(expected)}
    ranges = []
    for d in sorted(days):
        if ranges and idx.get(d) == idx.get(ranges[-1][-1], -9) + 1:
            ranges[-1].append(d)
        else:
            ranges.append([d])
    return [{'start': r[0].isoformat(), 'end': r[-1].isoformat(), 'days': len(r)} for r in ranges]


def scan(code: str) -> dict:
    from App.routes.data.download_data_route import get_latest_trading_date
    dq, d15 = _dirs()
    files = _quarter_files(code, dq)

    misplaced = []                       # [{file, rows, dates:[..]}]
    per_file_days: dict[date, int] = {}  # 某日出现在几个文件里
    counts: dict[date, int] = {}         # 去重后每日根数
    seen = set()
    for y, q, p in files:
        try:
            dts = pd.to_datetime(pd.read_parquet(p, columns=['date'])['date'])
        except Exception as e:
            logger.warning(f'[1m-health] 读 {p} 失败: {e}')
            continue
        wrong = dts[(dts.dt.year != y) | (((dts.dt.month - 1) // 3 + 1) != q)]
        if len(wrong):
            wd = sorted(set(wrong.dt.date))
            misplaced.append({'file': f'{y}/Q{q}', 'rows': int(len(wrong)),
                              'start': wd[0].isoformat(), 'end': wd[-1].isoformat(),
                              'days': len(wd)})
        for d in set(dts.dt.date):
            per_file_days[d] = per_file_days.get(d, 0) + 1
        new = dts[~dts.isin(seen)]
        seen.update(new)
        for d, n in new.dt.date.value_counts().items():
            counts[d] = counts.get(d, 0) + int(n)

    last_trading, _ = get_latest_trading_date()
    res = {
        'code': code, 'files': len(files), 'last_trading_day': last_trading.isoformat(),
        'first': None, 'last': None, 'expected_days': 0, 'have_days': len(counts),
        'tail': None, 'gaps': [], 'short': [], 'misplaced': misplaced,
        'dup_days': sum(1 for n in per_file_days.values() if n > 1),
        'calendar': None, 'last_15m': None, 'ok': False,
    }
    p15 = d15 / f'{code}.parquet'
    if p15.exists():
        try:
            res['last_15m'] = str(pd.to_datetime(pd.read_parquet(p15, columns=['date'])['date']).max())
        except Exception:
            pass
    if not counts:
        res['tail'] = {'start': None, 'end': last_trading.isoformat(), 'days': None}
        return res

    first, last = min(counts), max(counts)
    res['first'], res['last'] = first.isoformat(), last.isoformat()
    expected, res['calendar'] = _expected_days(first, last_trading)
    res['expected_days'] = len(expected)
    # 已由新浪 15m 直接补成 15m 的日子：1m 补不回来（免费源只能回溯约一周），不再算缺口，单列说明
    try:
        from App.services.m15_patch import patch_days
        patched = set(patch_days(code))
    except Exception:
        patched = set()
    pd_in = sorted(d for d in expected if d in patched and d not in counts)
    res['patched'] = ({'start': pd_in[0].isoformat(), 'end': pd_in[-1].isoformat(), 'days': len(pd_in)}
                      if pd_in else None)
    # 停牌日（分笔确认无成交）、years 旧存档里已有的日子都不算缺
    skip = set()
    try:
        skip |= notrade_days(code)
    except Exception:
        pass
    if first.year < 2025:
        skip |= years_archive_days(code, years=range(first.year, 2025))
    res['skipped_days'] = sum(1 for d in expected if d in skip and d not in counts)
    missing = [d for d in expected if d not in counts and d not in patched and d not in skip]
    tail = [d for d in missing if d > last]
    mid = [d for d in missing if d < last]
    if tail:
        res['tail'] = {'start': tail[0].isoformat(), 'end': tail[-1].isoformat(), 'days': len(tail)}
    res['gaps'] = _group_ranges(mid, expected)
    res['short'] = [{'date': d.isoformat(), 'bars': n} for d, n in sorted(counts.items())
                    if n < FULL_MIN_BARS and d in set(expected)]
    res['ok'] = not (tail or mid or res['short'] or misplaced)
    return res


def _todo_days(h: dict) -> list[date]:
    """体检结果里需要补的日子：尾部 + 断档 + 不足日。"""
    days = set()
    if h['first'] is None:
        return []
    exp, _ = _expected_days(date.fromisoformat(h['first']), date.fromisoformat(h['last_trading_day']))
    exp_set = set(exp)
    for r in ([h['tail']] if h['tail'] else []) + h['gaps']:
        s, e = date.fromisoformat(r['start']), date.fromisoformat(r['end'])
        days.update(d for d in exp_set if s <= d <= e)
    days.update(date.fromisoformat(x['date']) for x in h['short'])
    return sorted(days)


# ---------------- 修复 ----------------

def _fix_misplaced(code: str, dq: Path) -> int:
    """错放行归位，返回移动/删除的行数。正确季度文件里已有的同一分钟以正确文件为准。"""
    moved = 0
    for y, q, p in _quarter_files(code, dq):
        df = pd.read_parquet(p)
        dts = pd.to_datetime(df['date'])
        own = (dts.dt.year == y) & (((dts.dt.month - 1) // 3 + 1) == q)
        if own.all():
            continue
        wrong = df[~own].copy()
        wrong['date'] = pd.to_datetime(wrong['date'])
        wq = wrong.assign(_y=wrong['date'].dt.year, _q=(wrong['date'].dt.month - 1) // 3 + 1)
        for (ty, tq), part in wq.groupby(['_y', '_q']):
            part = part.drop(columns=['_y', '_q'])
            tp = dq / str(int(ty)) / f'Q{int(tq)}' / f'{code}.parquet'
            if tp.exists():
                tgt = pd.read_parquet(tp)
                tgt['date'] = pd.to_datetime(tgt['date'])
                cols = [c for c in tgt.columns if c in part.columns]
                merged = (pd.concat([part[cols], tgt[cols]], ignore_index=True)
                          .drop_duplicates(subset=['date'], keep='last'))   # 正确文件优先
            else:
                merged = part
            tp.parent.mkdir(parents=True, exist_ok=True)
            merged.sort_values('date').reset_index(drop=True).to_parquet(tp, index=False)
        df[own].reset_index(drop=True).to_parquet(p, index=False)
        moved += int((~own).sum())
        logger.info(f'[1m-health] {code} {y}/Q{q} 错放 {int((~own).sum())} 行已归位')
    return moved


def tick_fetch_write(pool, code: str, days, dq: Path, root: Path) -> dict:
    """用 TickPool 取 days 的分笔聚合成 1m，整天覆盖写进 quarters；空 = 停牌记入 tick_notrade.json。
    返回 {'written': 天数, 'bars': 根数, 'notrade': [...], 'failed': [...]}。"""
    from App.services import minute_data_repair as mdr
    res = pool.fetch_1m_days(code, days)
    frames, empty, failed = [], [], []
    for d, df in res.items():
        if df is None:
            failed.append(d)
        elif df.empty:
            empty.append(d)
        else:
            frames.append(df)
    bars = mdr._replace_days(pd.concat(frames, ignore_index=True), code, dq) if frames else 0
    if empty:
        nt = mdr._load_notrade(root)
        nt.setdefault(code, set()).update(d.isoformat() for d in empty)
        mdr._save_notrade(root, nt)
    return {'written': len(frames), 'bars': bars, 'notrade': sorted(empty), 'failed': sorted(failed)}


def _tick_fill(code: str, dq: Path, todo, last_trading: date, step) -> dict:
    from App.codes.downloads.DlTdxTick import TickPool
    from App.services import minute_data_repair as mdr
    window = set(mdr._tick_window(pd.Timestamp(last_trading)))
    days = [d for d in todo if d in window]
    if not days:
        step(f'缺的日子都早于分笔窗口（近 {mdr.TICK_WINDOW_DAYS} 个交易日），跳过分笔')
        return {}
    step(f'TDX 历史分笔聚合 1m：{len(days)} 个交易日…')
    pool = TickPool(last_trading, size=min(mdr.TICK_POOL_SIZE, len(days)))   # 只缺 1 天就别连 3 条
    try:
        if not pool.ok:
            step('分笔服务器不可用，跳过')
            return {}
        r = tick_fetch_write(pool, code, days, dq, dq.parent.parent)
    finally:
        pool.close()
    msg = f'分笔补入 {r["written"]} 天 / {r["bars"]} 根'
    if r['notrade']:
        msg += f'；{len(r["notrade"])} 天无成交（停牌）已记录'
    if r['failed']:
        msg += f'；{len(r["failed"])} 天取数失败'
    step(msg)
    return r


def _set(code, **kw):
    with _lock:
        _states[code].update(kw)


def _run(app, code: str):
    from scripts.Others.import_minute_zips import (
        _read_zip_csv, _write_quarter_parquet, _regen_15m, _M1_COLS)
    from App.codes.utils.Normal import ResampleData
    from App.codes.Signals.StatisticsMacd import SignalMethod
    from App.services import minute_data_repair as mdr
    from App.exts import db

    dq, d15 = _dirs()
    log = []

    def step(msg):
        log.append(f'{time.strftime("%H:%M:%S")} {msg}')
        logger.info(f'[1m-health] {code} {msg}')
        _set(code, log=list(log), phase=msg)

    api = None
    try:
        with app.app_context():
            changed = False
            # 1) 错放归位
            step('检查跨季度错放…')
            n = _fix_misplaced(code, dq)
            if n:
                changed = True
                step(f'错放 {n} 行已归位到正确季度文件')

            h = scan(code)
            todo = _todo_days(h)
            step(f'待补 {len(todo)} 个交易日' if todo else '没有缺失的交易日')

            # 2) 本地 zip：只取缺的那几天
            if todo:
                zp = mdr._find_zip(code, Path(mdr.DEFAULT_ZIP_DIR))
                if zp:
                    step(f'读取本地 zip {zp.name}…')
                    zdf = _read_zip_csv(zp)
                    if zdf is not None and not zdf.empty:
                        part = zdf[zdf['date'].dt.date.isin(set(todo))]
                        if not part.empty:
                            added = mdr._write_quarters(part, code, dq, _write_quarter_parquet)
                            changed = changed or added > 0
                            step(f'zip 补入 {part["date"].dt.date.nunique()} 天 / {added} 根')
                        h = scan(code)
                        todo = _todo_days(h)

            # 3) TDX：从最早缺口翻到最新，只写缺的那几天
            tdx_err = None
            tdx_earliest = None
            # 缺的日子都在分笔窗口内 → 跳过 K 线 TDX，直接走 3a 分笔（口径一致；K 线接口 2026-11 起全挂，探一次白等 ~5s）
            tick_win = set(mdr._tick_window(pd.Timestamp(date.fromisoformat(h['last_trading_day'])))) if todo else set()
            if todo and set(todo) <= tick_win:
                step(f'缺的 {len(todo)} 个交易日都在分笔窗口内，跳过 TDX K 线')
            elif todo:
                step('连接 TDX 行情服务器…')
                api, addr = mdr._connect_tdx()
                tried = {addr} if addr else set()

                def _reconnect():
                    a, ad = mdr._connect_tdx(exclude=tried)
                    if ad:
                        tried.add(ad)
                    return a

                if api is None:
                    tdx_err = 'TDX 不可用（未连上任何行情服务器）'
                    step(tdx_err)
                else:
                    since = todo[0]
                    span = len(_expected_days(since, date.fromisoformat(h['last_trading_day']))[0])
                    batches = min(60, span * BARS_PER_DAY // 800 + 2)
                    step(f'TDX 从 {since} 起回溯（约 {span} 个交易日 / {batches} 批）…')
                    tdf, tdx_err, api = mdr._tdx_recent_df(
                        api, code, _M1_COLS, batches, since=pd.Timestamp(since), reconnect=_reconnect)
                    if tdf is not None and not tdf.empty:
                        tdx_earliest = tdf['date'].min().date()
                        part = tdf[tdf['date'].dt.date.isin(set(todo))]
                        if not part.empty:
                            added = mdr._write_quarters(part, code, dq, _write_quarter_parquet)
                            changed = changed or added > 0
                            step(f'TDX 补入 {part["date"].dt.date.nunique()} 天 / {added} 根'
                                 f'（TDX 最早可取到 {tdf["date"].min():%Y-%m-%d}）')
                        else:
                            step('TDX 返回的数据里没有缺失的那几天')
                    if tdx_err:
                        step(f'TDX 提示：{tdx_err}')
                if todo:
                    h = scan(code)
                    todo = _todo_days(h)

            # 3a) TDX 历史分笔 → 1m：K 线接口失效后仍可用，口径与原 TDX 1m 一致（见 DlTdxTick）。
            #     只补近 TICK_WINDOW_DAYS 个交易日；更早的历史走个股页「补历史 1m」。
            tick_note = None
            if todo:
                tick_note = _tick_fill(code, dq, todo, date.fromisoformat(h['last_trading_day']), step)
                if tick_note.get('written'):
                    changed = True
                h = scan(code)
                todo = _todo_days(h)

            # 3b) 新浪 1m：只有最近约 8 个交易日，但字段完整（TDX 失效后的主力兜底）
            sina_note = None
            if todo:
                from App.codes.downloads.DlSina import sina_1m
                step('从新浪拉取最近 1m…')
                sdf = sina_1m(code)
                if sdf.empty:
                    sina_note = '新浪 1m 无数据（限流/停牌/代码不支持）'
                    step(sina_note)
                else:
                    sdf = sdf.copy()
                    for c, f in (('year', 'year'), ('month', 'month'), ('day', 'day'), ('hour', 'hour'), ('minute', 'minute')):
                        sdf[c] = getattr(sdf['date'].dt, f)
                    part = sdf[sdf['date'].dt.date.isin(set(todo))][_M1_COLS]
                    if not part.empty:
                        added = mdr._write_quarters(part, code, dq, _write_quarter_parquet)
                        changed = changed or added > 0
                        step(f'新浪 1m 补入 {part["date"].dt.date.nunique()} 天 / {added} 根'
                             f'（新浪 1m 最早到 {sdf["date"].min():%Y-%m-%d}）')
                    else:
                        step(f'新浪 1m（{sdf["date"].min():%m-%d} 起）不覆盖缺失的日子')
                    h = scan(code)
                    todo = _todo_days(h)

            # 3c) 仍缺的日子：新浪 15m 直接补成 15m 补丁（无 1m 量能字段），见 App/services/m15_patch.py
            if todo:
                from App.services.m15_patch import fill_days
                step(f'剩余 {len(todo)} 个交易日 1m 补不回，用新浪 15m 直接补 15m…')
                res15 = fill_days(code, todo)
                if res15.get('days'):
                    changed = True
                    step(f'新浪 15m 补入 {len(res15["days"])} 天 / {res15["bars"]} 根'
                         f'（{res15["days"][0]} ~ {res15["days"][-1]}，这些天没有 1m 量能字段）')
                else:
                    step(f'新浪 15m 未补入：{res15.get("error") or "不覆盖缺失的日子"}')

            # 4) 重生成 15m / 补日 K
            # 除了本轮有新数据，15m 落后于 1m/补丁（上轮中断、或别的流程补过 1m）也要重生成
            hh = scan(code)
            try:
                from App.services.m15_patch import patch_days
                pdays = patch_days(code)
            except Exception:
                pdays = []
            src_last = max([x for x in (hh['last'], pdays[-1].isoformat() if pdays else None) if x] or [''])
            stale_15m = bool(src_last) and (not hh['last_15m'] or hh['last_15m'][:10] < src_last)
            if stale_15m and not changed:
                step(f'15m 停在 {(hh["last_15m"] or "无")[:10]}，落后于已有数据 {src_last}')
            if changed or stale_15m or not (d15 / f'{code}.parquet').exists():
                step('重生成 15m…')
                _regen_15m(code, dq, d15, False, ResampleData, SignalMethod)
                try:
                    eng = db.engines['quanttradingsystem']
                    nd = mdr._upsert_daily(eng, code, mdr._resample_daily(code, dq))
                    # 补丁日没有 1m，聚合不出日K → 用新浪日K补（只插缺失日期）
                    from App.codes.downloads.DlSina import sina_daily
                    sd = sina_daily(code, 120)
                    if not sd.empty:
                        sd = sd.assign(date=sd['date'].dt.date)
                        nd += mdr._upsert_daily(eng, code, sd)
                    if nd:
                        step(f'日 K 补入 {nd} 天')
                except Exception:
                    logger.exception(f'[1m-health] {code} 补日K失败')
                    step('补日 K 失败（看后端日志），15m 已更新')

            # 5) 复检 + 回写账本
            after = scan(code)
            left = _todo_days(after)
            fail_reason = None
            if left:
                fail_reason = f'仍缺 {len(left)} 个交易日（最早 {left[0]}）'
                old = [d for d in left if tdx_earliest and d < tdx_earliest]
                if old and len(old) == len(left):
                    fail_reason += (f'，都早于 TDX 可回溯的最早日 {tdx_earliest}，公共行情服务器补不回，'
                                    f'只能靠本地 zip（{mdr.DEFAULT_ZIP_DIR}）')
                elif tdx_err:
                    fail_reason += f'；{tdx_err}'
                if sina_note:
                    fail_reason += f'；{sina_note}'
            try:
                mdr._upsert_download_record(code, after['last'], fail_reason=fail_reason)
            except Exception:
                db.session.rollback()
                logger.exception(f'[1m-health] {code} 回写下载账本失败')
            step('修复完成，数据已完整' if not left else f'修复结束：{fail_reason}')
            _set(code, result=after, changed=changed, remaining=[d.isoformat() for d in left])
    except Exception as e:
        logger.exception(f'[1m-health] {code} 修复异常')
        _set(code, error=str(e))
        step(f'异常：{e}')
    finally:
        if api is not None:
            try:
                api.disconnect()
            except Exception:
                pass
        _set(code, running=False)


def start_repair(app, code: str):
    from App.services.minute_data_repair import get_status as board_status
    if board_status().get('running'):
        return False, '板块批量修复正在运行，等它结束再修单只（两者会写同一批文件）'
    from App.services.stock_1m_backfill import get_status as bf_status
    if bf_status(code).get('running'):
        return False, '该股正在「补历史 1m」，等它结束再修复'
    with _lock:
        st = _states.get(code)
        if st and st.get('running'):
            return False, '该股修复已在进行中'
        _states[code] = {'running': True, 'started': time.strftime('%H:%M:%S'), 'phase': '准备中',
                         'log': [], 'error': None, 'result': None, 'remaining': None, 'changed': False}
    threading.Thread(target=_run, args=(app, code), daemon=True).start()
    return True, '已开始修复'


def get_status(code: str) -> dict:
    with _lock:
        return dict(_states.get(code) or {'running': False})
