# -*- coding: utf-8 -*-
"""市场维度（A 股 / 美股）的最小抽象：认代码、15m 时点、时区。

美股数据线与 A 股完全隔离（data/us/...），这里只负责「这只代码属于哪个市场、
那个市场的 15m K 线一天有哪些收盘时点、现在那边几点」。
美股一律用美东时间（ET）：K 线、预估时间、交易日全部按 ET 记，不换算成北京时间。
"""
from __future__ import annotations

import re
from datetime import datetime

# 1~5 个字母（可带 .B 这类股份类别后缀）或指数 .SPX，可带 US. 前缀。
# 限 5 个字母：/stock/<code> 路径式会接住 reports 这类单词，不能当成代码。
_US_CODE_RE = re.compile(r'^(?:US\.)?(?:\.[A-Z]{2,5}|[A-Z]{1,5}(?:\.[A-Z])?)$')

A_BAR_TIMES = ('09:45', '10:00', '10:15', '10:30', '10:45', '11:00', '11:15', '11:30',
               '13:15', '13:30', '13:45', '14:00', '14:15', '14:30', '14:45', '15:00')
US_BAR_TIMES = tuple(f'{h:02d}:{m:02d}' for h, m in
                     [(9, 45)] + [(h, m) for h in range(10, 16) for m in (0, 15, 30, 45)] + [(16, 0)])

US_TZ = 'America/New_York'


def us_symbol(raw) -> str | None:
    """美股代码 → 规整后的 symbol（去 US. 前缀、大写）；不是美股返回 None。"""
    s = (raw or '').strip().upper() if isinstance(raw, str) else ''
    if not s or re.match(r'^(SH|SZ|BJ)\d{6}$', s) or re.match(r'^BK\d', s):
        return None
    if not _US_CODE_RE.match(s):
        return None
    return s[3:] if s.startswith('US.') else s


def is_us(code) -> bool:
    return us_symbol(code) is not None


def market_of(code) -> str:
    return 'US' if is_us(code) else 'CN'


def bar_times(code) -> tuple:
    return US_BAR_TIMES if is_us(code) else A_BAR_TIMES


def now_for(code) -> datetime:
    """该市场的「现在」（naive）。美股 = 美东时间，A 股 = 本机时间。"""
    if is_us(code):
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(US_TZ)).replace(tzinfo=None)
    return datetime.now()
