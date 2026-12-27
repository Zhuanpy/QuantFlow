# -*- coding: utf-8 -*-
"""观察池 K 线：检测 + 一键更新 + 日K读取。

数据源（2026-12-27 实测）：
  * 美股 / 港股 → 富途 OpenD 日K，前复权，每次整段重取 10 年再整体替换文件。不做增量：拆股分红后
    前复权的历史价会变，拼接会断层；富途额度按「只」计，取多长都一样（7 天内重复取同一只不重复扣）。
  * 已有 1m 的美股（us_stock 清单里启用的）→ 另外走 us_maint_service 补 1m / 15m。
  * A 股 → minute_data_repair（通达信分笔 → 新浪兜底），补 1m / 15m / 日K，不复权。
    本账号的富途没有 A 股行情权限，所以 A 股不能走富途。

状态从本地文件 / 日K表现扫。data/watch_pool_kline.json 只存文件里看不出来的东西：
上次取到哪个交易日为止（停牌股没有新K线，靠它区分「停牌」和「没更新」）、上次失败原因。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from App.exts import db
from App.models.evaluation.WatchPool import WatchPool, ensure_tables

logger = logging.getLogger(__name__)

YEARS = 10
_FIRST_PAGE_GAP = 0.55          # 富途：历史K线首页每 30 秒最多 60 次
_COLS = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']

_state = {'running': False}
_lock = threading.Lock()
_stop = threading.Event()


def _root() -> Path:
    from config import Config
    return Path(Config.get_project_root())


def _first(stock_code):
    return stock_code.split('/')[0].strip()        # A+H 只看 A 股


def futu_code(market, stock_code) -> str:
    code = _first(stock_code)
    return 'HK.' + code.split('.')[0].zfill(5) if market == '港股' else 'US.' + code


def _daily_path(fcode) -> Path:
    mkt, code = fcode.split('.', 1)
    return _root() / 'data' / mkt.lower() / 'daily' / f'{code}.parquet'


# ---------------------------------------------------------------- 小文件

def _load_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except ValueError:
        logger.exception(f'[wp_kline] {p} 损坏，忽略')
        return {}


def _save_json(p: Path, d: dict):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
    tmp.replace(p)


def _notes_path():
    return _root() / 'data' / 'watch_pool_kline.json'


# ---------------------------------------------------------------- 最新交易日

def last_closed_day(now: datetime, close: str, half_close: str, days: dict, covered: date | None) -> date:
    """最近一个已收盘的交易日。days = {date: WHOLE|MORNING}，covered 之后日历没覆盖，按工作日估。"""
    d = now.date()
    for _ in range(40):
        known = covered is not None and d <= covered
        if (d in days) if known else d.weekday() < 5:
            end = half_close if days.get(d) == 'MORNING' else close
            if d < now.date() or now.strftime('%H:%M') >= end:
                return d
        d -= timedelta(days=1)
    return d


def _hk_latest(opend: bool) -> date:
    now = datetime.utcnow() + timedelta(hours=8)
    p = _root() / 'data' / 'hk' / 'calendar.json'
    cal = _load_json(p)
    if opend and cal.get('covered') != now.date().isoformat():
        try:
            from futu import RET_OK, Market
            from App.services.us_data_futu import _Quote
            with _Quote() as ctx:
                ret, days = ctx.request_trading_days(
                    market=Market.HK, start=(now.date() - timedelta(days=60)).isoformat(), end=now.date().isoformat())
            if ret != RET_OK:
                raise RuntimeError(days)
            cal = {'covered': now.date().isoformat(),
                   'days': {x['time'][:10]: x['trade_date_type'] for x in days}}
            _save_json(p, cal)
        except Exception as e:
            logger.warning(f'[wp_kline] 港股交易日历刷新失败，按工作日估: {e}')
    days = {date.fromisoformat(k): v for k, v in (cal.get('days') or {}).items()}
    covered = date.fromisoformat(cal['covered']) if cal.get('covered') else None
    return last_closed_day(now, '16:15', '12:15', days, covered)


def _us_latest():
    """→ (最新交易日, 日历)。日历过期时 us_maint 的算法会把「缓存最后一天」当最新，这里往后按工作日估。"""
    from App.services import us_maint_service as M
    cal = M.ensure_calendar()
    covered = None
    if cal['fetched_at']:
        covered = datetime.strptime(cal['fetched_at'][:10], '%Y-%m-%d').date() - timedelta(days=1)
    return last_closed_day(M.now_et(), '16:05', '13:05', cal['days'], covered), cal['days']


# ---------------------------------------------------------------- 检测

def _read_daily(fcode) -> pd.DataFrame:
    p = _daily_path(fcode)
    return pd.read_parquet(p) if p.exists() else pd.DataFrame(columns=_COLS)


def _behind(last: date, latest: date) -> int:
    return len(pd.bdate_range(last + timedelta(days=1), latest))


def _check_overseas(r, latest, note, m1_status):
    """美股 / 港股。m1_status = us_maint.stock_status 的结果，没有 1m 的为 None。"""
    d = _read_daily(futu_code(r.market, r.stock_code))
    out = {'last': None, 'state': 'nodata', 'detail': '本地没有日K', 'need': ['daily'], 'halted': False}
    if len(d):
        last = pd.Timestamp(d['date'].iloc[-1]).date()
        out.update(last=last.isoformat(), state='ok', detail='', need=[])
        if last < latest:
            if (note.get('checked') or '') >= latest.isoformat():
                out.update(detail='富途没有更新的K线，可能停牌', halted=True)
            else:
                out.update(state='behind', detail=f'日K落后约 {_behind(last, latest)} 个交易日', need=['daily'])
    if m1_status and m1_status['state'] != 'ok':
        m1 = m1_status['m1']
        text = {'nodata': '没有 1m', 'behind': f'1m 停在 {m1 and m1["end"]}',
                'gap': f'1m 缺 {len(m1_status["missing"])} 天', 'm15': '15m 未更新'}.get(m1_status['state'], '1m 异常')
        out['need'].append('repair' if m1_status['state'] == 'gap' else 'update')
        out['detail'] = '；'.join(x for x in (out['detail'], text) if x)
        if out['state'] == 'ok':
            out['state'] = 'gap' if m1_status['state'] == 'gap' else 'behind'
    return out


def _check_a(codes) -> tuple:
    """→ (最新交易日, {code: 状态})。待补哪些天直接用 minute_data_repair 的判断，和它实际会修的一致。"""
    from App.models.data.StockDaily import StockDaily
    from App.routes.data.download_data_route import get_latest_trading_date
    from App.services import minute_data_repair as R
    latest = get_latest_trading_date()[0]
    if not codes:
        return latest, {}
    dq = _root() / 'data' / 'quarters'
    qdirs = sorted((d for y in dq.iterdir() if y.is_dir() for d in y.iterdir() if d.is_dir()),
                   key=lambda d: (d.parent.name, d.name), reverse=True) if dq.exists() else []
    window, notrade = R._tick_window(pd.Timestamp(latest)), R._load_notrade(_root())
    daily = dict(db.session.query(StockDaily.stock_code, db.func.max(StockDaily.date))
                 .filter(StockDaily.stock_code.in_(codes)).group_by(StockDaily.stock_code).all())
    out = {}
    for c in codes:
        first, last1m = R._code_date_range(c, qdirs)
        last1m = last1m.date() if last1m is not None else None
        todo = R._tick_todo_days(c, dq, first, window, notrade.get(c, set()))
        dk = daily.get(c)
        s = {'last': dk.isoformat() if dk else None, 'state': 'ok', 'detail': '', 'need': [], 'halted': False}
        if last1m is None:
            s.update(state='nodata', detail='本地没有 1m', need=['a'])
        elif todo:
            late = [d for d in todo if d > last1m]
            if late:
                s.update(state='behind', detail=f'1m 停在 {last1m}，落后 {len(late)} 个交易日', need=['a'])
            else:
                s.update(state='gap', detail=f'1m 有 {len(todo)} 天待补', need=['a'])
        elif dk is None or dk < last1m:
            s.update(state='behind', detail=f'日K停在 {dk or "无"}，1m 已到 {last1m}', need=['a'])
        elif last1m < latest:
            s.update(detail='停牌，没有新K线', halted=True)
        out[c] = s
    return latest, out


def check() -> dict:
    """只读本地（富途在线时顺带查交易日历和额度，不耗额度）。"""
    from App.models.data.UsStock import UsStock
    from App.services import us_data_futu as F, us_maint_service as M
    ensure_tables()
    UsStock.ensure_table()
    opend = M.opend_up()
    us_latest, us_days = _us_latest()
    hk_latest = _hk_latest(opend)
    rows = WatchPool.query.filter(WatchPool.deleted_at.is_(None)).order_by(WatchPool.seq, WatchPool.id).all()
    a_latest, a = _check_a([_first(r.stock_code).split('.')[0] for r in rows if r.market == '沪深A股'])
    tracked = {s.symbol: s.to_dict() for s in UsStock.query.filter(UsStock.is_active.is_(True)).all()}
    notes = _load_json(_notes_path())
    out = []
    for r in rows:
        code = _first(r.stock_code)
        key = code.split('.')[0] if r.market == '沪深A股' else futu_code(r.market, r.stock_code)
        note = notes.get(key) or {}
        try:
            if r.market == '沪深A股':
                s = dict(a[key])
            elif r.market == '港股':
                s = _check_overseas(r, hk_latest, note, None)
            else:
                m1 = M.stock_status(tracked[code], us_days, us_latest) if code in tracked else None
                s = _check_overseas(r, us_latest, note, m1)
        except Exception as e:
            logger.exception(f'[wp_kline] {code} 检测失败')
            s = {'last': None, 'state': 'nodata', 'detail': f'检测失败：{e}', 'need': [], 'halted': False}
        s['error'] = note.get('error') if s['state'] != 'ok' else None
        out.append(dict(s, id=r.id, company=r.company, market=r.market, code=code, key=key))
    quota = None
    if opend:
        try:
            q = F.get_quota()
            used = {d['code'] for d in q['detail']}
            quota = {'remain': q['remain'], 'total': q['total'],
                     'need': sum(1 for x in out if x['market'] != '沪深A股' and x['need'] and x['key'] not in used)}
        except Exception as e:
            logger.warning(f'[wp_kline] 查询富途额度失败: {e}')
    return {'rows': out, 'opend': opend, 'quota': quota,
            'latest': {'美股': us_latest.isoformat(), '港股': hk_latest.isoformat(), '沪深A股': a_latest.isoformat()},
            'job': get_status()}


# ---------------------------------------------------------------- 更新

def get_status() -> dict:
    with _lock:
        return json.loads(json.dumps(_state))


def _set(**kw):
    with _lock:
        _state.update(kw)


def _fail(company, reason):
    with _lock:
        _state['failed'].append(f'{company}（{reason}）')


def fetch_daily(ctx, fcode, latest: date) -> pd.DataFrame:
    """前复权日K，翻页取满；去掉未收盘的当天和上市前 0 成交的占位K线。"""
    from futu import RET_OK, AuType, KLType
    frames, key = [], None
    start = latest - timedelta(days=int(365.25 * YEARS))
    while True:
        ret, df, key = ctx.request_history_kline(
            fcode, start=start.isoformat(), end=latest.isoformat(), ktype=KLType.K_DAY,
            autype=AuType.QFQ, max_count=1000, page_req_key=key)
        if ret != RET_OK:
            raise RuntimeError(str(df))
        frames.append(df)
        if not key:
            break
    df = pd.concat(frames, ignore_index=True)
    if df.empty:
        raise RuntimeError('富途没有返回K线')
    df = df.rename(columns={'turnover': 'money'}).assign(date=pd.to_datetime(df['time_key']).dt.normalize())[_COLS]
    df = df[df['date'] <= pd.Timestamp(latest)].drop_duplicates('date', keep='last').sort_values('date')
    traded = df.index[df['volume'] > 0]
    if not len(traded):
        raise RuntimeError('富途返回的K线都没有成交')
    return df.loc[traded[0]:].reset_index(drop=True)


def save_daily(fcode, df):
    old = _read_daily(fcode)
    if len(old) and df['date'].iloc[-1] < old['date'].iloc[-1]:
        raise RuntimeError('取到的K线比本地还旧，没有覆盖')
    p = _daily_path(fcode)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp.parquet')
    df.to_parquet(tmp, index=False)
    tmp.replace(p)


def _run_daily(rows, latest):
    from App.services.us_data_futu import _Quote
    notes = _load_json(_notes_path())
    with _Quote() as ctx:
        for r in rows:
            if _stop.is_set():
                return
            t = time.time()
            _set(cur=r['company'])
            try:
                day = date.fromisoformat(latest[r['market']])
                save_daily(r['key'], fetch_daily(ctx, r['key'], day))
                notes[r['key']] = {'checked': day.isoformat()}
            except Exception as e:
                logger.warning(f'[wp_kline] {r["key"]} 日K失败: {e}')
                notes[r['key']] = dict(notes.get(r['key']) or {}, error=str(e)[:200])
                _fail(r['company'], str(e)[:80])
            _save_json(_notes_path(), notes)
            with _lock:
                _state['done'] += 1
            _stop.wait(max(0, _FIRST_PAGE_GAP - (time.time() - t)))


def _follow(get, stop, names, n):
    """等现成的后台任务跑完，把它的进度并进来。返回它的最终状态。"""
    with _lock:
        base = _state['done']
    asked = False
    while True:
        s = get()
        _set(done=base + min(s.get('done') or 0, n), cur=names.get(s.get('cur'), s.get('cur')))
        if not s.get('running'):
            _set(done=base + n if not _stop.is_set() else base + min(s.get('done') or 0, n))
            return s
        if _stop.is_set() and not asked:
            stop()
            asked = True
        time.sleep(1)


def _run_us_1m(app, mode, rows):
    from App.models.data.UsStock import UsDataRun
    from App.services import us_data_futu as F, us_maint_service as M
    names = {r['code']: r['company'] for r in rows}
    ok, msg, _ = M.start_job(app, mode, list(names))
    if not ok:
        for r in rows:
            _fail(r['company'], f'1m：{msg}')
        return
    s = _follow(F.get_status, F.stop_download, names, len(rows))
    db.session.rollback()                          # 结束旧事务快照，读得到任务线程刚写的结果
    for sym in s.get('failed') or []:
        run = db.session.get(UsDataRun, sym)
        _fail(names.get(sym, sym), f'1m：{(run and run.message or "失败")[:80]}')
    if s.get('error'):
        _set(error=f'美股 1m：{s["error"]}')


def _run_a(app, rows):
    from App.models.data.Stock1m import DownloadRecord
    from App.services import minute_data_repair as R
    names = {r['key']: r['company'] for r in rows}
    ok, msg = R.start_repair(app, '观察池', list(names))
    if not ok:
        for r in rows:
            _fail(r['company'], msg)
        return
    s = _follow(R.get_status, R.stop_repair, names, len(rows))
    db.session.rollback()
    notes = _load_json(_notes_path())
    for c in names:
        notes.pop(c, None)
    for c in s.get('failed') or []:
        rec = DownloadRecord.query.filter(DownloadRecord.stock_code_id.in_(R._code_record_ids(c))).first()
        why = (rec and rec.repair_error or '失败')[:200]
        notes[c] = {'error': why}
        _fail(names.get(c, c), why[:80])
    _save_json(_notes_path(), notes)
    if s.get('error'):
        _set(error=f'A 股：{s["error"]}')
    if _stop.is_set():
        return
    # 1m 已是最新但日K表缺几天的，上面的任务会当成「没活干」跳过，这里从 1m 聚合补上
    eng, dq = db.engines['quanttradingsystem'], _root() / 'data' / 'quarters'
    for c in names:
        try:
            R._upsert_daily(eng, c, R._resample_daily(c, dq))
        except Exception as e:
            logger.exception(f'[wp_kline] {c} 补日K失败')
            _fail(names[c], f'日K：{str(e)[:60]}')


def _run(app, plan, latest):
    with app.app_context():
        try:
            for phase, rows, fn in plan:
                if _stop.is_set():
                    break
                _set(phase=phase)
                try:
                    fn(rows)
                except Exception as e:             # 一个市场出问题不影响下一个
                    logger.exception(f'[wp_kline] {phase} 异常')
                    _set(error=f'{phase}：{e}')
        finally:
            db.session.remove()
            _set(running=False, cur=None, stopped=_stop.is_set(), finished=time.strftime('%H:%M:%S'))


def start(app) -> dict:
    from App.services import minute_data_repair as R, us_data_futu as F
    with _lock:                                    # 先占位再检测，连点两次不会起两个任务
        if _state['running']:
            raise ValueError('K线更新正在进行中')
        _state.clear()
        _state.update(running=True, phase='检测中', total=0, done=0, cur=None, failed=[], skipped=None,
                      error=None, stopped=False, started=time.strftime('%H:%M:%S'), finished=None)
    _stop.clear()
    try:
        if R.get_status().get('running'):
            raise ValueError('「数据修复」正在运行，等它结束再更新')
        if F.get_status().get('running'):
            raise ValueError('美股下载任务正在运行，等它结束再更新')
        c = check()
        need = lambda what: [r for r in c['rows'] if what in r['need']]
        daily, update, repair, a = need('daily'), need('update'), need('repair'), need('a')
        skipped = None
        if not c['opend'] and (daily or update or repair):
            n = len({r['id'] for r in daily + update + repair})
            skipped = f'富途 OpenD 没有运行，跳过美股和港股 {n} 家；打开并登录后再点一次'
            daily = update = repair = []
        plan = [(p, rows, fn) for p, rows, fn in (
            ('美股 / 港股日K', daily, lambda rows: _run_daily(rows, c['latest'])),
            ('美股 1m / 15m', update, lambda rows: _run_us_1m(app, 'update', rows)),
            ('美股 1m 补缺口', repair, lambda rows: _run_us_1m(app, 'repair', rows)),
            ('A 股 1m / 15m / 日K', a, lambda rows: _run_a(app, rows))) if rows]
        if not plan:
            raise ValueError(skipped or '全部已是最新，不需要更新')
        _set(total=sum(len(x[1]) for x in plan), skipped=skipped, phase=plan[0][0])
        threading.Thread(target=_run, args=(app, plan, c['latest']), daemon=True).start()
    except BaseException:
        _set(running=False)
        raise
    return get_status()


def stop() -> dict:
    _stop.set()
    return get_status()


# ---------------------------------------------------------------- 看图

def bars(row_id: int) -> dict:
    ensure_tables()
    r = db.session.get(WatchPool, row_id)
    if r is None:
        raise ValueError('这条记录已不存在，请刷新页面')
    if r.market == '沪深A股':
        from App.models.data.StockDaily import StockDaily as S
        q = (db.session.query(S.date, S.open, S.close, S.low, S.high, S.volume)
             .filter(S.stock_code == _first(r.stock_code).split('.')[0]).order_by(S.date))
        # 2021~2024 有一批行 open=0（历史脏数据），用收盘价代替，否则图上全是到 0 的长线
        data = [[d.isoformat(), o or c, c, lo or c, h or c, v] for d, o, c, lo, h, v in q]
    else:
        d = _read_daily(futu_code(r.market, r.stock_code))
        data = [[x.date.strftime('%Y-%m-%d'), x.open, x.close, x.low, x.high, x.volume] for x in d.itertuples()]
    return {'company': r.company, 'code': _first(r.stock_code), 'bars': data,
            'adjust': '不复权' if r.market == '沪深A股' else '前复权',
            'fair_value': r.fair_value, 'buy_high': r.buy_high}
