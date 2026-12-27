# -*- coding: utf-8 -*-
"""观察池的下载 / 上传。

下载的 Excel 主表列名与导入格式一致，改完可以直接传回来；多出的「估值日期」「待重估原因」列和
「估值历史」表只供查看，上传时忽略（也靠「估值日期」这一列认出是本页下载的文件，见 import_workbook）。
上传先预览（整个导入跑一遍再回滚），确认后才写入；写入前把当前数据存一份到 data/watch_pool_backup/。
"""
import io
import json
import re
from datetime import date, datetime
from pathlib import Path

from App.models.evaluation.WatchPool import WatchPool, WatchPoolValuation, ensure_tables
from App.services.watch_pool_service import EXPORT_MARK, HEADERS, HISTORY_SHEET, import_workbook, load_page

MAX_SIZE = 10 * 1024 * 1024
_PCT = {'安全边际', '距52周高点', '距买入价上限', '最低折扣', '最高折扣'}
_LONG = {'核心护城河/竞争优势', '长期增长观察点', '主要研究风险/待验证事项', '个人研究备注', '当时的备注'}
_BAD_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _put(ws, r, c, v):
    if v is None:
        return
    cell = ws.cell(r, c)
    if isinstance(v, str):
        cell.value = _BAD_CHARS.sub('', v.replace('\r\n', '\n'))
        cell.data_type = 's'                       # 以 = 开头的备注是文字，不是公式
    else:
        cell.value = v


def _table(ws, intro, rows, start_bold=True):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    for i, t in enumerate(intro, 1):
        _put(ws, i, 1, t)
    top = len(intro) + 1
    for i, row in enumerate(rows):
        for j, v in enumerate(row, 1):
            _put(ws, top + i, j, v)
    if not rows:
        return
    head = rows[0]
    if start_bold:
        for j in range(1, len(head) + 1):
            c = ws.cell(top, j)
            c.font, c.fill = Font(bold=True), PatternFill('solid', fgColor='E0E7FF')
            c.alignment = Alignment(wrap_text=True, vertical='center')
        ws.freeze_panes = ws.cell(top + 1, 1)
    for j, h in enumerate(head, 1):
        long = h in _LONG
        ws.column_dimensions[get_column_letter(j)].width = 40 if long else 14
        for i in range(top + 1, top + len(rows)):
            c = ws.cell(i, j)
            if h in _PCT:
                c.number_format = '0.0%'
            elif isinstance(c.value, (date, datetime)):
                c.number_format = 'yyyy-mm-dd'
            if long:
                c.alignment = Alignment(wrap_text=True, vertical='top')


def _pe(v):
    """PE 存的是文字（可能是「亏损」），能转数字的写成数字，方便在 Excel 里排序。"""
    try:
        x = float(v)
        return int(x) if x.is_integer() else x
    except (TypeError, ValueError):
        return v


def build() -> bytes:
    from openpyxl import Workbook
    d = load_page()
    if not d['rows']:
        raise ValueError('观察池里没有公司')
    main = d['sheets'][0] if d['sheets'] else {'name': '观察池', 'intro': []}
    wb = Workbook()
    ws = wb.active
    ws.title = main['name']
    rows = [[*HEADERS, EXPORT_MARK, '待重估原因']]
    for r in d['rows']:
        line = {**r, 'pe_ttm': _pe(r['pe_ttm']), 'price_date': r['price_date'] and date.fromisoformat(r['price_date'])}
        rows.append([line[f] for f in HEADERS.values()] + [r['val_date'] and date.fromisoformat(r['val_date']), r['due']])
    _table(ws, main['intro'], rows)
    for s in d['sheets'][1:]:
        head = s['rows'][0] if s['rows'] else []
        _table(wb.create_sheet(s['name']), s['intro'], s['rows'], start_bold=len(head) > 2)

    names = {x.stock_code.split('/')[0].strip().upper(): x.company for x in WatchPool.query.all()}
    hist = [['公司', '代码', '估值日期', '类型', '合理价值', '买入价上限', '买入价下限', '当时现价', '当时的备注']]
    for v in WatchPoolValuation.query.order_by(WatchPoolValuation.code, WatchPoolValuation.id).all():
        hist.append([names.get(v.code), v.code, v.val_date, v.kind, v.fair_value, v.buy_high, v.buy_low, v.price, v.notes])
    _table(wb.create_sheet(HISTORY_SHEET), [], hist)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _backup_dir() -> Path:
    from config import Config
    return Path(Config.get_project_root()) / 'data' / 'watch_pool_backup'


def _backup():
    """→ 备份文件名；池子是空的就没什么可备份。"""
    ensure_tables()
    if not WatchPool.query.filter(WatchPool.deleted_at.is_(None)).first():
        return None
    p = _backup_dir() / f'观察池_{datetime.now():%Y%m%d_%H%M%S}.xlsx'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(build())
    return p.name


def upload(file, confirm: bool) -> dict:
    """file: werkzeug FileStorage。confirm=False 只预览不写库。"""
    if file is None or not file.filename:
        raise ValueError('请选择文件')
    name = re.split(r'[\\/]', file.filename)[-1][-200:]
    if not name.lower().endswith('.xlsx'):
        raise ValueError('只支持 .xlsx 文件（旧的 .xls 请在 Excel 里另存为 .xlsx）')
    data = file.read(MAX_SIZE + 1)
    if len(data) > MAX_SIZE:
        raise ValueError('文件超过 10 MB')
    from zipfile import BadZipFile
    try:
        backup = _backup() if confirm else None
        res = import_workbook(io.BytesIO(data), name=name, dry_run=not confirm)
    except (BadZipFile, KeyError, OSError) as e:
        raise ValueError(f'文件打不开，可能已损坏或不是真正的 Excel：{e}')
    return {**res, 'file': name, 'backup': backup}
