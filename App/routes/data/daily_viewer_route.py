"""
日线数据查看器路由
展示 data_stock_daily + data_daily_task_status 合并数据
"""
from flask import Blueprint, render_template, jsonify, request
from App.models.data.StockDaily import StockDaily, save_daily_stock_data_to_sql
from App.models.data.DailyTaskStatus import DailyTaskStatus
from App.models.data.basic_info import StockInfo
from App.exts import db
from datetime import date, datetime
import logging
import threading
import time

logger = logging.getLogger(__name__)

daily_viewer_bp = Blueprint('daily_viewer', __name__)


# ==================== 按股汇总缓存 ====================
# data_stock_daily ≈200 万行 / 200MB，除主键外只有 idx_date。按股 COUNT/MIN/MAX 一次全扫要 5~7s，
# 而总览与左侧列表每次打开都要它 → 这里算一次、进程内缓存，日K一天才更新一批，TTL 10 分钟足够；
# 本页「下载日线」写库后主动失效。
#   MIN/MAX 走主键 loose index scan（Using index for group-by，毫秒级）
#   COUNT 强制走 idx_date（二级索引自带 stock_code，体积远小于聚簇主键，≈1s）
_SUMMARY_TTL = 600
_summary_cache = {'at': 0.0, 'data': None}
_summary_lock = threading.Lock()


def _invalidate_summary():
    _summary_cache.update(at=0.0, data=None)


def _get_summary():
    """返回 [{code, name, records, start, end}]（start/end 为 date）。"""
    now = time.time()
    cached = _summary_cache['data']
    if cached is not None and now - _summary_cache['at'] < _SUMMARY_TTL:
        return cached
    with _summary_lock:
        cached = _summary_cache['data']
        if cached is not None and time.time() - _summary_cache['at'] < _SUMMARY_TTL:
            return cached
        from sqlalchemy import text as sa_text
        span = db.session.execute(sa_text(
            'SELECT stock_code, MIN(date), MAX(date) FROM data_stock_daily GROUP BY stock_code'
        )).fetchall()
        try:
            counts = dict(db.session.execute(sa_text(
                'SELECT stock_code, COUNT(*) FROM data_stock_daily FORCE INDEX (idx_date) GROUP BY stock_code'
            )).fetchall())
        except Exception as e:  # 库里没建 idx_date 时退回普通写法（慢但正确）
            logger.warning(f'[daily_viewer] idx_date 不可用，按主键统计: {e}')
            db.session.rollback()
            counts = dict(db.session.execute(sa_text(
                'SELECT stock_code, COUNT(*) FROM data_stock_daily GROUP BY stock_code'
            )).fetchall())
        names = dict(db.session.query(StockInfo.code, StockInfo.name).all())
        data = [{
            'code': code,
            'name': names.get(code) or '-',
            'records': int(counts.get(code, 0)),
            'start': mn,
            'end': mx,
        } for code, mn, mx in span]
        _summary_cache.update(at=time.time(), data=data)
        return data


@daily_viewer_bp.route('/daily_viewer')
def daily_viewer_page():
    """日线数据查看器页面"""
    return render_template('data/daily_viewer.html')


@daily_viewer_bp.route('/api/daily_viewer/overview', methods=['GET'])
def get_overview():
    """获取日线数据总览统计（由按股汇总缓存推出，不再三次全表扫描）"""
    try:
        summary = _get_summary()
        boards = [r for r in summary if r['code'].startswith('BK')]
        starts = [r['start'] for r in summary if r['start']]
        ends = [r['end'] for r in summary if r['end']]
        min_d = min(starts) if starts else None
        max_d = max(ends) if ends else None
        recent_count = sum(1 for r in summary if r['end'] == max_d) if max_d else 0

        return jsonify({
            'stock_count': len(summary),
            'board_count': len(boards),
            'ind_stock_count': len(summary) - len(boards),
            'min_date': min_d.strftime('%Y-%m-%d') if min_d else '-',
            'max_date': max_d.strftime('%Y-%m-%d') if max_d else '-',
            'recent_count': recent_count,
            'recent_date': max_d.strftime('%Y-%m-%d') if max_d else '-',
            # 数据过期的股票数（最新日期 < 全局最新日期）
            'outdated_count': len(summary) - recent_count if max_d else 0,
        }), 200

    except Exception as e:
        logger.error(f"获取日线数据总览失败: {e}")
        return jsonify({'error': str(e)}), 500


