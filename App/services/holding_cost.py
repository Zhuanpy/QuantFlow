"""持仓摊薄成本：与券商账户的「成本价 / 持仓盈亏」同口径。

本轮持仓（从空仓第一次买入算起，清仓即归零）里：
    总成本 = 买入实付合计 − 卖出实收合计      成本价 = 总成本 / 剩余股数
所以中途亏损卖出的部分会抬高剩余持仓的成本，和只看剩余批次买入价的 FIFO 不同。
"""

BUY_TYPES = ('buy', 'buy_back', 'cover')
SELL_TYPES = ('sell', 'short')

# 没有任何实际费用可参考时的估算：佣金万2.5（最低 5 元）+ 过户费 0.001% + 卖出印花税 0.05%
_COMMISSION, _COMMISSION_MIN, _TRANSFER, _STAMP = 0.00025, 5.0, 0.00001, 0.0005


def _fee(rec):
    """(成交额, 实际费用)；发生金额缺失或恰好等于成交额（导入时还没有费用）→ 费用为 None。"""
    amount = float(rec.price or 0) * int(rec.quantity or 0)
    if rec.net_amount is None:
        return amount, None
    net = abs(float(rec.net_amount))
    fee = net - amount if (rec.trade_type or '').lower() in BUY_TYPES else amount - net
    return amount, (fee if fee > 0.005 else None)


def diluted_position(recs):
    """按时间升序的成交记录 → {quantity, total_cost, cost_price}；空仓返回 None。

    没有对应买入的卖出（记录开始前的老仓）忽略，与 fifo_lots 一致。
    """
    rates = {}
    for r in recs:                      # 同一只股票、同方向最近一次的实际费率，用来补缺费用的成交
        amount, fee = _fee(r)
        if fee is not None and amount > 0:
            rates[(r.trade_type or '').lower() in BUY_TYPES] = fee / amount

    qty, total = 0, 0.0
    for r in recs:
        q, side = int(r.quantity or 0), (r.trade_type or '').lower()
        is_buy = side in BUY_TYPES
        if q <= 0 or not (is_buy or side in SELL_TYPES):
            continue
        amount, fee = _fee(r)
        if fee is None:
            if is_buy in rates:
                fee = amount * rates[is_buy]
            else:
                fee = max(amount * _COMMISSION, _COMMISSION_MIN) + amount * _TRANSFER
                fee += 0 if is_buy else amount * _STAMP
        if is_buy:
            qty += q
            total += amount + fee
        else:
            qty -= q
            total -= amount - fee
            if qty <= 0:                # 清仓，本轮结束
                qty, total = 0, 0.0
    if qty <= 0:
        return None
    return {'quantity': qty, 'total_cost': round(total, 2), 'cost_price': round(total / qty, 4)}
