/* 缠论监测 · 移动端 K 线图（v2，2026-11-08）
 *
 * 相比上一版新增：
 *   1. 默认画 **1000** 根 K 线（可选 500 / 1000 / 2000），结构仍按 5000 根计算后截取；
 *   2. **图层开关**：笔 / 段 / 中枢 / 笔买卖点 / 段买卖点 / 背驰，逐项可选，
 *      存 localStorage，下次打开保持；
 *   3. **笔买点与段买点分开画**（箭头 = 笔、圆点 = 段、背驰段高亮），图例写明；
 *   4. **K 线时间**：显示最后已收盘 K 线时间、当前未收盘 K 线的 UTC 区间 + 本地时间、
 *      距收盘倒计时（每秒刷新）；
 *   5. **刷新率可见可选**：关 / 10s / 15s / 30s / 60s，显示上次刷新时刻；
 *   6. 自动刷新走「软刷新」：保留缩放/平移位置，不会每 15 秒把图弹回最右。
 */
(function () {
  'use strict';

  const M = window.M;
  const LWC = window.LightweightCharts;

  // 2026-11-10 用户口径：绿涨红跌
  const UP = '#0ECB81';        // 涨 = 绿
  const DOWN = '#F6465D';      // 跌 = 红
  // 买卖点保持语义：买绿、卖红（不随涨跌色互换而反转）
  const BUY_COLOR = '#0ECB81';
  const SELL_COLOR = '#F6465D';
  const BI_COLOR = '#5B8DEF';
  const SEG_COLOR = '#B980FF';
  const ZS_FILL = 'rgba(124,92,255,.30)';
  const ZS_LINE = 'rgba(168,150,255,.90)';
  // 三种中枢样式：笔中枢（实线紫）/ 段中枢（虚线紫，更宽）/ 高级别中枢（虚线青）
  // 同级别分解（38/39 课）单元样式：绿色实线框（与图例一致）
  const ZS_STYLE_SL = { fill: 'rgba(96,214,146,.16)', line: 'rgba(96,214,146,.95)',
                        label: '#7FE8AE', dash: [], prefix: 'U' };

  const ZS_STYLES = {
    bi: { fill: ZS_FILL, line: ZS_LINE, label: '#C3B4FF', dash: [], prefix: '' },
    seg: { fill: 'rgba(185,128,255,.14)', line: 'rgba(185,128,255,.95)',
           label: '#D9B8FF', dash: [4, 3], prefix: '段' },
    hl: { fill: 'rgba(76,195,255,.10)', line: 'rgba(76,195,255,.90)',
          label: '#9BDCFF', dash: [6, 4], prefix: '高' },
    trendUp: { fill: 'rgba(246,70,93,.07)', line: 'rgba(246,70,93,.55)',
               label: '#FFB3BC', dash: [7, 5], prefix: '↑趋势' },
    trendDown: { fill: 'rgba(14,203,129,.07)', line: 'rgba(14,203,129,.55)',
                 label: '#8FE9C6', dash: [7, 5], prefix: '↓趋势' },
    trendCons: { fill: 'rgba(240,185,11,.06)', line: 'rgba(240,185,11,.55)',
                 label: '#FFE39B', dash: [4, 4], prefix: '盘整' },
    trendHigh: { fill: 'rgba(240,185,11,.04)', line: 'rgba(240,185,11,.65)',
                 label: '#FFE39B', dash: [9, 5], prefix: '高级别' },
  };

  const IV_SEC = {
    '1m': 60, '3m': 180, '5m': 300, '15m': 900, '30m': 1800,
    '1h': 3600, '2h': 7200, '4h': 14400, '6h': 21600,
    '1d': 86400, '1w': 604800, '1M': 2592000,
  };
  const ALL_IVS = Object.keys(IV_SEC);
  // A 股（R88）：只读看图。周期只支持这 6 档，复权口径=前复权。
  const ASHARE_IVS = ['1m', '5m', '15m', '30m', '1h', '1d'];
  function isAShareSymbol(sym) { return /\.(SH|SZ|BJ)$/i.test(sym || ''); }

  // R73：上限对齐服务端计算深度（CHART_COMPUTE_BARS=5000）。
  // 超过 5000 会被 /api/klines 静默截断，且要让更多K线参与缠论计算会显著拖慢
  // 段点全量回放（实测 5000→84s、7000→168s、10000→>350s），故不提供更大档。
  const BAR_CHOICES = [500, 1000, 2000, 5000];
  // A 股免费源（腾讯/东财）单次返回上限：15m 约 400 根、日线约 800 根。
  // 不要把币安的 5000 档直接套到 A 股：请求 5000 只会返回 400，看起来像“没加载够”。
  const ASHARE_MAX_BARS = { '1m': 400, '5m': 400, '15m': 400,
                           '30m': 400, '1h': 400, '1d': 800 };
  const ASHARE_BAR_CHOICES = {
    intraday: [100, 200, 400],
    daily: [100, 200, 400, 800],
  };
  function ashareMaxBars(interval) {
    return ASHARE_MAX_BARS[interval] || 400;
  }
  function barChoicesFor(symbol, interval) {
    if (!isAShareSymbol(symbol)) return BAR_CHOICES;
    return interval === '1d' ? ASHARE_BAR_CHOICES.daily : ASHARE_BAR_CHOICES.intraday;
  }
  function effectiveBarLimit(symbol, interval) {
    if (isAShareSymbol(symbol)) return Math.min(barLimit, ashareMaxBars(interval));
    // 从 A 股切回币安时，barLimit 可能停留在 100/200/400，不能拿来画币安
    return BAR_CHOICES.indexOf(barLimit) >= 0 ? barLimit : 1000;
  }
  let loadedBarCount = 0;
  const AUTO_CHOICES = [0, 10, 15, 30, 60];
  const CHART_BUILD = '20261227a';   // 顶栏显示，用于确认 App 真的加载了新 JS
  // 2026-12-27：无限缩放。缩到「已加载K线几乎全在屏幕上」或拖到左缘时，
  // 自动向前补历史；缠论结构仍只按最近 5000 根计算，更早K线只作行情背景。
  // 与桌面端「向左缩放自动加载」同口径（CHART_MAX_LOAD_BARS=20000）。
  const HIST_STEP = 1000;
  const HIST_MAX = 20000;
  const TZ_LABEL = (function () {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || '本地'; }
    catch (e) { return '本地'; }
  })();

  // 信号 kind 分组（与 chartapi/kinds.py 的 kind 名一一对应）
  const BI_KINDS = { buy1: 1, buy2: 1, buy3: 1, sell1: 1, sell2: 1, sell3: 1 };
  const SEG_LABEL = {
    seg_buy1: '一买', seg_buy2: '二买', seg_buy3: '三买',
    seg_sell1: '一卖', seg_sell2: '二卖', seg_sell3: '三卖',
    // 2026-12-17（用户选 B）：盘整背驰候选（单中枢）≠ 一买/一卖，只在图上提示
    seg_cons_buy: '盘整背驰·买', seg_cons_sell: '盘整背驰·卖',
  };
  const BI_LABEL = {
    buy1: '一买', buy2: '二买', buy3: '三买',
    sell1: '一卖', sell2: '二卖', sell3: '三卖',
  };
  const DIV_LABEL = {
    top: '笔顶背驰', bot: '笔底背驰', seg_top: '段顶背驰', seg_bot: '段底背驰',
  };

  const LAYERS = [
    ['bi', '笔', BI_COLOR],
    ['seg', '段', SEG_COLOR],
    ['zs', '笔中枢', ZS_LINE],
    ['segZs', '段中枢', '#B980FF'],
    ['hlZs', '高级别中枢', '#4CC3FF'],
    ['biPoints', '笔买卖点', BUY_COLOR],
    ['segPoints', '段买卖点(+N根)', '#E0AC4B'],
    ['div', '背驰', '#FF6B6B'],
  ];
  const LS = { layers: 'chanlun.layers', bars: 'chanlun.barLimit', auto: 'chanlun.autoSec',
    zsMode: 'chart.zsMode',
  };

  function lsGet(key, def) {
    try {
      const v = localStorage.getItem(key);
      return v == null ? def : v;
    } catch (e) { return def; }
  }
  function lsSet(key, val) {
    try { localStorage.setItem(key, String(val)); } catch (e) { /* 隐私模式 */ }
  }

  let layers = (function () {
    const def = {};
    LAYERS.forEach(([k]) => { def[k] = true; });
    try {
      const raw = JSON.parse(lsGet(LS.layers, '{}'));
      Object.keys(def).forEach((k) => {
        if (typeof raw[k] === 'boolean') def[k] = raw[k];
      });
    } catch (e) { /* 坏值用默认 */ }
    return def;
  })();

  // 中枢口径：'non' = 非同级别分解（现有，带延伸/扩展/升级）；'same' = 同级别分解（38/39课，只看图）
  let zsMode = (function () {
    const v = lsGet(LS.zsMode, 'non');
    return v === 'same' ? 'same' : 'non';
  })();

  let barLimit = (function () {
    const n = parseInt(lsGet(LS.bars, '1000'), 10);
    return BAR_CHOICES.indexOf(n) >= 0 ? n : 1000;
  })();

  let autoSec = (function () {
    const n = parseInt(lsGet(LS.auto, '15'), 10);
    return AUTO_CHOICES.indexOf(n) >= 0 ? n : 15;
  })();

  let chart = null;
  let chartHost = null;
  let candle = null;
  let biLine = null;
  let segLine = null;
  let segDivPool = [];
  let biDashLine = null;   // 未确认笔（fakeBi，目前引擎多为空，预留）
  let segDashLine = null;  // 未确认段（kind=provisional / confirmed=false）
  let markerApi = null;
  // 当前持仓（来自量化引擎 state/status.json → /api/m/positions）
  let posData = null;      // { symbol, interval, side, entry_price, ... } 或 null
  let posAll = [];         // 全部持仓（posbar 用）
  let dragState = null;    // 拖动止损/止盈线时的临时状态 {kind, price, ...}
  let macdPane = null;
  let macdHist = null;
  let macdDif = null;
  let macdDea = null;
  let canvas = null;
  let ctx = null;
  let posCanvas = null;   // 持仓线单独一层：拖动时只重画这一层，不重画中枢
  let posCtx = null;
  let dragRaf = 0;
  let ro = null;
  let zsBoxes = [];
  let loadSeq = 0;
  let histBars = [];        // 比当前结构快照更早的K线（仅K线，不参与结构）
  let histBusy = false;
  let histExhausted = false;
  let histTouchedAt = 0;    // 最近一次用户缩放/拖动时刻，避免首屏自动加载
  let histCheckTimer = 0;
  let histSymbol = '';
  let histInterval = '';
  let histBaseLimit = 0;
  let autoTimer = null;
  let tickTimer = null;
  let loadTimer = null;
  let lastRefresh = 0;
  let lastData = null;
  let cur = { symbol: '', interval: '' };
  // 2026-11-16 R54：H5 直接订阅 chartapi /ws。收盘后由服务端推 structure rev，
  // 本页立刻重拉结构；定时轮询只做兜底，解决 TTL 导致的“慢一根/两根K线”。
  let liveWs = null;
  let liveWsRetry = null;
  let liveRefreshTimer = null;
  let posTimer = null;
  let liveSubKey = '';

  function msg(text, isErr, withRetry) {
    const box = document.getElementById('chartmsg');
    if (!box) return;
    box.classList.remove('hide');
    if (isErr) {
      box.innerHTML = '<div><b style="color:#FF9AA2;display:block;margin-bottom:5px">图表加载失败</b>' +
        M.esc(text) + '<br><span style="font-size:11px;opacity:.7">' +
        '取不到K线（断网 / 品种不存在 / chartapi 还在缓存）；会自动重试一次。</span><br>' +
        '<button id="retryChartBtn" style="margin-top:8px;padding:5px 12px;border-radius:7px;' +
        'border:1px solid #52637a;background:#1c2430;color:#dbe4f0;font-size:12px">重新加载</button></div>';
      setTimeout(() => {
        const b = document.getElementById('retryChartBtn');
        if (b) b.onclick = () => { if (cur && cur.symbol) load(cur.symbol, cur.interval, false); };
      }, 0);
    } else {
      box.innerHTML = M.esc(text);
    }
  }

  function hideMsg() {
    const box = document.getElementById('chartmsg');
    if (box) box.classList.add('hide');
  }

  function destroyChart() {
    if (ro) { ro.disconnect(); ro = null; }
    if (chart) {
      try { chart.remove(); } catch (e) { /* 已销毁 */ }
    }
    chart = null; chartHost = null; candle = null; biLine = null;
    segLine = null; segDivPool = []; biDashLine = null; segDashLine = null;
    markerApi = null; macdPane = null; macdHist = null; macdDif = null;
    canvas = null; ctx = null;
    posCanvas = null; posCtx = null;
    if (dragRaf) { cancelAnimationFrame(dragRaf); dragRaf = 0; }
    zsBoxes = [];
    dragState = null;
  }

  function ensureChart() {
    const box = document.getElementById('chartbox');
    if (!box || !LWC) return;
    if (chart && chartHost !== box) destroyChart();
    if (chart) return;
    chartHost = box;
    chart = LWC.createChart(box, {
      autoSize: true,
      layout: {
        background: { type: LWC.ColorType.Solid, color: '#0E0E10' },
        textColor: '#8C8C93',
        fontSize: 10,
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: '#18181C' },
        horzLines: { color: '#18181C' },
      },
      rightPriceScale: { borderColor: '#242428', scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: {
        borderColor: '#242428', timeVisible: true, secondsVisible: false,
        rightOffset: 4, barSpacing: 5,
        // 2026-12-27：放开缩放下限（默认 0.5），手机才能把 5000~20000 根
        // K线压缩到一屏看整体行情；maxBarSpacing=0 保持放大无上限。
        minBarSpacing: 0.005, maxBarSpacing: 0,
      },
      crosshair: {
        mode: LWC.CrosshairMode ? LWC.CrosshairMode.Normal : 0,
        vertLine: { color: '#3A3A42', labelBackgroundColor: '#2A2A32' },
        horzLine: { color: '#3A3A42', labelBackgroundColor: '#2A2A32' },
      },
      localization: { locale: 'zh-CN' },
    });

    candle = chart.addSeries(LWC.CandlestickSeries, {
      upColor: UP, downColor: DOWN,
      borderUpColor: UP, borderDownColor: DOWN,
      wickUpColor: UP, wickDownColor: DOWN,
      priceLineColor: '#6B6B76',
      priceLineStyle: LWC.LineStyle ? LWC.LineStyle.Dashed : 2,
    });
    biLine = chart.addSeries(LWC.LineSeries, {
      color: BI_COLOR, lineWidth: 1.4, priceLineVisible: false,
      lastValueVisible: false, crosshairMarkerVisible: false,
    });
    segLine = chart.addSeries(LWC.LineSeries, {
      color: SEG_COLOR, lineWidth: 2.2, priceLineVisible: false,
      lastValueVisible: false, crosshairMarkerVisible: false,
    });
    const DASH = LWC.LineStyle ? LWC.LineStyle.Dashed : 2;
    biDashLine = chart.addSeries(LWC.LineSeries, {
      color: '#9DBBFF', lineWidth: 1.6, lineStyle: DASH, priceLineVisible: false,
      lastValueVisible: false, crosshairMarkerVisible: false,
    });
    // 未确认段用更亮的紫 + 虚线，避免与已完成段的实线紫糊在一起
    segDashLine = chart.addSeries(LWC.LineSeries, {
      color: '#E0C8FF', lineWidth: 2.6, lineStyle: DASH, priceLineVisible: false,
      lastValueVisible: false, crosshairMarkerVisible: false,
    });
    // R56/R77：背驰段高亮。**每个连续段单独一根 series**，
    // 不再把多段塞进同一条折线（否则图表库会把「段A终点 → 段B起点」连起来，
    // 图上会出现横跨很远的橙色直线）。series 由 applyDivRuns() 按需建/复用。
    segDivPool = [];
    markerApi = LWC.createSeriesMarkers(candle, []);

    // MACD 副图（与主图同一时间轴，自动对齐）：柱 = 同向力度，DIF = 黄线
    try {
      macdPane = chart.addPane();
      macdPane.setHeight(105);
      const macdIndex = macdPane.paneIndex();
      macdHist = chart.addSeries(LWC.HistogramSeries, {
        priceFormat: { type: 'price', precision: 2, minMove: 0.01 },
        priceLineVisible: false, lastValueVisible: false, base: 0,
      }, macdIndex);
      macdDif = chart.addSeries(LWC.LineSeries, {
        color: '#F0B90B', lineWidth: 1.2, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false,
      }, macdIndex);
    } catch (e) {
      macdPane = null; macdHist = null; macdDif = null; macdDea = null;
    }

    canvas = document.getElementById('overlay');
    ctx = canvas.getContext('2d');
    posCanvas = document.getElementById('overlayPos');
    posCtx = posCanvas ? posCanvas.getContext('2d') : null;
    const fit = () => {
      const r = box.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      for (const c of [canvas, posCanvas]) {
        if (!c) continue;
        c.width = Math.max(1, Math.round(r.width * dpr));
        c.height = Math.max(1, Math.round(r.height * dpr));
        c.style.width = r.width + 'px';
        c.style.height = r.height + 'px';
      }
      drawZS();
    };
    ro = new ResizeObserver(fit);
    ro.observe(box);
    fit();
    bindPositionDrag();
    bindHistGestures(box);

    chart.timeScale().subscribeVisibleLogicalRangeChange(drawZS);
    chart.timeScale().subscribeVisibleTimeRangeChange(drawZS);
    chart.timeScale().subscribeVisibleLogicalRangeChange(scheduleHistCheck);
    chart.subscribeCrosshairMove((p) => {
      if (!p || !p.time || !candle) return;
      const bar = p.seriesData && p.seriesData.get(candle);
      if (bar) updateOHLC(bar, p.time);
    });
  }

  function scheduleDraw() {
    requestAnimationFrame(drawZS);
    requestAnimationFrame(() => requestAnimationFrame(drawZS));
    setTimeout(drawZS, 120);
    setTimeout(drawZS, 400);
  }

  // ---------------------------------------------------------------- 无限缩放
  // 2026-12-27：用户要「手机上看整体行情」。两层配合：
  //   ① timeScale.minBarSpacing=0.005（默认 0.5）→ 缩放下限放开；
  //   ② 缩到一屏装下已加载K线的 80%+，或拖到左缘 → 调 /api/klines?end=
  //      向前翻页，每次 +1000 根，最多 20000 根。更早历史只画K线，
  //      缠论结构仍按最近 5000 根（CHART_COMPUTE_BARS）计算。
  function resetHistory(symbol, interval, limit) {
    histBars = [];
    histBusy = false;
    histExhausted = false;
    histTouchedAt = 0;
    if (histCheckTimer) { clearTimeout(histCheckTimer); histCheckTimer = 0; }
    histSymbol = symbol || '';
    histInterval = interval || '';
    histBaseLimit = limit || 0;
  }

  function histMarkTouched() { histTouchedAt = Date.now(); }

  function bindHistGestures(box) {
    if (!box || box.__histGestures) return;
    box.__histGestures = true;
    ['wheel', 'pointerdown', 'pointermove', 'touchstart', 'touchmove'].forEach((ev) => {
      // capture：LWC 内部若对触摸事件 stopPropagation，冒泡监听会漏掉。
      box.addEventListener(ev, histMarkTouched, { passive: true, capture: true });
    });
  }

  function scheduleHistCheck() {
    if (histCheckTimer) return;
    histCheckTimer = setTimeout(() => {
      histCheckTimer = 0;
      maybeLoadOlder(false);
    }, 220);
  }

  async function maybeLoadOlder(force) {
    if (histBusy || histExhausted || !lastData || !chart || !cur.symbol) return;
    // 首屏 fitContent 也会触发 range 变化；只有用户动手后才自动加载，
    // 否则一打开就会一路补到 20000 根。
    if (!force && (!histTouchedAt || Date.now() - histTouchedAt > 5000)) return;
    const bars = lastData.bars || [];
    if (bars.length < 1) return;
    if (bars.length >= HIST_MAX) { histExhausted = true; syncChips(); return; }
    let r = null;
    try { r = chart.timeScale().getVisibleLogicalRange(); } catch (e) { r = null; }
    if (!r) return;
    if (!force) {
      const span = r.to - r.from;
      const nearLeft = r.from < 12;
      const zoomedOut = span > bars.length * 0.8;
      if (!nearLeft && !zoomedOut) return;
    }
    const oldest = bars[0].t;
    const want = Math.min(HIST_STEP, HIST_MAX - bars.length);
    if (want <= 0) { histExhausted = true; syncChips(); return; }
    histBusy = true;
    const seq = loadSeq;
    const symbol = cur.symbol, interval = cur.interval;
    try {
      const d = await apiRetry('/api/klines?symbol=' + encodeURIComponent(symbol) +
        '&interval=' + encodeURIComponent(interval) +
        '&limit=' + want + '&end=' + (oldest - 1), 15000, 1);
      if (seq !== loadSeq || !lastData ||
          cur.symbol !== symbol || cur.interval !== interval) return;
      const raw = (d && d.bars) || [];
      const seen = {};
      const add = [];
      raw.forEach((b) => {
        if (!b || b.t == null || b.t >= oldest || seen[b.t]) return;
        seen[b.t] = 1;
        add.push(b);
      });
      add.sort((a, b) => a.t - b.t);
      if (!add.length) {
        histExhausted = true;
        syncChips();
        return;
      }
      const merged = {};
      add.concat(histBars).concat(lastData.bars).forEach((b) => {
        if (b && b.t != null) merged[b.t] = b;
      });
      const all = Object.keys(merged).map((k) => merged[k])
        .sort((a, b) => a.t - b.t);
      histBars = all.filter((b) => b.t < lastData.t0);
      lastData.bars = all;
      lastData.times = all.map((b) => b.t);
      loadedBarCount = all.length;
      candle.setData(all.map((b) => ({
        time: b.t, open: b.o, high: b.h, low: b.l, close: b.c,
      })));
      if (lastData.live) {
        candle.update({
          time: lastData.live.t, open: lastData.live.o, high: lastData.live.h,
          low: lastData.live.l, close: lastData.live.c,
        });
      }
      // 视窗保持原时间位置：前面多了 add.length 根，逻辑下标整体右移。
      try {
        chart.timeScale().setVisibleLogicalRange({
          from: r.from + add.length, to: r.to + add.length,
        });
      } catch (e) { /* 忽略 */ }
      if (all.length >= HIST_MAX) histExhausted = true;
      syncChips();
      scheduleDraw();
    } catch (e) {
      // 瞬时失败不置 exhausted，下一次缩放/拖动还能重试。
    } finally {
      histBusy = false;
    }
  }

  let drawStat = { boxes: 0, drawn: 0, skipNoTime: 0, skipNoPrice: 0, skipOffscreen: 0, w: 0, h: 0 };
  window.__chartStat = () => Object.assign({}, drawStat);

  function drawZS() {
    drawStat = { boxes: 0, drawn: 0, skipNoTime: 0, skipNoPrice: 0,
      skipOffscreen: 0, w: 0, h: 0 };
    if (!ctx || !chart || !candle) return;
    const w = canvas.width, h = canvas.height;
    const dpr = window.devicePixelRatio || 1;
    drawStat.w = Math.round(w / dpr);
    drawStat.h = Math.round(h / dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w / dpr, h / dpr);
    drawStat.boxes = zsBoxes.length;
    // 持仓线独立于中枢：没有中枢箱体也要画（否则新图/空图上看不到成本线）
    try {
      drawPosition();
    } catch (e) {
      window.__posErr = String(e && e.stack || e);
    }
    if (!zsBoxes.length) return;
    const ts = chart.timeScale();
    ctx.font = '9px -apple-system,sans-serif';
    // 2026-11-15 R40：中枢箱体可能从屏幕左侧之前开始、或延伸到屏幕右侧之后。
    // LightweightCharts 对**当前可见区间之外**的时间点返回 null，原先 x0/x1 任一为 null
    // 就整箱跳过 ⇒ 跨屏的大中枢（最新段ZS）在图上完全消失。这里按可见时间范围夹取。
    let _vr = null;
    try { _vr = ts.getVisibleRange ? ts.getVisibleRange() : null; } catch (e) { _vr = null; }
    const _tFrom = _vr && _vr.from != null ? _vr.from : null;
    const _tTo = _vr && _vr.to != null ? _vr.to : null;
    const _w = w / dpr;
    const _x = (t) => {
      const x = ts.timeToCoordinate(t);
      if (x != null) return x;
      if (_tFrom != null && t < _tFrom) return 0;
      if (_tTo != null && t > _tTo) return _w;
      return null;
    };
    zsBoxes.forEach((z) => {
      const x0 = _x(z.t0);
      const x1 = _x(z.t1);
      if (x0 == null || x1 == null) { drawStat.skipNoTime++; return; }
      const yTop = candle.priceToCoordinate(z.zg);
      const yBot = candle.priceToCoordinate(z.zd);
      if (yTop == null || yBot == null) { drawStat.skipNoPrice++; return; }
      let left = Math.min(x0, x1), right = Math.max(x0, x1);
      if (right < 0 || left > _w) { drawStat.skipOffscreen++; return; }
      // 夹到画布内：跨屏中枢只画可见部分
      left = Math.max(0, left);
      right = Math.min(_w, right);
      if (right - left < 0.5) { drawStat.skipOffscreen++; return; }
      drawStat.drawn++;
      const st = z._s || ZS_STYLES.bi;
      const bw = Math.max(2, right - left);
      const bh = Math.max(1, yBot - yTop);
      ctx.fillStyle = st.fill;
      ctx.fillRect(left, yTop, bw, bh);
      ctx.strokeStyle = st.line;
      ctx.lineWidth = 1;
      if (ctx.setLineDash) ctx.setLineDash(st.dash);
      ctx.strokeRect(left + 0.5, yTop + 0.5, bw - 1, bh - 1);
      if (ctx.setLineDash) ctx.setLineDash([]);
      if (z.labelRight && z.labelText) {
        // 最新中枢状态：画在箱体右上角，带半透明底，避免和 ZG 标签打架
        const labelY = Math.min(Math.max(yTop + 11, 12), h / dpr - 6);
        ctx.textAlign = 'right';
        const tw = ctx.measureText(z.labelText).width;
        const tx = right - 3;
        const ty = labelY;
        ctx.fillStyle = 'rgba(10,10,14,.72)';
        ctx.fillRect(tx - tw - 4, ty - 10, tw + 8, 13);
        ctx.fillStyle = st.label;
        ctx.fillText(z.labelText, tx, ty);
        ctx.textAlign = 'left';
      } else if (bw > 34) {
        ctx.fillStyle = st.label;
        // 走势框可能超出可视价格区间：把标签夹到画布内，保证总能看到
        const labelY = Math.min(Math.max(yTop + 10, 12), h / dpr - 6);
        ctx.fillText(z.labelText || (st.prefix + 'ZG ' + fmtAxis(z.zg)), left + 3, labelY);
      }
    });
  }

  /** 最新段中枢的状态：趋势第几枢 / 盘整。 */
  function zsStatusText(z) {
    if (!z) return '';
    if (!z.trendKind) return '未分类';
    const state = z.trendState === 'forming' ? ' · 形成中'
      : (z.trendState === 'diverged' ? ' · 背驰' : '');
    // 2026-11-15 R48：中枢方向(dir) 与走势趋势(trendDirection) 分开显示。
    const cdir = z.dir === 'up' ? '↑上涨中枢' : (z.dir === 'down' ? '↓下跌中枢' : '');
    if (z.trendKind === 'consolidation') return (cdir ? cdir + ' · ' : '') + '盘整' + state;
    const tdir = z.trendDirection === 'up' ? '↑上涨趋势' : '↓下跌趋势';
    return (cdir ? cdir + ' · ' : '') + tdir + ' · 第' + (z.trendOrdinal || '?') + '/' +
      (z.trendCount || '?') + '枢' + state;
  }

  function fmtAxis(v) {
    const n = Number(v);
    if (n >= 1000) return Math.round(n).toLocaleString('en-US');
    return n >= 1 ? n.toFixed(2) : n.toPrecision(4);
  }

  function pad2(n) { return (n < 10 ? '0' : '') + n; }

  /** Unix 秒 → "11-08 01:15"（UTC） */
  function fmtUTC(ts) {
    const d = new Date(ts * 1000);
    return pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate()) + ' ' +
      pad2(d.getUTCHours()) + ':' + pad2(d.getUTCMinutes());
  }
  function fmtUTCClock(ts) {
    const d = new Date(ts * 1000);
    return pad2(d.getUTCHours()) + ':' + pad2(d.getUTCMinutes());
  }
  /** Unix 秒 → 本地 "09:15" */
  function fmtLocalHM(ts) {
    const d = new Date(ts * 1000);
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }
  function fmtCountdown(sec) {
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    if (h > 0) return h + ':' + pad2(m) + ':' + pad2(s);
    return pad2(m) + ':' + pad2(s);
  }
  function fmtClockNow() {
    const d = new Date();
    return pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
  }

  /** 用 /api/structures 的 macd（t/dif/hist）刷新副图；按当前可见起点裁剪。 */
  function updateMacd(macd, t0, lastT) {
    if (!macdHist || !macdDif) return;
    const ts = (macd && macd.t) || [];
    const dif = (macd && macd.dif) || [];
    const hist = (macd && macd.hist) || [];
    const hData = [];
    const dData = [];
    const n = Math.min(ts.length, dif.length, hist.length);
    for (let i = 0; i < n; i++) {
      const t = Number(ts[i]);
      if (!(t >= t0) || (lastT && t > lastT)) continue;
      const h = Number(hist[i]);
      const d = Number(dif[i]);
      if (!isFinite(h) || !isFinite(d)) continue;
      hData.push({ time: t, value: h, color: h >= 0 ? UP : DOWN });
      dData.push({ time: t, value: d });
    }
    macdHist.setData(hData);
    macdDif.setData(dData);
    if (macdDea) {
      const deaData = [];
      for (let i = 0; i < hData.length; i++) {
        // hist = (DIF-DEA) * MACD_HIST_MULT(2.0) → DEA = DIF - hist/2
        deaData.push({ time: hData[i].time,
          value: dData[i].value - hData[i].value / 2 });
      }
      macdDea.setData(deaData);
    }
  }

  function updateOHLC(bar, ts) {
    const px = document.getElementById('barpx');
    if (px) {
      px.textContent = fmtAxis(bar.close);
      px.classList.toggle('up', bar.close >= bar.open);
      px.classList.toggle('down', bar.close < bar.open);
    }
    const el = document.getElementById('ohlc');
    if (!el) return;
    const cls = bar.close >= bar.open ? 'up' : 'down';
    el.innerHTML =
      (ts ? '<span class="tm">' + fmtUTC(ts) + ' UTC</span>' : '') +
      '<span>开 <b>' + fmtAxis(bar.open) + '</b></span>' +
      '<span>高 <b>' + fmtAxis(bar.high) + '</b></span>' +
      '<span>低 <b>' + fmtAxis(bar.low) + '</b></span>' +
      '<span>收 <b class="' + cls + '">' + fmtAxis(bar.close) + '</b></span>';
  }

  function nearestBarTime(t) {
    const arr = (lastData && lastData.times) || [];
    if (!arr.length) return null;
    if (t <= arr[0]) return arr[0];
    let lo = 0, hi = arr.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (arr[mid] <= t) lo = mid; else hi = mid - 1;
    }
    return arr[lo];
  }

  function mkMarker(o) {
    const t = nearestBarTime(o.t);
    if (t == null) return null;
    return {
      time: t,
      position: o.position,
      color: o.color,
      shape: o.shape,
      text: o.text,
      size: o.size || 1,
      _k: (o._k || '') + '@' + t,
    };
  }

  function biMarker(s, hist) {
    const buy = s.side === 'buy';
    const label = (BI_LABEL[s.kind] || s.label || s.kind || '信号');
    return mkMarker({
      t: s.t,
      position: buy ? 'belowBar' : 'aboveBar',
      color: s.provisional ? '#8C8C93' : (buy ? BUY_COLOR : SELL_COLOR),
      shape: buy ? 'arrowUp' : 'arrowDown',
      text: '笔' + label + (s.provisional ? '(预)' : ''),
      _k: 'bi' + s.kind,
    });
  }

  function segMarker(p) {
    if (!p || p.t == null) return null;
    const buy = p.side ? p.side === 'buy' : (String(p.kind).indexOf('buy') >= 0);
    const base = SEG_LABEL[p.kind] || p.kind;
    // 盘整背驰候选（seg_cons_*）不叫「段一买/一卖」，前缀也不加「段」
    const isCons = String(p.kind || '').indexOf('seg_cons_') === 0;
    // 标记K（价格极值）→ 触发K（报出根）的根距。后端 gap_bars 缺失时
    // 用 t_rep 时间和当前周期折算（旧缓存/旧接口仍可显示）。
    let gap = Number.isInteger(p.gap_bars) ? p.gap_bars : null;
    if (gap == null && p.t_rep != null && lastData && lastData.interval) {
      const ivs = M.intervalSeconds ? M.intervalSeconds(lastData.interval) : 0;
      if (ivs > 0) gap = Math.round((p.t_rep - p.t) / ivs);
    }
    const gapTxt = (gap == null) ? '' : (gap >= 0 ? '+' + gap + '根' : gap + '根');
    const candTxt = (p.triggerMode === 'fractal') ? '候选' : '';
    return mkMarker({
      t: p.t,
      position: buy ? 'belowBar' : 'aboveBar',
      color: p.broken ? '#6B6B76' : (buy ? '#E0AC4B' : '#D48AAD'),
      shape: 'circle',
      text: (isCons ? '' : '段') + base + (candTxt ? '(' + candTxt + ')' : '') + (p.provisional ? '(预)' : '') + (p.broken ? '×' : '') + gapTxt,
      // 同一 kind 可能有多个历史点；key 必须带时间，否则会被去重成只剩一个。
      _k: 'segpt' + p.kind + ':' + p.t + (p.broken ? 'x' : ''),
    });
  }

  function buildMarkers() {
    if (!markerApi || !lastData) return;
    const { st, hist, segs } = lastData;
    const out = [];
    const push = (m) => { if (m) out.push(m); };

    const histSignals = (hist && hist.signals) || [];
    const curSignals = (st && st.signals) || [];
    const mhistSignals = (lastData.mhist && lastData.mhist.items) || [];

    if (layers.biPoints) {
      curSignals.forEach((s) => { if (BI_KINDS[s.kind]) push(biMarker(s, false)); });
      histSignals.forEach((s) => { if (BI_KINDS[s.kind]) push(biMarker(s, true)); });
      mhistSignals.forEach((s) => { if (BI_KINDS[s.kind]) push(biMarker(s, true)); });
    }
    // 2026-11-17 R61：背驰只由段线颜色/灰虚线表达；不再画任何背驰方块。
    // 注意：layers.div 现在只控制背驰段高亮，不控制 marker。
    // 39 课「Ai 与 Ai+2 比较力度」（只在同级别分解视图下显示，不参与预警）
    if (zsMode === 'same' && (lastData.slForce || []).length) {
      lastData.slForce.forEach((f) => {
        if (!f.diverged || f.tJ == null) return;
        const isBuy = f.point === 'buy';
        const r = (f.ratio == null) ? '' : ' ' + f.ratio.toFixed(2);
        push(mkMarker({
          t: f.tJ,
          position: isBuy ? 'belowBar' : 'aboveBar',
          color: isBuy ? '#2FBF71' : '#E0567A',
          shape: 'circle',
          text: 'A' + f.i + '↔A' + f.j + ' 盘整背驰' + r + (isBuy ? '·买' : '·卖'),
          _k: 'slforce' + f.i + ':' + f.tJ,
        }));
      });
    }
    // ⚠️ 2026-12-15：段买卖点（seg_buy1..3 / seg_sell1..3 / 补全点）是**非同级别分解**
    //    口径（segment_zs 带延伸/扩展/升级）算出来的；同级别分解视图（zsMode==='same'）
    //    只显示 39 课「Ai↔Ai+2 盘整背驰」标注（slForce）。两种买卖点不能混画。
    if (zsMode !== 'same' && segs && segs.points) {
      segs.points.forEach((p) => {
        if (!layers.segPoints) return;
        push(segMarker(p));
      });
    }
    // 未确认段画虚线之外，再在末段终点/延伸点打个「未确认段」小标，避免虚线太细看不见
    if (layers.seg && lastData.segProvisional) {
      lastData.segProvisional.forEach((s) => {
        // 标在段终点 b（tailExt 可能贴边被裁），文字保持短
        const anchor = s.b || s.tailExt;
        if (!anchor || anchor.t == null) return;
        push(mkMarker({
          t: anchor.t,
          position: s.dir === 'up' ? 'aboveBar' : 'belowBar',
          color: '#E0C8FF',
          shape: 'circle',
          text: '未确认段',
          _k: 'unconfseg' + (s.i || ''),
        }));
      });
    }

    const seen = {};
    const marks = [];
    out.forEach((m) => {
      if (seen[m._k]) return;
      seen[m._k] = 1;
      delete m._k;
      marks.push(m);
    });
    marks.sort((a, b) => a.time - b.time);
    markerApi.setMarkers(marks.slice(-300));
  }

  // 背驰段高亮：逐“连续段 run”建 series，run 之间天然不连线。
  const DIV_RUN_STYLE = {
    closed: { color: '#FFB067', width: 2.2 },
    top: { color: '#FF2D78', width: 3.6 },
    bot: { color: '#00D4A0', width: 3.6 },
  };

  function applyDivRuns(runs) {
    if (!chart) return;
    const specs = [];
    ['closed', 'top', 'bot'].forEach((key) => {
      const st = DIV_RUN_STYLE[key];
      ((runs && runs[key]) || []).forEach((pts) => {
        if (pts && pts.length) specs.push({ pts: pts, st: st });
      });
    });
    while (segDivPool.length < specs.length) {
      segDivPool.push(chart.addSeries(LWC.LineSeries, {
        color: '#FFB067', lineWidth: 2.2, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false,
      }));
    }
    segDivPool.forEach((line, i) => {
      if (i < specs.length) {
        line.applyOptions({
          color: specs[i].st.color,
          lineWidth: specs[i].st.width,
          lineStyle: LWC.LineStyle ? LWC.LineStyle.Solid : 0,
        });
        line.setData(specs[i].pts);
      } else {
        line.setData([]);
      }
    });
  }

  function applyLayers() {
    if (!lastData || !chart) return;
    biLine.setData(layers.bi ? lastData.biPts : []);
    biDashLine.setData(layers.bi ? lastData.biDashPts : []);
    segLine.setData(layers.seg ? lastData.segPts : []);
    segDashLine.setData(layers.seg ? lastData.segDashPts : []);
    applyDivRuns(layers.div ? lastData.divSegRuns : null);
    const boxes = [];
    if (layers.zs) {
      lastData.zsAll.forEach((z) => boxes.push(
        { zg: z.zg, zd: z.zd, t0: z.t0, t1: z.t1, _s: ZS_STYLES.bi }));
    }
    if (layers.segZs) {
      const slUnits = (zsMode === 'same' && lastData.slUnits) || [];
      if (zsMode === 'same' && slUnits.length) {
        // 同级别分解（38课）：不定义延伸，3 段一中枢；只用于看图
        slUnits.forEach((u, idx) => {
          const isLast = idx === slUnits.length - 1;
          boxes.push({ zg: u.zg, zd: u.zd, t0: u.t0, t1: u.t1, _s: ZS_STYLE_SL,
                       labelText: isLast ? ('U' + (idx + 1) + ' · 同级别') : undefined,
                       labelRight: isLast });
        });
      } else {
        const segZsAll = lastData.segZsAll || [];
        segZsAll.forEach((z, idx) => {
          const isLatest = idx === segZsAll.length - 1;
          boxes.push({ zg: z.zg, zd: z.zd, t0: z.t0, t1: z.t1, _s: ZS_STYLES.seg,
                       labelText: isLatest ? ('段ZS' + (z.i || '') + ' · ' + zsStatusText(z)) : undefined,
                       labelRight: isLatest });
        });
      }
    }
    if (layers.hlZs) {
      lastData.hlZsAll.forEach((z) => boxes.push(
        { zg: z.zg, zd: z.zd, t0: z.t0, t1: z.t1, _s: ZS_STYLES.hl }));
    }
    zsBoxes = boxes;
    const hint = document.getElementById('trendhint');
    if (hint) {
      // 同级别分解视图：优先显示 39 课「Ai vs Ai+2」最近几次力度比较
      const slF = (zsMode === 'same' && lastData.slForce) || [];
      if (zsMode === 'same' && slF.length) {
        const tail = slF.slice(-3).map((f) => {
          const r = (f.ratio == null) ? '—' : f.ratio.toFixed(2);
          const tag = f.diverged
            ? '<b style="color:' + (f.point === 'buy' ? '#2FBF71' : '#E0567A') + '">'
              + (f.point === 'buy' ? '买' : '卖') + '</b>'
            : '—';
          return 'A' + f.i + '↔A' + f.j + ' 力度比 ' + r + ' ' + tag;
        }).join('　');
        hint.innerHTML = '<span class="thlab">39课 Ai↔Ai+2</span>' + tail;
        hint.style.display = '';
      } else {
        const segZsAll = lastData.segZsAll || [];
        const latest = segZsAll.length ? segZsAll[segZsAll.length - 1] : null;
        if (latest && latest.trendKind) {
          const col = latest.trendKind === 'consolidation' ? '#FFE39B'
            : (latest.trendDirection === 'up' ? '#FF8A9A' : '#62E6B6');
          hint.innerHTML = '<span class="thlab">最新中枢</span>' +
            '<span style="color:' + col + '">' + zsStatusText(latest) + '</span>';
          hint.style.display = '';
        } else {
          hint.innerHTML = '';
          hint.style.display = 'none';
        }
      }
    }
    scheduleDraw();
    buildMarkers();
  }

  // 中枢口径 UI 同步（面板 HTML 只在 render 时生成，切换后不会重建 → 必须手动刷）
  function syncZsModeUI() {
    document.querySelectorAll('[data-zsmode]').forEach((b) => {
      b.classList.toggle('on', (b.dataset.zsmode === 'same') === (zsMode === 'same'));
    });
    const note = document.getElementById('zsModeNote');
    if (note) {
      note.textContent = zsMode === 'same'
        ? '同级别分解（38/39课）：不定义中枢延伸，3 段重叠即成中枢，允许「盘整+盘整」；'
          + '只用于看图分析。此视图只显示 39 课「Ai↔Ai+2 盘整背驰」标注，'
          + '不显示非同级别分解的「段买卖点」（+N根图层）；两者口径不同，不能混用。'
        : '非同级别分解（默认）：中枢允许延伸/扩展/升级，与预警、买卖点口径一致。';
    }
  }

  function syncChips() {
    document.querySelectorAll('[data-layer]').forEach((b) => {
      b.classList.toggle('on', !!layers[b.dataset.layer]);
    });
    // 同级别分解视图不显示段买卖点（非同级别口径）→ 该图层 chip 置灰并禁用
    const segChip = document.querySelector('[data-layer="segPoints"]');
    if (segChip) {
      const same = zsMode === 'same';
      segChip.disabled = same;
      segChip.style.opacity = same ? '0.4' : '';
      segChip.title = same ? '同级别分解视图不显示段买卖点（非同级别口径）' : '';
    }
    const eff = effectiveBarLimit(cur.symbol, cur.interval);
    document.querySelectorAll('[data-bars]').forEach((b) => {
      b.classList.toggle('on', +b.dataset.bars === eff);
    });
    document.querySelectorAll('[data-auto]').forEach((b) => {
      b.classList.toggle('on', +b.dataset.auto === autoSec);
    });
    document.querySelectorAll('[data-zsmode]').forEach((b) => {
      b.classList.toggle('on', (b.dataset.zsmode === 'same') === (zsMode === 'same'));
    });
    const onCount = LAYERS.filter(([k]) => layers[k]).length;
    const lc = document.getElementById('layerCnt');
    if (lc) lc.textContent = onCount + '/' + LAYERS.length + ' 开启';
    const sub = document.getElementById('sheetSub');
    if (sub) sub.textContent = '图层 ' + onCount + '/' + LAYERS.length;
    const note = document.getElementById('barNote');
    if (note) {
      const histN = histBars.length;
      const histTxt = histN ? '已向前加载 ' + histN +
        ' 根更早K线（仅K线，不参与缠论结构/指标计算）' : '';
      const histEnd = histExhausted ? '已到最早历史/加载上限。' : '';
      if (isAShareSymbol(cur.symbol)) {
        const max = ashareMaxBars(cur.interval);
        const snapN = (lastData && lastData.snapshotCount) ? lastData.snapshotCount : loadedBarCount;
        note.textContent = 'A股：结构用 ' +
          (snapN ? snapN : '—') + ' 根K线计算；免费源该周期上限约 ' +
          max + ' 根' +
          (cur.interval === '1d' ? '（日线通常可到 800 根）' : '（分钟线通常 320~400 根）') +
          (histN ? '；' + histTxt : '') +
          '。结构也按实际可取得的根数计算，不是币安的 5000 根。' + histEnd;
      } else {
        const totalN = (lastData && lastData.bars) ? lastData.bars.length : loadedBarCount;
        const baseTxt = histN
          ? '图上已加载 ' + totalN + ' 根K线；最近 ' + eff +
            ' 根为当前结构快照（结构按 5000 根计算后截取）'
          : '图上画最近 ' + eff + ' 根K线（结构按 5000 根计算后截取）';
        const text = baseTxt +
          (histN ? '；' + histTxt : '') + (histExhausted ? '；' + histEnd : '') + '。' +
          (autoSec ? '每 ' + autoSec + ' 秒自动刷新。' : '手动刷新。') +
          '双指缩放、拖动平移；缩到全览会自动加载更早历史（最多 ' +
          HIST_MAX + ' 根，仅K线）。点上方「图层」可隐藏/显示各类标注。';
        note.textContent = text;
        const note2 = document.getElementById('chartnote');
        if (note2) note2.textContent = text;
      }
    }
  }

  function updateStatus() {
    const el = document.getElementById('kstatus');
    if (!el || !lastData) return;
    const ivSec = IV_SEC[lastData.interval] || 900;
    const bars = lastData.bars;
    const live = lastData.live;
    const last = bars[bars.length - 1];
    const now = Math.floor(Date.now() / 1000);
    const curT = live ? live.t : (last.t + ivSec);
    const endT = curT + ivSec;
    const left = Math.max(0, endT - now);
    let html = '';
    if (last) {
      html += '<span>最后K线 <b>' + fmtUTC(last.t) + '</b> UTC</span>';
    }
    html += '<span>当前K线 <b>' + fmtUTCClock(curT) + '–' + fmtUTCClock(endT) + '</b> UTC' +
      '<span class="dim">（' + TZ_LABEL + ' ' + fmtLocalHM(curT) + '–' + fmtLocalHM(endT) + '）</span></span>';
    html += '<span>距收盘 <b>' + fmtCountdown(left) + '</b></span>';
    html += '<span>' + (autoSec ? '每 ' + autoSec + 's 刷新' : '手动刷新') +
      ' · 上次 ' + (lastRefresh
        ? new Date(lastRefresh).toLocaleTimeString('zh-CN', { hour12: false })
        : '—') + '</span>';
    el.innerHTML = html;
  }

  function _liveWsUrl() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    return proto + '://' + location.host + M.withToken('/ws');
  }

  function _closeLiveWs() {
    if (liveWsRetry) { clearTimeout(liveWsRetry); liveWsRetry = null; }
    if (liveRefreshTimer) { clearTimeout(liveRefreshTimer); liveRefreshTimer = null; }
    if (liveWs) {
      const ws = liveWs;
      liveWs = null;
      try { ws.onclose = null; ws.close(); } catch (e) { /* 已关闭 */ }
    }
    liveSubKey = '';
  }

  function _scheduleLiveRefresh() {
    if (liveRefreshTimer) clearTimeout(liveRefreshTimer);
    // 服务端可能同时推 kline + structure；100ms 合并成一次 HTTP 重拉。
    liveRefreshTimer = setTimeout(() => {
      liveRefreshTimer = null;
      if (!lastData || !cur.symbol) return;
      if ((location.hash || '').indexOf('chart') < 0) return;
      load(cur.symbol, cur.interval, true);
    }, 100);
  }

  function connectLiveWs(symbol, interval) {
    _closeLiveWs();
    if (!window.WebSocket) return;
    const key = symbol + '|' + interval;
    liveSubKey = key;
    let retryMs = 3000;
    let conn;
    try { conn = new WebSocket(_liveWsUrl()); } catch (e) { return; }
    liveWs = conn;
    conn.onopen = () => {
      if (liveWs !== conn || liveSubKey !== key) return;
      liveWsRetry = null;
      try { conn.send(JSON.stringify({ action: 'subscribe', symbol: symbol, interval: interval })); }
      catch (e) { /* 忽略 */ }
    };
    conn.onmessage = (ev) => {
      if (liveWs !== conn || liveSubKey !== key) return;
      let msg = null;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (!msg || (msg.symbol && msg.symbol !== symbol) ||
          (msg.interval && msg.interval !== interval)) return;
      if (msg.type === 'structure' || msg.type === 'kline') {
        _scheduleLiveRefresh();
      }
    };
    conn.onerror = () => { /* 由 onclose 统一重连 */ };
    conn.onclose = () => {
      if (liveWs !== conn || liveSubKey !== key) return;
      liveWs = null;
      if ((location.hash || '').indexOf('chart') < 0) return;
      liveWsRetry = setTimeout(() => connectLiveWs(symbol, interval), retryMs);
      retryMs = Math.min(15000, retryMs * 2);
    };
    // 心跳：服务端支持 ping，避免中间层空闲断链
    const hb = setInterval(() => {
      if (liveWs !== conn) { clearInterval(hb); return; }
      try { conn.send(JSON.stringify({ action: 'ping' })); } catch (e) { /* 忽略 */ }
    }, 20000);
    conn._hb = hb;
  }

  // ---------------------------------------------------------------- 全屏查看（R75）
  // 目标：横屏、只看图，且**触控/缩放保持正常**。
  //
  // 🔴 为什么不再用 CSS rotate(90deg)：旋转后 lightweight-charts 的
  //    pointer 命中测试与容器尺寸都按「未旋转」假设工作，实测双指缩放、
  //    自动缩放失效，中枢 overlay 也会错位。正确做法是让**视口真的变成横屏**：
  //      ① App 内：调用 Android 宿主桥 ChartHost.setLandscape(true)
  //         → Activity 切到 SENSOR_LANDSCAPE，WebView 视口真正横过来；
  //      ② 浏览器内：requestFullscreen + screen.orientation.lock('landscape')；
  //      ③ 都不支持：退化为「沉浸竖屏」（只隐藏界面元素，不旋转），
  //         宁可竖着看，也不把触控搞坏。
  let fsMode = null;

  function isFsOn() {
    return document.body.classList.contains('fs-on');
  }

  function hostBridge() {
    const h = window.ChartHost;
    return (h && typeof h.setLandscape === 'function') ? h : null;
  }

  function afterFsChange() {
    // 视口变化后图表库与 overlay 都要重新量一次
    scheduleDraw();
    setTimeout(scheduleDraw, 120);
    setTimeout(scheduleDraw, 360);
  }

  function immersiveFallback() {
    fsMode = 'immersive';
    afterFsChange();
  }

  function enterChartFs() {
    const box = document.getElementById('chartbox');
    if (!box) return;
    document.body.classList.add('fs-on');
    const bridge = hostBridge();
    if (bridge) {
      fsMode = 'host';
      try { bridge.setLandscape(true); } catch (e) { /* 桥异常则继续用 CSS 之外的兜底 */ }
      afterFsChange();
      return;
    }
    const nativeReq = box.requestFullscreen || box.webkitRequestFullscreen;
    if (nativeReq) {
      try {
        const p = nativeReq.call(box);
        if (p && p.then) {
          p.then(() => { fsMode = 'native'; afterFsChange(); })
           .catch(() => immersiveFallback());
        } else {
          fsMode = 'native';
          afterFsChange();
        }
      } catch (e) {
        immersiveFallback();
      }
    } else {
      immersiveFallback();
    }
    try {
      if (screen.orientation && screen.orientation.lock) {
        screen.orientation.lock('landscape').catch(() => {});
      }
    } catch (e) { /* 不支持横屏锁 */ }
  }

  function exitChartFs() {
    document.body.classList.remove('fs-on');
    const bridge = hostBridge();
    if (bridge) {
      try { bridge.setLandscape(false); } catch (e) { /* 忽略 */ }
    }
    try {
      if (document.exitFullscreen && document.fullscreenElement) {
        const p = document.exitFullscreen();
        if (p && p.catch) p.catch(() => {});
      } else if (document.webkitExitFullscreen && document.webkitFullscreenElement) {
        document.webkitExitFullscreen();
      }
    } catch (e) { /* 已退出 */ }
    try {
      if (screen.orientation && screen.orientation.unlock) screen.orientation.unlock();
    } catch (e) { /* 忽略 */ }
    fsMode = null;
    afterFsChange();
  }

  function toggleChartFs() {
    if (isFsOn()) exitChartFs(); else enterChartFs();
  }

  // 旋转/尺寸变化后 overlay 跟着重量（真横屏时 WebView 会触发 resize）
  window.addEventListener('resize', () => { if (chart) scheduleDraw(); });
  window.addEventListener('orientationchange', () => { if (chart) afterFsChange(); });
  document.addEventListener('fullscreenchange', () => { if (chart) afterFsChange(); });

  function sleepMs(ms) { return new Promise((r) => setTimeout(r, ms)); }

  /** 单次请求带 AbortController 超时；K线失败时最多重试 tries 次。 */
  async function apiRetry(url, timeoutMs, tries) {
    let last = null;
    const n = Math.max(1, tries || 1);
    for (let i = 0; i < n; i++) {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), timeoutMs || 25000);
      try {
        return await M.apiRaw(url, { signal: ctrl.signal });
      } catch (e) {
        last = e;
        if (i + 1 < n) await sleepMs(700);
      } finally {
        clearTimeout(timer);
      }
    }
    throw last || new Error('请求失败');
  }
  async function apiSoft(url, timeoutMs, opts) {
    try { return await apiRetry(url, timeoutMs || 10000, 1); }
    catch (e) { return {}; }
  }

  let loadFailures = 0;

  async function load(symbol, interval, soft) {
    // 先记下当前标的：即使图表库未就绪，周期切换/刷新仍然按当前标的走。
    cur = { symbol: symbol, interval: interval };
    dragState = null;
    // 2026-12-27：换品种/周期/K线档位 → 丢掉旧的历史页；同参数刷新则保留，
    // 否则用户好不容易缩出去看的整体行情会被 15 秒软刷新打回 1000 根。
    const limit = effectiveBarLimit(symbol, interval);
    const sameBase = histSymbol === symbol && histInterval === interval &&
      histBaseLimit === limit;
    if (!sameBase) {
      resetHistory(symbol, interval, limit);
    }
    histTouchedAt = 0;
    ensureChart();
    if (!chart) { msg('图表库未加载'); return; }
    const seq = ++loadSeq;
    if (loadTimer) { clearInterval(loadTimer); loadTimer = null; }
    if (!soft) {
      const t0 = Date.now();
      msg('正在拉取 ' + symbol + ' ' + interval + ' …');
      loadTimer = setInterval(() => {
        if (seq !== loadSeq) { clearInterval(loadTimer); loadTimer = null; return; }
        msg('正在拉取 ' + symbol + ' ' + interval + ' … ' +
          Math.round((Date.now() - t0) / 1000) + 's');
      }, 1000);
    }

    let kl, st, hist, segs, mhist;
    // q 提升到 try 块外：段点异步补拉（下方）也在用，const 在 try 内会出作用域
    // （R92 引入的 ReferenceError: q is not defined —— K线画出后 load 中断，
    //   MACD/标记/loading 全停）。
    const q = '?symbol=' + encodeURIComponent(symbol) +
      '&interval=' + encodeURIComponent(interval);
    // 同级别分解（38/39 课）只在「同级别」视图下才请求，避免每次多算
    const qStruct = q + (zsMode === 'same' ? '&sameLevel=1' : '');
    try {
      // K线是主数据：单独重试；结构/信号/段点失败或超时不能拖垮 K线。
      const [klv, aux] = await Promise.all([
        apiRetry('/api/klines' + q + '&limit=' + effectiveBarLimit(symbol, interval),
                 20000, 2),
        Promise.all([
          apiSoft('/api/structures' + qStruct, 6000),
          apiSoft('/api/signals' + q + '&limit=300', 6000),
          // 段点（尾档）改为**异步补拉**：实测尾档回放可达 16s、全量 30~77s，
          // 放进首屏 Promise.all 会把画图拖死，并在每根K线收盘后触发全量回放风暴。
          Promise.resolve({}),
          // 片区背离 / 背驰 / 段点等全类型历史（/api/signals 只给笔买卖点）
          M.api('/signals?limit=300&group=0').catch(() => ({ items: [] })),
        ]),
      ]);
      kl = klv || {};
      st = aux[0] && aux[0].bars ? aux[0] : {};
      hist = aux[1] || {}; segs = aux[2] || {}; mhist = aux[3] || {};
    } catch (e) {
      if (loadTimer) { clearInterval(loadTimer); loadTimer = null; }
      if (seq !== loadSeq) return;
      loadFailures++;
      msg(e && e.message ? e.message : '网络超时', true, true);
      // 瞬断/冷启动：自动再试一次，避免用户手动重开页面
      if (loadFailures <= 2) {
        setTimeout(() => { if (seq === loadSeq) load(symbol, interval, false); }, 4000);
      }
      return;
    }
    loadFailures = 0;
    if (loadTimer) { clearInterval(loadTimer); loadTimer = null; }
    if (seq !== loadSeq) return;

    const bars = kl.bars || [];
    if (!bars.length) { msg('该品种没有返回K线'); return; }
    const t0 = bars[0].t;
    // 2026-12-27：合并已向前加载的更早历史。结构只按 bars（最近 5000 根）算，
    // 更早的只作为价格背景；换周期/换档位时 histBars 已被 resetHistory 清空。
    // 同时收留「上一份快照里、这次快照已经滑出去」的K线，避免软刷新在
    // 已加载历史与最新快照之间留下逐根缺口（每次刷新滑出一根）。
    const oldBars = (sameBase && lastData && lastData.bars) ? lastData.bars : null;
    const prevOlder = oldBars ? oldBars.filter((b) => b.t < t0) : [];
    const olderMap = {};
    histBars.concat(prevOlder).forEach((b) => {
      if (b && b.t != null && b.t < t0) olderMap[b.t] = b;
    });
    let older = Object.keys(olderMap).map((k) => olderMap[k])
      .sort((a, b) => a.t - b.t);
    const maxOlder = Math.max(0, HIST_MAX - bars.length);
    if (older.length > maxOlder) older = older.slice(-maxOlder);
    histBars = older;
    const allBars = older.concat(bars);
    loadedBarCount = allBars.length;
    const times = allBars.map((b) => b.t);
    let vis = null;
    try { vis = soft ? chart.timeScale().getVisibleLogicalRange() : null; } catch (e) { vis = null; }
    // 软刷新时前面可能多出历史页：逻辑下标整体右移，保持同一时间视窗。
    if (vis && oldBars && oldBars.length) {
      const idx = allBars.findIndex((b) => b.t === oldBars[0].t);
      if (idx > 0) vis = { from: vis.from + idx, to: vis.to + idx };
    }

    // 已收盘 bars 由服务端与结构计算共用；live 是尚未收盘的当前 K 线
    // （服务端明确「只画不入引擎」）。必须画出来，否则盘中出现的止损/止盈
    // 影线在手机图上完全看不到，用户会以为没打到止损。
    const liveBar = (kl.live && kl.live.t && (!bars.length ||
      kl.live.t >= bars[bars.length - 1].t)) ? kl.live : null;
    candle.setData(allBars.map((b) => ({
      time: b.t, open: b.o, high: b.h, low: b.l, close: b.c,
    })));
    if (liveBar) {
      candle.update({
        time: liveBar.t, open: liveBar.o, high: liveBar.h,
        low: liveBar.l, close: liveBar.c,
      });
    }

    const biPts = [];
    const biDashPts = [];
    (st.bi || []).forEach((b) => {
      [b.a, b.b].forEach((p) => {
        if (p && p.t >= t0) biPts.push({ time: p.t, value: p.p });
      });
    });
    // 未确认笔：引擎目前 fakeBi 基本为空（笔列表只给已完成的笔），有就画虚线
    (st.fakeBi || []).forEach((b) => {
      [b.a, b.b].forEach((p) => {
        if (p && p.t >= t0) biDashPts.push({ time: p.t, value: p.p });
      });
    });
    const segPts = [];
    const segDashPts = [];
    const segProvisional = [];
    (st.seg || []).forEach((s) => {
      const pts = [];
      [s.a, s.b].forEach((p) => {
        if (p && p.t >= t0) pts.push({ time: p.t, value: p.p });
      });
      if (s.tailExt && s.tailExt.t >= t0) {
        pts.push({ time: s.tailExt.t, value: s.tailExt.p });
      }
      // 未确认段（kind=provisional / confirmed=false）画虚线，含末段延伸 tailExt
      if (s.confirmed === false) { segDashPts.push(...pts); segProvisional.push(s); }
      else segPts.push(...pts);
    });
    // R56/R63/R76：背驰段高亮。
    //   · 活动窗口：顶=洋红 / 底=青绿，实线；
    //   · 历史窗口 + 历史背驰信号：橙色实线；
    // 🔴 R76 修复：过去把所有历史段塞进**同一条 LineSeries**，图表库会把
    //    「段A终点 → 段B起点」直接连起来，图上就出现一条莫名其妙的橙色直线。
    //    现在改成「每个连续段 run 一根独立 series」，run 之间根本不存在连线。
    // 原始段下标 → 点列（同一下标只取一次，避免重复点）
    const _segPtsOf = (seg) => {
      const pts = [];
      [seg.a, seg.b].forEach((p) => {
        if (p && p.t >= t0) pts.push({ time: p.t, value: p.p });
      });
      if (seg.tailExt && seg.tailExt.t >= t0) {
        pts.push({ time: seg.tailExt.t, value: seg.tailExt.p });
      }
      const seen = {};
      return pts.filter((p) => (seen[p.time] ? false : (seen[p.time] = true)));
    };
    // ---- ① 窗口（活动 + 最近关闭）----
    const _activeRaw = new Set();
    const _closedRows = [];
    const _rowSegs = (w) => {
      const rr = [];
      (w.leaveSegments || []).forEach((x) => {
        const n = Number(x);
        if (Number.isInteger(n)) rr.push(n);
      });
      if (!rr.length && w.leaveSegment != null) {
        const n = Number(w.leaveSegment);
        if (Number.isInteger(n)) rr.push(n);
      }
      return rr;
    };
    (st.divWindows || []).forEach((w) => {
      const isOpen = !!w.open;
      const key = isOpen ? (w.divType === 'top' ? 'top' : 'bot') : 'closed';
      _rowSegs(w).forEach((raw) => {
        if (isOpen) _activeRaw.add(raw);
        else _closedRows.push(raw);
      });
    });

    // ---- ② 历史背驰信号 → 所在段（只取没被窗口覆盖的段）----
    const _histRaw = new Set();
    const _histRows = [];
    const _addHistSegAt = (tRaw) => {
      const t = Number(tRaw);
      if (!Number.isFinite(t)) return;
      let best = null;
      let bestD = Infinity;
      (st.seg || []).forEach((x) => {
        const a = Number(x.a && x.a.t);
        const b = Number((x.b && x.b.t) || (x.tailExt && x.tailExt.t));
        if (!Number.isFinite(a) || !Number.isFinite(b)) return;
        const raw = Number(x.i) - 1;
        if (_activeRaw.has(raw)) return;
        let d = 0;
        if (t < a) d = a - t;
        else if (t > b) d = t - b;
        if (d < bestD) { bestD = d; best = x; }
      });
      if (!best || bestD > 2 * (IV_SEC[interval] || 900)) return;
      const raw = Number(best.i) - 1;
      if (_histRaw.has(raw)) return;
      _histRaw.add(raw);
      _histRows.push(raw);
    };
    const _isHistDivKind = (k) => k === 'top' || k === 'bot' ||
      k === 'seg_top' || k === 'seg_bot';
    ((hist && hist.signals) || []).forEach((x) => {
      if (_isHistDivKind(String(x.kind || ''))) _addHistSegAt(x.t);
    });
    ((mhist && mhist.items) || []).forEach((x) => {
      // 全局信号流可能混入其它品种：带 symbol 的必须与本图一致，否则会把
      // 别人的时间点映射到本图的段上，画出莫名其妙的橙色线段。
      if (x && x.symbol && String(x.symbol).toUpperCase() !== String(symbol).toUpperCase()) return;
      if (_isHistDivKind(String(x.kind || ''))) _addHistSegAt(x.t);
    });
    ((st && st.signals) || []).forEach((x) => {
      if (_isHistDivKind(String(x.kind || ''))) _addHistSegAt(x.t);
    });

    // ---- ③ 全局按段下标排序，再切「连续段」run ----
    // ⚠️ 必须先合并排序再切 run：窗口段与历史信号段的顺序是乱的（历史可能比窗口更早），
    // 只要顺序错一次，run 就会跨段合并，图上立刻出现横跨很远的连线。
    const _segByRaw = (raw) => (st.seg || []).find((x) => Number(x.i) === raw + 1);
    const _closedAll = Array.from(new Set(_closedRows));
    const _histAll = Array.from(new Set(_histRows))
      .filter((r) => !_closedAll.includes(r));
    const _entries = [];
    _closedAll.forEach((raw) => _entries.push({ raw: raw, key: 'closed' }));
    _histAll.forEach((raw) => _entries.push({ raw: raw, key: 'closed' }));
    (st.divWindows || []).forEach((w) => {
      if (!w.open) return;
      const key = w.divType === 'top' ? 'top' : 'bot';
      _rowSegs(w).forEach((raw) => _entries.push({ raw: raw, key: key }));
    });
    _entries.sort((a, b) => a.raw - b.raw);

    const divSegRuns = { closed: [], top: [], bot: [] };
    const _lastRaw = { closed: null, top: null, bot: null };
    const _ivSec = IV_SEC[interval] || 900;
    _entries.forEach((e) => {
      const seg = _segByRaw(e.raw);
      if (!seg) return;
      const pts = _segPtsOf(seg);
      if (!pts.length) return;
      const arr = divSegRuns[e.key];
      const prev = arr[arr.length - 1];
      // 只有「下标相邻」且「时间相接」才并成同一条折线；
      // 时间断档超过 3 根K线也强制断开 —— 双保险，避免任何情况下出现跨段长线。
      const _prevEnd = prev ? prev[prev.length - 1].time : null;
      const _adjacent = prev && _lastRaw[e.key] === e.raw - 1 &&
        _prevEnd != null && (pts[0].time - _prevEnd) <= 3 * _ivSec;
      if (_adjacent) {
        const have = new Set(prev.map((p) => p.time));
        pts.forEach((p) => { if (!have.has(p.time)) { prev.push(p); have.add(p.time); } });
      } else {
        arr.push(pts.slice());
      }
      _lastRaw[e.key] = e.raw;
    });
    // 历史背驰只保留最近 12 段，避免 series 数量无限增长
    if (divSegRuns.closed.length > 12) {
      divSegRuns.closed = divSegRuns.closed.slice(-12);
    }

    const zsAll = (st.zs || []).filter((z) => z.t1 >= t0);
    const segZsAll = (st.segZs || []).filter((z) => z.t1 >= t0);
    const hlZsAll = (st.hlZs || []).filter((z) => z.t1 >= t0);
    const trends = (st.trends || []).filter((z) => z.t1 >= t0);
    // trendsHigh：旧字段（需 ≥3 个已完成走势类型才有值，通常为空），
    // 且前端从未用于渲染 —— 2026-12-13 移除死数据，高级别中枢走 hlZs。

    window.__lastDivRuns = divSegRuns;
    st.macd = st.macd || {};
    lastData = {
      symbol: symbol, interval: interval, bars: allBars, times: times,
      snapshotCount: bars.length,
      live: liveBar, t0: t0,
      biPts: dedupe(biPts), segPts: dedupe(segPts),
      biDashPts: dedupe(biDashPts), segDashPts: dedupe(segDashPts),
      segProvisional: segProvisional,
      divSegRuns: divSegRuns,
      // 调试用：验收脚本据此核对「背驰段 run 是否跨段连线」
      __debug: true,
      zsAll: zsAll, segZsAll: segZsAll, hlZsAll: hlZsAll,
      slUnits: (st.sameLevel && st.sameLevel.units) || [],
      slForce: (st.sameLevel && st.sameLevel.force) || [],
      trends: trends, lastT: bars[bars.length - 1].t,
      st: st, hist: hist, segs: segs, mhist: mhist,
    };

    // R92：段点异步补拉（不阻塞首屏；warm=0 不触发全量回放）
    // 2026-12-15：同级别分解视图不请求/不显示段买卖点（非同级别分解口径）。
    if (layers.segPoints && zsMode !== 'same') {
      apiRetry('/api/segpoints' + q + '&warm=0', 30000, 0)
        .then((d) => {
          if (seq !== loadSeq || !lastData) return;
          lastData.segs = d || {};
          buildMarkers();
        })
        .catch(() => { /* 段点失败不影响主图 */ });
    }
    applyLayers();
    updateMacd(st.macd, t0, bars[bars.length - 1].t);

    if (vis) {
      try { chart.timeScale().setVisibleLogicalRange(vis); } catch (e) { /* 忽略 */ }
    } else {
      chart.timeScale().fitContent();
    }
    scheduleDraw();

    const last = bars[bars.length - 1];
    const shown = liveBar || last;
    updateOHLC({ open: shown.o, high: shown.h, low: shown.l, close: shown.c }, shown.t);
    // A 股：补一次市场元信息（复权/交易时段），失败不影响图
    if (isAShareSymbol(symbol)) {
      M.apiRaw('/api/meta?symbol=' + encodeURIComponent(symbol) +
               '&interval=' + encodeURIComponent(interval))
        .then((m) => {
          const el = document.getElementById('mktInfo');
          if (!el || !m) return;
          const S = { open: '交易中', lunch: '午休', pre: '盘前', post: '盘后',
                      closed: '休市' };
          el.textContent = 'A股 · ' + (m.adjustLabel || '前复权') +
            ' · ' + (S[m.session] || m.session || '—');
        }).catch(() => { /* 忽略 */ });
    }
    hideMsg();
    syncChips();
    loadPositions(symbol, interval);
    lastRefresh = Date.now();
    updateStatus();
  }

  // ---------------------------------------------------------------- 实时持仓
  // 数据源：量化引擎每秒写 state/status.json，chartapi 的 /api/m/positions 只读转发。
  // 图表上要能直接看到：成本线、止损、止盈、进场 K 线和持仓区间。
  async function loadPositions(symbol, interval) {
    let d = null;
    try {
      d = await apiSoft('/api/m/positions', 6000);
    } catch (e) {
      d = null;
    }
    posAll = (d && d.positions) ? d.positions : [];
    posData = null;
    for (const p of posAll) {
      if (p.symbol === symbol && (!p.interval || p.interval === interval)) {
        posData = p;
        break;
      }
    }
    if (!posData || (dragState && dragState.symbol !== posData.symbol)) dragState = null;
    renderPosBar(d);
    scheduleDraw();
  }

  function intervalOfCur() { return (cur && cur.interval) || '15m'; }

  function fmtPx(v) {
    const n = Number(v);
    if (!isFinite(n) || n === 0) return '—';
    if (n >= 1000) return n.toFixed(2);
    if (n >= 1) return n.toFixed(4).replace(/0+$/, '').replace(/\.$/, '');
    return n.toPrecision(6);
  }

  function renderPosBar(d) {
    const el = document.getElementById('posbar');
    if (!el) return;
    const p = posData;
    if (!p) {
      const others = (posAll || []).filter((x) => x !== p);
      if (!others.length) {
        el.innerHTML = '';
        el.style.display = 'none';
        return;
      }
      el.style.display = '';
      el.innerHTML = '<span class="plab dim">其他持仓</span>' + others.map((o) => {
        const sd = o.side === 'short' ? '空' : '多';
        const col = Number(o.unrealized) >= 0 ? UP : DOWN;
        const jump = M.esc(o.symbol) + '|' + M.esc(o.interval || '15m');
        return '<span class="pchip tap" data-jump="' + jump + '">' +
          M.esc(o.symbol) + ' <b>' + sd + '</b> ' +
          '<span style="color:' + col + '">' + (Number(o.unrealized) >= 0 ? '+' : '') +
          Number(o.unrealized).toFixed(2) + '</span> ' +
          '<span class="dim">' + M.esc(o.interval || '') + '</span></span>';
      }).join('');
      return;
    }
    const short = p.side === 'short';
    const sd = short ? '空' : '多';
    const pnl = Number(p.unrealized || 0);
    const col = pnl >= 0 ? UP : DOWN;
    const stale = d && d.stale;
    const hold = Number(p.hold_seconds || 0);
    const holdText = hold >= 3600
      ? (hold / 3600).toFixed(1) + 'h'
      : Math.round(hold / 60) + 'm';
    el.style.display = '';
    const selfJump = M.esc(p.symbol) + '|' + M.esc(p.interval || intervalOfCur());
    el.innerHTML =
      '<span class="pchip on tap ' + (short ? 'short' : 'long') + '" data-jump="' +
        selfJump + '">' +
        '<b>' + sd + '</b> ' + M.esc(p.symbol) +
        ' <span class="dim">' + M.esc(p.interval || '') + ' ' +
        Number(p.leverage || 1).toFixed(0) + 'x</span></span>' +
      '<span class="pchip">成本 <b>' + fmtPx(p.entry_price) + '</b></span>' +
      '<span class="pchip">现价 <b>' + fmtPx(p.price) + '</b></span>' +
      '<span class="pchip" style="color:' + col + '">' +
        (pnl >= 0 ? '+' : '') + pnl.toFixed(2) + ' USDT (' +
        (Number(p.unrealized_pct) >= 0 ? '+' : '') +
        Number(p.unrealized_pct).toFixed(2) + '%)</span>' +
      '<span class="pchip dim">止损 ' + fmtPx(p.stop) + '</span>' +
      '<span class="pchip dim">止盈 ' + fmtPx(p.take_profit) + '</span>' +
      '<span class="pchip dim">持 ' + holdText + '</span>' +
      (stale ? '<span class="pchip warn">引擎状态过期</span>' :
        '<span class="pchip tap adj" data-adjust="1">⚙️ 调/拖止损止盈</span>');
  }

  /** 画仓位线：成本/止损/止盈横线 + 进场竖线 + 盈亏色带。 */
  function drawPosition() {
    if (!posCtx || !posCanvas) return;
    const pctx = posCtx;
    const w = posCanvas.width, h = posCanvas.height;
    const dpr = window.devicePixelRatio || 1;
    pctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    pctx.clearRect(0, 0, w / dpr, h / dpr);
    if (!chart || !candle || !posData) return;
    const W = w / dpr;
    const ts = chart.timeScale();
    let vr = null;
    try { vr = ts.getVisibleRange ? ts.getVisibleRange() : null; } catch (e) { vr = null; }
    const short = posData.side === 'short';
    const entry = Number(posData.entry_price) || 0;
    const drag = (dragState && dragState.symbol === posData.symbol) ? dragState : null;
    const stop = drag && drag.kind === 'stop' ? drag.price : (Number(posData.stop) || 0);
    const tp = drag && drag.kind === 'tp' ? drag.price : (Number(posData.take_profit) || 0);
    const nowPx = Number(posData.price) || 0;
    if (!entry) return;

    // 进场 K 线：把 entry_ts 对齐到它所在的那根收盘 K 线
    let entryBar = 0;
    if (lastData && lastData.times && posData.entry_ts) {
      for (const t of lastData.times) {
        if (t <= posData.entry_ts) entryBar = t;
        else break;
      }
    }
    const xOf = (t) => {
      const x = ts.timeToCoordinate(t);
      if (x != null) return x;
      if (vr && vr.from != null && t < vr.from) return 0;
      if (vr && vr.to != null && t > vr.to) return W;
      return null;
    };
    const yOf = (p) => candle.priceToCoordinate(p);
    const H = h / dpr;

    // ① 盈亏色带：从进场那根到最右，夹在成本价与现价之间
    if (entryBar && nowPx) {
      const x0 = xOf(entryBar);
      const yA = yOf(entry);
      const yB = yOf(nowPx);
      if (x0 != null && yA != null && yB != null && x0 < W) {
        const left = Math.max(0, x0);
        const top = Math.min(yA, yB);
        const bh = Math.abs(yB - yA);
        pctx.fillStyle = nowPx >= entry ? 'rgba(14,203,129,.14)' : 'rgba(246,70,93,.14)';
        pctx.fillRect(left, top, W - left, Math.max(1, bh));
        // 进场竖线
        pctx.strokeStyle = 'rgba(230,236,247,.45)';
        pctx.lineWidth = 1;
        if (pctx.setLineDash) pctx.setLineDash([3, 3]);
        pctx.beginPath();
        pctx.moveTo(x0, 0);
        pctx.lineTo(x0, h / dpr);
        pctx.stroke();
        if (pctx.setLineDash) pctx.setLineDash([]);
        // 进场标记：空心框圈住进场 K 线 + 底部时间标签 + 实体旁「进场」标签
        const bar = (lastData.bars || []).find((b) => b.t === entryBar);
        const bw = Math.max(9, Math.abs((ts.timeToCoordinate(entryBar) || 0) -
                                       (ts.timeToCoordinate(entryBar - 900) || 0)) * 0.9);
        if (bar) {
          const yHi0 = yOf(Number(bar.h));
          const yLo0 = yOf(Number(bar.l));
          if (yHi0 != null && yLo0 != null) {
            pctx.strokeStyle = short ? '#FF8A9A' : '#7CF0C2';
            pctx.lineWidth = 1.6;
            if (pctx.setLineDash) pctx.setLineDash([]);
            pctx.strokeRect(x0 - bw / 2, yHi0 - 4, bw, Math.max(6, yLo0 - yHi0) + 8);
            // 底部时间标签（进场那根的 K 线时间）
            const tl = '进场 ' + fmtLocalHM(entryBar);
            pctx.font = 'bold 9px -apple-system,sans-serif';
            const tlw = pctx.measureText(tl).width;
            // 放主图顶部：那里通常最空，也不会压到 MACD 副图或时间轴
            const ty = 16;
            pctx.fillStyle = short ? 'rgba(246,70,93,.92)' : 'rgba(14,203,129,.92)';
            pctx.fillRect(x0 - tlw / 2 - 4, ty - 10, tlw + 8, 13);
            pctx.fillStyle = '#0B0F14';
            pctx.fillText(tl, x0 - tlw / 2, ty);
          }
        }
        const label = short ? '开空' : '开多';
        pctx.font = '10px -apple-system,sans-serif';
        const tw = pctx.measureText(label).width;
        let by, yHi = null, yLo = null;
        if (bar) {
          yHi = yOf(Number(bar.h));
          yLo = yOf(Number(bar.l));
          if (yHi != null && yLo != null) {
            by = short ? yHi - 8 : yLo + 18;
          }
        }
        if (by == null) by = Math.max(12, Math.min(top - 8, h / dpr - 8));
        by = Math.max(12, Math.min(by, h / dpr - 6));
        const bx = Math.min(Math.max(x0 + 3, 2), W - tw - 10);
        pctx.fillStyle = short ? 'rgba(246,70,93,.92)' : 'rgba(14,203,129,.92)';
        pctx.fillRect(bx, by - 10, tw + 8, 13);
        pctx.fillStyle = '#0B0F14';
        pctx.fillText(label, bx + 4, by);
        // 小箭头指向进场那根 K 线
        pctx.strokeStyle = short ? 'rgba(246,70,93,.9)' : 'rgba(14,203,129,.9)';
        pctx.lineWidth = 1.6;
        pctx.beginPath();
        pctx.moveTo(x0, by - (short ? -2 : 4));
        pctx.lineTo(x0, short ? (yHi != null ? yHi : by) : (yLo != null ? yLo : by));
        pctx.stroke();
      }
    }

    // ② 三条价格线（成本实线 + 止损/止盈虚线），右侧带文字
    const lines = [
      { p: entry, color: '#8AB4F8', text: '成本 ' + fmtPx(entry), dash: [],
        width: 1.8, strong: true },
      { p: stop, color: DOWN, text: '止损 ' + fmtPx(stop), dash: [5, 3], width: 1.2 },
      { p: tp, color: UP, text: '止盈 ' + fmtPx(tp), dash: [5, 3], width: 1.2 },
    ];
    pctx.font = '10px -apple-system,sans-serif';
    const placed = [];
    // 先画线，再统一排标签（同一侧、避免两条线靠太近时文字叠在一起）
    const drawn = [];
    for (const ln of lines) {
      if (!ln.p || ln.p <= 0) continue;
      const y = yOf(ln.p);
      if (y == null || y < 0 || y > h / dpr) continue;
      pctx.strokeStyle = ln.color;
      pctx.lineWidth = ln.width || 1.2;
      if (pctx.setLineDash) pctx.setLineDash(ln.dash);
      pctx.beginPath();
      pctx.moveTo(0, y);
      pctx.lineTo(W, y);
      pctx.stroke();
      if (pctx.setLineDash) pctx.setLineDash([]);
      drawn.push({ y: y, color: ln.color, text: ln.text, strong: !!ln.strong });
    }
    // 从上到下排布，间距不足 13px 就往下推，底部超出画布则往上收
    drawn.sort((a, b) => a.y - b.y);
    for (const d of drawn) {
      let y = d.y;
      for (const q of placed) {
        if (Math.abs(y - q) < 14) y = q + 14;
      }
      if (y > H - 8) y = H - 8;
      placed.push(y);
      d.labelY = y;
    }
    for (const d of drawn) {
      // 成本线标签用「实底 pill」抢注意力；止损/止盈用半透明底
      const strong = !!d.strong;
      pctx.font = strong ? 'bold 10px -apple-system,sans-serif'
                        : '9px -apple-system,sans-serif';
      const tw = pctx.measureText(d.text).width;
      const bx = 4;
      const ly = d.labelY != null ? d.labelY : d.y;
      const bh = strong ? 14 : 12;
      pctx.fillStyle = strong ? d.color : 'rgba(10,12,16,.88)';
      pctx.fillRect(bx - 2, ly - bh + 3, tw + 8, bh);
      pctx.fillStyle = strong ? '#0B0F14' : d.color;
      pctx.fillText(d.text, bx + 2, ly);
      // 成本线左端加一个小三角，指向那条线
      if (strong) {
        pctx.fillStyle = d.color;
        pctx.beginPath();
        pctx.moveTo(bx + tw + 10, ly - 4);
        pctx.lineTo(bx + tw + 16, ly - 4);
        pctx.lineTo(bx + tw + 10, ly + 2);
        pctx.closePath();
        pctx.fill();
      }
    }

    // ③ 右侧可拖动把手：止损/止盈各一个，像币安/欧易那样直接拖线
    const handles = [
      { kind: 'stop', p: stop, color: DOWN, text: '止损 ' + fmtPx(stop) },
      { kind: 'tp', p: tp, color: UP, text: '止盈 ' + fmtPx(tp) },
    ];
    const Hh = H;
    const hw = 78, hh = 20;
    for (const h of handles) {
      if (!h.p || h.p <= 0) continue;
      const y = yOf(h.p);
      if (y == null || y < 0 || y > Hh) continue;
      const hx = W - hw - 3;
      const hy = Math.max(2, Math.min(Hh - hh - 2, y - hh / 2));
      pctx.fillStyle = h.color;
      pctx.strokeStyle = 'rgba(8,12,18,.85)';
      pctx.lineWidth = 1;
      if (pctx.roundRect) {
        pctx.beginPath();
        pctx.roundRect(hx, hy, hw, hh, 5);
        pctx.fill(); pctx.stroke();
      } else {
        pctx.fillRect(hx, hy, hw, hh);
      }
      pctx.fillStyle = '#0B0F14';
      pctx.font = 'bold 10px -apple-system,sans-serif';
      pctx.fillText(h.text, hx + 7, hy + 14);
      // 右侧小拖动点
      pctx.fillStyle = 'rgba(8,12,18,.55)';
      for (let k = 0; k < 3; k++) {
        pctx.beginPath();
        pctx.arc(hx + hw - 11, hy + 6 + k * 4, 1.1, 0, Math.PI * 2);
        pctx.fill();
      }
    }
  }

  // ---------------------------------------------------------------- 拖动止损/止盈
  function snapDragPrice(v) {
    const a = Math.abs(v);
    const d = a >= 1000 ? 2 : a >= 10 ? 3 : a >= 1 ? 4 : 6;
    return Number(v.toFixed(d));
  }

  function dragHit(e) {
    if (!posData || !chart || !candle || !chartHost || !ctx) return null;
    const rect = chartHost.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    if (x < 0 || x > rect.width || y < 0 || y > rect.height) return null;
    const yOf = (p) => candle.priceToCoordinate(p);
    const cands = [];
    for (const [kind, p] of [['stop', Number(posData.stop)], ['tp', Number(posData.take_profit)]]) {
      if (!(p > 0)) continue;
      const yy = yOf(p);
      if (yy == null) continue;
      cands.push({ kind, p, y: yy, dist: Math.abs(y - yy) });
    }
    cands.sort((a, b) => a.dist - b.dist);
    const hit = cands[0];
    if (!hit || hit.dist > 13) return null;
    return hit;
  }

  function dragValidate(kind, value) {
    if (!posData || !(value > 0)) return '价格不对';
    const price = Number(posData.price) || 0;
    const short = posData.side === 'short';
    const stop = Number(posData.stop) || 0;
    const tp = Number(posData.take_profit) || 0;
    if (kind === 'stop') {
      if (short ? value <= price : value >= price) {
        return short ? '空单止损要高于现价' : '多单止损要低于现价';
      }
      if (short ? !(value > tp) : !(value < tp)) {
        return short ? '空单止损要高于止盈' : '多单止损要低于止盈';
      }
    } else {
      if (short ? value >= price : value <= price) {
        return short ? '空单止盈要低于现价' : '多单止盈要高于现价';
      }
      if (short ? !(value < stop) : !(value > stop)) {
        return short ? '空单止盈要低于止损' : '多单止盈要高于止损';
      }
    }
    return '';
  }

  function bindPositionDrag() {
    const box = document.getElementById('chartbox');
    if (!box || box.__posDragBound) return;
    box.__posDragBound = true;
    box.addEventListener('pointerdown', (e) => {
      const hit = dragHit(e);
      if (!hit) return;
      e.preventDefault();
      e.stopPropagation();
      dragState = {
        kind: hit.kind, price: hit.p, startY: e.clientY,
        moved: false, symbol: posData.symbol, short: posData.side === 'short',
      };
      try { box.setPointerCapture(e.pointerId); } catch (_) {}
      window.addEventListener('pointermove', onDragMove, true);
      window.addEventListener('pointerup', onDragEnd, true);
      window.addEventListener('pointercancel', onDragCancel, true);
      scheduleDraw();
    }, true);
  }

  function onDragMove(e) {
    if (!dragState || !candle || !chartHost) return;
    e.preventDefault();
    e.stopPropagation();
    const rect = chartHost.getBoundingClientRect();
    const y = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    if (Math.abs(e.clientY - dragState.startY) > 2) dragState.moved = true;
    let price = null;
    try { price = candle.coordinateToPrice(y); } catch (_) { price = null; }
    if (!(price > 0)) return;
    dragState.price = snapDragPrice(price);
    if (!dragRaf) {
      dragRaf = requestAnimationFrame(() => { dragRaf = 0; drawPosition(); });
    }
  }

  function endDragListeners() {
    window.removeEventListener('pointermove', onDragMove, true);
    window.removeEventListener('pointerup', onDragEnd, true);
    window.removeEventListener('pointercancel', onDragCancel, true);
  }

  function onDragCancel() {
    endDragListeners();
    dragState = null;
    scheduleDraw();
  }

  function onDragEnd(e) {
    if (!dragState) return;
    e.preventDefault();
    e.stopPropagation();
    const d = dragState;
    endDragListeners();
    if (!d.moved) {
      dragState = null;
      scheduleDraw();
      return;
    }
    const err = dragValidate(d.kind, d.price);
    if (err) {
      dragState = null;
      scheduleDraw();
      M.toast(err);
      return;
    }
    const body = { symbol: d.symbol };
    body[d.kind === 'stop' ? 'stop' : 'take_profit'] = d.price;
    dragState = null;
    M.apiRaw('/api/m/positions/adjust', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(() => {
      if (posData && posData.symbol === d.symbol) {
        if (d.kind === 'stop') posData.stop = d.price;
        else posData.take_profit = d.price;
      }
      scheduleDraw();
      M.toast('已提交：' + (d.kind === 'stop' ? '止损 ' : '止盈 ') + fmtPx(d.price) + '（≤20秒生效）');
      setTimeout(() => loadPositions(cur.symbol, cur.interval), 1500);
      setTimeout(() => loadPositions(cur.symbol, cur.interval), 6500);
    }).catch((err2) => {
      scheduleDraw();
      M.toast('调整失败：' + (err2 && err2.message ? err2.message : '网络错误'));
    });
  }

  function dedupe(pts) {
    const m = {};
    pts.forEach((p) => { m[p.time] = p; });
    return Object.keys(m).map((k) => m[k]).sort((a, b) => a.time - b.time);
  }

  function setupTimers() {
    clearTimers();
    if (autoSec > 0) {
      autoTimer = setInterval(() => {
        if (document.visibilityState === 'visible' &&
            (location.hash || '').indexOf('chart') >= 0) {
          load(cur.symbol, cur.interval, true);
        }
      }, autoSec * 1000);
    }
    tickTimer = setInterval(updateStatus, 1000);
    // 持仓线独立刷新：与 K 线自动刷新解耦，5 秒一次（数据源是本地 JSON，很便宜）
    if (posTimer) clearInterval(posTimer);
    posTimer = setInterval(() => {
      if (document.visibilityState === 'visible' &&
          (location.hash || '').indexOf('chart') >= 0 && cur.symbol) {
        loadPositions(cur.symbol, cur.interval);
      }
    }, 5000);
  }

  function clearTimers() {
    if (autoTimer) { clearInterval(autoTimer); autoTimer = null; }
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
    if (posTimer) { clearInterval(posTimer); posTimer = null; }
  }

  function chipsHTML(list) {
    return list.join('');
  }

  function render(args) {
    // 换屏/换品种时清掉上一份数据：否则 tickTimer 会拿旧的 lastData 去更新
    // 新页面的状态栏，出现「状态说已加载、图还是空」的假象（实测踩到）。
    lastData = null;
    resetHistory('', '', 0);
    const targets = (window.__targets || []);
    let symbol = args[0] ? decodeURIComponent(args[0]) : '';
    let interval = args[1] ? decodeURIComponent(args[1]) : '';
    if (!symbol) {
      symbol = targets.length ? targets[0].symbol : 'BTCUSDT';
      interval = targets.length ? targets[0].interval : '15m';
    }
    if (!interval) interval = '15m';
    const ashare = isAShareSymbol(symbol);
    if (ashare && ASHARE_IVS.indexOf(interval) < 0) interval = '15m';
    const ivList = ashare ? ASHARE_IVS : ALL_IVS;

    document.getElementById('topbar').innerHTML =
      '<span class="ttl">图表</span><span class="spacer"></span>' +
      '<span class="sub">' + M.esc(symbol) + ' · ' + M.esc(interval) +
      (ashare ? ' · A股 前复权' : '') +
      ' · ' + CHART_BUILD + '</span>';

    const tgtChips = targets.map((t) =>
      '<button class="chip' + (t.symbol === symbol && t.interval === interval ? ' on' : '') +
      '" data-tgt="' + M.esc(t.symbol) + '|' + M.esc(t.interval) + '">' +
      M.esc(t.symbol) + ' ' + M.esc(t.interval) + '</button>').join('');
    const layerChips = LAYERS.map(([k, label, color]) =>
      '<button class="chip lyr' + (layers[k] ? ' on' : '') + '" data-layer="' + k + '">' +
      '<i style="background:' + color + '"></i>' + label + '</button>').join('');
    const barChoices = barChoicesFor(symbol, interval);
    const effBarLimit = effectiveBarLimit(symbol, interval);
    const barChips = barChoices.map((n) =>
      '<button class="chip' + (effBarLimit === n ? ' on' : '') + '" data-bars="' + n + '">' +
      n +
      '</button>').join('');
    const autoChips = AUTO_CHOICES.map((n) =>
      '<button class="chip' + (autoSec === n ? ' on' : '') + '" data-auto="' + n + '">' +
      (n === 0 ? '关' : n + 's') + '</button>').join('');

    document.getElementById('screen').innerHTML =
      // 一行：品种 · 周期 · 最新价 · 刷新 · 设置
      '<div id="chartbar">' +
        '<span class="sym">' + M.esc(symbol) + '</span>' +
        '<select id="ivSelTop" class="msel">' +
          ivList.map((iv) => '<option value="' + iv + '"' +
            (iv === interval ? ' selected' : '') + '>' + iv + '</option>').join('') +
        '</select>' +
        '<span class="px" id="barpx">—</span>' +
        '<span class="spacer"></span>' +
        '<button class="ibtn" id="ashBtn" aria-label="看A股">A股</button>' +
        '<button class="ibtn" id="reload" aria-label="刷新">↻</button>' +
        '<button class="ibtn" id="fsBtn" aria-label="全屏查看">⛶</button>' +
        '<button class="ibtn" id="sheetOpen" aria-label="图表设置">☰</button>' +
      '</div>' +
      // 一行：开高低收（其余行情状态全部收进设置面板）
      '<div class="ohlc" id="ohlc"></div>' +
      '<div class="posbar" id="posbar" style="display:none"></div>' +
      '<div id="chartbox"><div id="chart"></div><canvas id="overlay"></canvas><canvas id="overlayPos"></canvas>' +
      '<button class="fs-exit" id="fsExit" aria-label="退出全屏">✕</button>' +
      '<div id="chartmsg">正在加载…</div></div>' +
      // 设置面板：所有非图表因素分类收纳
      '<div class="sheet" id="chartSheet" aria-hidden="true">' +
        '<div class="sheet-mask" id="chartSheetMask"></div>' +
        '<div class="sheet-body" role="dialog" aria-modal="true" aria-label="图表设置">' +
          '<div class="sheet-hd"><span class="sttl">图表设置</span>' +
            '<span class="spacer"></span>' +
            '<span class="sub" id="sheetSub"></span>' +
            '<button class="sheet-x" id="sheetClose" aria-label="关闭">×</button>' +
          '</div>' +
          '<div class="sheet-sec"><h4>行情状态</h4>' +
            '<div class="kstatus" id="kstatus">正在计算…</div>' +
            '<div class="trendhint" id="trendhint"></div></div>' +
          '<div class="sheet-sec"><h4>监控品种 · ' + (targets.length || 0) + ' 组</h4>' +
            '<div class="chips wrap">' +
            (tgtChips || '<span class="clab dim">（没有启用组合，去设置页添加）</span>') +
            '</div></div>' +
          '<div class="sheet-sec"><h4>中枢口径</h4>' +
            '<div class="chips wrap">' +
              '<button class="chip' + (zsMode !== 'same' ? ' on' : '') +
                '" data-zsmode="non">非同级别分解</button>' +
              '<button class="chip' + (zsMode === 'same' ? ' on' : '') +
                '" data-zsmode="same">同级别分解</button>' +
            '</div>' +
            '<div class="note" id="zsModeNote">' +
              (zsMode === 'same'
                ? '同级别分解（38/39课）：不定义中枢延伸，3 段重叠即成中枢，允许「盘整+盘整」；'
                  + '只用于看图分析。此视图只显示 39 课「Ai↔Ai+2 盘整背驰」标注，'
                  + '不显示非同级别分解的「段买卖点」（+N根图层）；两者口径不同，不能混用。'
                : '非同级别分解（默认）：中枢允许延伸/扩展/升级，与预警、买卖点口径一致。') +
            '</div></div>' +
          '<div class="sheet-sec"><h4>图层 · <span id="layerCnt"></span></h4>' +
            '<div class="chips wrap">' + layerChips + '</div>' +
            '<div class="chips"><button class="chip" id="layerAll">全开</button>' +
            '<button class="chip" id="layerNone">清空</button></div></div>' +
          '<div class="sheet-sec"><h4>市场 / 代码</h4>' +
            '<div class="chips"><span class="clab">常用</span>' +
              [['600519.SH', '贵州茅台'], ['000001.SZ', '平安银行'],
               ['300750.SZ', '宁德时代'], ['601318.SH', '中国平安'],
               ['000858.SZ', '五粮液']].map(function (p) {
                return '<button class="chip" data-sym="' + p[0] + '">' +
                  p[1] + ' ' + p[0].split('.')[0] + '</button>';
              }).join('') +
            '</div>' +
            '<div class="chips">' +
              '<input id="symInput" class="msel" style="flex:1;min-width:120px" ' +
                'placeholder="A股代码/名称/拼音，如 600519 / 茅台">' +
              '<button class="chip" id="symGo">查看</button>' +
            '</div>' +
            '<div class="chips wrap" id="symSug"></div>' +
            '<div class="note" id="mktInfo">' +
              (ashare ? 'A股 · 前复权（qfq）' : '加密货币') +
            '</div></div>' +
          '<div class="sheet-sec"><h4>显示</h4>' +
            '<div class="chips"><span class="clab">缩放</span>' +
              '<button class="chip" id="fitAll">全览已加载</button>' +
              '<button class="chip" id="loadOlder">加载更早</button></div>' +
            '<div class="chips"><span class="clab">K线</span>' + barChips + '</div>' +
            '<div class="note" id="barNote"></div>' +
            '<div class="chips"><span class="clab">刷新</span>' + autoChips + '</div></div>' +
          '<div class="sheet-sec"><h4>图例</h4>' +
          '<details class="monpick legendpick"><summary><span>展开图例</span>' +
          '<span class="car">▾</span></summary><div class="legend">' +
            '<span><i class="ln" style="background:' + SEG_COLOR + '"></i>段</span>' +
            '<span><i class="ln dashline" style="background:' + BI_COLOR + '"></i>虚线=未确认笔/段</span>' +
            '<span><i class="ln" style="background:' + BI_COLOR + '"></i>笔</span>' +
            '<span><i class="box" style="background:' + ZS_FILL + ';border:1px solid ' +
              ZS_LINE + '"></i>笔中枢</span>' +
            '<span><i class="box" style="background:rgba(185,128,255,.16);border:1px dashed #B980FF' +
              '"></i>段中枢</span>' +
            '<span><i class="box" style="background:rgba(76,195,255,.12);border:1px dashed #4CC3FF' +
              '"></i>高级别中枢</span>' +
            '<span><i class="ar" style="background:' + BUY_COLOR + '"></i>笔买卖点（箭头）</span>' +
            '<span><i class="cir" style="background:#E0AC4B"></i>段买卖点（圆点）</span>' +
            '<span><i class="ln" style="background:#FF2D78"></i>活动背驰段·顶</span>' +
            '<span><i class="ln" style="background:#00D4A0"></i>活动背驰段·底</span>' +
            '<span><i class="ln" style="background:#FFB067"></i>历史背驰段（细线）</span>' +
            '<span><i class="ln" style="background:#F0B90B"></i>MACD-DIF</span>' +
            '<span><i class="ln" style="background:' + UP + '"></i>MACD柱</span>' +
          '</div></details></div>' +
        '</div>' +
      '</div>';

    // 设置面板开合（非图表因素全部收在这里）
    const sheetEl = document.getElementById('chartSheet');
    const setSheet = (on) => {
      if (!sheetEl) return;
      sheetEl.classList.toggle('open', !!on);
      sheetEl.setAttribute('aria-hidden', on ? 'false' : 'true');
    };
    window.__chartSheet = setSheet;

    // A 股「键盘精灵」：输入代码/名称/拼音 → 联想；回车或「查看」→ 出图
    (function bindSymSearch() {
      const inp = document.getElementById('symInput');
      const sug = document.getElementById('symSug');
      const info = document.getElementById('mktInfo');
      if (!inp || !sug) return;
      const showErr = (t) => { if (info) info.textContent = t; };
      let timer = null;
      inp.addEventListener('input', () => {
        const q = inp.value.trim();
        if (timer) clearTimeout(timer);
        if (!q) { sug.innerHTML = ''; return; }
        timer = setTimeout(() => {
          M.apiRaw('/api/ashare/search?q=' + encodeURIComponent(q) + '&limit=8')
            .then((d) => {
              const items = (d && d.items) || [];
              sug.innerHTML = items.map((it) =>
                '<button class="chip" data-pick="' + M.esc(it.code) + '">' +
                M.esc(it.name) + ' ' + M.esc(it.code.split('.')[0]) + '</button>').join('');
            }).catch(() => { /* 联想失败不影响手输 */ });
        }, 220);
      });
      inp.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          const btn = document.getElementById('symGo');
          if (btn) btn.click();
        }
      });
    })();

    syncChips();
    ensureChart();
    load(symbol, interval, false);
    connectLiveWs(symbol, interval);
    setupTimers();

    const ivSelTop = document.getElementById('ivSelTop');
    if (ivSelTop) {
      ivSelTop.onchange = () => {
        M.go('chart/' + encodeURIComponent(cur.symbol) +
          '/' + encodeURIComponent(ivSelTop.value));
      };
    }

    document.getElementById('screen').onclick = (ev) => {
      const t = ev.target.closest(
        '[data-tgt],[data-iv],[data-layer],[data-bars],[data-auto],' +
        '#reload,#mgr,#sheetOpen,#sheetClose,#chartSheetMask,#fsBtn,#fsExit,#symGo,' +
        '#ashBtn,#fitAll,#loadOlder,[data-sym],[data-pick],[data-jump],' +
        '[data-adjust],[data-zsmode]');
      if (!t) return;
      if (t.dataset && t.dataset.adjust) {
        const p = posData;
        if (!p) return;
        const s = window.prompt('新的止损价（留空=不改）', fmtPx(p.stop));
        if (s === null) return;
        const tp = window.prompt('新的止盈价（留空=不改）', fmtPx(p.take_profit));
        if (tp === null) return;
        const body = { symbol: p.symbol };
        if (String(s).trim()) body.stop = Number(String(s).trim());
        if (String(tp).trim()) body.take_profit = Number(String(tp).trim());
        if (body.stop === undefined && body.take_profit === undefined) return;
        M.apiRaw('/api/m/positions/adjust', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body)
        }).then(() => {
          M.toast('已提交，引擎下一轮（≤20秒）生效');
          setTimeout(() => loadPositions(cur.symbol, cur.interval), 1200);
        }).catch((e) => M.toast('调整失败：' + e.message));
        return;
      }
      if (t.dataset && t.dataset.jump) {
        const parts = String(t.dataset.jump).split('|');
        const sym = parts[0];
        const iv = parts[1] || intervalOfCur();
        if (sym && (sym !== cur.symbol || iv !== cur.interval)) {
          M.go('chart/' + encodeURIComponent(sym) + '/' + encodeURIComponent(iv));
        }
        return;
      }
      if (t.id === 'ashBtn') {
        setSheet(true);
        setTimeout(function () {
          const inp = document.getElementById('symInput');
          if (inp) {
            if (inp.scrollIntoView) inp.scrollIntoView({ block: 'center' });
            inp.focus();
          }
        }, 60);
        return;
      }
      if (t.dataset && t.dataset.sym) {
        setSheet(false);
        M.go('chart/' + encodeURIComponent(t.dataset.sym) + '/' +
             encodeURIComponent(cur.interval || '15m'));
        return;
      }
      if (t.dataset && t.dataset.pick) {
        setSheet(false);
        M.go('chart/' + encodeURIComponent(t.dataset.pick) + '/' +
             encodeURIComponent(cur.interval || '15m'));
        return;
      }
      if (t.id === 'symGo') {
        const inp = document.getElementById('symInput');
        const raw = (inp && inp.value || '').trim();
        if (!raw) return;
        const info = document.getElementById('mktInfo');
        const go = (code) => {
          setSheet(false);
          M.go('chart/' + encodeURIComponent(code) + '/' +
               encodeURIComponent(cur.interval || '15m'));
        };
        if (/^[0-9]{6}$/.test(raw) || /^[0-9]{6}\.(SH|SZ|BJ)$/i.test(raw)) {
          go(raw.toUpperCase());
          return;
        }
        // 名称 / 拼音：先解析成代码（如「中国平安」→ 601318.SH）
        M.apiRaw('/api/ashare/resolve?q=' + encodeURIComponent(raw))
          .then((d) => {
            if (d && d.code) go(d.code);
            else if (info) info.textContent = '找不到 A 股标的：' + raw;
          })
          .catch(() => { if (info) info.textContent = '找不到 A 股标的：' + raw; });
        return;
      }
      if (t.id === 'fsBtn') { toggleChartFs(); return; }
      if (t.id === 'fsExit') { exitChartFs(); return; }
      if (t.id === 'fitAll') {
        try { chart.timeScale().fitContent(); } catch (e) { /* 忽略 */ }
        if (lastData) M.toast('已全览 ' + lastData.bars.length + ' 根K线');
        return;
      }
      if (t.id === 'loadOlder') {
        histTouchedAt = Date.now();
        maybeLoadOlder(true);
        return;
      }
      if (t.id === 'sheetOpen') { setSheet(true); return; }
      if (t.id === 'sheetClose' || t.id === 'chartSheetMask') { setSheet(false); return; }
      if (t.id === 'reload') { load(cur.symbol, cur.interval, false); return; }
      if (t.id === 'mgr') { M.go('settings'); return; }
      if (t.dataset.zsmode) {
        const m = t.dataset.zsmode === 'same' ? 'same' : 'non';
        if (m !== zsMode) {
          zsMode = m;
          lsSet(LS.zsMode, m);
          syncZsModeUI();                       // 面板 HTML 不重建 → 必须手动同步状态
          load(cur.symbol, cur.interval, false); // 同级别模式会带 sameLevel=1
        }
        return;
      }
      if (t.id === 'layerAll' || t.id === 'layerNone') {
        const v = t.id === 'layerAll';
        LAYERS.forEach(([k]) => { layers[k] = v; });
        lsSet(LS.layers, JSON.stringify(layers));
        applyLayers();
        syncChips();
        return;
      }
      if (t.dataset.layer) {
        layers[t.dataset.layer] = !layers[t.dataset.layer];
        lsSet(LS.layers, JSON.stringify(layers));
        applyLayers();
        syncChips();
        return;
      }
      if (t.dataset.bars) {
        barLimit = +t.dataset.bars;
        lsSet(LS.bars, barLimit);
        syncChips();
        load(cur.symbol, cur.interval, false);
        return;
      }
      if (t.dataset.auto) {
        autoSec = +t.dataset.auto;
        lsSet(LS.auto, autoSec);
        syncChips();
        setupTimers();
        updateStatus();
        return;
      }
      if (t.dataset.iv) {
        M.go('chart/' + encodeURIComponent(cur.symbol) + '/' + encodeURIComponent(t.dataset.iv));
        return;
      }
      if (t.dataset.tgt) {
        const parts = t.dataset.tgt.split('|');
        setSheet(false);
        M.go('chart/' + encodeURIComponent(parts[0]) + '/' + encodeURIComponent(parts[1]));
      }
    };

    if (!targets.length) {
      M.api('/overview?recent=1').then((d) => {
        window.__targets = d.targets || [];
        if (window.__targets.length && (location.hash || '').indexOf('chart') >= 0) {
          render(args);
        }
      }).catch(() => { /* 拿不到就只显示默认周期芯片 */ });
    }

  }

  function stop() {
    loadSeq++;
    _closeLiveWs();
    resetHistory('', '', 0);
    if (isFsOn()) exitChartFs();
    if (window.__chartSheet) window.__chartSheet(false);
    clearTimers();
    if (loadTimer) { clearInterval(loadTimer); loadTimer = null; }
  }

  // 只挂一次：切回前台时软刷新一次（保留缩放）
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    if ((location.hash || '').indexOf('chart') < 0) return;
    if (!lastData) return;
    load(cur.symbol, cur.interval, true);
  });

  window.ChartScreen = { render, stop, load };
})();