@daily_viewer_bp.route('/api/daily_viewer/stocks', methods=['GET'])
def get_stocks():
    """获取所有维护的股票列表（含每只股票的记录数和日期范围）。

    基于按股汇总缓存在内存里搜索/排序/分页（原实现 count() + 取页 各做一遍全表 GROUP BY）。
    """
    try:
        page = max(request.args.get('page', 1, type=int), 1)
        per_page = request.args.get('per_page', 50, type=int)
        search = request.args.get('search', '', type=str).strip()
        sort_by = request.args.get('sort_by', 'records', type=str)  # records / code / date
        per_page = min(max(per_page, 1), 200)

        rows = _get_summary()
        if search:
            kw = search.lower()
            rows = [r for r in rows if kw in r['code'].lower() or kw in (r['name'] or '').lower()]

        if sort_by == 'code':
            rows = sorted(rows, key=lambda r: r['code'])
        elif sort_by == 'date':
            rows = sorted(rows, key=lambda r: (r['end'] or date.min, r['code']), reverse=True)
        else:  # records
            rows = sorted(rows, key=lambda r: r['records'], reverse=True)

        total = len(rows)
        page_rows = rows[(page - 1) * per_page: page * per_page]
        stocks = [{
            'code': r['code'],
            'name': r['name'],
            'records': r['records'],
            'start_date': r['start'].strftime('%Y-%m-%d') if r['start'] else '-',
            'end_date': r['end'].strftime('%Y-%m-%d') if r['end'] else '-',
        } for r in page_rows]

        return jsonify({
            'stocks': stocks,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': (total + per_page - 1) // per_page,
        }), 200

    except Exception as e:
        logger.error(f"获取股票列表失败: {e}")
        return jsonify({'error': str(e)}), 500


