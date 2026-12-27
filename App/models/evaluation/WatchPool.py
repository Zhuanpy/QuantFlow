# -*- coding: utf-8 -*-
"""长期研究观察池（eval_watch_pool / eval_watch_pool_sheet）—— 美股、港股、A 股一张表。

来源是对话里做的 Excel《股票分析_N家_日期.xlsx》，用 scripts/Others/import_watch_pool.py
整份导入；也可以在页面 /watch_pool 手动添加、删除。

- source=excel 的行，总分、估值结论等公式列存 Excel 算好的结果；source=manual 的行在
  服务层按同一套公式算。排名随增删变化，读取时统一现算，rank_* 两列只是导入时的留底。
- 删除是打 deleted_at 标记，可恢复；重新导入 Excel 不会让删过的公司回来，也不会冲掉手动添加的。

现价是 price_date 当天的快照，不是实时行情；页面「更新现价」按钮手动刷新（services/watch_pool_price.py）。
"""
import json
from datetime import datetime

from App.exts import db

_BIND = 'quanttradingsystem'
_Double = db.Float(53)      # MySQL 的 FLOAT 只留 6 位有效数字，价格会被截断


class WatchPool(db.Model):
    __bind_key__ = _BIND
    __tablename__ = 'eval_watch_pool'
    __table_args__ = {'comment': '长期研究观察池（Excel 整份导入）'}

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    seq = db.Column(db.Integer, nullable=False, comment='Excel 中的行序')
    market = db.Column(db.String(10), nullable=False, comment='美股 / 港股 / 沪深A股')
    industry = db.Column(db.String(50), comment='行业/板块')
    company = db.Column(db.String(100), nullable=False, comment='公司')
    stock_code = db.Column(db.String(40), nullable=False, unique=True,
                           comment='原样代码，A+H 为 "300750.SZ / 3750.HK"')
    total_score = db.Column(_Double, comment='总分(100)')
    rank_all = db.Column(db.Integer, comment='总排名')
    rank_market = db.Column(db.Integer, comment='市场内排名')
    priority = db.Column(db.String(20), comment='研究优先级')
    moat = db.Column(db.Text, comment='核心护城河/竞争优势')
    growth_watch = db.Column(db.Text, comment='长期增长观察点')
    risks = db.Column(db.Text, comment='主要研究风险/待验证事项')
    score_moat = db.Column(_Double, comment='护城河(25)')
    score_culture = db.Column(_Double, comment='企业文化(20)')
    score_growth = db.Column(_Double, comment='未来增长(20)')
    score_finance = db.Column(_Double, comment='财务质量(20)')
    score_brand = db.Column(_Double, comment='品牌价值(15)')
    research_status = db.Column(db.String(20), comment='研究状态')
    fair_value = db.Column(_Double, comment='合理价值/股（当地货币）')
    price = db.Column(_Double, comment='现价快照（当地货币）')
    mos = db.Column(_Double, comment='安全边际 = 1 − 现价/合理价值')
    buy_high = db.Column(_Double, comment='买入价上限')
    buy_low = db.Column(_Double, comment='买入价下限')
    verdict = db.Column(db.String(50), comment='估值结论')
    pe_ttm = db.Column(db.String(20), comment='PE(TTM)，亏损公司为文字「亏损」')
    from_high = db.Column(_Double, comment='距52周高点，如 -0.16')
    price_date = db.Column(db.Date, comment='最近更新日期')
    price_note = db.Column(db.String(20), comment='盘中取的价标「盘中 10:30」，收盘价为 NULL')
    notes = db.Column(db.Text, comment='个人研究备注')
    list_type = db.Column(db.String(20), comment='名单分类')
    source = db.Column(db.String(10), nullable=False, default='excel', server_default='excel',
                       comment='来源 excel / manual')
    edits = db.Column(db.Text, comment='页面改过的字段 JSON {字段: 改之前的 Excel 值}，重新导入时靠它决定保留谁')
    deleted_at = db.Column(db.DateTime, comment='删除时间，NULL = 在池中')

    # 表已存在时靠这里补列（项目没有迁移工具）
    _ADD_COLUMNS = {
        'source': "VARCHAR(10) NOT NULL DEFAULT 'excel' COMMENT '来源 excel / manual'",
        'price_note': "VARCHAR(20) NULL COMMENT '盘中取的价标「盘中 10:30」，收盘价为 NULL'",
        'edits': "TEXT NULL COMMENT '页面改过的字段 JSON {字段: 改之前的 Excel 值}'",
        'deleted_at': "DATETIME NULL COMMENT '删除时间，NULL = 在池中'",
    }

    FIELDS = ('market', 'industry', 'company', 'stock_code', 'total_score', 'rank_all', 'rank_market',
              'priority', 'moat', 'growth_watch', 'risks', 'score_moat', 'score_culture', 'score_growth',
              'score_finance', 'score_brand', 'research_status', 'fair_value', 'price', 'mos', 'buy_high',
              'buy_low', 'verdict', 'pe_ttm', 'from_high', 'price_date', 'notes', 'list_type')

    def to_dict(self):
        d = {k: getattr(self, k) for k in self.FIELDS}
        d.update(id=self.id, source=self.source, price_note=self.price_note,
                 deleted_at=self.deleted_at.strftime('%Y-%m-%d %H:%M') if self.deleted_at else None)
        d['price_date'] = self.price_date.isoformat() if self.price_date else None
        return d


