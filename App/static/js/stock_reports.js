// 个股分析报告卡片（templates/data/_stock_reports_panel.html）。只读展示，入库走脚本。
(function () {
  const panel = document.getElementById('stockReportsPanel');
  if (!panel) return;
  const code = panel.dataset.code;
  const hint = document.getElementById('srHint');
  const list = document.getElementById('srList');
  if (!code) { panel.style.display = 'none'; return; }

  const VERDICT_STYLE = {
    severely_over: 'background:#fee2e2;color:#b91c1c;',
    over: 'background:#ffedd5;color:#c2410c;',
    fair: 'background:#e0f2fe;color:#0369a1;',
    under: 'background:#dcfce7;color:#15803d;',
    severely_under: 'background:#bbf7d0;color:#166534;',
  };

  const esc = s => String(s ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const num = v => (v == null ? '—' : (+v).toFixed(2));
  // A 股习惯：涨红跌绿
  const pct = (a, b) => {
    if (a == null || b == null || !b) return '';
    const p = (a / b - 1) * 100;
    const color = p >= 0 ? '#b91c1c' : '#15803d';
    return `<span style="color:${color};">${p >= 0 ? '+' : ''}${p.toFixed(1)}%</span>`;
  };

  function renderMd(md) {
    const html = window.marked ? marked.parse(md || '') : `<pre>${esc(md)}</pre>`;
    const safe = window.DOMPurify ? DOMPurify.sanitize(html) : esc(md);
    const box = document.createElement('div');
    box.innerHTML = safe;
    box.querySelectorAll('a').forEach(a => { a.target = '_blank'; a.rel = 'noopener'; });
    return box.innerHTML;
  }

  function rowHtml(r, cur, curDate, i) {
    const v = r.verdict ? `<span class="sr-tag" style="${VERDICT_STYLE[r.verdict] || ''}">${esc(r.verdict_label)}</span>` : '';
    const retro = r.is_retrospective
      ? '<span class="sr-tag" style="background:#f3e8ff;color:#7e22ce;" title="写报告时已知该日之后的走势，校准统计时剔除">回溯</span>' : '';
    const fair = r.fair_mid != null
      ? `合理 ${num(r.fair_low)} ~ <b>${num(r.fair_mid)}</b> ~ ${num(r.fair_high)}` : '';
    const then = r.price_at != null ? `当时 ${num(r.price_at)}` : '';
    // 当时价 → 现价：这次判断之后实际走了多少
    const since = (r.price_at != null && cur != null && curDate && curDate > r.as_of_date)
      ? `→ 现 ${num(cur)} ${pct(cur, r.price_at)}` : '';
    const vsMid = (r.fair_mid != null && cur != null)
      ? `<span class="sr-num" title="现价相对该报告中性价的偏离">现价 vs 中性 ${pct(cur, r.fair_mid)}</span>` : '';
    const srcs = (r.sources || []).length
      ? '<div style="margin-top:.8rem;font-size:.78rem;color:#6b7280;">来源：' +
        r.sources.map(s => `<a href="${esc(s.url)}" target="_blank" rel="noopener" style="color:#2563eb;margin-right:.6rem;">${esc(s.title || s.url)}</a>`).join('') + '</div>'
      : '';
    const meta = `<div style="font-size:.75rem;color:#9ca3af;margin-bottom:.6rem;">分析时点 ${esc(r.as_of_date)}` +
      (r.basis_report ? ` · 依据 ${esc(r.basis_report)}` : '') +
      ` · 入库 ${esc(r.created_at)}` + (r.author ? ` · ${esc(r.author)}` : '') + '</div>';
    return `
      <div class="sr-row" data-i="${i}">
        <span class="sr-num" style="font-weight:600;">${esc(r.as_of_date)}</span>${retro}${v}
        <span style="font-weight:600;color:#111827;">${esc(r.title)}</span>
        <span class="sr-num">${then} ${since}</span>
        <span class="sr-num">${fair}</span>
        ${vsMid}
        <span style="flex:1"></span>
        <span class="sr-caret" style="color:#9ca3af;font-size:.8rem;">展开 ▾</span>
      </div>
      ${r.summary ? `<div style="font-size:.8rem;color:#4b5563;padding:.25rem .7rem 0;">${esc(r.summary)}</div>` : ''}
      <div class="sr-body" id="srBody${i}">${meta}<div class="sr-md">${renderMd(r.content_md)}</div>${srcs}</div>`;
  }

  // 结论配色：与列表标签同色系；文字一律用墨色，颜色只在标记/区间上
  const VERDICT_COLOR = {
    severely_over: '#b91c1c', over: '#ea580c', fair: '#0369a1',
    under: '#16a34a', severely_under: '#166534',
  };
  const rgba = (hex, a) => {
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${n >> 16},${(n >> 8) & 255},${n & 255},${a})`;
  };

  function toggleBody(i, forceOpen, noScroll) {
    const body = document.getElementById('srBody' + i);
    const row = list.querySelector(`.sr-row[data-i="${i}"]`);
    if (!body || !row) return;
    const open = forceOpen ?? body.style.display !== 'block';
    body.style.display = open ? 'block' : 'none';
    row.querySelector('.sr-caret').textContent = open ? '收起 ▴' : '展开 ▾';
    if (forceOpen && !noScroll) row.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  // 日收盘线 + 每份报告的合理区间（从分析日画到下一份报告/最新一天）+ 分析日价格点
  function drawChart(reports, prices) {
    const el = document.getElementById('srChart');
    if (!window.Plotly || !prices.length) return;
    el.style.display = 'block';
    document.getElementById('srKey').style.display = 'block';
    const lastDate = prices[prices.length - 1].date;
    const traces = [{
      x: prices.map(p => p.date), y: prices.map(p => p.close),
      type: 'scatter', mode: 'lines', line: { color: '#4b5563', width: 2 },
      hovertemplate: '%{x}<br>收盘 %{y:.2f}<extra></extra>',
    }];
    const annotations = [];
    // reports 按 as_of 倒序：第 i 份的区间画到第 i-1 份（更新的那份）开始
    reports.forEach((r, i) => {
      const c = VERDICT_COLOR[r.verdict] || '#6b7280';
      const s = r.as_of_date;
      // 最新一份往后画 45 天（作为接下来的合理区间参考），且至少画到最新 K 线
      const fwd = new Date(new Date(s).getTime() + 45 * 864e5).toISOString().slice(0, 10);
      const e = i > 0 ? reports[i - 1].as_of_date : (lastDate > fwd ? lastDate : fwd);
      if (r.fair_low != null && r.fair_high != null) {
        traces.push({
          x: [s, e, e, s, s], y: [r.fair_low, r.fair_low, r.fair_high, r.fair_high, r.fair_low],
          type: 'scatter', mode: 'lines', fill: 'toself', fillcolor: rgba(c, .1),
          line: { width: 0 }, hoverinfo: 'skip',
        });
        // 区间上下沿：细实线，可悬停（色带本身不响应悬停）
        [['上沿', r.fair_high], ['下沿', r.fair_low]].forEach(([k, y]) => traces.push({
          x: [s, e], y: [y, y], type: 'scatter', mode: 'lines',
          line: { color: rgba(c, .55), width: 1 },
          hovertemplate: `${r.as_of_date} 报告<br>合理区间${k} ${num(y)}（${num(r.fair_low)} ~ ${num(r.fair_high)}）<extra></extra>`,
        }));
      }
      // 安全边际价（买入价上限）：绿色点线，与日K查看器同色
      if (r.buy_below != null) {
        const mos = r.mos_required != null ? `（要求边际 ${Math.round(r.mos_required * 100)}%）` : '';
        traces.push({
          x: [s, e], y: [r.buy_below, r.buy_below], type: 'scatter', mode: 'lines',
          line: { color: '#15803d', width: 2, dash: 'dot' },
          hovertemplate: `${r.as_of_date} 报告<br>安全边际价 ${num(r.buy_below)}${mos}<extra></extra>`,
        });
      }
      // 最新一份：右端标出数值 + 距现价，一眼看到现在离各价位多远
      if (i === 0) {
        const last = prices[prices.length - 1].close;
        const d = y => (last ? `（${y >= last ? '+' : ''}${((y - last) / last * 100).toFixed(1)}%）` : '');
        [['合理上沿', r.fair_high, rgba(c, .85)], ['中性价', r.fair_mid, c], ['合理下沿', r.fair_low, rgba(c, .85)],
         ['安全边际价', r.buy_below, '#15803d']].forEach(([k, y, col]) => {
          if (y == null) return;
          annotations.push({
            x: e, y, xanchor: 'left', yanchor: 'middle', showarrow: false,
            text: `${k} ${num(y)}${d(y)}`, font: { size: 10, color: '#fff' },
            bgcolor: col, borderpad: 2, opacity: .92,
          });
        });
      }
      if (r.fair_mid != null) {
        traces.push({
          x: [s, e], y: [r.fair_mid, r.fair_mid], type: 'scatter', mode: 'lines',
          line: { color: c, width: 2, dash: 'dash' },
          hovertemplate: `${r.as_of_date} 报告<br>中性 ${num(r.fair_mid)}（${num(r.fair_low)} ~ ${num(r.fair_high)}）<extra></extra>`,
        });
      }
      if (r.price_at != null) {
        traces.push({
          x: [s], y: [r.price_at], type: 'scatter', mode: 'markers', customdata: [i],
          marker: { size: 12, color: c, symbol: r.is_retrospective ? 'diamond' : 'circle',
                    line: { color: '#fff', width: 2 } },
          hovertemplate: `<b>${esc(r.title)}</b><br>${r.as_of_date} · ${esc(r.verdict_label || '')}` +
            (r.is_retrospective ? '（回溯）' : '') +
            `<br>当时 ${num(r.price_at)} · 中性 ${num(r.fair_mid)}<br>点击查看全文<extra></extra>`,
        });
        annotations.push({
          x: s, y: r.price_at, text: esc(r.verdict_label || '') + (r.is_retrospective ? '·回溯' : ''),
          showarrow: true, arrowhead: 0, arrowcolor: c, ax: 0, ay: -26,
          font: { size: 11, color: '#374151' }, bgcolor: '#fff', bordercolor: c, borderpad: 2,
        });
      }
    });
    Plotly.newPlot(el, traces, {
      margin: { l: 50, r: 170, t: 34, b: 36 }, showlegend: false, hovermode: 'closest',
      xaxis: { type: 'date', gridcolor: '#f3f4f6', linecolor: '#e5e7eb' },
      yaxis: { title: { text: '元', font: { size: 11, color: '#6b7280' } },
               gridcolor: '#f3f4f6', zeroline: false },
      annotations, plot_bgcolor: '#fff', paper_bgcolor: '#fff',
      font: { size: 11, color: '#6b7280' },
    }, { displayModeBar: false, responsive: true });
    el.on('plotly_click', ev => {
      const p = ev.points && ev.points[0];
      if (p && p.customdata != null) toggleBody(p.customdata, true);
    });
  }

  // Plotly 在页面主脚本里、排在本卡片之后加载：等整页 load 完再画
  const whenLoaded = fn => (document.readyState === 'complete'
    ? fn() : window.addEventListener('load', fn, { once: true }));

  let url = `/stock/api/${encodeURIComponent(code)}/reports`;
  if (panel.dataset.viewMode === 'replay') {
    const asOf = new URLSearchParams(location.search).get('as_of') || sessionStorage.getItem('stockReplayAsOf');
    if (asOf) url += '?as_of=' + encodeURIComponent(asOf.slice(0, 10));
  }

  fetch(url).then(r => {
    if (!r.ok) throw new Error(`HTTP ${r.status}` + (r.status === 404 ? '（接口未注册，服务需重启）' : ''));
    return r.json();
  }).then(j => {
    if (!j.success) throw new Error(j.message || '读取失败');
    const { reports, current_price: cur, price_date: curDate } = j.data;
    if (!reports.length) {
      hint.textContent = '暂无报告 —— 在对话里让 Claude 分析后入库（scripts/Others/save_stock_report.py）';
      return;
    }
    hint.textContent = `共 ${reports.length} 份` + (cur != null ? ` · 现价 ${num(cur)}（${curDate}）` : '');
    list.innerHTML = reports.map((r, i) => rowHtml(r, cur, curDate, i)).join('');
    list.querySelectorAll('.sr-row').forEach(row => {
      row.addEventListener('click', e => {
        if (e.target.closest('a')) return;
        toggleBody(row.dataset.i);
      });
    });
    whenLoaded(() => drawChart(reports, j.data.prices || []));
    // 独立的「分析报告」标签页：默认展开最新一份全文
    if (panel.dataset.expandFirst === '1') toggleBody(0, true, true);
  }).catch(e => { hint.textContent = '读取失败：' + e.message; hint.style.color = '#b91c1c'; });
})();