@daily_viewer_bp.route('/api/daily_viewer/stock/<stock_code>', methods=['GET'])
def get_stock_daily_data(stock_code):
    """获取指定股票的日线数据（合并 StockDaily + DailyTaskStatus）"""
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 100, type=int)
        start_date = request.args.get('start_date', None)
        end_date = request.args.get('end_date', None)
        per_page = min(per_page, 500)

        T = DailyTaskStatus

        # LEFT JOIN: StockDaily 左连接 DailyTaskStatus
        query = db.session.query(
            StockDaily, T
        ).outerjoin(
            T,
            db.and_(
                StockDaily.stock_code == T.stock_code,
                StockDaily.date == T.date
            )
        ).filter(StockDaily.stock_code == stock_code)

        if start_date:
            query = query.filter(StockDaily.date >= start_date)
        if end_date:
            query = query.filter(StockDaily.date <= end_date)

        total = query.count()
        rows = query.order_by(StockDaily.date.desc()).offset(
            (page - 1) * per_page
        ).limit(per_page).all()

        def _r(val, n=2):
            """安全四舍五入"""
            return round(val, n) if val else 0

        # 空 task 模板
        _empty_task = {
            # 任务状态
            't_1m_dl': False, 't_1m_cl': False, 't_15m': False,
            't_macd': False, 't_vol': False, 't_daily': False,
            't_feat': False, 't_rnn': False, 't_board': False, 't_fund': False,
            # 趋势
            'signal': None, 'signal_name': '', 'signal_id': '',
            'signal_start': '', 're_trend': 0,
            # 周期
            'cyc_amp_bar': 0, 'cyc_amp_max': 0, 'cyc_amp': 0,
            'cyc_vol1': 0, 'cyc_vol5': 0, 'cyc_len': 0,
            # 预测
            'pred_cyc_len': 0, 'pred_cyc_chg': 0, 'pred_cyc_price': 0,
            'pred_bar_chg': 0, 'pred_bar_price': 0, 'pred_bar_vol': 0,
            # 真实
            'real_cyc_len': 0, 'real_cyc_chg': 0, 'real_bar_chg': 0, 'real_bar_vol': 0,
            # 评分
            'sc_rnn': 0, 'sc_boll': 0, 'sc_money': 0, 'sc_hot': 0,
            'sc_fund': 0, 'trend_prob': 0, 'trend_score': 0,
            'trade_action': 0,
            'has_task': False,
        }

        data = []
        for daily, task in rows:
            row_data = {
                # StockDaily 行情
                'date': daily.date.strftime('%Y-%m-%d') if daily.date else '-',
                'open': _r(daily.open), 'close': _r(daily.close),
                'high': _r(daily.high), 'low': _r(daily.low),
                'volume': daily.volume or 0, 'money': daily.money or 0,
                'fund_count': daily.fund_holdings_count or 0,
                'fund_ratio': _r(daily.fund_holdings_ratio),
                # 个股统计快照字段（ss_*，由 save_daily_stats.py 写入；原值，None 由前端显示 —）
                'ss_direction': daily.ss_direction,
                'ss_signal_name': daily.ss_signal_name,
                'ss_len_current': daily.ss_len_current, 'ss_len_mean': daily.ss_len_mean,
                'ss_len_z': daily.ss_len_z, 'ss_len_pct': daily.ss_len_pct, 'ss_len_n': daily.ss_len_n,
                'ss_amp_current': daily.ss_amp_current, 'ss_amp_mean': daily.ss_amp_mean,
                'ss_amp_z': daily.ss_amp_z, 'ss_amp_pct': daily.ss_amp_pct,
                'ss_v5_current': daily.ss_v5_current, 'ss_v5_mean': daily.ss_v5_mean,
                'ss_v5_z': daily.ss_v5_z, 'ss_v5_pct': daily.ss_v5_pct,
                'ss_board_name': daily.ss_board_name, 'ss_board_code': daily.ss_board_code,
                'ss_board_trend_stage': daily.ss_board_trend_stage,
                'ss_board_trend_score': daily.ss_board_trend_score,
                'ss_rnn_trends': daily.ss_rnn_trends,
                'ss_rnn_trade_point': daily.ss_rnn_trade_point,
                'ss_rnn_score_trends': daily.ss_rnn_score_trends,
                'ss_rnn_predict_cycle_length': daily.ss_rnn_predict_cycle_length,
                'ss_rnn_real_cycle_length': daily.ss_rnn_real_cycle_length,
                'ss_rnn_predict_cycle_change': daily.ss_rnn_predict_cycle_change,
                'ss_rnn_real_cycle_change': daily.ss_rnn_real_cycle_change,
            }
            if task:
                row_data.update({
                    # 任务状态
                    't_1m_dl': task.is_1m_downloaded, 't_1m_cl': task.is_1m_cleaned,
                    't_15m': task.is_15m_generated, 't_macd': task.is_macd_calculated,
                    't_vol': task.is_volume_processed, 't_daily': task.is_daily_processed,
                    't_feat': task.is_feature_generated, 't_rnn': task.is_rnn_predicted,
                    't_board': task.is_board_downloaded, 't_fund': task.is_fund_analyzed,
                    # 趋势
                    'signal': task.signal, 'signal_name': task.signal_name or '',
                    'signal_id': task.signal_id or '',
                    'signal_start': task.signal_start_time.strftime('%m-%d %H:%M') if task.signal_start_time else '',
                    're_trend': task.re_trend or 0,
                    # 周期
                    'cyc_amp_bar': _r(task.cycle_amplitude_per_bar, 4),
                    'cyc_amp_max': _r(task.cycle_amplitude_max, 4),
                    'cyc_amp': _r(task.cycle_amplitude, 4),
                    'cyc_vol1': task.cycle_1m_vol_max1 or 0,
                    'cyc_vol5': task.cycle_1m_vol_max5 or 0,
                    'cyc_len': task.cycle_length_per_bar or 0,
                    # 预测
                    'pred_cyc_len': task.predict_cycle_length or 0,
                    'pred_cyc_chg': _r(task.predict_cycle_change),
                    'pred_cyc_price': _r(task.predict_cycle_price),
                    'pred_bar_chg': _r(task.predict_bar_change),
                    'pred_bar_price': _r(task.predict_bar_price),
                    'pred_bar_vol': task.predict_bar_volume or 0,
                    # 真实
                    'real_cyc_len': task.real_cycle_length or 0,
                    'real_cyc_chg': _r(task.real_cycle_change),
                    'real_bar_chg': _r(task.real_bar_change),
                    'real_bar_vol': task.real_bar_volume or 0,
                    # 评分
                    'sc_rnn': _r(task.score_rnn_model),
                    'sc_boll': _r(task.score_board_boll),
                    'sc_money': _r(task.score_board_money),
                    'sc_hot': _r(task.score_board_hot),
                    'sc_fund': _r(task.score_funds_awkward),
                    'trend_prob': _r(task.trend_probability),
                    'trend_score': _r(task.trend_score),
                    'trade_action': task.trade_action or 0,
                    'has_task': True,
                })
            else:
                row_data.update(_empty_task)
            data.append(row_data)

        # 股票名称
        stock_info = StockInfo.query.filter_by(code=stock_code).first()
        stock_name = stock_info.name if stock_info else '-'

        return jsonify({
            'stock_code': stock_code,
            'stock_name': stock_name,
            'data': data,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': (total + per_page - 1) // per_page,
        }), 200

    except Exception as e:
        logger.error(f"获取股票 {stock_code} 日线数据失败: {e}")
        return jsonify({'error': str(e)}), 500


