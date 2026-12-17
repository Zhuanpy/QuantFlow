# -*- coding: utf-8 -*-
"""美股 1m 历史数据下载页（数据源：富途 OpenAPI）。

与 A 股下载/修复页分开是刻意的：数据源、交易日历、作息、额度模型全都不同，
挤进同一个页面做条件分支会很快失控。这里也不用 data_download_records 账本，
本地 parquet 就是唯一真相源，状态每次现扫现算。
"""
import logging

from flask import Blueprint, jsonify, render_template, request, current_app

us_data_bp = Blueprint('us_data', __name__)


@us_data_bp.route('/us_data_page')
def us_data_page():
    return render_template('data/us_data.html')


# ================================================================ 美股维护清单（EBK 导入 / 管理）

@us_data_bp.route('/us/stocks')
def us_stocks_page():
    return render_template('data/us_stocks.html')


def _ebk_items_from_request():
    """上传文件(file) 或 粘贴文本(text) → parse_ebk 结果 + 文件名。"""
    from App.services.us_stock_service import parse_ebk
    f = request.files.get('file')
    if f:
        return parse_ebk(f.read()), f.filename
    data = request.get_json(silent=True) or {}
    return parse_ebk(data.get('text') or request.form.get('text') or ''), data.get('filename')


@us_data_bp.route('/api/us/stocks', methods=['GET'])
def api_us_stocks():
    try:
        from App.services.us_stock_service import list_stocks
        return jsonify({'success': True, 'stocks': list_stocks(with_local=request.args.get('local') != '0')})
    except Exception as e:
        logging.exception('[us_stock] 列表失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/import/preview', methods=['POST'])
def api_us_stocks_preview():
    try:
        from App.services.us_stock_service import preview
        parsed, fname = _ebk_items_from_request()
        if not parsed['items']:
            return jsonify({'success': False, 'message': '文件里没有可识别的美股代码',
                            'ignored': parsed['ignored']}), 200
        return jsonify({'success': True, 'filename': fname, 'items': parsed['items'],
                        'ignored': parsed['ignored'], 'diff': preview(parsed['items'])})
    except Exception as e:
        logging.exception('[us_stock] 预览失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/import/apply', methods=['POST'])
def api_us_stocks_apply():
    """body{items:[...preview 返回的 items], mode: merge|sync, filename}"""
    try:
        from App.services.us_stock_service import apply_import
        data = request.get_json(silent=True) or {}
        items = data.get('items') or []
        mode = 'sync' if data.get('mode') == 'sync' else 'merge'
        if not items:
            return jsonify({'success': False, 'message': '没有要导入的代码'}), 200
        return jsonify({'success': True, 'result': apply_import(items, mode, data.get('filename'))})
    except Exception as e:
        logging.exception('[us_stock] 导入失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/add', methods=['POST'])
def api_us_stocks_add():
    try:
        from App.services.us_stock_service import add_manual
        sym = (request.get_json(silent=True) or {}).get('symbol') or ''
        return jsonify({'success': True, 'stock': add_manual(sym)})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/<int:stock_id>', methods=['PATCH', 'DELETE'])
def api_us_stock_one(stock_id):
    try:
        from App.services import us_stock_service as svc
        if request.method == 'DELETE':
            return jsonify({'success': True, 'stock': svc.delete(stock_id)})
        return jsonify({'success': True, 'stock': svc.update(stock_id, request.get_json(silent=True) or {})})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/fill_names', methods=['POST'])
def api_us_stocks_fill_names():
    try:
        from App.services.us_stock_service import fill_names
        data = request.get_json(silent=True) or {}
        return jsonify({'success': True, 'result': fill_names(data.get('symbols') or None,
                                                               overwrite=bool(data.get('overwrite')))})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/stocks/active_codes', methods=['GET'])
def api_us_stocks_active_codes():
    """1m 下载页「从清单载入」用：启用中的富途代码。"""
    try:
        from App.services.us_stock_service import active_futu_codes
        return jsonify({'success': True, 'codes': active_futu_codes(request.args.get('index') != '0')})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 200


