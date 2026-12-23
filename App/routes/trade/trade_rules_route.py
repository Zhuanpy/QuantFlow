# -*- coding: utf-8 -*-
"""交易规则页：我的规则 / 买前检查 / 执行记录。"""
import logging
from functools import wraps

from flask import Blueprint, jsonify, render_template, request

from App.exts import db
from App.services import trade_rules_service as svc

logger = logging.getLogger(__name__)
trade_rules_bp = Blueprint('trade_rules', __name__)


def _api(fn):
    @wraps(fn)
    def w(*a, **k):
        try:
            svc.setup()
            return jsonify({'success': True, 'data': fn(*a, **k)})
        except ValueError as e:
            db.session.rollback()
            return jsonify({'success': False, 'message': str(e)}), 400
        except Exception as e:
            db.session.rollback()
            logger.exception('交易规则接口失败')
            return jsonify({'success': False, 'message': str(e)}), 500
    return w


def _body() -> dict:
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def _code(raw) -> str:
    from App.routes.data.stock_detail_route import _resolve_stock_code
    code = _resolve_stock_code(str(raw or '').strip())
    if not code:
        raise ValueError('没找到这只股票')
    return code


@trade_rules_bp.route('/trade/rules')
def rules_page():
    return render_template('trade/trade_rules.html')


@trade_rules_bp.route('/api/trade/rules', methods=['GET'])
@_api
def api_rules():
    return {'rules': svc.list_rules(), 'settings': svc.settings_dict(), 'tickets': svc.list_tickets()}


@trade_rules_bp.route('/api/trade/rules', methods=['POST'])
@_api
def api_rule_add():
    return svc.save_rule(_body())


@trade_rules_bp.route('/api/trade/rules/<int:rule_id>', methods=['PATCH'])
@_api
def api_rule_edit(rule_id):
    return svc.save_rule(_body(), rule_id)


@trade_rules_bp.route('/api/trade/rules/<int:rule_id>', methods=['DELETE'])
@_api
def api_rule_delete(rule_id):
    svc.delete_rule(rule_id)


@trade_rules_bp.route('/api/trade/rules/settings', methods=['PATCH'])
@_api
def api_settings():
    return svc.save_settings(_body())


@trade_rules_bp.route('/api/trade/rules/check', methods=['POST'])
@_api
def api_check():
    b = _body()
    return svc.buy_check(_code(b.get('code')), b.get('stop'), b.get('quantity'), b.get('confirmed') or ())


@trade_rules_bp.route('/api/trade/rules/lock', methods=['POST'])
@_api
def api_lock():
    b = _body()
    return svc.lock_ticket(_code(b.get('code')), b.get('stop'), b.get('quantity'), b.get('confirmed') or ())


@trade_rules_bp.route('/api/trade/rules/audit', methods=['GET'])
@_api
def api_audit():
    return svc.audit('since' if request.args.get('scope') == 'since' else 'all')
