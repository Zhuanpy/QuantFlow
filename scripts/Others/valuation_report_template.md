# 财报季估值报告模板

> 用途：用户说「分析 XX 某期财报的估值并入库」时，Claude 按此结构写报告，
> 入库后在日线查看器（/daily_viewer?stock=XX）的估值带、报价栏、财报详情里展示。

## 流程

1. **底稿**：`python scripts/Others/financial_pack.py <code> [--as-of YYYY-MM-DD]`
   拿到多期指标、单季值、TTM EPS、现价、历史 PE/PB 分位、发布后股价反应、原文 PDF 链接。
   回溯某个过去时点就加 `--as-of`，只用当时已公告的数据；这种报告 meta 里 `is_retrospective: true`。
2. **读原文**：至少看最新一期的管理层讨论、主营构成、毛利率变化原因、非经常性损益、
   现金流与应收/存货变化；必要时联网查行业价格与同行估值。数字以财报原文/底稿为准，不凭记忆。
3. **写报告**（下面的结构）→ 存成 report.md + meta.json → `python scripts/Others/save_stock_report.py --file report.md --meta meta.json`

## 报告结构（report.md）

```
# <股票名> <报告期名> 后估值：<一句话结论>

## 1. 这一期发生了什么
- 营收/净利（累计与单季）、同比环比，和上一期相比的拐点
- 利润质量：扣非 vs 归母、经营现金流 vs 净利润、毛利率变化及原因
- 一次性因素（减值、资产处置、政府补助等）

## 2. 盈利的可持续水平
- 下一年/正常化 EPS 的估计，写清楚假设（量、价、毛利率、费用率）
- 给出 悲观 / 中性 / 乐观 三档

## 3. 估值方法（至少两种，互相校验）
- 相对估值：自身历史 PE/PB 分位（底稿给出）、同行可比
- 绝对估值或资产锚：DCF / PB-ROE / 重置成本 等，视行业而定
- 周期股、亏损股不要用当期 PE 直接乘；说明为什么选这个方法

## 4. 合理区间
| 档位 | 每股价值 | 依据 |
|---|---|---|
| 下沿 fair_low  | | 悲观 EPS × 合理倍数 / 资产锚 |
| 中性 fair_mid  | | |
| 上沿 fair_high | | |

## 5. 安全边际
- 要求的安全边际 mos_required（逐只定）：
  - 确定性高、现金流稳的龙头：15%~25%
  - 一般成长 / 竞争格局在变：25%~35%
  - 周期股、亏损或刚扭亏、高杠杆、信息不透明：35%~50%
- 买入价上限 buy_below = fair_mid × (1 − mos_required)
- 当前价相对中性价的边际 = (fair_mid − 现价) / fair_mid

## 6. 结论与触发条件
- 现价落在哪一档、verdict
- 什么情况下这份估值要作废/上调/下调（下一期财报看什么指标）

## 7. 主要风险
```

## meta.json

```json
{
  "stock_code": "002812",
  "title": "2026三季报后估值：……",
  "as_of_date": "2026-11-26",
  "report_period": "2026-09-30",
  "basis_report": "2026三季报 + 2025年报",
  "fair_low": 0, "fair_mid": 0, "fair_high": 0,
  "mos_required": 0.3,
  "mos_reason": "为什么是这个比例（一句话）",
  "verdict": "fair",
  "is_retrospective": false,
  "summary": "一句话结论",
  "sources": [{"title": "2026年三季度报告", "url": "http://static.cninfo.com.cn/..."}],
  "author": "claude-opus-5-5"
}
```

`buy_below` 不填会按 `fair_mid × (1 − mos_required)` 自动算；`price_at` 不填取 as_of 当天本地收盘。
`verdict` 是**写报告当时**的判断（供日后回测）；页面上的「低估/合理/高估」按现价实时重算。
