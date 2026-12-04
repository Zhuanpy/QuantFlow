# -*- coding: utf-8 -*-
"""美股「大佬持仓」跟踪（数据源 Dataroma，底层是 SEC 13F）—— 三张表。

  us_si_stock      每只股票每季度一行：持有大佬数、季末价（Hold Price）
  us_si_holding    当季持仓快照：谁持有、占其组合%、股数、市值（只有最新季度能抓到）
  us_si_activity   历次增减持流水：Dataroma 的 activity 页一次给出全部历史季度

13F 只按季度披露（季末后 45 天截止），所以表以「季度」为粒度；
同一季度重复抓取是 upsert，不会重复行（申报季里会陆续有人补交）。
"""
from datetime import datetime

from App.exts import db

ACTION_SIGN = {'Buy': 1, 'Add': 1, 'Reduce': -1, 'Sell': -1}
ACTION_LABEL = {'Buy': '新建仓', 'Add': '增持', 'Reduce': '减持', 'Sell': '清仓'}


class _LazyTable:
    _ensured = False

    @classmethod
    def ensure_table(cls):
        """惰性建表（项目不做全局 create_all）；表已存在时补齐模型里新增的列（只加可空列）。"""
        if cls.__dict__.get('_ensured'):
            return
        eng = db.engines['quanttradingsystem']
        insp = db.inspect(eng)
        if not insp.has_table(cls.__tablename__):
            cls.__table__.create(bind=eng)
        else:
            have = {c['name'] for c in insp.get_columns(cls.__tablename__)}
            with eng.begin() as conn:
                for col in cls.__table__.columns:
                    if col.name not in have:
                        conn.execute(db.text(f'ALTER TABLE {cls.__tablename__} ADD COLUMN {col.name} '
                                             f'{col.type.compile(dialect=eng.dialect)} NULL'))
        cls._ensured = True


class UsSiStock(_LazyTable, db.Model):
    __tablename__ = 'us_si_stock'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (db.UniqueConstraint('symbol', 'quarter', name='uq_us_si_stock'),)

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    symbol = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False, comment='如 2026Q3')
    name = db.Column(db.String(100))
    holder_count = db.Column(db.Integer, comment='Dataroma 跟踪的大佬中持有人数')
    hold_price = db.Column(db.Float, comment='季末收盘价（Dataroma Hold Price）')
    fetched_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


class UsSiHolding(_LazyTable, db.Model):
    __tablename__ = 'us_si_holding'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (db.UniqueConstraint('symbol', 'quarter', 'manager', name='uq_us_si_holding'),)

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    symbol = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    manager = db.Column(db.String(120), nullable=False)
    pct_portfolio = db.Column(db.Float, comment='占其组合 %')
    recent = db.Column(db.String(40), comment='最近动作原文，如 Add 9.29%')
    shares = db.Column(db.BigInteger)
    value = db.Column(db.BigInteger, comment='美元')

    def to_dict(self):
        return {'manager': self.manager, 'pct_portfolio': self.pct_portfolio,
                'recent': self.recent, 'shares': self.shares, 'value': self.value}


