"""周期预估记录（eval_cycle_forecast）—— 把 live 页两个预估面板的结果存下来。

为什么单独一张表，而不是塞进 TradePlan
--------------------------------------
TradePlan 是"交易计划"，只装得下 目标价→entry_price、结束时间→expire_time；
而预估真正的价值在参数上：**分位 P、预估整段振幅%、起点价、预估长度、当时现价、
拟合的均值与σ** —— 这些塞进 notes 就变成一段死文本，事后没法统计。

留档是为了回答两个问题：
  1. 交易层面：我挂的这个价，到了没有？等了几天？段有没有先翻转让预估作废？
  2. 校准层面：现在「多周期自动定 P」用的是硬编码表（上涨 P55/65/80、下跌 P65/80/90），
     纯拍脑袋。攒够样本后就能统计"实际振幅落在预估的哪个分位""按 P65 挂单的触达率
     与平均等待时间"，把那张表从拍脑袋变成数据驱动。
     **这类记录不可回补** —— 今天不开始记，这段历史就永远没有。

段标识
------
一条预估绑定**一段周期**，不是绑一个孤立价格：`(stock_code, timeframe, seg_start_at)`，
其中 seg_start_at 取 15m parquet 的 `SignalStartIndex`（段起始时间戳，与页面
current_trend.started_at 同源）。段一旦翻转，基于它的预估立即作废（status=invalidated）
—— 没有这一条，就会拿着一个逻辑已经不成立的价格傻等。
"""
from datetime import datetime

from App.exts import db

TIMEFRAMES = ('15m',)
DIRECTIONS = ('up', 'down')
P_SOURCES = ('auto', 'manual')   # auto = 多周期趋势自动定 P

# —— 状态 ——
ST_PENDING = 'pending'            # 等待触达
ST_REACHED = 'reached'            # 价格已触达目标（还没决定买不买）
ST_EXPIRED = 'expired'            # 超过预估结束时间仍未触达（段还在）
ST_INVALIDATED = 'invalidated'    # 段已翻转，预估的前提没了
ST_SUPERSEDED = 'superseded'      # 同一段里被新的预估覆盖
ST_CONVERTED = 'converted'        # 已转成交易计划
ST_CANCELLED = 'cancelled'        # 手工作废
STATUSES = (ST_PENDING, ST_REACHED, ST_EXPIRED, ST_INVALIDATED,
            ST_SUPERSEDED, ST_CONVERTED, ST_CANCELLED)

# 还"活着"、需要每次刷新去判定的状态
LIVE_STATUSES = (ST_PENDING, ST_REACHED)

STATUS_LABEL = {
    ST_PENDING: '等待中', ST_REACHED: '已触达', ST_EXPIRED: '周期未走完',   # 过了预估结束时间但段还在走（说明见 status_note）
    ST_INVALIDATED: '周期走完·未达标', ST_SUPERSEDED: '被覆盖',
    ST_CONVERTED: '已转计划', ST_CANCELLED: '手工作废',
}

# —— 段走完之后的结算说法 ——
# 段走完不是"作废"，恰恰相反：那是这条预估**唯一能结算**的时刻，它从"待验证"
# 变成"已验证"，而且不管中没中都是校准 P 表的有效样本（只统计中了的会把分位调偏）。
# 所以 status 一走到段末，说法就该从"我的流程状态"切成"这一周期的结果"。
# 注意 status 一个字段同时扛了两件正交的事 —— 段生命周期(进行中/已走完) 与
# 预估结果(达标/未达标) —— 这里不改枚举（改了要迁历史+改全部筛选统计），
# 而是按 reviewed_at 派生 seg_closed，再合成结果导向的 label。
SETTLED_LABEL = {
    ST_INVALIDATED: '周期走完·未达标',
    ST_EXPIRED: '周期走完·未达标',
    ST_PENDING: '周期走完·未达标',
    ST_REACHED: '周期走完·已达标',
    ST_CONVERTED: '周期走完·已转计划',
    # 撤销/被覆盖是我自己中途收回的，与这一周期走出什么结果无关，保持原说法
    ST_CANCELLED: '手工作废', ST_SUPERSEDED: '被覆盖',
}


def _actual_p(x, samples_text, mean, std):
    """实际值的分位。必须用下预估时的同一种算法反算，否则和预估 P 没法比：
    2026-12-25 起按历史样本的实际分位；之前的记录没存样本，仍按正态。"""
    from App.utils.empirical_quantile import load_samples, percentile_of
    samples = load_samples(samples_text)
    return percentile_of(samples, x) if samples else _norm_cdf_p(x, mean, std)


