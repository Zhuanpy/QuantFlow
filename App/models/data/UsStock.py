# -*- coding: utf-8 -*-
"""美股维护清单 us_stock —— 「我维护哪些美股」的唯一来源。

刻意不并入 A 股全市场表 data_stock_info：那张表被下载队列、筛选器、统计页整表遍历，
混进美股会被当成 A 股去拉通达信/算沪深时段。美股这条线（下载、档案页、SEC 监控）
都从这里取清单。

导入方式：通达信导出的自选股 .ebk（每行 `31#NVDA`，31 = 通达信美股市场代码；
指数形如 `31#.SPX`）。见 App/services/us_stock_service.py。
"""
from datetime import datetime

from App.exts import db

KIND_STOCK = 'stock'
KIND_INDEX = 'index'
KIND_LABEL = {KIND_STOCK: '个股', KIND_INDEX: '指数'}


class UsStock(db.Model):
    __bind_key__ = 'quanttradingsystem'
    __tablename__ = 'us_stock'
    __table_args__ = (
        db.UniqueConstraint('symbol', name='uq_us_stock_symbol'),
        {'comment': '美股维护清单（EBK 导入 / 手工添加）'},
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    symbol = db.Column(db.String(16), nullable=False, comment='代码，如 NVDA；指数带点 .SPX')
    futu_code = db.Column(db.String(24), nullable=False, comment='富途代码 US.NVDA / US..SPX')
    name = db.Column(db.String(100), comment='名称（富途基础信息补全，可手改）')
    kind = db.Column(db.String(10), default=KIND_STOCK, comment='stock 个股 / index 指数')
    is_active = db.Column(db.Boolean, default=True, comment='是否维护（停用保留数据，不再更新）')
    sec_watch = db.Column(db.Boolean, default=False, comment='是否纳入 SEC 披露监控')
    notes = db.Column(db.String(500), comment='备注')
    source = db.Column(db.String(20), default='ebk', comment='来源 ebk / manual')
    source_file = db.Column(db.String(200), comment='最近一次导入它的文件名')
    added_at = db.Column(db.DateTime, default=datetime.now, comment='首次加入时间')
    updated_at = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    @classmethod
    def ensure_table(cls):
        """惰性建表（项目不做全局 create_all，也没有迁移工具）。"""
        eng = db.engines['quanttradingsystem']
        if not db.inspect(eng).has_table(cls.__tablename__):
            cls.__table__.create(bind=eng)

    def to_dict(self):
        return {
            'id': self.id, 'symbol': self.symbol, 'futu_code': self.futu_code,
            'name': self.name, 'kind': self.kind, 'kind_label': KIND_LABEL.get(self.kind, self.kind),
            'is_active': bool(self.is_active), 'sec_watch': bool(self.sec_watch),
            'notes': self.notes, 'source': self.source, 'source_file': self.source_file,
            'added_at': self.added_at.strftime('%Y-%m-%d %H:%M') if self.added_at else None,
            'updated_at': self.updated_at.strftime('%Y-%m-%d %H:%M') if self.updated_at else None,
        }


class UsDataRun(db.Model):
    """每只美股最近一次数据维护的结果（只留最近一次：成功/失败原因/新增根数）。

    状态本身（落后几天、缺哪些交易日、15m 新不新）每次从本地文件现扫，不存这里——
    A 股那边账本和文件漂移的教训。这里只存「文件里看不出来」的东西：上次跑没跑、为什么失败。
    """
    __bind_key__ = 'quanttradingsystem'
    __tablename__ = 'us_data_run'
    __table_args__ = {'comment': '美股数据维护：每只最近一次运行结果'}

    symbol = db.Column(db.String(16), primary_key=True)
    run_at = db.Column(db.DateTime, comment='运行时间（本地）')
    mode = db.Column(db.String(12), comment='update 更新 / repair 修复 / rebuild15m 重建15m')
    result = db.Column(db.String(10), comment='ok / fail / stopped')
    message = db.Column(db.String(500), comment='结果说明 / 失败原因')
    added = db.Column(db.Integer, comment='本次新增 1m 根数')

    @classmethod
    def ensure_table(cls):
        eng = db.engines['quanttradingsystem']
        if not db.inspect(eng).has_table(cls.__tablename__):
            cls.__table__.create(bind=eng)

    def to_dict(self):
        return {'run_at': self.run_at.strftime('%Y-%m-%d %H:%M') if self.run_at else None,
                'mode': self.mode, 'result': self.result, 'message': self.message, 'added': self.added}