# 周期 → pandas 重采样规则（周K 以周五为周末；月/季/年取自然期末）
_PERIOD_RULES = {'w': 'W-FRI', 'm': 'ME', 'q': 'QE', 'y': 'YE'}


def _load_daily_df(stock_code):
    import pandas as pd
    rows = db.session.query(
        StockDaily.date, StockDaily.open, StockDaily.high, StockDaily.low,
        StockDaily.close, StockDaily.volume, StockDaily.money,
    ).filter(StockDaily.stock_code == stock_code).order_by(StockDaily.date).all()
    df = pd.DataFrame(rows, columns=['date', 'open', 'high', 'low', 'close', 'volume', 'money'])
    if not df.empty:
        df['date'] = pd.to_datetime(df['date'])
        # 2021-07~2024-03 旧导入数据约 2.1 万行 open=0（291 只），直接画会把K线实体拉到 0。
        # 仅展示层兜底：开盘缺失按昨收（无昨收则按收盘）填，并打 open_missing 标记让前端注明；不改库。
        miss = df['open'] <= 0
        df['open_missing'] = miss
        if miss.any():
            fill = df['close'].shift(1).fillna(df['close'])
            df.loc[miss, 'open'] = fill[miss]
            df['high'] = df[['high', 'open', 'close']].max(axis=1)
            low_ok = df['low'] > 0
            df.loc[low_ok, 'low'] = df.loc[low_ok, ['low', 'open', 'close']].min(axis=1)
    return df


def _resample(df, period):
    """日K → 周/月/季/年K。date 取该周期内最后一个真实交易日（而非日历期末）。"""
    rule = _PERIOD_RULES.get(period)
    if not rule or df.empty:
        return df
    d = df.set_index('date')
    d['last_date'] = d.index
    out = d.resample(rule).agg({'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last',
                                'volume': 'sum', 'money': 'sum', 'last_date': 'max',
                                'open_missing': 'first'})
    out = out.dropna(subset=['close'])
    out['date'] = out['last_date']
    return out.drop(columns=['last_date']).reset_index(drop=True)