def _norm_cdf_p(x, mean, std):
    """实际值落在拟合正态分布的哪个分位（1-99）。只用于没存样本的旧记录。

    这是旧口径下预估时那步的**逆运算** —— 当时按 `proj = mean + invNorm(P/100)*std`
    从 P 算出目标，这里就从实际值反算 P。它比 amp_err_pct（绝对百分点差）更有用：
    不同股票振幅量级不同，pt 差没法横向汇总，分位可以。
    「预估 P65 → 实际 P82」直接就是调 MTF_P_TABLE 的证据。
    """
    import math
    if x is None or mean is None or std is None or std <= 0:
        return None
    z = (float(x) - float(mean)) / float(std)
    p = 0.5 * (1.0 + math.erf(z / math.sqrt(2.0))) * 100.0
    return int(round(min(99.0, max(1.0, p))))


def _p_verdict(p_proj, p_actual, what, unit_up, unit_dn, tol=8):
    """一句人话结论：这次的 P 定高了还是定低了。tol 内算准。"""
    if p_proj is None or p_actual is None:
        return None
    d = p_actual - p_proj
    if abs(d) <= tol:
        return f'{what}准（预估 P{p_proj} → 实际 P{p_actual}）'
    if d > 0:
        return f'{what}偏保守：预估 P{p_proj}，实际{unit_up}到 P{p_actual} —— 档位可上调'
    return f'{what}偏乐观：预估 P{p_proj}，实际只{unit_dn} P{p_actual} —— 档位应下调'


