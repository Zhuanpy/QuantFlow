# -*- coding: utf-8 -*-
"""美股「大佬持仓」页：Dataroma(13F) 季度增减持对比。逻辑见 services/superinvestor_service.py。"""
import logging
import re

from flask import Blueprint, jsonify, render_template, request, current_app

superinvestor_bp = Blueprint('superinvestor', __name__)


def _sym(s):
    s = (s or '').strip().upper().replace('US.', '')
    if not re.fullmatch(r'[A-Z][A-Z.]{0,9}', s):
        raise ValueError(f'股票代码不合法：{s or "(空)"}')
    return s


@superinvestor_bp.route('/us/superinvestors')
@superinvestor_bp.route('/us/superinvestors/<symbol>')
def page(symbol=None):
    from App.services.superinvestor_service import ensure_started
    try:
        ensure_started(current_app._get_current_object())
    except Exception as e:
        logging.warning(f'[superinv] 兜底自启失败: {e}')
    try:
        symbol = _sym(symbol) if symbol else None
    except ValueError:
        symbol = None
    return render_template('data/superinvestors.html', symbol=symbol)


def _code(s):
    s = (s or '').strip()
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,16}', s):
        raise ValueError(f'大佬代码不合法：{s or "(空)"}')
    return s


@superinvestor_bp.route('/us/superinvestors/m/<code>')
def manager_page(code):
    try:
        code = _code(code)
    except ValueError:
        return render_template('data/superinvestors.html', symbol=None)
    return render_template('data/superinvestor_manager.html', code=code)


@superinvestor_bp.route('/api/superinvestors/managers')
def api_managers():
    try:
        from App.services.superinvestor_mgr_service import managers_list
        return jsonify({'success': True, 'data': managers_list()})
    except Exception as e:
        logging.exception('[superinv] 大佬列表失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/managers/_sync', methods=['POST'])
def api_managers_sync():
    from App.services.superinvestor_mgr_service import start_job
    full = bool((request.get_json(silent=True) or {}).get('full'))
    ok, msg = start_job(current_app._get_current_object(), full=full)
    return jsonify({'success': ok, 'message': msg})


@superinvestor_bp.route('/api/superinvestors/managers/_seen', methods=['POST'])
def api_managers_seen():
    """更新提醒标为已读：body {codes: [...]}，不传 = 全部。"""
    try:
        from App.services.superinvestor_mgr_service import mark_seen
        codes = (request.get_json(silent=True) or {}).get('codes') or None
        if codes:
            codes = [_code(c) for c in codes]
        return jsonify({'success': True, 'marked': mark_seen(codes)})
    except Exception as e:
        from App.exts import db
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/managers/<code>')
def api_manager(code):
    try:
        from App.services.superinvestor_mgr_service import manager_detail
        return jsonify({'success': True, 'data': manager_detail(_code(code))})
    except Exception as e:
        logging.exception('[superinv] 大佬详情失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/managers/<code>/key', methods=['POST'])
def api_manager_key(code):
    try:
        from App.services.superinvestor_mgr_service import toggle_key
        return jsonify({'success': True, 'is_key': toggle_key(_code(code))})
    except Exception as e:
        from App.exts import db
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/consensus')
def api_consensus():
    try:
        from App.services.superinvestor_mgr_service import consensus
        q = request.args.get('quarter') or None
        if q and not re.fullmatch(r'\d{4}Q[1-4]', q):
            raise ValueError('季度格式应为 2026Q3')
        return jsonify({'success': True, 'data': consensus(q)})
    except Exception as e:
        logging.exception('[superinv] 共识股失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/overview')
def api_overview():
    try:
        from App.services.superinvestor_service import overview
        return jsonify({'success': True, 'items': overview()})
    except Exception as e:
        logging.exception('[superinv] overview 失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/<symbol>')
def api_detail(symbol):
    try:
        from App.services.superinvestor_service import analyze
        return jsonify({'success': True, 'data': analyze(_sym(symbol))})
    except Exception as e:
        logging.exception('[superinv] 分析失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/<symbol>/sync', methods=['POST'])
def api_sync(symbol):
    """立即抓一只（也是「添加跟踪」的入口：入库后即进入后台调度名单）。"""
    try:
        from App.services.superinvestor_service import sync_symbol
        return jsonify({'success': True, 'result': sync_symbol(_sym(symbol), push=False)})
    except Exception as e:
        from App.exts import db
        db.session.rollback()
        logging.exception('[superinv] 手动同步失败')
        return jsonify({'success': False, 'message': str(e)})


@superinvestor_bp.route('/api/superinvestors/watch/status')
def api_status():
    from App.services.superinvestor_service import get_status
    return jsonify({'success': True, 'data': get_status()})