@daily_viewer_bp.route('/api/daily_viewer/stock/<stock_code>/chart', methods=['GET'])
def get_stock_chart_data(stock_code):
    """K线数据（不分页）。

    period: d(默认)/w/m/q/y —— 周期 K 由日K现场合成。
    days:   只取最近 N 根；0 或不传 = 全部（本地日K自 2021 起，全量也只 ~1300 根）。
    volume 单位为「股」（见 fix_daily_volume_units.py），money 为元。
    """
    try:
        period = (request.args.get('period') or 'd').lower()
        if period not in ('d', 'w', 'm', 'q', 'y'):
            period = 'd'
        days = request.args.get('days', 0, type=int)

        df = _resample(_load_daily_df(stock_code), period)
        if days and days > 0:
            df = df.tail(days)

        data = [{
            'date': r.date.strftime('%Y-%m-%d'),
            'open': round(float(r.open), 3), 'high': round(float(r.high), 3),
            'low': round(float(r.low), 3), 'close': round(float(r.close), 3),
            'volume': int(r.volume or 0), 'money': float(r.money or 0),
            **({'om': 1} if getattr(r, 'open_missing', False) else {}),
        } for r in df.itertuples(index=False)]

        return jsonify({'data': data, 'period': period, 'days': days}), 200

    except Exception as e:
        logger.error(f"获取K线图数据失败: {e}")
        return jsonify({'error': str(e)}), 500


def _limit_pct(code: str, name: str) -> float:
    """涨跌停幅度：ST 5%；创业板/科创板 20%；北交所 30%；其余 10%。"""
    if name and 'ST' in name.upper():
        return 0.05
    if code.startswith(('300', '301', '688', '689')):
        return 0.20
    if code.startswith(('8', '4', '920')):
        return 0.30
    return 0.10


@daily_viewer_bp.route('/api/daily_viewer/stock/<stock_code>/quote', methods=['GET'])
def get_stock_quote(stock_code):
    """右侧报价栏：价格类全由本地日K算；股本/估值取 data_stock_basic_quote 快照（标注快照日期）。"""
    try:
        import pandas as pd
        df = _load_daily_df(stock_code)
        if df.empty:
            return jsonify({'error': '无日K数据'}), 404

        info = StockInfo.query.filter_by(code=stock_code).first()
        name = info.name if info else '-'
        is_board = stock_code.upper().startswith('BK')

        last = df.iloc[-1]
        prev_close = float(df.iloc[-2].close) if len(df) > 1 else None
        close = float(last.close)

        def pct(a, b):
            return round((a - b) / b * 100, 2) if (a is not None and b) else None

        vol = float(last.volume or 0)
        money = float(last.money or 0)
        prev5 = df.iloc[-6:-1]['volume']
        vol_ratio = round(vol / prev5.mean(), 2) if len(prev5) and prev5.mean() > 0 else None
        y1 = df[df['date'] > last.date - pd.Timedelta(days=365)]

        q = {
            'code': stock_code, 'name': name, 'is_board': is_board,
            'date': last.date.strftime('%Y-%m-%d'),
            'close': close, 'prev_close': prev_close,
            'change': round(close - prev_close, 3) if prev_close else None,
            'change_pct': pct(close, prev_close),
            'open': float(last.open), 'high': float(last.high), 'low': float(last.low),
            'amplitude': round((float(last.high) - float(last.low)) / prev_close * 100, 2) if prev_close else None,
            'avg_price': round(money / vol, 3) if (vol > 0 and money > 0 and not is_board) else None,
            'volume': vol, 'money': money, 'vol_ratio': vol_ratio,
            'high_52w': float(y1['high'].max()), 'low_52w': float(y1['low'].min()),
            'high_all': float(df['high'].max()), 'low_all': float(df['low'].min()),
            'first_date': df.iloc[0].date.strftime('%Y-%m-%d'),
            'bars': len(df),
        }

        if not is_board and prev_close:
            lp = _limit_pct(stock_code, name)
            q['limit_up'] = round(prev_close * (1 + lp) + 1e-9, 2)
            q['limit_down'] = round(prev_close * (1 - lp) + 1e-9, 2)

        # 股本 / 估值快照
        if not is_board:
            from App.models.data.StockBasicQuote import StockBasicQuote
            bq = StockBasicQuote.query.filter_by(stock_code=stock_code).first()
            if bq:
                q['fund'] = {
                    'quote_date': bq.quote_date.strftime('%Y-%m-%d') if bq.quote_date else None,
                    'total_shares': bq.total_shares, 'float_shares': bq.float_shares,
                    # 市值按「最新收盘 × 股本」现算（股本变动慢，比快照里的旧市值更贴近当前）
                    'total_mv': close * bq.total_shares if bq.total_shares else None,
                    'float_mv': close * bq.float_shares if bq.float_shares else None,
                    # 估值是快照当日口径（利润会随财报变，不按现价外推）
                    'pe_ttm': bq.pe_ttm, 'pe_static': bq.pe_static, 'pb': bq.pb,
                }
                if bq.float_shares:
                    q['turnover'] = round(vol / bq.float_shares * 100, 2)

        return jsonify(q), 200

    except Exception as e:
        logger.error(f"获取 {stock_code} 报价栏失败: {e}")
        return jsonify({'error': str(e)}), 500