class UsSiActivity(_LazyTable, db.Model):
    __tablename__ = 'us_si_activity'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.UniqueConstraint('symbol', 'quarter', 'manager', name='uq_us_si_activity'),
        db.Index('ix_us_si_activity_sym_q', 'symbol', 'quarter'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    symbol = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    manager = db.Column(db.String(120), nullable=False)
    action = db.Column(db.String(10), nullable=False, comment='Buy/Add/Reduce/Sell')
    change_pct = db.Column(db.Float, comment='持股数变化 %（Buy 为空）')
    share_change = db.Column(db.BigInteger, comment='股数变化（绝对值）')
    port_change = db.Column(db.Float, comment='该笔交易占其组合的百分点（绝对值）')

    @property
    def sign(self):
        return ACTION_SIGN.get(self.action, 0)

    def to_dict(self):
        return {'manager': self.manager, 'action': self.action,
                'label': ACTION_LABEL.get(self.action, self.action),
                'change_pct': self.change_pct, 'sign': self.sign,
                'share_change': self.sign * (self.share_change or 0),
                'port_change': self.sign * (self.port_change or 0)}


# ====================================================================== 以「大佬」为主体的全量数据
# 来源：home.php（名单 + 更新日期）→ holdings.php（当季完整持仓）→ m_activity.php（历年增减持）。
# 个股视角（谁持有、几人增减持）由这几张表在本地聚合，不再逐只抓 stock.php。

class UsSiManager(_LazyTable, db.Model):
    __tablename__ = 'us_si_manager'
    __bind_key__ = 'quanttradingsystem'

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    code = db.Column(db.String(16), nullable=False, unique=True, comment='Dataroma 代码，如 BRK')
    name = db.Column(db.String(160), nullable=False)
    period = db.Column(db.String(8), comment='已入库的最新持仓季度')
    portfolio_date = db.Column(db.Date)
    n_stocks = db.Column(db.Integer)
    portfolio_value = db.Column(db.BigInteger, comment='美元')
    dr_updated = db.Column(db.Date, comment='Dataroma 首页的 Updated 日期（变化即需重抓）')
    is_key = db.Column(db.Boolean, default=False, nullable=False, comment='重点大佬：新季度披露时推送')
    history_synced = db.Column(db.Boolean, default=False, nullable=False, comment='历史增减持是否已回补')
    active = db.Column(db.Boolean, default=True, nullable=False, comment='是否仍在 Dataroma 名单上')
    fetched_at = db.Column(db.DateTime)
    updated_at = db.Column(db.DateTime, comment='最近一次检测到更新（新季度 / 数据修订）的时间；首次入库不算')
    update_note = db.Column(db.String(60), comment='如「新季度 2026Q4」「数据修订 2026Q3」')
    seen_at = db.Column(db.DateTime, comment='用户最近一次在页面上看过该大佬更新的时间')


class UsSiMgrQuarter(_LazyTable, db.Model):
    """每位大佬每季度的组合概况（从首次同步起逐季累积）。"""
    __tablename__ = 'us_si_mgr_quarter'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (db.UniqueConstraint('code', 'quarter', name='uq_us_si_mgr_quarter'),)

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    code = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    portfolio_date = db.Column(db.Date)
    n_stocks = db.Column(db.Integer)
    portfolio_value = db.Column(db.BigInteger)
    fetched_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)


class UsSiMgrHolding(_LazyTable, db.Model):
    """每位大佬每季度的完整持仓快照。"""
    __tablename__ = 'us_si_mgr_holding'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.UniqueConstraint('code', 'quarter', 'symbol', name='uq_us_si_mgr_holding'),
        db.Index('ix_us_si_mgr_holding_sym', 'symbol', 'quarter'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    code = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    symbol = db.Column(db.String(16), nullable=False)
    stock_name = db.Column(db.String(120))
    pct = db.Column(db.Float, comment='占其组合 %')
    recent = db.Column(db.String(40), comment='本季动作原文，如 Add 9.29%')
    shares = db.Column(db.BigInteger)
    price = db.Column(db.Float, comment='季末价（Reported Price）')
    value = db.Column(db.BigInteger, comment='美元')


class UsSiMgrActivity(_LazyTable, db.Model):
    """每位大佬历年增减持流水。"""
    __tablename__ = 'us_si_mgr_activity'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.UniqueConstraint('code', 'quarter', 'symbol', name='uq_us_si_mgr_activity'),
        db.Index('ix_us_si_mgr_activity_sym', 'symbol', 'quarter'),
        db.Index('ix_us_si_mgr_activity_q', 'quarter'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    code = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    symbol = db.Column(db.String(16), nullable=False)
    stock_name = db.Column(db.String(120))
    action = db.Column(db.String(10), nullable=False, comment='Buy/Add/Reduce/Sell')
    change_pct = db.Column(db.Float)
    share_change = db.Column(db.BigInteger, comment='绝对值')
    port_change = db.Column(db.Float, comment='占其组合的百分点（绝对值）')

    @property
    def sign(self):
        return ACTION_SIGN.get(self.action, 0)


class UsSiMgrHist(_LazyTable, db.Model):
    """p_hist.php：每位大佬每季度的组合市值 + 前 20 大持仓占比（Dataroma 给多年历史，一页拿全）。

    单独成表，不并入 us_si_mgr_quarter —— 后者表示「有完整持仓快照」，个股持有人数的结转口径依赖它。
    """
    __tablename__ = 'us_si_mgr_hist'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (db.UniqueConstraint('code', 'quarter', name='uq_us_si_mgr_hist'),)

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    code = db.Column(db.String(16), nullable=False)
    quarter = db.Column(db.String(8), nullable=False)
    portfolio_value = db.Column(db.BigInteger, comment='美元（页面给的是 $3.78 B 这种近似值）')
    top_json = db.Column(db.Text, comment='[{symbol, name, pct}] 前 20 大，按占比降序')
    fetched_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)
