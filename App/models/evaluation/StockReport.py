"""个股分析报告（eval_stock_report）—— 把对话里写的估值分析存下来，挂到个股页面上看。

报告由 Claude 在对话里联网查财报写成，用 scripts/Others/save_stock_report.py 入库；
页面只读不写（/stock 与 /stock/live 的「分析报告」卡片）。

为什么拆结构化字段，而不是只存一段 Markdown
------------------------------------------
全文给人看，但事后要回答"判断准不准"就得能统计：
  - 判定「严重高估」后 N 天实际跌了多少？
  - 中性价 fair_mid 与 N 天后实际价格的误差分布？
所以 price_at / fair_* / verdict 单独成列，content_md 只是正文。

as_of_date 与 is_retrospective
------------------------------
as_of_date 是「站在哪一天分析」，不是写入日期（写入日期看 created_at）。
回溯报告（例如 10 月才写的「6 月 22 日是否高估」）写的时候已经知道之后的走势，
带事后信息，校准统计时必须剔除或单列 —— 否则准确度会被高估。
"""
import json
from datetime import datetime

from App.exts import db

REPORT_TYPES = ('valuation',)

# 结论档位：从贵到便宜
VERDICTS = ('severely_over', 'over', 'fair', 'under', 'severely_under')
VERDICT_LABEL = {
    'severely_over': '严重高估', 'over': '高估', 'fair': '合理',
    'under': '低估', 'severely_under': '严重低估',
}


class StockReport(db.Model):
    __tablename__ = 'eval_stock_report'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.Index('idx_sr_code_asof', 'stock_code', 'as_of_date'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    stock_code = db.Column(db.String(10), nullable=False, comment='股票代码')
    stock_name = db.Column(db.String(50), comment='股票名称')
    report_type = db.Column(db.String(20), default='valuation', comment='报告类型，见 REPORT_TYPES')
    title = db.Column(db.String(200), nullable=False, comment='标题')

    # —— 分析时点 ——
    as_of_date = db.Column(db.Date, nullable=False, comment='站在哪一天分析（不是写入日期）')
    basis_report = db.Column(db.String(100), comment='依据的财报口径，如 2026Q1+2025年报')
    report_period = db.Column(db.Date, comment='依据的最新一期财报报告期末，关联 data_stock_financial_report')
    price_at = db.Column(db.Float, comment='as_of_date 当天价格（收盘）')

    # —— 结论（结构化，供回测校准）——
    fair_low = db.Column(db.Float, comment='合理区间下沿')
    fair_mid = db.Column(db.Float, comment='中性合理价')
    fair_high = db.Column(db.Float, comment='合理区间上沿')
    verdict = db.Column(db.String(20), comment='结论档位，见 VERDICTS')
    # —— 安全边际（逐只由分析者定：确定性越低要求越高）——
    mos_required = db.Column(db.Float, comment='要求的安全边际，0~1，如 0.3 = 30%')
    buy_below = db.Column(db.Float, comment='买入价上限 = fair_mid × (1 − mos_required)')
    mos_reason = db.Column(db.String(300), comment='为什么要求这个安全边际')
    is_retrospective = db.Column(db.Boolean, default=False,
                                 comment='回溯报告：写时已知 as_of_date 之后的走势，校准时剔除')

    # —— 正文 ——
    summary = db.Column(db.String(500), comment='一句话结论')
    content_md = db.Column(db.Text(length=4294967295), nullable=False, comment='报告全文 Markdown')
    sources = db.Column(db.Text, comment='来源链接 JSON 数组 [{title,url}]')
    author = db.Column(db.String(50), comment='撰写者，如 claude-opus-5-5')

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 表已存在时靠这里补列（项目没有迁移工具）
    _ADD_COLUMNS = {
        'report_period': "DATE NULL COMMENT '依据的最新一期财报报告期末'",
        'mos_required': "FLOAT NULL COMMENT '要求的安全边际 0~1'",
        'buy_below': "FLOAT NULL COMMENT '买入价上限'",
        'mos_reason': "VARCHAR(300) NULL COMMENT '安全边际要求的理由'",
    }

    @classmethod
    def ensure_table(cls):
        """惰性建表 + 缺列自动补齐（项目不做全局 create_all，也没有迁移工具）。"""
        eng = db.engines['quanttradingsystem']
        insp = db.inspect(eng)
        if not insp.has_table(cls.__tablename__):
            cls.__table__.create(bind=eng)
            return
        have = {c['name'] for c in insp.get_columns(cls.__tablename__)}
        missing = [(k, v) for k, v in cls._ADD_COLUMNS.items() if k not in have]
        if not missing:
            return
        from sqlalchemy import text
        with eng.begin() as conn:
            for name, ddl in missing:
                conn.execute(text(f'ALTER TABLE {cls.__tablename__} ADD COLUMN {name} {ddl}'))

    def to_dict(self, with_content=True):
        try:
            sources = json.loads(self.sources) if self.sources else []
        except (TypeError, ValueError):
            sources = []
        d = {
            'id': self.id,
            'stock_code': self.stock_code, 'stock_name': self.stock_name,
            'report_type': self.report_type, 'title': self.title,
            'as_of_date': self.as_of_date.isoformat() if self.as_of_date else None,
            'basis_report': self.basis_report, 'price_at': self.price_at,
            'report_period': self.report_period.isoformat() if self.report_period else None,
            'mos_required': self.mos_required, 'buy_below': self.buy_below, 'mos_reason': self.mos_reason,
            'fair_low': self.fair_low, 'fair_mid': self.fair_mid, 'fair_high': self.fair_high,
            'verdict': self.verdict, 'verdict_label': VERDICT_LABEL.get(self.verdict, self.verdict),
            'is_retrospective': bool(self.is_retrospective),
            'summary': self.summary, 'sources': sources, 'author': self.author,
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M') if self.created_at else None,
        }
        if with_content:
            d['content_md'] = self.content_md
        return d
