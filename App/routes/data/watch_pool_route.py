# -*- coding: utf-8 -*-
"""长期研究观察池页。数据由 scripts/Others/import_watch_pool.py 从 Excel 导入，也可在页面增删。"""
import logging

from flask import Blueprint, jsonify, render_template, request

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


@watch_pool_bp.route('/api/watch_pool/<int:row_id>', methods=['DELETE'])
def api_watch_pool_delete(row_id):
    from App.services.watch_pool_service import set_deleted
    return _run('删除', lambda: set_deleted(row_id, True))


@watch_pool_bp.route('/api/watch_pool/<int:row_id>/restore', methods=['POST'])
def api_watch_pool_restore(row_id):
    from App.services.watch_pool_service import set_deleted
    return _run('恢复', lambda: set_deleted(row_id, False))
