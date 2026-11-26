"""首页「今日数据状态」条：每项数据实际更新到哪天、比应到日期落后几个交易日。

应到日期 = get_latest_trading_date()（15:00 前算上一交易日；请求线程只读日历缓存，
不会在 worker 线程初始化 akshare/V8）。

各项尽量看真值而非流程标志：
    日K        data_stock_daily 最新日期 + 应到日实有只数（idx_date）/ 下载记录在册只数
    1m / 15m   DailyTaskStatus 应到日的完成率（STEP3 假 True 已修，标志可信度够用）
    分布快照   stock_dist_snapshot.last_bar_date（快照所基于的 15m 最新 K 线，非跑批日）
    板块热度   mkt_sector_flow_daily 最新**收盘**快照日（漏一天永久缺，落后 1 天即红）

结果进程内缓存 60 秒，首页异步拉取，不拖慢首屏。
"""
import logging
import time
from datetime import date, timedelta

from flask import url_for
from sqlalchemy import func

from App.exts import db

logger = logging.getLogger(__name__)

_CACHE = {'at': 0.0, 'data': None}
_TTL = 60


def _trading_lag(latest, expected, cal):
    """latest 落后 expected 几个交易日；无日历时按工作日估。latest 为空返回 None。"""
    if latest is None:
        return None
    if latest >= expected:
        return 0
    if cal:
        return sum(1 for d in cal if latest < d <= expected)
    n, d = 0, latest
    while d < expected:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


def _lag_level(lag, strict=False):
    if lag is None:
        return 'bad'
    if lag == 0:
        return 'ok'
    if strict:
        return 'bad'
    return 'warn' if lag == 1 else 'bad'


def _rate_level(rate):
    if rate is None:
        return 'bad'
    return 'ok' if rate >= 95 else ('warn' if rate >= 50 else 'bad')


def _fmt(d):
    return d.isoformat() if d else None


def _item(key, label, href, fn):
    """单项独立兜底：某项查询失败只把这一项标 unknown，不影响其余。"""
    try:
        res = fn()
    except Exception as e:
        logger.warning(f'[home_status] {key} 查询失败: {e}')
        db.session.rollback()
        res = {'level': 'unknown', 'latest': None, 'detail': f'查询失败: {e}'[:80]}
    res.update({'key': key, 'label': label, 'href': href})
    return res


def _daily(expected, cal):
    """日K：全表最新日期 + 应到日实际有日K的只数（都走 idx_date，毫秒级）。
    覆盖率分母用下载记录表的在册只数（含退市/长停牌，常态覆盖≈94%）。"""
    from App.models.data.StockDaily import StockDaily
    from App.models.data.Stock1m import DownloadRecord as Rec
    latest = db.session.query(func.max(StockDaily.date)).scalar()
    lag = _trading_lag(latest, expected, cal)
    have = db.session.query(func.count()).select_from(StockDaily).filter(
        StockDaily.date == expected).scalar() or 0
    total = Rec.query.filter(Rec.record_date != date(2050, 1, 1)).count()
    rate = round(have / total * 100) if total else None
    level = _lag_level(lag)
    # 低于 90% 才提示
    if level == 'ok' and rate is not None and rate < 90:
        level = 'warn'
    detail = f'{have}/{total} 只' if lag == 0 else (f'落后 {lag} 个交易日' if lag else '无数据')
    return {'level': level, 'latest': _fmt(latest), 'lag': lag, 'rate': rate, 'detail': detail}


