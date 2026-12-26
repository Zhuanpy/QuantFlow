"""经验分位：周期振幅 / 长度预估用历史样本的实际分位，不再假设正态分布。

用 (n+1)·p 插值（Weibull）：样本独立同分布时，下一次超过 P90 的概率正好是 10%。
振幅右偏，正态拟合会低估大跌：P90 实际被跌破 16.8%，本方法 14.2%（2026-12 用 912 只回测；
剩下的偏差来自 2026 年普遍跌得更深，2025 下半年两者分别为 11.0% / 8.4%）。
前端同口径实现：stock_live.html 的 qAt / pOf，改这里要一起改。
"""
import json


def quantile_at(samples, p):
    """分位 p(0~1) → 数值。样本撑不到那么高的分位时取最大/最小样本，不外推。"""
    s = sorted(float(v) for v in (samples if samples is not None else []) if v is not None)
    if not s:
        return None
    n = len(s)
    h = min(max((n + 1) * float(p), 1.0), float(n))
    k = int(h)
    return s[k - 1] + (h - k) * (s[min(k, n - 1)] - s[k - 1])


def percentile_of(samples, x):
    """数值 → 分位(1~99)，quantile_at 的逆运算。"""
    s = sorted(float(v) for v in (samples if samples is not None else []) if v is not None)
    if not s or x is None:
        return None
    x, n = float(x), len(s)
    if x < s[0]:
        return 1
    if x > s[-1]:
        return 99
    k = sum(1 for v in s if v <= x)          # s[k-1] <= x < s[k]
    h = k + ((x - s[k - 1]) / (s[k] - s[k - 1]) if k < n else 0)
    return int(min(99, max(1, h / (n + 1) * 100 + 0.5)))


def dump_samples(samples):
    """入库用的紧凑 JSON；空或非法返回 None。"""
    if not isinstance(samples, (list, tuple)):
        return None
    try:
        vals = [round(float(v), 2) for v in samples if v is not None][-200:]
    except (TypeError, ValueError):
        return None
    return json.dumps(vals, separators=(',', ':')) if vals else None


def load_samples(text):
    try:
        v = json.loads(text) if text else None
    except ValueError:
        return None
    return v if isinstance(v, list) and v else None