@daily_viewer_bp.route('/api/daily_viewer/stock/<stock_code>/financials', methods=['GET'])
def get_stock_financials(stock_code):
    """定期报告（发布日 / 指标 / 单季 / 发布后反应 / PDF）+ 关联的 Claude 估值报告。?force=1 强制重抓。"""
    try:
        from App.services.financial_report_service import build, sync
        if stock_code.upper().startswith('BK'):
            return jsonify({'code': stock_code, 'reports': [], 'valuations': [], 'is_board': True}), 200
        if request.args.get('force') == '1':
            sync(stock_code, force=True)
        return jsonify(build(stock_code)), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"获取 {stock_code} 财报失败: {e}")
        return jsonify({'error': str(e)}), 500


@daily_viewer_bp.route('/api/daily_viewer/latest_all', methods=['GET'])
def get_latest_all():
    """获取所有维护股票最新日期的数据（合并 StockDaily + DailyTaskStatus + StockInfo）"""
    try:
        sort_by = request.args.get('sort_by', 'code')
        search = request.args.get('search', '').strip()

        T = DailyTaskStatus

        # 子查询：每只股票的最新日期
        latest_date_sq = db.session.query(
            StockDaily.stock_code,
            db.func.max(StockDaily.date).label('max_date')
        ).group_by(StockDaily.stock_code).subquery()

        # 主查询：用最新日期关联取完整行
        query = db.session.query(
            StockDaily, T, StockInfo.name.label('stock_name')
        ).join(
            latest_date_sq,
            db.and_(
                StockDaily.stock_code == latest_date_sq.c.stock_code,
                StockDaily.date == latest_date_sq.c.max_date
            )
        ).outerjoin(
            T,
            db.and_(
                StockDaily.stock_code == T.stock_code,
                StockDaily.date == T.date
            )
        ).outerjoin(
            StockInfo,
            StockInfo.code == StockDaily.stock_code
        )

        if search:
            query = query.filter(db.or_(
                StockDaily.stock_code.like(f'%{search}%'),
                StockInfo.name.like(f'%{search}%')
            ))

        # 排序
        if sort_by == 'close_desc':
            query = query.order_by(StockDaily.close.desc())
        elif sort_by == 'close_asc':
            query = query.order_by(StockDaily.close.asc())
        elif sort_by == 'volume_desc':
            query = query.order_by(StockDaily.volume.desc())
        elif sort_by == 'score_desc':
            query = query.order_by(db.case((T.score_rnn_model != None, T.score_rnn_model), else_=0).desc())
        elif sort_by == 'date_desc':
            query = query.order_by(StockDaily.date.desc(), StockDaily.stock_code)
        else:  # code
            query = query.order_by(StockDaily.stock_code)

        rows = query.all()

        def _r(val, n=2):
            return round(val, n) if val else 0

        data = []
        for daily, task, stock_name in rows:
            row = {
                'code': daily.stock_code,
                'name': stock_name or '-',
                'date': daily.date.strftime('%Y-%m-%d') if daily.date else '-',
                'open': _r(daily.open), 'close': _r(daily.close),
                'high': _r(daily.high), 'low': _r(daily.low),
                'volume': daily.volume or 0, 'money': daily.money or 0,
                'fund_count': daily.fund_holdings_count or 0,
                'fund_ratio': _r(daily.fund_holdings_ratio),
            }
            if task:
                row.update({
                    'signal': task.signal, 'signal_name': task.signal_name or '',
                    're_trend': task.re_trend or 0,
                    'pred_bar_chg': _r(task.predict_bar_change),
                    'pred_bar_price': _r(task.predict_bar_price),
                    'sc_rnn': _r(task.score_rnn_model),
                    'sc_boll': _r(task.score_board_boll),
                    'sc_money': _r(task.score_board_money),
                    'sc_hot': _r(task.score_board_hot),
                    'sc_fund': _r(task.score_funds_awkward),
                    'trend_prob': _r(task.trend_probability),
                    'trend_score': _r(task.trend_score),
                    'trade_action': task.trade_action or 0,
                    'has_task': True,
                })
            else:
                row.update({
                    'signal': None, 'signal_name': '', 're_trend': 0,
                    'pred_bar_chg': 0, 'pred_bar_price': 0,
                    'sc_rnn': 0, 'sc_boll': 0, 'sc_money': 0, 'sc_hot': 0,
                    'sc_fund': 0, 'trend_prob': 0, 'trend_score': 0,
                    'trade_action': 0, 'has_task': False,
                })
            data.append(row)

        return jsonify({
            'total': len(data),
            'data': data,
        }), 200

    except Exception as e:
        logger.error(f"获取全部股票最新数据失败: {e}")
        return jsonify({'error': str(e)}), 500