class CycleForecast(db.Model):
    __tablename__ = 'eval_cycle_forecast'
    __bind_key__ = 'quanttradingsystem'
    __table_args__ = (
        db.Index('idx_cf_code_status', 'stock_code', 'status'),
        db.Index('idx_cf_seg', 'stock_code', 'timeframe', 'seg_start_at'),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    stock_code = db.Column(db.String(10), nullable=False, comment='股票代码')
    stock_name = db.Column(db.String(50), comment='股票名称')
    timeframe = db.Column(db.String(10), default='15m', comment='周期，目前只有 15m')
    direction = db.Column(db.String(10), nullable=False, comment='段方向 up/down')
    signal_name = db.Column(db.String(40),
                            comment='下预估时该段的趋势名，如 ↓跌#260818-1000（方向+段起点，'
                                    '同段内稳定、趋势一翻就换名），用来一眼认出这条预估管的是哪一波')

    # —— 段标识（预估绑定的那一段）——
    seg_start_at = db.Column(db.DateTime, nullable=False,
                             comment='段起始时间(= 15m SignalStartIndex)，段标识')
    seg_start_price = db.Column(db.Float, comment='段起点价(振幅口径 StartPrice)')

    # —— 下预估时的现场 ——
    forecast_at = db.Column(db.DateTime, default=datetime.utcnow, comment='下预估的时刻')
    price_at = db.Column(db.Float, comment='下预估时的现价')
    bars_at = db.Column(db.Integer, comment='下预估时该段已持续根数')
    amp_walked_pct = db.Column(db.Float, comment='下预估时已走振幅%')

    # —— 幅度预估 ——
    amp_p = db.Column(db.Integer, comment='振幅分位 P (1-99)')
    amp_p_source = db.Column(db.String(10), comment='P 来源 auto/manual')
    proj_amp_pct = db.Column(db.Float, comment='预估整段振幅%')
    target_price = db.Column(db.Float, nullable=False, comment='预估目标价（核心）')
    amp_fit_mean = db.Column(db.Float, comment='振幅分布拟合均值%')
    amp_fit_std = db.Column(db.Float, comment='振幅分布拟合σ')
    amp_samples = db.Column(db.Text, comment='下预估时的历史振幅样本%(JSON)；空=旧记录，按正态算分位')

    # —— 周期预估 ——
    len_p = db.Column(db.Integer, comment='长度分位 P (1-99)')
    len_p_source = db.Column(db.String(10), comment='P 来源 auto/manual')
    proj_len_bars = db.Column(db.Integer, comment='预估整段长度(根)')
    remaining_bars = db.Column(db.Integer, comment='下预估时预计还剩(根)')
    proj_end_at = db.Column(db.DateTime, comment='预估结束时间')
    len_fit_mean = db.Column(db.Float, comment='长度分布拟合均值(根)')
    len_fit_std = db.Column(db.Float, comment='长度分布拟合σ')
    len_samples = db.Column(db.Text, comment='下预估时的历史长度样本(JSON)；空=旧记录')

    # —— 量能快照（下预估那一刻，见 services/forecast_volume_context.py）——
    # 只采集不判定：「底部放量→反弹概率增加」还是未验证的假设，先记录，
    # 攒够样本做"放量组 vs 非放量组"的触达率对比，验证成立才谈得上让它影响预估。
    rvol_15m = db.Column(db.Float, comment='个股最新15m相对量 = 本根量/前N根均量')
    rvol_base_n = db.Column(db.Integer, comment='相对量的基准根数')
    v5_dn_pct = db.Column(db.Float, comment='本波最大分钟量在历史下跌周期中的经验分位 0-1')
    amp_dn_pct = db.Column(db.Float, comment='下跌振幅经验分位 0-1（底部程度）')
    vol_board_code = db.Column(db.String(20), comment='所属板块（取不到则空，不阻断保存）')
    vol_board_name = db.Column(db.String(50), comment='所属板块名')
    board_rvol = db.Column(db.Float, comment='板块同口径相对量（看有没有板块共振）')
    bottom_vol_hit = db.Column(db.Boolean, comment='是否命中现有「底部放量」三条件')
    vol_note = db.Column(db.String(200), comment='命中/差在哪一条的说明')

    # —— 状态 ——
    status = db.Column(db.String(20), default=ST_PENDING, comment='见 STATUSES')
    reached_at = db.Column(db.DateTime, comment='触达目标价的时间')
    reached_price = db.Column(db.Float, comment='触达时的价格')
    status_note = db.Column(db.String(200), comment='状态变更说明')

    # —— 复盘（段结束后回填，用于校准 P 表）——
    actual_extreme = db.Column(db.Float, comment='该段实际极值（上涨取最高/下跌取最低）')
    actual_extreme_at = db.Column(db.DateTime, comment='实际极值出现时间')
    actual_amp_pct = db.Column(db.Float, comment='该段实际整段振幅%')
    actual_len_bars = db.Column(db.Integer, comment='该段实际总长度(根)')
    amp_err_pct = db.Column(db.Float, comment='实际振幅% − 预估振幅%（正=实际更大）')
    len_err_bars = db.Column(db.Integer, comment='实际长度 − 预估长度（正=实际更长）')
    reviewed_at = db.Column(db.DateTime, comment='复盘回填时间')

    # —— 关联 ——
    plan_id = db.Column(db.String(50), comment='转成交易计划后的 TradePlan.plan_id')
    note = db.Column(db.Text, comment='我的备注（为什么这么预估）')

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 表已存在时靠这里补列（项目没有迁移工具）
    _ADD_COLUMNS = {
        'signal_name': 'VARCHAR(40) NULL COMMENT "下预估时的趋势名 如 ↓跌#260818-1000"',
        'rvol_15m': 'DOUBLE NULL COMMENT "个股15m相对量"',
        'rvol_base_n': 'INT NULL COMMENT "相对量基准根数"',
        'v5_dn_pct': 'DOUBLE NULL COMMENT "周期量能经验分位0-1"',
        'amp_dn_pct': 'DOUBLE NULL COMMENT "下跌振幅经验分位0-1"',
        'vol_board_code': 'VARCHAR(20) NULL COMMENT "所属板块"',
        'vol_board_name': 'VARCHAR(50) NULL COMMENT "所属板块名"',
        'board_rvol': 'DOUBLE NULL COMMENT "板块相对量"',
        'bottom_vol_hit': 'TINYINT(1) NULL COMMENT "是否命中底部放量三条件"',
        'vol_note': 'VARCHAR(200) NULL COMMENT "量能说明"',
        'amp_samples': 'TEXT NULL COMMENT "下预估时的历史振幅样本%(JSON)"',
        'len_samples': 'TEXT NULL COMMENT "下预估时的历史长度样本(JSON)"',
    }

    @classmethod
    def ensure_table(cls):
        """惰性建表 + 缺列自动补齐（项目不做全局 create_all，也没有迁移工具）。"""
        import logging
        logger = logging.getLogger(__name__)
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
                try:
                    conn.execute(text(
                        f'ALTER TABLE {cls.__tablename__} ADD COLUMN {name} {ddl}'))
                    logger.info(f'[forecast] 补列 {name}')
                except Exception as e:
                    logger.warning(f'[forecast] 补列 {name} 失败: {e}')

    # ---- 段走完后的结算派生（不落库，实时算：改口径不用回填历史）----
    @property
    def seg_closed(self) -> bool:
        """这一周期是不是已经走完了。

        review() 只在段走完时回填，所以 reviewed_at 是主要标志（status 不是 ——
        reached/converted 的记录段走完后状态原地不动，光看 status 分不出段还在不在）。
        再并上 invalidated：它正是 refresh() 判出"段已不活跃"时才置的；有一种情况
        review() 永远回不了填 —— 弱段被合并吸收后 SignalStartIndex 消失，段找不到了，
        这时只有 status 还记得这一周期已经结束。"""
        return self.reviewed_at is not None or self.status == ST_INVALIDATED

    @property
    def amp_p_actual(self):
        return _actual_p(self.actual_amp_pct, self.amp_samples, self.amp_fit_mean, self.amp_fit_std)

    @property
    def len_p_actual(self):
        return _actual_p(self.actual_len_bars, self.len_samples, self.len_fit_mean, self.len_fit_std)

    def settle_verdict(self):
        """段走完后的一句话结论，给行内对比块收尾用。"""
        if not self.seg_closed:
            return None
        parts = [_p_verdict(self.amp_p, self.amp_p_actual, '幅度', '走', '走到'),
                 _p_verdict(self.len_p, self.len_p_actual, '周期', '拖', '走到')]
        parts = [x for x in parts if x]
        return '；'.join(parts) if parts else None

    def to_dict(self):
        from App.utils.empirical_quantile import load_samples
        def _dt(v):
            return v.strftime('%Y-%m-%d %H:%M:%S') if v else None
        closed = self.seg_closed
        base_label = STATUS_LABEL.get(self.status, self.status)
        return {
            'id': self.id,
            'stock_code': self.stock_code, 'stock_name': self.stock_name,
            'timeframe': self.timeframe, 'direction': self.direction,
            'signal_name': self.signal_name,
            'rvol_15m': self.rvol_15m, 'rvol_base_n': self.rvol_base_n,
            'v5_dn_pct': self.v5_dn_pct, 'amp_dn_pct': self.amp_dn_pct,
            'vol_board_code': self.vol_board_code, 'vol_board_name': self.vol_board_name,
            'board_rvol': self.board_rvol,
            'bottom_vol_hit': (None if self.bottom_vol_hit is None else bool(self.bottom_vol_hit)),
            'vol_note': self.vol_note,
            'seg_start_at': _dt(self.seg_start_at), 'seg_start_price': self.seg_start_price,
            'forecast_at': _dt(self.forecast_at), 'price_at': self.price_at,
            'bars_at': self.bars_at, 'amp_walked_pct': self.amp_walked_pct,
            'amp_p': self.amp_p, 'amp_p_source': self.amp_p_source,
            'proj_amp_pct': self.proj_amp_pct, 'target_price': self.target_price,
            'amp_fit_mean': self.amp_fit_mean, 'amp_fit_std': self.amp_fit_std,
            'amp_samples': load_samples(self.amp_samples),
            'len_p': self.len_p, 'len_p_source': self.len_p_source,
            'proj_len_bars': self.proj_len_bars, 'remaining_bars': self.remaining_bars,
            'proj_end_at': _dt(self.proj_end_at),
            'len_fit_mean': self.len_fit_mean, 'len_fit_std': self.len_fit_std,
            'status': self.status,
            # 段走完 → 说结果；段还在 → 说流程状态
            'status_label': (SETTLED_LABEL.get(self.status, base_label) if closed
                             else base_label),
            'status_base_label': base_label,
            'seg_closed': closed,
            'reached_at': _dt(self.reached_at), 'reached_price': self.reached_price,
            'status_note': self.status_note,
            'actual_extreme': self.actual_extreme,
            'actual_extreme_at': _dt(self.actual_extreme_at),
            'actual_amp_pct': self.actual_amp_pct, 'actual_len_bars': self.actual_len_bars,
            'amp_err_pct': self.amp_err_pct, 'len_err_bars': self.len_err_bars,
            'reviewed_at': _dt(self.reviewed_at),
            # 实际值落在拟合分布的哪个分位 —— 与 amp_p/len_p 直接对照就是校准证据
            'amp_p_actual': self.amp_p_actual, 'len_p_actual': self.len_p_actual,
            'settle_verdict': self.settle_verdict(),
            'plan_id': self.plan_id, 'note': self.note,
        }

    def __repr__(self):
        return (f'<CycleForecast {self.stock_code} {self.direction} '
                f'target={self.target_price} {self.status}>')