def _task_rates(expected):
    """应到日 1m / 15m 完成率，一次查完两项。

    DailyTaskStatus 主键是 (stock_code, date)、无单独 date 索引：按 date 直接 SUM 标志要回表全扫(~3s)，
    而只取 stock_code 能走索引 skip scan(毫秒级)。故先取当日代码，再按主键精确取标志。
    """
    from App.models.data.DailyTaskStatus import DailyTaskStatus as T
    codes = [c for (c,) in db.session.query(T.stock_code).filter(T.date == expected).all()]
    if not codes:
        return None
    rows = []
    for i in range(0, len(codes), 500):
        rows += db.session.query(T.is_1m_downloaded, T.is_15m_generated).filter(
            T.stock_code.in_(codes[i:i + 500]), T.date == expected).all()
    total = len(rows)
    return {'total': total,
            'is_1m_downloaded': sum(1 for r in rows if r[0]),
            'is_15m_generated': sum(1 for r in rows if r[1])}


def _task_item(stats, field, expected):
    if stats is None:
        return {'level': 'bad', 'latest': None, 'rate': None, 'detail': '应到日无任务记录（没跑下载？）'}
    total, done = stats['total'], stats[field]
    rate = round(done / total * 100)
    return {'level': _rate_level(rate), 'latest': _fmt(expected) if done else None, 'rate': rate,
            'detail': f'{done}/{total} 只 ({rate}%)'}


def _snapshot(expected, cal):
    from App.models.strategy.StockDistSnapshot import StockDistSnapshot
    latest_bar = db.session.query(func.max(StockDistSnapshot.last_bar_date)).scalar()
    latest = latest_bar.date() if latest_bar else None
    lag = _trading_lag(latest, expected, cal)
    detail = '已是最新' if lag == 0 else (f'落后 {lag} 个交易日' if lag else '无快照')
    return {'level': _lag_level(lag), 'latest': _fmt(latest), 'lag': lag, 'detail': detail}


def _sector_flow(expected, cal):
    from App.models.strategy.SectorFlowDaily import SectorFlowDaily
    latest = db.session.query(func.max(SectorFlowDaily.date)).filter(
        SectorFlowDaily.is_intraday == False).scalar()  # noqa: E712
    lag = _trading_lag(latest, expected, cal)
    if lag == 0:
        detail = '已是最新'
    elif lag:
        detail = f'缺 {lag} 天（漏跑补不回，尽快跑）'
    else:
        detail = '无快照'
    return {'level': _lag_level(lag, strict=True), 'latest': _fmt(latest), 'lag': lag, 'detail': detail}


def _build():
    from App.routes.data.download_data_route import get_latest_trading_date, get_trading_dates
    expected, is_today_trading = get_latest_trading_date()
    cal = get_trading_dates()

    try:
        task_stats = _task_rates(expected)
        task_err = None
    except Exception as e:
        db.session.rollback()
        task_stats, task_err = None, e

    def _task(field):
        if task_err is not None:
            raise task_err
        return _task_item(task_stats, field, expected)

    items = [
        _item('daily', '日K', url_for('dl_bp.dl'), lambda: _daily(expected, cal)),
        _item('1m', '1m', url_for('stock_detail_bp.stock_onemin_check_page'),
              lambda: _task('is_1m_downloaded')),
        _item('15m', '15m', url_for('process_data.process_15m_data_page'),
              lambda: _task('is_15m_generated')),
        _item('snapshot', '分布快照', url_for('stock_stats.page'), lambda: _snapshot(expected, cal)),
        _item('sector_flow', '板块热度', url_for('board_data.board_hot_page', tab='track'),
              lambda: _sector_flow(expected, cal)),
    ]
    rank = {'ok': 0, 'unknown': 1, 'warn': 2, 'bad': 3}
    overall = max((it['level'] for it in items), key=lambda lv: rank.get(lv, 1))
    return {
        'expected_date': expected.isoformat(),
        'is_today_trading': is_today_trading,
        'calendar_ok': cal is not None,
        'overall': overall,
        'items': items,
        'task_board': url_for('task_status.task_status_page'),
        'generated_at': time.strftime('%H:%M:%S'),
    }


def get_home_status(force=False):
    now = time.time()
    if not force and _CACHE['data'] and now - _CACHE['at'] < _TTL:
        return _CACHE['data']
    data = _build()
    _CACHE.update(at=now, data=data)
    return data
