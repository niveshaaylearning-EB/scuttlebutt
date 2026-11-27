// Brand tracker charts (Chart.js). One axis per chart, thin 2px lines, a crosshair + tooltip on hover, a legend,
// end-of-line labels when there are 4 lines or fewer, and a table of the same numbers under every chart.
window.SBChart = (function () {
  // categorical order (dataviz reference palette); dark mode uses lighter steps of the same hues, so the marks keep
  // their contrast on the dark card. "Other" is neutral grey. Colours are taken when a chart is drawn.
  const DARK = document.documentElement.dataset.theme === 'dark';
  const SLOTS = DARK ? ['#5b9cf0', '#f2875a', '#2fc48e', '#f2b42a', '#ef94b6', '#45b045', '#8f80f0', '#f06b69']
    : ['#2a78d6', '#eb6834', '#1baf7a', '#eda100', '#e87ba4', '#008300', '#6250d6', '#e34948'];
  const OTHER = DARK ? '#8d97a9' : '#898781';
  const INK = DARK ? { primary: '#eef0f4', secondary: '#b9c0cc', muted: '#8d97a9', grid: '#263040', axis: '#3b4556' }
    : { primary: '#0b0b0b', secondary: '#52514e', muted: '#898781', grid: '#e1e0d9', axis: '#c3c2b7' };
  const TIP = DARK ? '#1c2330' : '#fff';
  const RING = DARK ? '#161c26' : '#fcfcfb';

  // colour follows the entity: the page passes its company + peers in a fixed order
  function colorMap(order) {
    const m = {};
    (order || []).forEach((n, i) => { m[n] = SLOTS[i % SLOTS.length]; });
    return m;
  }

  const crosshair = {
    id: 'crosshair',
    afterDatasetsDraw(chart) {
      const a = chart.tooltip && chart.tooltip.getActiveElements();
      if (!a || !a.length) return;
      const x = a[0].element.x, { top, bottom } = chart.chartArea, ctx = chart.ctx;
      ctx.save(); ctx.strokeStyle = INK.axis; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke(); ctx.restore();
    },
  };

  const endLabels = {
    id: 'endLabels',
    afterDatasetsDraw(chart) {
      const sets = chart.data.datasets.filter((d, i) => chart.isDatasetVisible(i));
      if (sets.length > 4) return;
      const ctx = chart.ctx, placed = [];
      ctx.save(); ctx.font = '12px system-ui, -apple-system, "Segoe UI", sans-serif'; ctx.textBaseline = 'middle';
      chart.data.datasets.forEach((d, i) => {
        if (!chart.isDatasetVisible(i)) return;
        const meta = chart.getDatasetMeta(i);
        let k = d.data.length - 1;
        while (k >= 0 && (d.data[k] === null || d.data[k] === undefined)) k--;
        if (k < 0) return;
        const pt = meta.data[k];
        let y = pt.y;
        placed.forEach((py) => { if (Math.abs(py - y) < 14) y = py + 14; });  // nudge apart, never overlap
        placed.push(y);
        ctx.fillStyle = d.borderColor; ctx.beginPath(); ctx.arc(pt.x + 10, y, 3.5, 0, 7); ctx.fill();
        ctx.fillStyle = INK.secondary;  // text wears ink, the dot carries identity
        ctx.fillText(d.label.length > 18 ? d.label.slice(0, 17) + '…' : d.label, pt.x + 17, y);
      });
      ctx.restore();
    },
  };

  function fmt(v, unit) {
    if (v === null || v === undefined || Number.isNaN(v)) return '–';
    if (unit === 'inr') {
      if (Math.abs(v) >= 1e7) return '₹' + (v / 1e7).toFixed(2) + ' cr';
      if (Math.abs(v) >= 1e5) return '₹' + (v / 1e5).toFixed(1) + ' L';
      return '₹' + Math.round(v).toLocaleString('en-IN');
    }
    return Math.abs(v) >= 1000 ? Math.round(v).toLocaleString('en-IN') : (Math.round(v * 10) / 10).toString();
  }

  function table(el, data, unit) {
    const box = document.createElement('details');
    box.className = 'chart-table';
    const rows = data.series.map((s) => `<tr><th>${escapeHtml(s.name)}</th>${s.values.map((v) => `<td class="num">${fmt(v, unit)}</td>`).join('')}</tr>`).join('');
    box.innerHTML = `<summary>Show the numbers</summary><div class="table-wrap"><table class="mini"><tr><th></th>${data.labels.map((l) => `<th class="num">${escapeHtml(l)}</th>`).join('')}</tr>${rows}</table></div>`;
    el.parentNode.insertBefore(box, el.nextSibling);
  }

  // one bar per company with its latest value: used while there are only one or two months to show
  function latestBars(el, data, opts) {
    const colors = colorMap(opts.order);
    let next = Object.keys(colors).length;
    const latest = data.series.map((s) => {
      const vals = s.values.filter((v) => v !== null && v !== undefined);
      return { name: s.name, value: vals.length ? vals[vals.length - 1] : null };
    }).filter((x) => x.value !== null);
    const fill = latest.map((x) => (x.name === 'Other' ? OTHER : (colors[x.name] || (colors[x.name] = SLOTS[next++ % SLOTS.length]))));
    const valueLabels = {
      id: 'valueLabels',
      afterDatasetsDraw(chart) {
        const ctx = chart.ctx;
        ctx.save(); ctx.font = '12px system-ui, -apple-system, "Segoe UI", sans-serif'; ctx.fillStyle = INK.secondary;
        ctx.textBaseline = 'middle';
        chart.getDatasetMeta(0).data.forEach((bar, i) => ctx.fillText(fmt(latest[i].value, opts.unit), bar.x + 6, bar.y));
        ctx.restore();
      },
    };
    el.parentNode.style.height = Math.max(120, 44 * latest.length + 40) + 'px';
    new Chart(el, {
      type: 'bar',
      data: { labels: latest.map((x) => x.name), datasets: [{ data: latest.map((x) => x.value), backgroundColor: fill,
        borderRadius: 4, borderSkipped: 'start', barThickness: 18 }] },
      options: {
        indexAxis: 'y', responsive: true, maintainAspectRatio: false, animation: false,
        layout: { padding: { right: 70 } },
        plugins: { legend: { display: false }, tooltip: { backgroundColor: TIP, titleColor: INK.primary,
          bodyColor: INK.secondary, borderColor: INK.grid, borderWidth: 1,
          callbacks: { label: (ctx) => ' ' + fmt(ctx.parsed.x, opts.unit) } } },
        scales: { x: { beginAtZero: true, grid: { color: INK.grid }, border: { display: false },
          ticks: { color: INK.muted, font: { size: 11 }, callback: (v) => fmt(v, opts.unit), maxTicksLimit: 5 } },
          y: { grid: { display: false }, border: { color: INK.axis }, ticks: { color: INK.secondary, font: { size: 12 } } } },
      },
      plugins: [valueLabels],
    });
    const note = document.createElement('div');
    note.className = 'hint';
    note.textContent = `${data.labels[data.labels.length - 1]}. This becomes a month-by-month line once there's history.`;
    el.parentNode.parentNode.insertBefore(note, el.parentNode.nextSibling);
    table(el.parentNode, data, opts.unit);
  }

  function line(canvasId, data, opts) {
    opts = opts || {};
    const el = document.getElementById(canvasId);
    if (!el || !data || !data.series || !data.series.length) return null;
    if (data.labels.length <= 2) return latestBars(el, data, opts);
    const colors = colorMap(opts.order);
    let next = Object.keys(colors).length;
    const datasets = data.series.map((s) => {
      const c = s.name === 'Other' ? OTHER : (colors[s.name] || (colors[s.name] = SLOTS[next++ % SLOTS.length]));
      return {
        label: s.name, data: s.values, borderColor: c, backgroundColor: c, borderWidth: 2, tension: 0.25,
        pointRadius: 0, pointHoverRadius: 5, pointHoverBorderWidth: 2, pointHoverBorderColor: RING,
        spanGaps: true,
      };
    });
    const few = datasets.length <= 4;
    const chart = new Chart(el, {
      type: 'line',
      data: { labels: data.labels, datasets },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        layout: { padding: { right: few ? 130 : 8, top: 6 } },
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: datasets.length >= 2, position: 'top', align: 'start',
            labels: { usePointStyle: true, pointStyle: 'circle', boxWidth: 8, boxHeight: 8, color: INK.secondary,
              font: { size: 12 } } },
          tooltip: {
            backgroundColor: TIP, titleColor: INK.primary, bodyColor: INK.secondary, borderColor: INK.grid,
            borderWidth: 1, padding: 10, usePointStyle: true, boxWidth: 8, boxHeight: 8,
            callbacks: { label: (ctx) => ` ${ctx.dataset.label}: ${fmt(ctx.parsed.y, opts.unit)}` },
          },
        },
        scales: {
          x: { grid: { display: false }, border: { color: INK.axis },
            ticks: { color: INK.muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 10, font: { size: 11 } } },
          y: { beginAtZero: opts.zero !== false, grid: { color: INK.grid }, border: { display: false },
            ticks: { color: INK.muted, font: { size: 11 }, callback: (v) => fmt(v, opts.unit), maxTicksLimit: 6 },
            ...(opts.max ? { max: opts.max } : {}) },
        },
      },
      plugins: [crosshair, endLabels],
    });
    table(el.parentNode, data, opts.unit);
    return chart;
  }

  // one series as bars, one per period (days, weeks): counts that jump about read better as bars than as a line
  function bars(canvasId, data, opts) {
    opts = opts || {};
    const el = document.getElementById(canvasId);
    if (!el || !data || !data.series || !data.series.length) return null;
    const s = data.series[0];
    const chart = new Chart(el, {
      type: 'bar',
      data: { labels: data.labels, datasets: [{ label: s.name, data: s.values, backgroundColor: SLOTS[0],
        hoverBackgroundColor: DARK ? '#86b6f5' : '#1d5fae', borderRadius: 4, borderSkipped: 'start', maxBarThickness: 32,
        categoryPercentage: 0.9, barPercentage: 0.92 }] },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        layout: { padding: { top: 6 } },
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: { backgroundColor: TIP, titleColor: INK.primary, bodyColor: INK.secondary, borderColor: INK.grid,
            borderWidth: 1, padding: 10, displayColors: false,
            callbacks: { label: (ctx) => ` ${s.name}: ${fmt(ctx.parsed.y, opts.unit)}` } },
        },
        scales: {
          x: { grid: { display: false }, border: { color: INK.axis },
            ticks: { color: INK.muted, maxRotation: 0, autoSkip: true, maxTicksLimit: 12, font: { size: 11 } } },
          y: { beginAtZero: true, grid: { color: INK.grid }, border: { display: false },
            ticks: { color: INK.muted, font: { size: 11 }, callback: (v) => fmt(v, opts.unit), maxTicksLimit: 6 } },
        },
      },
    });
    table(el.parentNode, data, opts.unit);
    return chart;
  }

  // tiny trend line on a card (no axes, no tooltip)
  function spark(canvasId, values) {
    const el = document.getElementById(canvasId);
    if (!el || !values || !values.length) return;
    new Chart(el, {
      type: 'line',
      data: { labels: values.map((_, i) => i), datasets: [{ data: values, borderColor: SLOTS[0], borderWidth: 2,
        pointRadius: 0, tension: 0.3, spanGaps: true, fill: false }] },
      options: { responsive: true, maintainAspectRatio: false, animation: false, events: [],
        plugins: { legend: { display: false }, tooltip: { enabled: false } },
        scales: { x: { display: false }, y: { display: false, beginAtZero: true } } },
    });
  }

  return { line, bars, spark, fmt };
})();
