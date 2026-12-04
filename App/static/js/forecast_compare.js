/* 周期预估「走完后的总结」—— 预估 vs 实际对比块。
 *
 * 为什么单独一个文件：盘中页(stock_live)和汇总页(stock_forecasts)是两套模板、
 * 两套表格样式，但对比块的内容完全一样。抄两份 = 以后改口径要改两处，必漏一处。
 * 块本身全内联样式，不依赖任何一边的 CSS。
 *
 * 数据来源：CycleForecast.to_dict()。段走完(seg_closed)时才有实际值 ——
 * review() 在段走完时回填 actual_*，amp_p_actual/len_p_actual 由拟合分布反算。
 */
(function (w) {
  'use strict';

  var G = '#9ca3af', D = '#374151', RED = '#b91c1c', GRN = '#15803d', BLU = '#2563eb';

  function t(v, n) { return (v == null || v === '') ? '—' : String(v).slice(5, n || 16); }
  function sgn(v, unit, digits) {
    if (v == null) return '—';
    var n = Number(v);
    return (n > 0 ? '+' : '') + n.toFixed(digits == null ? 2 : digits) + (unit || '');
  }
  // 振幅在库里是**正的幅度**（_segment_of 取了 abs），显示时按段方向补回符号
  function amp(v, dir) {
    if (v == null) return '—';
    return (dir === 'down' ? '-' : '+') + Number(v).toFixed(2) + '%';
  }
  function pTag(p) {
    return p == null ? '' : ' <span style="color:' + G + ';font-size:.72rem;">P' + p + '</span>';
  }

  /* 一行：标签 / 预估 / 实际 / 差异 */
  function row(label, projHtml, realHtml, diffHtml) {
    return '<tr>'
      + '<td style="padding:.22rem .5rem;color:' + G + ';white-space:nowrap;">' + label + '</td>'
      + '<td style="padding:.22rem .5rem;font-family:monospace;white-space:nowrap;">' + projHtml + '</td>'
      + '<td style="padding:.22rem .5rem;font-family:monospace;white-space:nowrap;">' + realHtml + '</td>'
      + '<td style="padding:.22rem .5rem;white-space:nowrap;color:' + D + ';">' + (diffHtml || '') + '</td>'
      + '</tr>';
  }

  /* 对比块本体（不含 <tr><td>），可单独嵌到任何容器里 */
  function fcCompareHtml(f) {
    var dir = f.direction, down = dir === 'down';
    var dc = down ? GRN : RED;

    // —— 振幅 ——
    var ampDiff = '';
    if (f.amp_err_pct != null) {
      var deeper = f.amp_err_pct > 0;   // 实际幅度比预估大
      ampDiff = '<span style="color:' + (deeper ? RED : G) + ';">'
        + (deeper ? '实际多走 ' : '实际少走 ') + Math.abs(f.amp_err_pct).toFixed(2) + 'pt</span>';
    }
    // —— 长度 ——
    var lenDiff = '';
    if (f.len_err_bars != null) {
      var longer = f.len_err_bars > 0;
      lenDiff = '<span style="color:' + (longer ? '#9a3412' : G) + ';">'
        + (longer ? '实际多走 ' : '实际少走 ') + Math.abs(f.len_err_bars) + ' 根</span>';
    }
    // —— 目标价：到过没有是事实，与状态无关 ——
    var hit = f.reached_at
      ? '<span style="color:' + RED + ';font-weight:700;">✓ ' + t(f.reached_at) + ' 到过 ' + f.reached_price + '</span>'
      : '<span style="color:' + G + ';">全程未触达</span>';
    var extLabel = down ? '最低' : '最高';

    var rows = ''
      + row('振幅',
            amp(f.proj_amp_pct, dir) + pTag(f.amp_p),
            '<b style="color:' + dc + ';">' + amp(f.actual_amp_pct, dir) + '</b>' + pTag(f.amp_p_actual),
            ampDiff)
      + row('长度',
            (f.proj_len_bars == null ? '—' : f.proj_len_bars + ' 根')
              + pTag(f.len_p) + ' <span style="color:' + G + ';">→ ' + t(f.proj_end_at) + '</span>',
            '<b>' + (f.actual_len_bars == null ? '—' : f.actual_len_bars + ' 根') + '</b>'
              + pTag(f.len_p_actual) + ' <span style="color:' + G + ';">→ ' + t(f.actual_extreme_at) + '</span>',
            lenDiff)
      + row('目标价',
            '<b style="color:' + dc + ';">' + (f.target_price == null ? '—' : f.target_price) + '</b>',
            extLabel + ' ' + (f.actual_extreme == null ? '—' : f.actual_extreme),
            hit);

    // 段结束了却没有实际值：段被弱段合并吸收、SignalStartIndex 没了，回填不了
    var noReal = (f.actual_amp_pct == null)
      ? '<div style="margin-top:.4rem;color:#9a3412;font-size:.74rem;white-space:normal;">'
        + '这一周期已结束，但取不到它的实际走势（多半是净振幅不足被并进了前一段）'
        + (f.status_note ? '：' + f.status_note : '') + '</div>'
      : '';

    // 结论：分位偏差直说 P 该往哪调 —— 这才是当初把 P/拟合参数一起存下来的目的
    var verdict = f.settle_verdict
      ? '<div style="margin-top:.4rem;padding:.3rem .5rem;background:#eef2ff;border-left:3px solid #4f46e5;'
        + 'border-radius:0 4px 4px 0;color:#3730a3;font-size:.76rem;white-space:normal;">结论：'
        + f.settle_verdict + '</div>'
      : '<div style="margin-top:.4rem;color:' + G + ';font-size:.74rem;">'
        + '没有拟合分布参数，算不出实际分位（老记录或当时样本不足）</div>';

    return '<div style="padding:.5rem .7rem;background:#f8fafc;border:1px solid #e5e7eb;border-radius:6px;">'
      + '<div style="font-size:.75rem;color:' + D + ';margin-bottom:.3rem;">'
      + '<b>' + (f.signal_name || '') + '</b> 这一周期已走完'
      + '<span style="color:' + G + ';">　下预估于 ' + t(f.forecast_at) + '</span></div>'
      + '<table style="border-collapse:collapse;font-size:.78rem;">'
      + '<thead><tr style="color:' + G + ';font-size:.72rem;"><th></th>'
      + '<th style="text-align:left;padding:0 .5rem;">预估</th>'
      + '<th style="text-align:left;padding:0 .5rem;color:' + BLU + ';">实际</th>'
      + '<th style="text-align:left;padding:0 .5rem;">差异</th></tr></thead>'
      + '<tbody>' + rows + '</tbody></table>'
      + noReal + (noReal ? '' : verdict) + '</div>';
  }

  /* 整行（折叠态），插在数据行后面 */
  function fcCompareRowHtml(f, colspan) {
    return '<tr class="fc-cmp" id="fc-cmp-' + f.id + '" style="display:none;">'
      + '<td colspan="' + colspan + '" style="padding:.35rem .5rem;text-align:left;font-family:inherit;'
      + 'white-space:normal;">' + fcCompareHtml(f) + '</td></tr>';
  }

  /* 复盘列里的触发器 */
  function fcCompareLink(f) {
    if (!f.seg_closed) {
      return '<span style="color:' + G + ';">周期还没走完</span>';
    }
    var brief = (f.amp_err_pct == null) ? '已走完·无实际值'
      : (sgn(f.amp_err_pct, 'pt') + ' / ' + sgn(f.len_err_bars, '根', 0));
    return '<a onclick="fcToggleCmp(' + f.id + ')" style="color:' + BLU + ';cursor:pointer;" '
      + 'title="展开预估 vs 实际对比">' + brief + ' <span id="fc-cmp-arrow-' + f.id + '">▸</span></a>';
  }

  function fcToggleCmp(id) {
    var tr = document.getElementById('fc-cmp-' + id);
    if (!tr) return;
    var open = tr.style.display === 'none';
    tr.style.display = open ? '' : 'none';
    var a = document.getElementById('fc-cmp-arrow-' + id);
    if (a) a.textContent = open ? '▾' : '▸';
  }

  w.fcCompareHtml = fcCompareHtml;
  w.fcCompareRowHtml = fcCompareRowHtml;
  w.fcCompareLink = fcCompareLink;
  w.fcToggleCmp = fcToggleCmp;
})(window);
