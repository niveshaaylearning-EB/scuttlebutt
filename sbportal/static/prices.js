/* Share-price chart (TradingView Lightweight Charts): daily candles (or the closing line for BSE-only stocks),
   volume underneath, range buttons, a legend that follows the crosshair, and flags on alert days. */
(function () {
  const DARK = document.documentElement.dataset.theme === 'dark';  // colours are taken when the chart is drawn
  const UP = DARK ? '#2fbf86' : '#12805c', DOWN = DARK ? '#f0714f' : '#c4320a';
  const INK = DARK ? '#b3bccb' : '#475467', GRID = DARK ? '#222a37' : '#f0f2f5', EDGE = DARK ? '#2a3342' : '#e4e7ec';
  const LINE = DARK ? '#3cc3a3' : '#0e7c66', AREA = DARK ? '60,195,163' : '14,124,102', RESULTS = DARK ? '#f2b257' : '#7a4b05';

  function fmt(n, d = 2) {
    return n == null ? '–' : Number(n).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
  }
  function vol(n) {
    if (n == null) return '–';
    if (n >= 1e7) return (n / 1e7).toFixed(2) + ' cr';
    if (n >= 1e5) return (n / 1e5).toFixed(2) + ' L';
    return Number(n).toLocaleString('en-IN');
  }

  window.SBPrice = function (el, bars, marks, legend, ranges) {
    const candles = bars.some(b => b.o != null);
    const chart = LightweightCharts.createChart(el, {
      height: 400,
      layout: { background: { color: 'transparent' }, textColor: INK, fontSize: 12,
                fontFamily: getComputedStyle(document.body).fontFamily },
      grid: { vertLines: { color: GRID }, horzLines: { color: GRID } },
      rightPriceScale: { borderColor: EDGE },
      timeScale: { borderColor: EDGE },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
      localization: { priceFormatter: p => fmt(p) },
    });
    const prev = {};
    bars.forEach((b, i) => { prev[b.t] = i ? bars[i - 1].c : null; });
    const main = candles
      ? chart.addCandlestickSeries({ upColor: UP, downColor: DOWN, borderVisible: false, wickUpColor: UP, wickDownColor: DOWN })
      : chart.addAreaSeries({ lineColor: LINE, topColor: `rgba(${AREA},.22)`, bottomColor: `rgba(${AREA},0)`, lineWidth: 2 });
    main.setData(bars.map(b => candles
      ? { time: b.t, open: b.o ?? b.c, high: b.h ?? b.c, low: b.l ?? b.c, close: b.c }
      : { time: b.t, value: b.c }));
    main.priceScale().applyOptions({ scaleMargins: { top: 0.08, bottom: 0.24 } });
    const volume = chart.addHistogramSeries({ priceFormat: { type: 'volume' }, priceScaleId: '', lastValueVisible: false, priceLineVisible: false });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    volume.setData(bars.filter(b => b.v != null).map(b => {
      const up = b.c >= (b.o ?? prev[b.t] ?? b.c);
      return { time: b.t, value: b.v, color: (up ? UP : DOWN) + '59' };  // 35% opaque
    }));
    const days = new Set(bars.map(b => b.t));
    main.setMarkers(marks.filter(m => days.has(m.t)).sort((a, b) => a.t < b.t ? -1 : 1).map(m => ({
      time: m.t, position: m.up ? 'belowBar' : 'aboveBar', color: m.kind === 'results' ? RESULTS : (m.up ? UP : DOWN),
      shape: m.kind === 'results' ? 'circle' : (m.up ? 'arrowUp' : 'arrowDown'),
      text: { move: 'Big move', unusual: 'Unusual', volume: 'Volume', results: 'Results' }[m.kind] || '',
    })));

    const byTime = {};
    bars.forEach(b => { byTime[b.t] = b; });
    function show(b) {
      if (!b || !legend) return;
      const p = prev[b.t];
      const ch = p ? (b.c / p - 1) * 100 : null;
      const cls = ch == null ? '' : (ch >= 0 ? 'up' : 'down');
      legend.innerHTML = `<b>${new Date(b.t).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: 'numeric' })}</b>` +
        (candles ? ` O <b>${fmt(b.o)}</b> H <b>${fmt(b.h)}</b> L <b>${fmt(b.l)}</b>` : '') +
        ` C <b>${fmt(b.c)}</b>` + (ch == null ? '' : ` <span class="${cls}">${ch >= 0 ? '+' : ''}${ch.toFixed(2)}%</span>`) +
        ` · Vol <b>${vol(b.v)}</b>`;
    }
    show(bars[bars.length - 1]);
    chart.subscribeCrosshairMove(param => {
      const t = param.time;
      show(t ? byTime[typeof t === 'string' ? t : `${t.year}-${String(t.month).padStart(2, '0')}-${String(t.day).padStart(2, '0')}`]
             : bars[bars.length - 1]);
    });

    function setRange(r) {
      const last = new Date(bars[bars.length - 1].t);
      const from = new Date(last);
      const n = parseInt(r, 10);
      if (r.endsWith('M')) from.setMonth(from.getMonth() - n); else from.setFullYear(from.getFullYear() - n);
      const iso = from.toISOString().slice(0, 10);
      chart.timeScale().setVisibleRange({ from: iso < bars[0].t ? bars[0].t : iso, to: bars[bars.length - 1].t });
    }
    if (ranges) {
      ranges.querySelectorAll('a').forEach(a => a.addEventListener('click', e => {
        e.preventDefault();
        ranges.querySelectorAll('a').forEach(x => x.classList.toggle('on', x === a));
        setRange(a.dataset.r);
      }));
    }
    setRange('1Y');
    new ResizeObserver(() => chart.applyOptions({ width: el.clientWidth })).observe(el);
  };
})();