# ================================================================ 美股数据维护（状态总表 / 更新 / 修复 / 重建 15m）

@us_data_bp.route('/api/us/maint/status', methods=['GET'])
def api_us_maint_status():
    try:
        from App.services.us_maint_service import maint_status
        return jsonify({'success': True, 'data': maint_status()})
    except Exception as e:
        logging.exception('[us_maint] 状态失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/maint/plan', methods=['POST'])
def api_us_maint_plan():
    """body{mode: update|repair|rebuild15m, symbols?:[...]} → 预览目标与额度消耗"""
    try:
        from App.services.us_maint_service import plan_job
        data = request.get_json(silent=True) or {}
        return jsonify({'success': True, 'data': plan_job(data.get('mode') or 'update', data.get('symbols') or None)})
    except Exception as e:
        logging.exception('[us_maint] 预览失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us/maint/run', methods=['POST'])
def api_us_maint_run():
    """body{mode, symbols?} → 启动后台任务；进度走 /api/us_data/status，停止走 /api/us_data/stop"""
    try:
        from App.services.us_maint_service import start_job
        data = request.get_json(silent=True) or {}
        ok, msg, targets = start_job(current_app._get_current_object(),
                                     data.get('mode') or 'update', data.get('symbols') or None)
        return jsonify({'success': ok, 'message': msg, 'targets': targets}), 200
    except Exception as e:
        logging.exception('[us_maint] 启动失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us_data/quota', methods=['GET'])
def api_quota():
    """历史K线额度。页面常驻显示——这是与 A 股页面最本质的区别：
    pytdx 点错重来就行，富途每碰一只新票就永久消耗 1/300。"""
    try:
        from App.services.us_data_futu import get_quota
        return jsonify({'success': True, 'quota': get_quota()})
    except Exception as e:
        logging.error(f'[us] 查询额度失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us_data/check', methods=['POST'])
