"""A 股定期报告（年报 / 半年报 / 一季报 / 三季报）—— 发布日期 + 核心指标 + 原文 PDF。

来源
----
- 东方财富数据中心「业绩报表」RPT_LICO_FN_CPD：公告日、营收/归母净利及同比环比、EPS、ROE、
  毛利率、每股净资产、每股经营现金流、分配方案。指标是**年初至报告期末的累计值**（单季值由服务层相减得出）。
- 巨潮资讯（证监会指定披露平台）：定期报告原文 PDF、摘要 PDF。

用途：日线查看器K线上的财报发布标记与详情；Claude 做估值分析时的数据底稿
（分析结论存 eval_stock_report，按 report_period 与本表关联）。
"""
from datetime import datetime

from App.exts import db

# report_type：按报告期月日区分
REPORT_TYPES = {'03-31': 'Q1', '06-30': 'H1', '09-30': 'Q3', '12-31': 'FY'}
REPORT_TYPE_LABEL = {'Q1': '一季报', 'H1': '中报', 'Q3': '三季报', 'FY': '年报'}


class FinancialReport(db.Model):
    __tablename__ = 'data_stock_financial_report'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.UniqueConstraint('stock_code', 'report_period', name='uq_fr_code_period'),
        db.Index('idx_fr_notice', 'notice_date'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    stock_code = db.Column(db.String(10), nullable=False, comment='股票代码')
    report_period = db.Column(db.Date, nullable=False, comment='报告期末，如 2026-09-30')
    report_type = db.Column(db.String(4), comment='Q1/H1/Q3/FY')
    notice_date = db.Column(db.Date, comment='首次公告日')

    # —— 累计口径（年初至报告期末）——
    revenue = db.Column(db.Float, comment='营业总收入(元)')
    revenue_yoy = db.Column(db.Float, comment='营收同比(%)')
    revenue_qoq = db.Column(db.Float, comment='营收环比(%)，东财口径')
    net_profit = db.Column(db.Float, comment='归母净利润(元)')
    net_profit_yoy = db.Column(db.Float, comment='归母净利同比(%)')
    net_profit_qoq = db.Column(db.Float, comment='归母净利环比(%)，东财口径')
    eps = db.Column(db.Float, comment='基本每股收益(元)')
    roe = db.Column(db.Float, comment='加权净资产收益率(%)')
    gross_margin = db.Column(db.Float, comment='销售毛利率(%)')
    bps = db.Column(db.Float, comment='每股净资产(元)')
    ocf_ps = db.Column(db.Float, comment='每股经营现金流(元)')
    dividend_plan = db.Column(db.String(200), comment='利润分配方案')

    # —— 原文 ——
    title = db.Column(db.String(200), comment='公告标题（巨潮）')
    pdf_url = db.Column(db.String(300), comment='正文 PDF')
    summary_pdf_url = db.Column(db.String(300), comment='摘要 PDF')

    fetched_at = db.Column(db.DateTime, default=datetime.utcnow, comment='最近一次抓取（UTC）')

    @classmethod
    def ensure_table(cls):
        eng = db.engines['quanttradingsystem']
        if not db.inspect(eng).has_table(cls.__tablename__):
            cls.__table__.create(bind=eng)

    @property
    def report_name(self):
        if not self.report_period:
            return ''
        return f'{self.report_period.year}{REPORT_TYPE_LABEL.get(self.report_type, "")}'

    def to_dict(self):
        f = lambda d: d.isoformat() if d else None
        return {
            'period': f(self.report_period), 'type': self.report_type,
            'type_label': REPORT_TYPE_LABEL.get(self.report_type, ''), 'name': self.report_name,
            'notice_date': f(self.notice_date),
            'revenue': self.revenue, 'revenue_yoy': self.revenue_yoy, 'revenue_qoq': self.revenue_qoq,
            'net_profit': self.net_profit, 'net_profit_yoy': self.net_profit_yoy,
            'net_profit_qoq': self.net_profit_qoq,
            'eps': self.eps, 'roe': self.roe, 'gross_margin': self.gross_margin,
            'bps': self.bps, 'ocf_ps': self.ocf_ps, 'dividend_plan': self.dividend_plan,
            'title': self.title, 'pdf_url': self.pdf_url, 'summary_pdf_url': self.summary_pdf_url,
        }
