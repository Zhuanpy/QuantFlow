"""全站导航单一配置：顶部导航(base.html)与首页(index.html)都从这里生成。

新增页面只改 NAV_SECTIONS 一处。结构：分区 → 小组 → 页面。
页面字段：
    endpoint  Flask endpoint
    label     显示名
    params    可选，url_for 额外参数；同时参与「当前页」高亮匹配（如 tab='track'）
    real      可选，实盘类入口用醒目色
    pin       可选，首页「常用」区入口，数值为排序
"""
from flask import request, url_for
from werkzeug.routing import BuildError

NAV_SECTIONS = [
    {
        'key': 'acquire', 'title': '数据获取', 'accent': '#2563eb',
        'desc': '行情 / 基金 / 美股原始数据下载与每日任务',
        'groups': [
            {'title': None, 'links': [
                {'endpoint': 'dl_bp.dl', 'label': '股票数据下载'},
                {'endpoint': 'dl_funds_awkward_bp.download_funds_awake_index', 'label': '基金数据下载'},
                {'endpoint': 'us_data.us_stocks_page', 'label': '美股股票管理'},
                {'endpoint': 'us_data.us_data_page', 'label': '美股数据维护'},
                {'endpoint': 'data_bp.record_stock_minute', 'label': '股票分钟数据记录'},
                {'endpoint': 'task_status.task_status_page', 'label': '每日任务状态看板'},
            ]},
        ],
    },
    {
        'key': 'process', 'title': '数据处理', 'accent': '#0891b2',
        'desc': '重采样、完整性检测、基础数据维护',
        'groups': [
            {'title': '处理 / 检测', 'links': [
                {'endpoint': 'process_data.process_15m_data_page', 'label': '15分钟数据处理'},
                {'endpoint': 'stock_detail_bp.stock_onemin_check_page', 'label': '1分钟完整性检测'},
                {'endpoint': 'daily_viewer.daily_viewer_page', 'label': '日线数据查看器'},
            ]},
            {'title': '基础数据管理', 'links': [
                {'endpoint': 'data_bp.stock_classification', 'label': '股票分类管理'},
                {'endpoint': 'data_bp.stock_market_data', 'label': '股票市场数据管理'},
                {'endpoint': 'board_data.page', 'label': '板块数据管理'},
            ]},
        ],
    },
    {
        'key': 'analysis', 'title': '分析研判', 'accent': '#d97706',
        'desc': '板块热点、个股筛选打分、资讯',
        'groups': [
            {'title': '板块', 'links': [
                {'endpoint': 'board_data.board_hot_page', 'label': '🔥 近期热点', 'pin': 1},
                {'endpoint': 'board_data.board_hot_page', 'label': '📈 热度追踪', 'params': {'tab': 'track'}},
                {'endpoint': 'board_pool.page', 'label': '🎯 候选池(L1)'},
                {'endpoint': 'board_overview.page', 'label': '板块整体预览'},
                {'endpoint': 'board_trend.page', 'label': '板块趋势打分'},
                {'endpoint': 'board_pref.page', 'label': '板块偏好评分'},
            ]},
            {'title': '个股', 'links': [
                {'endpoint': 'screener.page', 'label': '个股筛选(当前)', 'pin': 2},
                {'endpoint': 'screener.page_history', 'label': '个股筛选(历史)'},
                {'endpoint': 'stock_stats.page', 'label': '个股统计列表'},
                {'endpoint': 'stock_trend.page', 'label': '个股打分历史'},
                {'endpoint': 'compare_bp.compare_page', 'label': '多标的对比分析'},
                {'endpoint': 'watch_pool.page', 'label': '📚 长期研究观察池'},
            ]},
            {'title': '资讯 / 美股', 'links': [
                {'endpoint': 'news_hotspots_bp.hotspots_page', 'label': '新闻热点话题'},
                {'endpoint': 'us_data.us_profile_page', 'label': '🇺🇸 美股档案 SPCX'},
                {'endpoint': 'superinvestor.page', 'label': '🧭 大佬持仓追踪'},
            ]},
        ],
    },
    {
        'key': 'model', 'title': '模型', 'accent': '#7c3aed',
        'desc': 'RNN 模型数据、训练与预测',
        'groups': [
            {'title': None, 'links': [
                {'endpoint': 'RnnData.rnn_data_page', 'label': '模型数据'},
                {'endpoint': 'rnn_strategies_bp.training_page', 'label': '模型训练'},
                {'endpoint': 'rnn_strategies_bp.prediction_page', 'label': '模型预测'},
            ]},
        ],
    },
    {
        'key': 'trade', 'title': '交易', 'accent': '#059669',
        'desc': '股票池、预估、模拟/实盘与复盘',
        'groups': [
            {'title': '计划', 'links': [
                {'endpoint': 'stock_pool.stock_pool_page', 'label': '股票池管理', 'pin': 3},
                {'endpoint': 'stock_detail_bp.forecasts_page', 'label': '📐 我的预估', 'pin': 4},
                {'endpoint': 'trade_rules.rules_page', 'label': '📏 交易规则'},
                {'endpoint': 'trade_plan.trade_page', 'label': '交易管理'},
            ]},
            {'title': '执行', 'links': [
                {'endpoint': 'trade_plan.simulate_trade_page', 'label': '模拟交易'},
                {'endpoint': 'trade_plan.real_trade_page', 'label': '实盘交易', 'real': True, 'pin': 5},
            ]},
            {'title': '复盘', 'links': [
                {'endpoint': 'trade_plan.trade_statistics_page', 'label': '历史交易统计'},
                {'endpoint': 'trade_plan.trade_reasons_page', 'label': '交易理由复盘'},
            ]},
        ],
    },
]