class WatchPoolSheet(db.Model):
    """主表以外的附表（核心估值、优先研究、名单变动、框架、说明），按表格原样存。"""
    __bind_key__ = _BIND
    __tablename__ = 'eval_watch_pool_sheet'
    __table_args__ = {'comment': '观察池附表（Excel 其余工作表原样）'}

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    seq = db.Column(db.Integer, nullable=False, comment='工作表顺序，0 = 主表（只存标题与说明）')
    name = db.Column(db.String(50), nullable=False, comment='工作表名')
    intro = db.Column(db.Text, comment='表头之前的标题/说明行 JSON 数组')
    rows_json = db.Column(db.Text(length=16777215), comment='二维数组 JSON，首行为表头')
    source_file = db.Column(db.String(200), comment='导入的文件名')
    imported_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        return {'name': self.name, 'intro': json.loads(self.intro or '[]'),
                'rows': json.loads(self.rows_json or '[]')}


class WatchPoolValuation(db.Model):
    """估值历史：只追加。code 是第一个代码（A+H 取 A 股），重新导入 Excel 后仍对得上。"""
    __bind_key__ = _BIND
    __tablename__ = 'eval_watch_pool_valuation'
    __table_args__ = {'comment': '观察池估值历史'}

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    code = db.Column(db.String(20), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False, comment='估值 / 复核 / 导入')
    val_date = db.Column(db.Date, nullable=False, comment='估值日期')
    fair_value = db.Column(_Double)
    buy_high = db.Column(_Double)
    buy_low = db.Column(_Double)
    price = db.Column(_Double, comment='当时的现价')
    notes = db.Column(db.Text, comment='当时的备注（估值假设）')
    report_date = db.Column(db.Date, comment='当时已知的最近财报公布日')
    report_label = db.Column(db.String(30))
    old_verdict = db.Column(db.String(50), comment='复核前人工写的结论，撤销复核时还原')
    created_at = db.Column(db.DateTime, default=datetime.now)

    def to_dict(self):
        d = {k: getattr(self, k) for k in ('id', 'kind', 'fair_value', 'buy_high', 'buy_low', 'price', 'notes', 'report_label')}
        d['val_date'] = self.val_date.isoformat()
        return d


class WatchPoolReport(db.Model):
    """每家公司最近一次财报的公布日，用来判断估值是否过期。"""
    __bind_key__ = _BIND
    __tablename__ = 'eval_watch_pool_report'
    __table_args__ = {'comment': '观察池最近财报公布日'}

    code = db.Column(db.String(20), primary_key=True)
    release_date = db.Column(db.Date, comment='公布日')
    label = db.Column(db.String(30), comment='哪一期')
    source = db.Column(db.String(10), comment='富途 / 东财')
    ok_at = db.Column(db.DateTime, nullable=False, comment='最近一次查成功的时间')

    def to_dict(self):
        return {'date': self.release_date and self.release_date.isoformat(), 'label': self.label,
                'source': self.source, 'ok_at': self.ok_at.strftime('%Y-%m-%d %H:%M')}


def ensure_tables():
    """惰性建表 + 缺列自动补齐（项目不做全局 create_all，也没有迁移工具）。"""
    eng = db.engines[_BIND]
    insp = db.inspect(eng)
    for m in (WatchPool, WatchPoolSheet, WatchPoolValuation, WatchPoolReport):
        if not insp.has_table(m.__tablename__):
            m.__table__.create(bind=eng)
    have = {c['name'] for c in db.inspect(eng).get_columns(WatchPool.__tablename__)}
    with eng.begin() as conn:
        for name, ddl in WatchPool._ADD_COLUMNS.items():
            if name not in have:
                conn.execute(db.text(f'ALTER TABLE {WatchPool.__tablename__} ADD COLUMN {name} {ddl}'))