def api_check():
    """体检：本地有没有数据、缺哪些交易日、哪些日子根数不足、是否已在额度内。
    body{codes:[...]}"""
    try:
        from App.services.us_data_futu import check_local
        data = request.get_json(silent=True) or {}
        codes = data.get('codes') or []
        if not codes:
            return jsonify({'success': False, 'message': '请先输入股票代码'}), 200
        return jsonify({'success': True, 'items': check_local(codes)})
    except Exception as e:
        logging.error(f'[us] 体检失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 200


@us_data_bp.route('/api/us_data/download', methods=['POST'])
def api_download():
    """启动后台下载。body{codes:[...], years?}
    默认顶格回溯 8 年——额度按「只」计，与区间长短无关，分批拉只会白白多花额度。"""
    try:
        from App.services.us_data_futu import start_download, MAX_YEARS
        data = request.get_json(silent=True) or {}
        codes = data.get('codes') or []
        years = int(data.get('years') or MAX_YEARS)
        years = max(1, min(MAX_YEARS, years))
        app = current_app._get_current_object()
        ok, msg = start_download(app, codes, years)
        return jsonify({'success': ok, 'message': msg}), (200 if ok else 409)
    except Exception as e:
        logging.error(f'[us] 启动下载失败: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@us_data_bp.route('/api/us_data/status', methods=['GET'])
def api_status():
    from App.services.us_data_futu import get_status
    return jsonify({'success': True, 'data': get_status()})


@us_data_bp.route('/api/us_data/stop', methods=['POST'])
def api_stop():
    """停止：当前这只处理完即停（翻页循环里检查停止标志）。"""
    from App.services.us_data_futu import stop_download
    stop_download()
    return jsonify({'success': True, 'message': '已请求停止，当前标的处理完即停'})


# ================================================================ 美股档案页（长期跟踪）
# 方案 A：SEC 披露监控（us_sec_watch 后台线程）；方案 B：日K + 事件时间线 + 季度 KPI。

def _sym(symbol):
    return (symbol or 'SPCX').strip().upper().replace('US.', '')


def _ok(**kw):
    return jsonify({'success': True, **kw})


def _err(e, code=200):
    return jsonify({'success': False, 'message': str(e)}), code


@us_data_bp.route('/us/profile')
@us_data_bp.route('/us/profile/<symbol>')
def us_profile_page(symbol='SPCX'):
    from App.services.us_sec_watch import ensure_started
    from App.models.data.UsWatch import EVENT_CATEGORIES
    try:
        ensure_started(current_app._get_current_object())
    except Exception as e:
        logging.warning(f'[sec] 兜底自启失败: {e}')
    return render_template('data/us_profile.html', symbol=_sym(symbol), categories=EVENT_CATEGORIES)


@us_data_bp.route('/api/us/<symbol>/daily', methods=['GET'])
def api_us_daily(symbol):
    try:
        from App.services.us_profile_service import daily_payload
        return _ok(**daily_payload(_sym(symbol)))
    except Exception as e:
        logging.exception('[us_profile] 日K失败')
        return _err(e)


@us_data_bp.route('/api/us/<symbol>/events', methods=['GET'])
def api_us_events(symbol):
    try:
        from App.services.us_profile_service import list_events
        return _ok(items=list_events(_sym(symbol)))
    except Exception as e:
        logging.exception('[us_profile] 事件列表失败')
        return _err(e)


@us_data_bp.route('/api/us/<symbol>/events', methods=['POST'])
def api_us_event_save(symbol):
    try:
        from App.services.us_profile_service import save_event
        return _ok(item=save_event(_sym(symbol), request.get_json(silent=True) or {}))
    except Exception as e:
        return _err(e)


@us_data_bp.route('/api/us/events/<int:eid>', methods=['DELETE'])
def api_us_event_delete(eid):
    try:
        from App.services.us_profile_service import delete_event
        delete_event(eid)
        return _ok()
    except Exception as e:
        return _err(e)


@us_data_bp.route('/api/us/<symbol>/kpis', methods=['GET'])
def api_us_kpis(symbol):
    try:
        from App.services.us_profile_service import list_kpis
        return _ok(**list_kpis(_sym(symbol)))
    except Exception as e:
        logging.exception('[us_profile] KPI 列表失败')
        return _err(e)


@us_data_bp.route('/api/us/<symbol>/kpis', methods=['POST'])
def api_us_kpi_save(symbol):
    try:
        from App.services.us_profile_service import save_kpi
        return _ok(item=save_kpi(_sym(symbol), request.get_json(silent=True) or {}))
    except Exception as e:
        return _err(e)


@us_data_bp.route('/api/us/kpis/<int:kid>', methods=['DELETE'])
def api_us_kpi_delete(kid):
    try:
        from App.services.us_profile_service import delete_kpi
        delete_kpi(kid)
        return _ok()
    except Exception as e:
        return _err(e)


@us_data_bp.route('/api/us/<symbol>/filings', methods=['GET'])
def api_us_filings(symbol):
    try:
        from App.services.us_profile_service import list_filings
        return _ok(items=list_filings(_sym(symbol)))
    except Exception as e:
        logging.exception('[us_profile] 披露列表失败')
        return _err(e)


@us_data_bp.route('/api/us/sec_watch/status', methods=['GET'])
def api_sec_watch_status():
    from App.services.us_sec_watch import get_status
    from App.services.notifier import channels_configured
    return _ok(data=get_status(), channels=channels_configured())


@us_data_bp.route('/api/us/sec_watch/run_once', methods=['POST'])
def api_sec_watch_run_once():
    """立即同步一次（同步执行，几秒）。"""
    try:
        from App.services.us_sec_watch import sync_all
        return _ok(result=sync_all(current_app._get_current_object()))
    except Exception as e:
        logging.exception('[sec] 手动同步失败')
        return _err(e)


@us_data_bp.route('/api/us/sec_watch/<action>', methods=['POST'])
def api_sec_watch_toggle(action):
    from App.services.us_sec_watch import start_watch, stop_watch
    if action == 'start':
        ok, msg = start_watch(current_app._get_current_object())
    elif action == 'stop':
        ok, msg = stop_watch()
    else:
        return _err('未知操作', 404)
    return jsonify({'success': ok, 'message': msg})