# 不进主流程的辅助入口（页脚 / 首页底部）
NAV_EXTRA = [
    {'endpoint': 'issue_bp.issues', 'label': '问题与解决方案'},
]


def _match_score(item, endpoint, args):
    """当前请求与某页面的匹配度：endpoint 不同返回 -1；params 全部吻合时按 params 个数计分。"""
    if item['endpoint'] != endpoint:
        return -1
    params = item.get('params') or {}
    for k, v in params.items():
        if args.get(k) != str(v):
            return -1
    return len(params)


def _build(item):
    """生成链接；endpoint 未注册（蓝图导入失败）时返回 None，整项跳过而不是整页 500。"""
    try:
        href = url_for(item['endpoint'], **(item.get('params') or {}))
    except BuildError:
        return None
    return {'label': item['label'], 'href': href, 'real': item.get('real', False), 'pin': item.get('pin'),
            'endpoint': item['endpoint'], 'params': item.get('params') or {}, 'active': False}


def build_nav():
    """按当前请求生成可渲染的导航结构，标出当前页与所属分区。"""
    endpoint = request.endpoint if request else None
    args = request.args if request else {}

    sections, pinned, best, best_score = [], [], None, -1
    for sec in NAV_SECTIONS:
        groups = []
        for grp in sec['groups']:
            items = []
            for raw in grp['links']:
                it = _build(raw)
                if it is None:
                    continue
                s = _match_score(raw, endpoint, args)
                if s > best_score:
                    best, best_score = (it, sec['key']), s
                items.append(it)
                if it['pin']:
                    pinned.append(it)
            if items:
                groups.append({'title': grp['title'], 'links': items})
        if groups:
            sections.append({'key': sec['key'], 'title': sec['title'], 'accent': sec['accent'],
                             'desc': sec['desc'], 'groups': groups, 'active': False})

    if best:
        best[0]['active'] = True
        for sec in sections:
            if sec['key'] == best[1]:
                sec['active'] = True

    extra = [it for it in (_build(x) for x in NAV_EXTRA) if it]
    for it in extra:
        if it['endpoint'] == endpoint:
            it['active'] = True
    pinned.sort(key=lambda x: x['pin'])
    return sections, extra, pinned


def register_nav(app):
    @app.context_processor
    def _inject_nav():
        sections, extra, pinned = build_nav()
        return {'nav_sections': sections, 'nav_extra': extra, 'nav_pinned': pinned}