@daily_viewer_bp.route('/api/daily_viewer/download_daily', methods=['POST'])
def download_daily_data():
    """
    下载并补充日线数据到数据库

    请求参数:
        stock_code: 股票代码
        days: 下载天数（默认 365）
    """
    try:
        data = request.get_json() or {}
        stock_code = data.get('stock_code', '').strip()
        days = data.get('days', 365)

        if not stock_code:
            return jsonify({'error': '请提供股票代码'}), 400

        # 查询当前已有数据范围
        existing = db.session.query(
            db.func.count(StockDaily.date),
            db.func.min(StockDaily.date),
            db.func.max(StockDaily.date),
        ).filter(StockDaily.stock_code == stock_code).first()
        old_count = existing[0] or 0
        old_min = existing[1]
        old_max = existing[2]

        # 使用 AKShare 下载日线数据
        from App.codes.downloads.DlAkshare import AkshareDownloader
        downloader = AkshareDownloader()

        if not downloader.akshare_available:
            return jsonify({'error': 'AKShare 未安装，请运行: pip install akshare'}), 500

        df, end_date = downloader.get_daily_data(stock_code, days=days)

        if df.empty:
            return jsonify({'error': f'未获取到 {stock_code} 的日线数据，请检查代码是否正确'}), 404

        # 保存到数据库
        success = save_daily_stock_data_to_sql(stock_code, df)
        if not success:
            return jsonify({'error': '保存数据到数据库失败'}), 500
        _invalidate_summary()

        # 查询保存后的数据范围
        updated = db.session.query(
            db.func.count(StockDaily.date),
            db.func.min(StockDaily.date),
            db.func.max(StockDaily.date),
        ).filter(StockDaily.stock_code == stock_code).first()
        new_count = updated[0] or 0
        new_min = updated[1]
        new_max = updated[2]

        return jsonify({
            'message': f'下载完成',
            'stock_code': stock_code,
            'downloaded': len(df),
            'old_count': old_count,
            'new_count': new_count,
            'added': new_count - old_count,
            'date_range': {
                'start': new_min.strftime('%Y-%m-%d') if new_min else '-',
                'end': new_max.strftime('%Y-%m-%d') if new_max else '-',
            },
            'old_range': {
                'start': old_min.strftime('%Y-%m-%d') if old_min else '-',
                'end': old_max.strftime('%Y-%m-%d') if old_max else '-',
            },
        }), 200

    except Exception as e:
        logger.error(f"下载日线数据失败: {e}")
        return jsonify({'error': str(e)}), 500
