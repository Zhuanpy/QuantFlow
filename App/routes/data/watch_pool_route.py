# -*- coding: utf-8 -*-
"""长期研究观察池页（只读）。数据由 scripts/Others/import_watch_pool.py 从 Excel 导入。"""
import logging

from flask import Blueprint, jsonify, render_template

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
