# -*- coding: utf-8 -*-
"""长期研究观察池页。数据由 scripts/Others/import_watch_pool.py 从 Excel 导入，也可在页面增删。"""
import logging

from flask import Blueprint, current_app, jsonify, render_template, request, send_file

watch_pool_bp = Blueprint('watch_pool', __name__)


@watch_pool_bp.route('/watch_pool')
def page():
    return render_template('data/watch_pool.html')


@watch_pool_bp.route('/api/watch_pool')
def api_watch_pool():
    try:
        from App.services.watch_pool_service import load_page
        return jsonify({'success': True, **load_page()})
    except Exception as e:
        logging.exception('[watch_pool] 读取失败')
        return jsonify({'success': False, 'message': str(e)}), 200


def _run(what, fn):
    """执行写操作：ValueError 是给用户看的提示，其余记日志。"""
    try:
        return jsonify({'success': True, 'row': fn()})
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 200
    except Exception as e:
        logging.exception(f'[watch_pool] {what}失败')
        return jsonify({'success': False, 'message': str(e)}), 200


@watch_pool_bp.route('/api/watch_pool', methods=['POST'])
def api_watch_pool_add():
    from App.services.watch_pool_service import add_manual
    return _run('添加', lambda: add_manual(request.get_json(silent=True) or {}))


@watch_pool_bp.route('/api/watch_pool/refresh_price', methods=['POST'])
def api_watch_pool_refresh_price():
    from App.services.watch_pool_price import refresh_prices
    return _run('更新现价', refresh_prices)


@watch_pool_bp.route('/api/watch_pool/kline')
def api_watch_pool_kline_check():
    from App.services.watch_pool_kline import check
    return _run('检测K线', check)


@watch_pool_bp.route('/api/watch_pool/kline/status')
def api_watch_pool_kline_status():
    from App.services.watch_pool_kline import get_status
    return _run('读取K线更新进度', get_status)


@watch_pool_bp.route('/api/watch_pool/kline/update', methods=['POST'])
def api_watch_pool_kline_update():
    from App.services.watch_pool_kline import start
    app = current_app._get_current_object()
    return _run('更新K线', lambda: start(app))


@watch_pool_bp.route('/api/watch_pool/kline/stop', methods=['POST'])
def api_watch_pool_kline_stop():
    from App.services.watch_pool_kline import stop
    return _run('停止K线更新', stop)


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/kline')
def api_watch_pool_kline_bars(row_id):
    from App.services.watch_pool_kline import bars
    return _run('读取K线', lambda: bars(row_id))


@watch_pool_bp.route('/api/watch_pool/export')
def api_watch_pool_export():
    import io
    from datetime import datetime
    from App.services.watch_pool_excel import build
    try:
        data = build()
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 200
    return send_file(io.BytesIO(data), as_attachment=True, download_name=f'观察池_{datetime.now():%Y%m%d_%H%M}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@watch_pool_bp.route('/api/watch_pool/import', methods=['POST'])
def api_watch_pool_import():
    from App.services.watch_pool_excel import upload
    return _run('导入', lambda: upload(request.files.get('file'), request.form.get('confirm') == '1'))


@watch_pool_bp.route('/api/watch_pool/check_reports', methods=['POST'])
def api_watch_pool_check_reports():
    from App.services.watch_pool_review import check_reports
    return _run('检查财报', check_reports)


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/valuation')
def api_watch_pool_valuation(row_id):
    from App.services.watch_pool_review import history
    return _run('读取估值历史', lambda: history(row_id))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/valuation', methods=['POST'])
def api_watch_pool_valuation_confirm(row_id):
    from App.services.watch_pool_review import confirm
    return _run('复核', lambda: confirm(row_id))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/valuation/<int:history_id>', methods=['DELETE'])
def api_watch_pool_valuation_undo(row_id, history_id):
    from App.services.watch_pool_review import undo_confirm
    return _run('撤销复核', lambda: undo_confirm(row_id, history_id))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>', methods=['PATCH'])
def api_watch_pool_edit(row_id):
    from App.services.watch_pool_service import update_row
    return _run('修改', lambda: update_row(row_id, request.get_json(silent=True) or {}))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>', methods=['DELETE'])
def api_watch_pool_delete(row_id):
    from App.services.watch_pool_service import set_deleted
    return _run('删除', lambda: set_deleted(row_id, True))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/restore', methods=['POST'])
def api_watch_pool_restore(row_id):
    from App.services.watch_pool_service import set_deleted
    return _run('恢复', lambda: set_deleted(row_id, False))
