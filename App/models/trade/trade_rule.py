# -*- coding: utf-8 -*-
"""交易规则：规则/感悟、买前检查单、参数。见 services/trade_rules_service.py。"""
from datetime import datetime

from App.exts import db

BIND = 'quanttradingsystem'


class TradeRule(db.Model):
    """一条规则或感悟。check_key 非空 = 系统能自动检查；空 = 买前要自己勾选确认（感悟只展示）。"""
    __tablename__ = 'trade_rules'
    __bind_key__ = BIND

    CATEGORIES = ('buy', 'sell', 'insight')

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    category = db.Column(db.String(20), nullable=False, comment='buy/sell/insight')
    title = db.Column(db.String(200), nullable=False, comment='一句话规则')
    detail = db.Column(db.Text, comment='说明：为什么、怎么执行')
    check_key = db.Column(db.String(40), comment='自动检查项；空=手写')
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    sort = db.Column(db.Integer, nullable=False, default=100)
    source = db.Column(db.String(200), comment='来源，如哪笔交易的感悟')
    created_at = db.Column(db.DateTime, default=datetime.now)
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    def to_dict(self):
        return {'id': self.id, 'category': self.category, 'title': self.title, 'detail': self.detail or '',
                'check_key': self.check_key, 'enabled': bool(self.enabled), 'source': self.source or '',
                'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M') if self.updated_at else ''}


class TradeRuleCheck(db.Model):
    """买前检查单。只有全部通过才能存，存下即锁定止损价/目标价/股数，之后不改。"""
    __tablename__ = 'trade_rule_checks'
    __bind_key__ = BIND

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    stock_code = db.Column(db.String(10), nullable=False, index=True)
    stock_name = db.Column(db.String(50))
    price = db.Column(db.Float, nullable=False, comment='检查时现价')
    stop_price = db.Column(db.Float, nullable=False, comment='锁定止损价')
    target_price = db.Column(db.Float, nullable=False, comment='锁定目标价')
    quantity = db.Column(db.Integer, nullable=False, comment='计划股数')
    max_quantity = db.Column(db.Integer, comment='当时允许的最多股数')
    forecast_id = db.Column(db.BigInteger, comment='依据的看涨预估')
    results = db.Column(db.Text, comment='逐条检查结果 JSON')
    created_at = db.Column(db.DateTime, default=datetime.now, index=True, comment='本地时间')

    def to_dict(self):
        return {'id': self.id, 'stock_code': self.stock_code, 'stock_name': self.stock_name, 'price': self.price,
                'stop_price': self.stop_price, 'target_price': self.target_price, 'quantity': self.quantity,
                'max_quantity': self.max_quantity, 'forecast_id': self.forecast_id,
                'created_at': self.created_at.strftime('%Y-%m-%d %H:%M')}


class TradeRuleSetting(db.Model):
    """参数，只有 id=1 一行。"""
    __tablename__ = 'trade_rule_settings'
    __bind_key__ = BIND

    id = db.Column(db.Integer, primary_key=True)
    capital = db.Column(db.Float, comment='账户总资金')
    risk_pct = db.Column(db.Float, nullable=False, default=1.0, comment='单笔最多亏总资金的 %')
    min_rr = db.Column(db.Float, nullable=False, default=2.0, comment='目标空间 / 止损距离 下限')
    max_ext_pct = db.Column(db.Float, nullable=False, default=2.0, comment='现价最多高出 MA12 的 %')
    min_risk_dist_pct = db.Column(db.Float, nullable=False, default=5.0,
                                  comment='算股数时止损距离至少按现价的这个 % 算（防隔夜跳空/T+1）')
    start_date = db.Column(db.Date, nullable=False, comment='规则生效日，此后的买入必须先有检查单')


def ensure_tables():
    """惰性建表（项目不做全局 create_all）。"""
    eng = db.engines[BIND]
    insp = db.inspect(eng)
    for m in (TradeRule, TradeRuleCheck, TradeRuleSetting):
        if not insp.has_table(m.__tablename__):
            m.__table__.create(bind=eng, checkfirst=True)
