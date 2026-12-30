/* 缠论监测 · 移动端 H5 —— 外壳 / 总览 / 信号 / 链路 / 设置
 *
 * 数据来源全部是 chartapi 的同源接口：
 *   /api/m/*        只读 SQLite（本文件用到的全部）
 *   /api/klines 等  交给 chart.js
 *
 * 三条纪律（都是踩过的坑）：
 *   1. **时间一律按 UTC 展示并标注** —— DB 里是 naive UTC，浏览器却是本地时区，
 *      直接 new Date("2026-11-07 21:45:00") 会被当本地时间解析，整体偏移 8 小时。
 *   2. 轮询只在**页面可见 + 当前屏需要**时跑，切走立即停（手机省电，也让 SSE 不堆积）。
 *   3. 任何 fetch 失败都要把**失败原因**写进界面，不能留白 —— 手机上看不到控制台。
 */
(function () {
  'use strict';

  // 手机实际安装的 APK 版本（由 /api/m/appversion 查询包管理器，避免页面缓存误显示）
  let APPVER = '';
  let APPVER_CODE = 0;

  function verHTML() {
    return '<span class="ver" id="appver">' + (APPVER ? 'v' + APPVER : 'v?') + '</span>';
  }

  async function loadAppVer() {
    try {
      const d = await api('/appversion');
      APPVER = d.name && d.name !== '未知' ? d.name : '';
      APPVER_CODE = d.code || 0;
      const el = $('#appver');
      if (el) el.textContent = d.label || ('v' + (APPVER || '?'));
    } catch (e) { /* 版本接口失败不阻塞首页 */ }
  }

  // ---------------------------------------------------------------- 基础工具
  const $ = (sel, root) => (root || document).querySelector(sel);

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function fmtPrice(v) {
    if (v == null || isNaN(v)) return '—';
    const n = Number(v);
    if (n >= 1000) return n.toLocaleString('en-US', { maximumFractionDigits: 1 });
    if (n >= 1) return n.toFixed(2);
    return n.toPrecision(4);
  }

  function fmtAmt(v) {
    if (v == null || isNaN(v)) return '—';
    return Number(v).toLocaleString('en-US',
      { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function fmtQty(v) {
    if (v == null || isNaN(v)) return '—';
    return Number(v).toLocaleString('en-US', { maximumFractionDigits: 8 });
  }

  /** "2026-11-07 21:45:00" (UTC) → "11-07 21:45" */
  function fmtMD(s) {
    if (!s || s.length < 16) return '—';
    return s.slice(5, 10) + ' ' + s.slice(11, 16);
  }

  /** "2026-11-07 21:45:00" (UTC) → "21:45:00" */
  function fmtHMS(s) {
    return s && s.length >= 19 ? s.slice(11, 19) : '';
  }

  /** 秒 → "3 分钟前" / "2 小时前" / "12 天前" */
  function relTime(sec) {
    if (sec == null) return '未知';
    if (sec < 60) return sec + ' 秒前';
    if (sec < 3600) return Math.floor(sec / 60) + ' 分钟前';
    if (sec < 86400) return Math.floor(sec / 3600) + ' 小时前';
    return Math.floor(sec / 86400) + ' 天前';
  }

  async function api(path, opts) {
    return apiRaw('/api/m' + path, opts);
  }

  /** 可选鉴权 token：CHARTAPI_TOKEN 启用时由页面注入或 localStorage 提供。
   *  默认空 ⇒ 不发送头，与旧行为完全一致（dsh-go 插件直连 overview 也不受影响）。 */
  function authToken() {
    try {
      if (window.__CHANLUN_TOKEN__) return String(window.__CHANLUN_TOKEN__);
      return localStorage.getItem('chanlun_token') || '';
    } catch (e) { return ''; }
  }

  /** 拼到 SSE/EventSource 的 query 上（EventSource 不能自定义头）。 */
  function withToken(url) {
    const tok = authToken();
    if (!tok) return url;
    return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'token=' + encodeURIComponent(tok);
  }

  /** 直接打 chartapi 的原始路径（`/api/klines` 等），供图表页用。 */
  async function apiRaw(url, opts) {
    // 2026-11-12：所有请求统一带客户端头，写接口（settings/symbols）据此拒绝非手机页调用。
    const headers = Object.assign({ 'X-Chanlun-Client': 'mobile' },
      (opts && opts.headers) || {});
    // 可选鉴权（CHARTAPI_TOKEN 默认空 = 不需要）
    const tok = authToken();
    if (tok) headers['X-Chanlun-Token'] = tok;
    const res = await fetch(url, Object.assign({ cache: 'no-store' }, opts, { headers }));
    let body = null;
    try { body = await res.json(); } catch (e) { /* 非 JSON 响应 */ }
    if (!res.ok) {
      const msg = (body && body.detail) || ('HTTP ' + res.status);
      throw new Error(msg);
    }
    return body;
  }

  function toast(msg) {
    const t = $('#toast');
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(t._h);
    t._h = setTimeout(() => t.classList.remove('show'), 1800);
  }

  function errBlock(title, detail) {
    return '<div class="err"><b>' + esc(title) + '</b>' + esc(detail) + '</div>';
  }

  // ---------------------------------------------------------------- 全局状态
  const S = {
    screen: '',
    args: [],
    overview: null,
    ovErr: null,
    quant: null,
    quantErr: null,
    quantEquityAll: false,
    quantTradesOpen: false,
    quantTradesAnimating: false,
    quantTradesTimer: null,
    timer: null,
    sig: { pushed: 'all', grouped: true, offset: 0, items: [], total: 0, loading: false, err: null,
      alerts: [], alertsLoading: false, alertsErr: null },
    pipe: { name: 'monitor', es: null, lines: [], paused: false, seq: 0 },
    // 信号详情 sheet（task-16）：open/sig/level/levelLoading/levelErr/fbErr
    sheet: { open: false, sig: null, level: null, levelLoading: false,
      levelErr: null, fbErr: null },
  };

  // ---------------------------------------------------------------- 导航
  const TABS = [
    ['overview', '总览', 'M3 12h3l3-8 3 14 3-6h3'],
    ['chart', '图表', 'M4 19V9m5 10V5m5 14v-7m5 7V8'],
    ['signals', '信号', 'M4 6h16M4 12h16M4 18h10'],
    ['quant', '量化', 'M4 19V9m5 10V5m5 14v-7m5 7V8'],
    ['pipeline', '链路', 'M4 7h6l2 3h8M4 17h6l2-3h8'],
    ['settings', '设置', 'M12 15a3 3 0 100-6 3 3 0 000 6z M19 12a7 7 0 00-.1-1l2-1.5-2-3.4-2.3 1a7 7 0 00-1.7-1L14.5 3h-4l-.4 2.6a7 7 0 00-1.7 1l-2.3-1-2 3.4L5 11a7 7 0 000 2l-2 1.5 2 3.4 2.3-1a7 7 0 001.7 1l.4 2.6h4l.4-2.6a7 7 0 001.7-1l2.3 1 2-3.4-2-1.5c.1-.3.1-.7.1-1z'],
  ];

  function renderTabbar() {
    $('#tabbar').innerHTML = TABS.map(([key, label, d]) =>
      '<button class="nv' + (S.screen === key ? ' on' : '') + '" data-go="' + key + '">' +
      '<svg viewBox="0 0 24 24"><path d="' + d + '"/></svg>' +
      '<span class="lb">' + label + '</span></button>'
    ).join('');
  }

  function go(hash) { location.hash = hash; }

  function parseHash() {
    const raw = (location.hash || '#/overview').replace(/^#\/?/, '');
    const parts = raw.split('/').filter(Boolean);
    return { screen: parts[0] || 'overview', args: parts.slice(1) };
  }

  // ---------------------------------------------------------------- 屏幕：总览
  function procStrip(p) {
    const items = [
      ['监控', p.monitor && p.monitor.alive],
      ['看门狗', p.watchdog && p.watchdog.alive],
      ['图表', p.chartapi && p.chartapi.alive],
      ['面板', p.panel && p.panel.alive],
    ];
    return '<div class="pstat">' + items.map(([n, ok]) =>
      '<div class="p"><span class="n">' + n + '</span>' +
      '<span class="v"><i class="' + (ok ? 'g' : 'r') + '"></i>' +
      (ok ? '运行' : '停') + '</span></div>'
    ).join('') + '</div>';
  }

  // QJT 生命周期状态 → 小标签（无 qjt 不显示；后端未就绪时 item 里没有该字段）
  const QJT_TAGS = {
    pending: ['待确认', 'qjt pending'],
    confirmed: ['已确认', 'qjt confirmed'],
    failed: ['未通过', 'qjt failed'],
  };
  const FB_TAGS = {
    good: ['👍 对', 'fb'],
    bad: ['👎 错', 'fb'],
    neutral: ['🤔 待观察', 'fb'],
  };

  function qjtTag(s) {
    const q = s && s.qjt;
    if (!q || !q.state) return '';
    const t = QJT_TAGS[q.state];
    if (!t) return '';
    return '<span class="tag ' + t[1] + '" title="QJT: ' + esc(q.state) + '">' +
      t[0] + '</span>';
  }

  function fbTag(s) {
    const f = s && s.feedback;
    if (!f || !f.rating) return '';
    const t = FB_TAGS[f.rating];
    if (!t) return '';
    return '<span class="tag ' + t[1] + '" title="人工反馈：' + esc(f.rating) + '">' +
      t[0] + '</span>';
  }

  function sigRow(s) {
    const tag = s.pushed
      ? '<span class="tag pushed">已推</span>'
      : '<span class="tag">未推</span>';
    // 同一事件被反复报出时给个次数标；1 次就不显示，免得整屏都是 ×1
    const dup = (s.dup && s.dup > 1)
      ? '<span class="tag" title="该信号被重复报出 ' + s.dup + ' 次">×' + s.dup + '</span>'
      : '';
    // 详情入口：行本身仍进图表页（保持既有深链），⋯ 只开详情 sheet
    const more = (s.id != null)
      ? '<button class="sigmore" data-sig-detail="' + esc(s.id) + '" title="信号详情">⋯</button>'
      : '';
    return '<div class="sig" data-sig="' + esc(s.symbol) + '|' + esc(s.interval) + '">' +
      '<span class="bar ' + (s.side || 'info') + '"></span>' +
      '<div class="l"><div class="nm">' + esc(s.label) + tag + dup + qjtTag(s) +
      fbTag(s) + '</div>' +
      '<div class="meta">' + fmtMD(s.t_str) + ' UTC · ' + esc(s.symbol) + ' ' +
      esc(s.interval) + '</div></div>' +
      '<div class="p">' + fmtPrice(s.price) + '</div>' + more + '</div>';
  }

  function renderOverview() {
    const d = S.overview;
    if (!d) {
      $('#topbar').innerHTML = '<span class="ttl">监控总览</span>';
      $('#screen').innerHTML = S.ovErr
        ? errBlock('读取失败', S.ovErr)
        : '<div class="empty"><b>正在读取…</b>数据库可能较大，首次稍慢</div>';
      return;
    }
    const p = d.process || {};
    const k = d.kpi || {};
    const mon = p.monitor || {};
    const live = mon.alive
      ? '<span class="livedot ok"><i></i>' + (mon.ws === 'connected' ? '实时' : '运行') + '</span>'
      : '<span class="livedot bad"><i></i>停</span>';

    $('#topbar').innerHTML =
      '<span class="ttl">监控总览</span><span class="spacer"></span>' + live +
      '<span class="sub">' + fmtHMS(d.now) + ' UTC</span>' + verHTML();

    // 主标的：取"最近更新"的那个组合，避免固定显示某个品种而它其实没在跑
    let hero = null;
    (d.targets || []).forEach((t) => {
      if (!hero || (t.updated_at || '') > (hero.updated_at || '')) hero = t;
    });

    let html = '';
    if (hero) {
      html += '<div class="hero"><div class="row">' +
        '<span class="px">' + fmtPrice(hero.price) + '</span>' +
        '<span class="sub">' + esc(hero.symbol) + ' · ' + esc(hero.interval) + '</span>' +
        '</div><div class="meta">笔 ' + (hero.bi ?? '—') + ' · 中枢 ' + (hero.zs ?? '—') +
        ' · 段 ' + (hero.seg ?? '—') + ' · 最新K线 ' + fmtMD(hero.last_bar_dt) + ' UTC ' +
        '(' + relTime(hero.age_s) + ')</div></div>';
    }
    html += procStrip(p);

    if (!mon.alive && mon.age_s != null) {
      html += errBlock('监控进程未在运行',
        '最后心跳 ' + relTime(mon.age_s) + '。此时数据不会更新，看到的是历史快照。');
    }

    html += '<div class="kpis">' +
      '<div class="kpi"><div class="k">24 小时信号</div><div class="v">' +
      (k.signals_24h ?? 0) + '<small>条</small></div></div>' +
      '<div class="kpi"><div class="k">24 小时已推送</div><div class="v">' +
      (k.pushed_24h ?? 0) + '<small>条</small></div></div>' +
      '<div class="kpi"><div class="k">监控组合</div><div class="v">' +
      (k.targets ?? 0) + '<small>个</small></div></div>' +
      '<div class="kpi"><div class="k">累计信号</div><div class="v">' +
      (k.signals_total ?? 0) + '<small>条</small></div></div>' +
      '</div>';

    // QJT 生命周期卡片（后端 /overview 增加 qjt:{pending,confirmed,failed} 后显示；
    // 旧后端无该字段 ⇒ 整块不渲染，保持兼容）
    const qj = d.qjt;
    if (qj) {
      html += '<div class="kpis">' +
        '<div class="kpi"><div class="k">QJT 待确认</div><div class="v">' +
        (qj.pending ?? 0) + '<small>个</small></div></div>' +
        '<div class="kpi"><div class="k">QJT 已确认</div><div class="v">' +
        (qj.confirmed ?? 0) + '<small>个</small></div></div>' +
        '</div>';
    }

    // 各组合
    html += '<div class="sect">监控组合<span class="spacer"></span>' +
      '<span class="cnt">' + (d.targets || []).length + ' 个</span>' +
      '<a href="#/settings" style="font-size:11px;font-weight:650">管理 ›</a></div>';
    if (!(d.targets || []).length) {
      html += '<div class="empty"><b>还没有启用的组合</b>' +
        '点上面「管理 ›」或在「设置」页添加品种与周期，监控进程 5 秒内自动热加载。</div>';
    } else {
      html += '<div class="card">' + d.targets.map((t) => {
        const s = t.last_signal;
        return '<div class="tgt" data-sig="' + esc(t.symbol) + '|' + esc(t.interval) + '">' +
          '<div class="l"><div class="nm">' + esc(t.symbol) +
          '<span class="iv">' + esc(t.interval) + '</span></div>' +
          '<div class="sub">笔 ' + (t.bi ?? '—') + ' · 中枢 ' + (t.zs ?? '—') +
          ' · 段 ' + (t.seg ?? '—') + ' · ' + relTime(t.age_s) + '</div></div>' +
          '<div class="r"><div class="p">' + fmtPrice(t.price) + '</div>' +
          '<div class="s" style="color:' + (s ? (s.side === 'buy' ? 'var(--down)' :
            s.side === 'sell' ? 'var(--up)' : 'var(--t3)') : 'var(--t4)') + '">' +
          (s ? esc(s.label) : '无信号') + '</div></div></div>';
      }).join('') + '</div>';
    }

    html += '<div class="sect">最近信号<span class="spacer"></span>' +
      '<a href="#/signals" style="font-size:11px;font-weight:650">全部 ›</a></div>';
    if (!(d.recent || []).length) {
      html += '<div class="empty"><b>暂无信号</b>监控运行后，触发买卖点会出现在这里</div>';
    } else {
      html += '<div class="card">' + d.recent.map(sigRow).join('') + '</div>';
    }
    $('#screen').innerHTML = html;
  }

  // ---------------------------------------------------------------- 屏幕：信号
  function signalAlertsHTML(st) {
    const al = st.alerts || [];
    let h = '<div class="qcard" style="margin-bottom:10px"><div class="qtitle">引擎处理 / 预警对账' +
      '<span class="qdim">最近 ' + al.length + ' 条</span></div>';
    if (st.alertsErr) h += '<div class="qempty">引擎记录读取失败：' + esc(st.alertsErr) + '</div>';
    else if (!al.length) h += '<div class="qempty">' + (st.alertsLoading ? '正在读取…' : '暂无引擎处理记录') + '</div>';
    else h += al.map((a) => {
      const opened = String(a.outcome || '') === 'opened';
      const sym = a.symbol || '';
      const jump = sym ? ('chart/' + encodeURIComponent(sym) + '/' + encodeURIComponent(a.interval || '15m')) : '';
      const title = a.title ? esc(a.title) : (esc(sym) + ' ' + esc(a.kind || ''));
      return '<div class="qtrade">' +
        '<div class="qtrade-h"><b>' + esc(sym || '—') + '</b> ' +
        '<span class="qdim">' + esc(a.interval || '') + ' · ' + esc(a.kind || '') +
        (a.price != null ? ' · ' + fmtPrice(a.price) : '') + '</span>' +
        '<span class="qpnl ' + (opened ? 'up' : 'qdim') + '" style="font-size:11px">' +
        esc(sigOutcome(a.outcome)) + '</span></div>' +
        '<div class="qdim">' + esc(title) + ' · ' + qTime(a.alert_ts || a.ts) +
        (jump ? ' · <a href="#/' + jump + '">图表</a>' : '') + '</div></div>';
    }).join('');
    h += '</div>';
    return h;
  }

  function renderSignals() {
    const st = S.sig;
    const filters = [['all', '全部'], ['yes', '已推送'], ['no', '未推送']];
    $('#topbar').innerHTML = '<span class="ttl">信号</span><span class="spacer"></span>' +
      '<span class="sub">' + (st.total || 0) + (st.grouped ? ' 个事件' : ' 条') + '</span>';

    let html = '<div class="chips">' + filters.map(([k, label]) =>
      '<button class="chip' + (st.pushed === k ? ' on' : '') + '" data-pushed="' + k + '">' +
      label + '</button>').join('') +
      '<button class="chip' + (st.grouped ? ' on' : '') + '" id="grp">' +
      (st.grouped ? '已折叠重复' : '显示原始') + '</button></div>';

    // 引擎处理 / 预警对账放最上面：先看量化有没有开仓，再看监控信号列表
    html += signalAlertsHTML(st);
    if (st.err) html += errBlock('读取失败', st.err);
    if (!st.items.length) {
      html += st.loading
        ? '<div class="empty">正在加载…</div>'
        : '<div class="empty"><b>没有符合条件的信号</b>换个筛选条件试试</div>';
    } else {
      html += '<div class="card">' + st.items.map(sigRow).join('') + '</div>';
      if (st.items.length < st.total) {
        html += '<div style="text-align:center;padding:14px 0">' +
          '<button class="chip" id="more">' +
          (st.loading ? '加载中…' : '加载更多（' + st.items.length + '/' + st.total + '）') +
          '</button></div>';
      }
    }
    $('#screen').innerHTML = html;
  }

  function sigOutcome(o) {
    const x = String(o || '');
    if (x === 'opened' || x === 'tentative:opened') return '已开仓';
    if (x === 'parse_failed') return '解析失败（未入引擎）';
    if (x.indexOf('no_monitor_fx') >= 0) return '未开仓：无监控分型';
    if (x.indexOf('max_same_direction') >= 0) return '未开仓：同方向已满';
    if (x.indexOf('halted') >= 0) return '未开仓：引擎暂停';
    if (x.indexOf('max_positions') >= 0) return '未开仓：持仓上限';
    if (x.indexOf('reject') >= 0) return '未开仓：确认失败';
    if (x.indexOf('skip:') >= 0) return '未开仓：' + x.replace('skip:', '');
    return x || '—';
  }

  async function loadSignalAlerts() {
    const st = S.sig;
    if (st.alertsLoading) return;
    st.alertsLoading = true;
    st.alertsErr = null;
    if (S.screen === 'signals') renderSignals();
    try {
      const d = await api('/quant/alerts?limit=30');
      st.alerts = d.items || [];
    } catch (e) {
      st.alertsErr = e.message || '请求失败';
    } finally {
      st.alertsLoading = false;
      if (S.screen === 'signals') renderSignals();
    }
  }

  async function loadSignals(reset) {
    const st = S.sig;
    if (st.loading) return;
    st.loading = true;
    if (reset) { st.items = []; st.offset = 0; st.err = null; }
    if (S.screen === 'signals') renderSignals();
    try {
      const q = '/signals?pushed=' + st.pushed + '&group=' + (st.grouped ? 1 : 0) +
        '&limit=60&offset=' + st.offset;
      const d = await api(q);
      st.total = d.total;
      st.items = st.items.concat(d.items);
      st.offset = st.items.length;
    } catch (e) {
      st.err = e.message;
    } finally {
      st.loading = false;
      if (S.screen === 'signals') renderSignals();
    }
  }

  // ---------------------------------------------------------------- 信号详情 sheet
  // 设计：行点击仍走既有深链（图表页）；行尾「⋯」打开底部 sheet。
  // 后端 v20 契约：/signals item 带 anchor/qjt/feedback；/levels 给 LevelGraph；
  // POST /feedback 写人工反馈。任一接口未就绪都只降级显示，不白屏、不阻塞。
  const LEVEL_KEYS = ['operation', 'chain', 'parent', 'child', 'available', 'trend'];

  function findSigById(id) {
    const sid = String(id);
    const pools = [];
    if (S.sig && S.sig.items) pools.push(S.sig.items);
    if (S.overview) {
      if (S.overview.recent) pools.push(S.overview.recent);
      (S.overview.targets || []).forEach((t) => {
        if (t && t.last_signal) pools.push([t.last_signal]);
      });
    }
    for (let i = 0; i < pools.length; i++) {
      const pool = pools[i];
      for (let j = 0; j < pool.length; j++) {
        const s = pool[j];
        if (s && String(s.id) === sid) return s;
      }
    }
    return null;
  }

  function compactVal(v) {
    if (v == null) return '—';
    if (typeof v === 'string') return v;
    if (typeof v === 'number' || typeof v === 'boolean') return String(v);
    try {
      const t = JSON.stringify(v);
      return t && t.length > 240 ? t.slice(0, 240) + '…' : t;
    } catch (e) { return String(v); }
  }

  function kvRow(k, v) {
    return '<div class="kv"><span class="k">' + esc(k) + '</span>' +
      '<span class="v">' + esc(compactVal(v)) + '</span></div>';
  }

  function sheetRow(label, d) {
    const q = d && d.qjt;
    const f = d && d.feedback;
    let html = '<div class="sheet-sec"><h4>信号</h4>' +
      kvRow('类型', d.label || d.kind || '—') +
      kvRow('方向', d.side === 'buy' ? '买' : (d.side === 'sell' ? '卖' : '—')) +
      kvRow('品种 / 周期', (d.symbol || '') + ' ' + (d.interval || '')) +
      kvRow('K线时间 (UTC)', d.t_str || '—') +
      kvRow('价格', fmtPrice(d.price)) +
      kvRow('推送', d.pushed ? '已推送' : '未推送') +
      (d.dup && d.dup > 1 ? kvRow('重复报出', '×' + d.dup) : '') +
      '</div>';

    // ---- QJT ----
    html += '<div class="sheet-sec"><h4>QJT 生命周期（父级信号 → 次级别确认）</h4>';
    if (q) {
      html += kvRow('状态', QJT_STATE_LABEL[q.state] || q.state) +
        kvRow('kind', q.kind) +
        kvRow('次级别', q.child_interval) +
        kvRow('次级别中枢数', q.child_zs) +
        kvRow('次级别买卖点', q.child_point) +
        kvRow('滞后（秒）', q.lag_seconds == null ? '—' : Number(q.lag_seconds).toFixed(1)) +
        kvRow('原因', q.reason);
    } else {
      html += '<div class="note">无 QJT 记录：该信号未进入 QJT 跟踪，或后端 API 尚未就绪。</div>';
    }
    html += '</div>';

    // ---- level 快照 ----
    html += '<div class="sheet-sec"><h4>级别快照（LevelGraph）</h4>';
    if (S.sheet && S.sheet.levelLoading) {
      html += '<div class="note">正在读取 /api/m/levels…</div>';
    } else if (S.sheet && S.sheet.levelErr) {
      html += '<div class="note">level 快照不可用：' + esc(S.sheet.levelErr) +
        '（接口未就绪时属预期，不影响信号与反馈）</div>';
    } else if (S.sheet && S.sheet.level) {
      html += levelBlock(S.sheet.level);
    } else {
      html += '<div class="note">暂无级别快照（该品种/周期还没保存 LevelGraph）。</div>';
    }
    html += '</div>';

    // ---- 反馈 ----
    const cur = (f && f.rating) || '';
    html += '<div class="sheet-sec"><h4>人工反馈</h4>' +
      '<div class="note">反馈入库（signal_feedback），用于研究页统计判对率；可附备注 ≤500 字。</div>' +
      '<div class="fbbtns">' +
      ['good', 'bad', 'neutral'].map((r) =>
        '<button class="fbbtn' + (cur === r ? ' on' : '') + '" data-fb="' + r + '">' +
        FB_TAGS[r][0] + '</button>').join('') + '</div>' +
      '<textarea id="fbNote" maxlength="500" placeholder="备注（可选）">' +
      esc((f && f.note) || '') + '</textarea>' +
      (S.sheet && S.sheet.fbErr
        ? '<div class="note" style="color:#FF8A93">上次保存失败：' +
          esc(S.sheet.fbErr) + '</div>' : '') +
      '</div>';
    return html;
  }

  const QJT_STATE_LABEL = { pending: '待确认', confirmed: '已确认', failed: '未通过' };

  function levelBlock(item) {
    const p = (item && (item.payload || item)) || {};
    const g = p.levelGraph || p;
    const op = g.operation || {};
    const chain = g.chain || [];
    const parent = g.parent || {};
    const child = g.child || {};
    const levels = g.levels || {};
    // trend：优先操作级别节点，其次父/子级别
    const node = levels[op.interval] || levels[item.interval] || null;
    const trend = node
      ? [node.trend_kind, node.trend_direction, node.trend_state].filter(Boolean).join(' / ')
      : '—';
    const avail = (parent.available ? '父 ✓' : '父 ✗') + ' · ' +
      (child.available ? '子 ✓' : '子 ✗');
    let html = kvRow('操作级别', 'L' + (op.level == null ? '?' : op.level) + ' · ' +
      (op.interval || item.interval || '—')) +
      kvRow('级别链', chain.length ? chain.join(' → ') : '—') +
      kvRow('父级', (parent.interval || '—') + ' · 可用=' + !!parent.available) +
      kvRow('子级', (child.interval || '—') + ' · 可用=' + !!child.available) +
      kvRow('可用性', avail) +
      kvRow('趋势', trend || '—');
    if (item.updated_at) html += kvRow('快照时间 (UTC)', item.updated_at);
    if (g.warnings && g.warnings.length) {
      html += '<div class="note">warnings：' + esc(g.warnings.join('；')) + '</div>';
    }
    return html;
  }

  function renderSheet() {
    const el = document.getElementById('sheetContent');
    if (!el) return;
    const sh = S.sheet;
    if (!sh || !sh.open || !sh.sig) { el.innerHTML = ''; return; }
    el.innerHTML = sheetRow('', sh.sig);
    const box = document.getElementById('sheet');
    if (box) box.classList.add('open');
  }

  function closeSheet() {
    const box = document.getElementById('sheet');
    if (box) box.classList.remove('open');
    if (S.sheet) S.sheet.open = false;
  }

  async function openSigDetail(id) {
    const sig = findSigById(id);
    if (!sig) { toast('该信号不在当前列表，请刷新后重试'); return; }
    S.sheet = { open: true, sig: sig, level: null, levelLoading: true,
      levelErr: null, fbErr: null };
    renderSheet();
    // level 快照（后端口径：GET /api/m/levels?symbol=&interval=）
    try {
      const d = await api('/levels?symbol=' + encodeURIComponent(sig.symbol) +
        '&interval=' + encodeURIComponent(sig.interval));
      const items = (d && d.items) || [];
      S.sheet.level = items.length ? items[0] : null;
    } catch (e) {
      S.sheet.levelErr = e.message;
    }
    S.sheet.levelLoading = false;
    if (S.sheet.open) renderSheet();
    // 列表 item 可能没带 qjt（旧后端）；有 anchor 时兜底查一次 /qjt
    if (!sig.qjt && sig.anchor) {
      try {
        const d = await api('/qjt?symbol=' + encodeURIComponent(sig.symbol) +
          '&interval=' + encodeURIComponent(sig.interval) +
          '&point_type=' + encodeURIComponent(sig.kind || '') +
          '&anchor=' + encodeURIComponent(sig.anchor) + '&limit=1');
        const it = ((d && d.items) || [])[0];
        if (it) { sig.qjt = it; if (S.sheet.open) renderSheet(); }
      } catch (e) { /* 接口未就绪：保持"无 QJT 记录"降级显示 */ }
    }
  }

  async function submitFeedback(rating) {
    const sh = S.sheet;
    if (!sh || !sh.open || !sh.sig) return;
    const noteEl = document.getElementById('fbNote');
    const note = noteEl ? noteEl.value.trim().slice(0, 500) : '';
    try {
      const d = await apiRaw('/api/m/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ signal_id: Number(sh.sig.id), rating: rating, note: note }),
      });
      sh.sig.feedback = (d && d.feedback) || { rating: rating, note: note };
      sh.fbErr = null;
      toast('反馈已保存');
    } catch (e) {
      sh.fbErr = e.message;
      toast('反馈保存失败：' + e.message);
    }
    if (sh.open) renderSheet();
    // 列表/总览同步回显（同一对象引用即可，不用重拉）
    if (S.screen === 'signals') renderSignals();
    else if (S.screen === 'overview') renderOverview();
  }

  // ---------------------------------------------------------------- 屏幕：链路
  const LOG_NAMES = [
    ['monitor', '监控'],
    ['panel', '面板'],
    ['chartapi', '图表'],
    ['watchdog', '看门狗'],
    ['monitor_stdout', '监控·原始输出'],
  ];

  function logLineHTML(l) {
    if (!l.level) {
      return '<div class="logline raw"><span class="x">' + esc(l.text) + '</span></div>';
    }
    return '<div class="logline lv-' + esc(l.level) + '">' +
      '<span class="t">' + esc(l.time) + '</span>' +
      '<span class="g">' + esc(l.tag) + '</span>' +
      '<span class="x">' + esc(l.text) + '</span></div>';
  }

  /** 整段日志 → HTML，遇到跨天就插一条日期分隔。
   *  日志里只有 HH:MM:SS，而一次能看到好几天前的行（监控没跑的时候尤其明显），
   *  不标日期会让人以为"刚刚"发生。 */
  function renderLogHTML(lines) {
    let out = '';
    let curDay = '';
    lines.forEach((l) => {
      const day = l.ts ? l.ts.slice(0, 10) : '';
      if (day && day !== curDay) {
        curDay = day;
        out += '<div class="logday">' + esc(day) + ' · UTC</div>';
      }
      out += logLineHTML(l);
    });
    return out || '<div class="empty">等待日志…</div>';
  }

  function renderPipeline() {
    const p = S.pipe;
    $('#topbar').innerHTML = '<span class="ttl">链路透视</span><span class="spacer"></span>' +
      '<span class="sub">' + (p.paused ? '已暂停' : '实时') + '</span>';

    let html = '<div class="chips">' + LOG_NAMES.map(([k, label]) =>
      '<button class="chip' + (p.name === k ? ' on' : '') + '" data-log="' + k + '">' +
      label + '</button>').join('') +
      '<button class="chip' + (p.paused ? ' on' : '') + '" id="pause">' +
      (p.paused ? '继续' : '暂停') + '</button></div>';

    html += '<div class="logwrap" id="logbox">' +
      (p.lines.length ? renderLogHTML(p.lines)
        : '<div class="empty">等待日志…</div>') + '</div>';

    html += '<div class="logfoot"><span id="logcnt">' + p.lines.length + ' 行</span>' +
      '<span class="spacer" style="flex:1"></span>' +
      '<span>自动滚到底 · 只读</span></div>';

    html += '<div class="note">这里是监控进程的真实日志流（<code>logs/</code> 目录）。' +
      '「监控」只看结构化事件；「原始输出」包含所有 print 与第三方库输出。</div>';
    $('#screen').innerHTML = html;
    scrollLog();
  }

  /** 滚到底部。滚的是日志框自己，不是外层 main —— 否则芯片会被顶出屏幕。 */
  function scrollLog() {
    const b = $('#logbox');
    if (b) b.scrollTop = b.scrollHeight;
  }

  function pipeStop() {
    if (S.pipe.es) { S.pipe.es.close(); S.pipe.es = null; }
  }

  function pipeStart() {
    pipeStop();
    const seq = ++S.pipe.seq;
    const name = S.pipe.name;
    S.pipe.lines = [];
    if (S.screen === 'pipeline') renderPipeline();

    // 先拉一次尾部快照再开 SSE。SSE 的首包要等下一个轮询周期（~0.8s），
    // 期间页面是空的 —— 先给快照，用户点进来立刻能看见内容。
    api('/logs?name=' + encodeURIComponent(name) + '&lines=200')
      .then((d) => {
        if (seq !== S.pipe.seq || S.screen !== 'pipeline') return;
        if (!S.pipe.lines.length) {
          S.pipe.lines = d.lines || [];
          renderPipeline();
          scrollLog();
        }
      })
      .catch(() => { /* 快照失败就让 SSE 兜底 */ });

    const es = new EventSource(withToken('/api/m/logs/stream?name=' + encodeURIComponent(name)));
    S.pipe.es = es;
    es.onmessage = (ev) => {
      if (seq !== S.pipe.seq) return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'init') {
        S.pipe.lines = msg.lines || [];
      } else if (msg.type === 'lines') {
        if (S.pipe.paused) return;
        S.pipe.lines = S.pipe.lines.concat(msg.lines).slice(-600);
      } else if (msg.type === 'reset') {
        S.pipe.lines = [];
      } else {
        return;
      }
      if (S.screen !== 'pipeline') return;
      const box = $('#logbox');
      if (!box) return;
      const atBottom = (box.scrollTop + box.clientHeight) > (box.scrollHeight - 60);
      box.innerHTML = renderLogHTML(S.pipe.lines);
      const cnt = $('#logcnt');
      if (cnt) cnt.textContent = S.pipe.lines.length + ' 行';
      if (atBottom) scrollLog();
    };
    es.onerror = () => {
      if (seq !== S.pipe.seq) return;
      // EventSource 自带重连；这里只在界面上留个痕，不主动关
      if (S.screen === 'pipeline') {
        const box = $('#logbox');
        if (box) box.insertAdjacentHTML('beforeend',
          '<div class="logline raw"><span class="x" style="color:#E0AC4B">' +
          '── 连接中断，正在重连 ──</span></div>');
      }
    };
  }

  // ---------------------------------------------------------------- 屏幕：设置
  function renderSettings() {
    const d = S.overview;
    $('#topbar').innerHTML = '<span class="ttl">设置</span><span class="spacer"></span>' +
      '<span class="sub">' + (d ? fmtHMS(d.now) + ' UTC' : '') + '</span>';
    // 设置页**不依赖总览**数据，直接拉设置。
    // （早先这里 if(!d) return '正在读取…' ⇒ 从别的入口直接进设置页会永久空白）
    $('#screen').innerHTML = '<div class="empty">正在加载推送设置…</div>';
    loadSettings();
    if (!d) refreshOverview();     // 只是为了让标题栏显示当前时间，不阻塞渲染
  }

  async function loadSettings() {
    try {
      const both = await Promise.all([api('/settings'), api('/symbols')]);
      const d = both[0];
      const mon = both[1] || {};
      const groups = {};
      d.toggles.forEach((t) => {
        (groups[t.group] = groups[t.group] || []).push(t);
      });

      const monRows = (mon.items || []).map((m) =>
        '<div class="row mon"><div class="rl"><div class="rt">' + esc(m.symbol) +
        '<span class="iv">' + esc(m.interval) + '</span></div>' +
        '<div class="rs">' + (m.enabled ? '监控中' : '已暂停') + '</div></div>' +
        '<div class="sw' + (m.enabled ? ' on' : '') + '" data-mon-toggle="' +
        esc(m.symbol + '|' + m.interval) + '"><i></i></div>' +
        '<button class="del" data-mon-remove="' + esc(m.symbol + '|' + m.interval) +
        '" title="移除">×</button></div>').join('') ||
        '<div class="row"><div class="rs">还没有监控组合，在下面添加</div></div>';
      const ivOpts = (mon.intervals || []).map((iv) =>
        '<option value="' + esc(iv) + '"' + (iv === '15m' ? ' selected' : '') + '>' +
        esc(iv) + '</option>').join('');
      const lim = mon.limits || {};

      let html = '<div class="grp"><div class="ghd">监控品种与周期</div>' +
        '<div class="card">' + monRows +
        '<div class="addrow"><input id="symInput" class="inp" placeholder="代码，如 BTCUSDT" autocomplete="off">' +
        '<select id="ivSel" class="inp sel">' + ivOpts + '</select>' +
        '<button id="symAdd" class="btn">添加</button></div></div>' +
        '<div class="chips" id="symSuggest"></div>' +
        '<div class="note">添加后监控进程 5 秒内热加载。上限：品种 ' +
        (lim.maxSymbols != null ? lim.maxSymbols : '—') + ' 个，每品种 ' +
        (lim.maxIntervalsPerSymbol != null ? lim.maxIntervalsPerSymbol : '—') +
        ' 个周期。这里是「后台同时监控」的清单，与图表看哪个品种无关。' +
        '输入代码会联想（如输入 ETH）。</div></div>';

      html += '<div class="grp"><div class="ghd">推送总开关</div><div class="card">' +
        '<div class="row"><div class="rl"><div class="rt">推送总闸</div>' +
        '<div class="rs">关闭后所有信号只入库、不推送</div></div>' +
        '<div class="sw' + (d.enabled ? ' on' : '') + '" data-toggle="enabled">' +
        '<i></i></div></div></div></div>';

      Object.keys(groups).forEach((g) => {
        html += '<div class="grp"><div class="ghd">' + esc(g) + '</div><div class="card">' +
          groups[g].map((t) =>
            '<div class="row"><div class="rl"><div class="rt">' + esc(t.label) + '</div>' +
            '<div class="rs">' + esc(t.key) + '</div></div>' +
            '<div class="sw' + (t.value ? ' on' : '') + '" data-toggle="' + t.key + '">' +
            '<i></i></div></div>').join('') + '</div></div>';
      });

      // 2026-11-15 R38：这三项是**只读状态**，手机端不能改；不再画成可点的开关，
      // 否则用户会以为点了有效。密钥/Webhook 只能在电脑端设置。
      html += '<div class="grp"><div class="ghd">通道（只读）</div><div class="card">' +
        '<div class="row"><div class="rl"><div class="rt">系统通知栏</div>' +
        '<div class="rs">手机本地通知（经 DSH Go 手机桥）</div></div>' +
        '<span class="tag">固定开启</span></div>' +
        '<div class="row"><div class="rl"><div class="rt">Webhook</div>' +
        '<div class="rs">' + (d.channels.webhook ? '已配置' : '未配置') +
        '；在电脑端设置</div></div>' +
        '<span class="tag">' + (d.channels.webhook ? '已配置' : '未配置') + '</span></div>' +
        '<div class="row"><div class="rl"><div class="rt">Telegram</div>' +
        '<div class="rs">' + (d.channels.telegram ? '已配置' : '未配置') +
        '；在电脑端设置</div></div>' +
        '<span class="tag">' + (d.channels.telegram ? '已配置' : '未配置') + '</span></div>' +
        '</div></div>';

      html += '<div class="note">开关直接写 <code>alert_settings</code> 表，与电脑端面板同源，' +
        '改完立即生效、无需重启监控。密钥类字段（Webhook / Token）只能在电脑端改。' +
        (d.updated_at ? '<br>上次修改：' + fmtMD(d.updated_at) + ' UTC' : '') + '</div>';

      $('#screen').innerHTML = html;
      bindSymbolSearch();
    } catch (e) {
      $('#screen').innerHTML = errBlock('读取设置失败', e.message);
    }
  }

  // ---------------------------------------------------------------- 监控组合增删
  function bindSymbolSearch() {
    const inp = $('#symInput');
    if (!inp) return;
    let timer = null;
    const run = async () => {
      const q = inp.value.trim();
      try {
        const d = await api('/symbols/search?q=' + encodeURIComponent(q) + '&limit=12');
        const box = $('#symSuggest');
        if (!box) return;
        box.innerHTML = (d.matches || []).map((sym) =>
          '<button class="chip" data-pick="' + esc(sym) + '">' + esc(sym) + '</button>').join('') ||
          '<span class="clab dim">没有匹配的代码</span>';
      } catch (e) { /* 联想失败不打断输入 */ }
    };
    inp.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(run, 260);
    });
    inp.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') { ev.preventDefault(); addMonitor(); }
    });
  }

  async function monAction(body, okMsg) {
    try {
      await api('/symbols', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      toast(okMsg);
      await loadSettings();
      refreshOverview();
    } catch (e) {
      toast('操作失败：' + e.message);
    }
  }

  function addMonitor() {
    const inp = $('#symInput');
    const sel = $('#ivSel');
    if (!inp || !sel) return;
    const symbol = inp.value.trim().toUpperCase();
    if (!symbol) { toast('先输入交易对代码'); return; }
    monAction({ action: 'add', symbol: symbol, interval: sel.value },
      '已添加 ' + symbol + ' ' + sel.value);
  }

  async function toggleSetting(key, node) {
    const on = !node.classList.contains('on');
    node.classList.toggle('on', on);           // 乐观更新，失败再回滚
    try {
      const body = {};
      body[key] = on;
      await api('/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      toast(on ? '已开启' : '已关闭');
    } catch (e) {
      node.classList.toggle('on', !on);
      toast('保存失败：' + e.message);
    }
  }

  // ---------------------------------------------------------------- 屏幕：量化
  function qTime(ts) {
    const n = Number(ts);
    if (!isFinite(n) || n <= 0) return '—';
    const d = new Date(n * 1000);
    const p = (x) => (x < 10 ? '0' + x : '' + x);
    return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }

  function qDur(sec) {
    const n = Math.max(0, Number(sec) || 0);
    if (n < 3600) return Math.round(n / 60) + 'm';
    if (n < 86400) return (n / 3600).toFixed(1) + 'h';
    return (n / 86400).toFixed(1) + 'd';
  }

  function qCurveSvg(curve, showAll) {
    const allVals = (curve && curve.values) || [];
    const allDates = (curve && curve.dates) || [];
    const total = allVals.length;
    const start = (showAll || total <= 20) ? 0 : total - 20;
    const vals = allVals.slice(start);
    if (vals.length < 2) return '<div class="qempty">暂无权益曲线</div>';
    const W = 320, H = 84, pad = 6;
    const lo = Math.min.apply(null, vals);
    const hi = Math.max.apply(null, vals);
    const span = (hi - lo) || Math.max(1, Math.abs(hi) * 0.002);
    const pts = vals.map((v, i) => {
      const x = pad + (W - pad * 2) * (i / (vals.length - 1));
      const y = H - pad - (H - pad * 2) * ((v - lo) / span);
      return [x, y];
    });
    const line = pts.map((p, i) => (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1)).join(' ');
    const area = line + ' L' + pts[pts.length - 1][0].toFixed(1) + ' ' + H + ' L' + pts[0][0].toFixed(1) + ' ' + H + ' Z';
    const dates = allDates.slice(start);
    return '<svg class="qcurve" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="none">' +
      '<path d="' + area + '" fill="rgba(79,195,247,.12)"/>' +
      '<path d="' + line + '" fill="none" stroke="#4FC3F7" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>' +
      '</svg>' +
      '<div class="qcurve-x"><span>' + esc(dates[0] || '') + '</span><span>' + esc(dates[dates.length - 1] || '') + '</span></div>' +
      '<div class="qcurve-y"><span>高 ' + fmtPrice(hi) + '</span><span>低 ' + fmtPrice(lo) + '</span></div>';
  }

  function qEquityCard(c) {
    const total = ((c && c.values) || []).length;
    const showAll = S.quantEquityAll || total <= 20;
    const range = total ? (showAll ? '全部 ' + total + ' 点' : '最近 20/' + total + ' 点') : '';
    let html = '<div class="qcard" id="qEquityCard"><div class="qtitle">权益曲线 <span class="qdim">日收盘 · ' +
      esc((c && c.from) || '') + ' ~ ' + esc((c && c.to) || '') +
      ' · 全期最大回撤 ' + Number((c && c.max_drawdown_pct) || 0).toFixed(2) + '%' +
      (range ? ' · ' + range : '') + '</span></div>' +
      qCurveSvg(c, showAll);
    if (total > 20) {
      html += '<div class="qcurve-more' + (showAll ? ' open' : '') + '">' +
        '<button type="button" class="qcurve-toggle" data-qequity-toggle aria-expanded="' +
          (showAll ? 'true' : 'false') + '">' +
          '<span class="more-open">展开全部 ' + total + ' 点</span>' +
          '<span class="more-close">收起至最近 20 点</span>' +
          '<span class="qtrades-chevron" aria-hidden="true">▾</span>' +
        '</button></div>';
    }
    html += '</div>';
    return html;
  }

  function qStatRow(label, s) {
    if (!s) return '';
    return '<div class="qstat"><b>' + esc(label) + '</b>' +
      '<span>' + (s.trades || 0) + ' 笔</span>' +
      '<span>胜率 ' + Number(s.win_rate || 0).toFixed(1) + '%</span>' +
      '<span>PF ' + (s.profit_factor == null ? '—' : Number(s.profit_factor).toFixed(2)) + '</span>' +
      '<span>均R ' + Number(s.avg_r || 0).toFixed(2) + '</span>' +
      '<span>盈亏 ' + (Number(s.total_pnl || 0) >= 0 ? '+' : '') + Number(s.total_pnl || 0).toFixed(1) + '</span></div>';
  }

  function qPosCard(p) {
    const short = p.side === 'short';
    const pnl = Number(p.unrealized || 0);
    const col = pnl >= 0 ? 'up' : 'down';
    const sym = esc(p.symbol);
    const iv = esc(p.interval || '15m');
    const stopId = 'qstop-' + p.symbol;
    const tpId = 'qtp-' + p.symbol;
    const addQuoteId = 'qaddq-' + p.symbol;
    const redPctId = 'qredp-' + p.symbol;
    const addCount = Number(p.add_count || 0);
    return '<div class="qpos">' +
      '<div class="qpos-h"><b class="' + (short ? 'down' : 'up') + '">' + (short ? '空' : '多') + ' ' + sym + '</b>' +
        '<span class="qdim">' + iv + ' · ' + Number(p.leverage || 1).toFixed(0) + 'x</span>' +
        '<span class="qpnl ' + col + '">' + (pnl >= 0 ? '+' : '') + pnl.toFixed(2) + '</span></div>' +
      '<div class="qpos-b">成本 <b>' + fmtPrice(p.entry_price) + '</b> · 现价 <b>' + fmtPrice(p.price) + '</b>' +
        ' · 止损 <b>' + fmtPrice(p.stop) + '</b> · 止盈 <b>' + (Number(p.take_profit || 0) > 0 ? fmtPrice(p.take_profit) : '不设') + '</b></div>' +
      '<div class="qpos-m">保证金 ' + fmtPrice(p.margin) + ' · 浮盈 ' +
        (Number(p.unrealized_pct || 0) >= 0 ? '+' : '') + Number(p.unrealized_pct || 0).toFixed(2) + '%' +
        ' · 持 ' + qDur(p.hold_seconds) + ' · <span class="qdim">' + esc(p.origin || '') + '</span>' +
        (addCount > 0 ? ' · 已加 ' + addCount + ' 次' : '') + '</div>' +
      '<div class="qpos-actions">' +
        '<button class="qbtn" data-go="chart/' + encodeURIComponent(p.symbol) + '/' + encodeURIComponent(p.interval || '15m') + '">图表/拖线</button>' +
        '<button class="qbtn qbtn-add" data-qadd="' + sym + '">加仓</button>' +
        '<button class="qbtn qbtn-reduce" data-qreduce="' + sym + '">减仓</button>' +
        '<button class="qbtn" data-qclose="' + sym + '">平仓</button>' +
      '</div>' +
      '<details class="qedit"><summary>加减仓数量 / 精确调整止损止盈</summary>' +
        '<div class="qedit-row">' +
          '<label>加仓金额(USDT)<input id="' + addQuoteId + '" type="number" min="1" step="any" placeholder="100"></label>' +
          '<button class="qbtn" data-qadd-go="' + sym + '">加仓提交</button>' +
        '</div>' +
        '<div class="qedit-row">' +
          '<label>减仓比例(%)<input id="' + redPctId + '" type="number" min="1" max="99" step="any" placeholder="25"></label>' +
          '<button class="qbtn" data-qreduce-go="' + sym + '">减仓提交</button>' +
        '</div>' +
        '<div class="qedit-row">' +
          '<label>止损<input id="' + stopId + '" type="number" step="any" value="' + Number(p.stop || 0) + '"></label>' +
          '<label>止盈<input id="' + tpId + '" type="number" step="any" value="' + Number(p.take_profit || 0) + '"></label>' +
          '<button class="qbtn" data-qsave="' + sym + '">保存</button>' +
        '</div>' +
        '<div class="qdim" style="margin-top:5px">加仓默认 100 USDT、减仓默认 25%，进入下一步后 4 秒内再点确认；加仓止损只能收紧，均 ≤20 秒生效。</div>' +
      '</details>' +
    '</div>';
  }

  function qTradeRow(t) {
    const pnl = Number(t.pnl || 0);
    const pct = Number(t.pnl_pct || 0);
    const col2 = pnl >= 0 ? 'up' : 'down';
    const qty = Number(t.qty || 0);
    const margin = Number(t.margin || 0);
    const lev = Number(t.leverage || 1);
    const fee = Number(t.fee || 0);
    const notional = Number(t.entry_notional != null
      ? t.entry_notional : qty * Number(t.entry_price || 0));
    const pos = margin > 0
      ? '仓位 <b>' + fmtAmt(margin) + ' USDT</b>（' + lev.toFixed(0) +
        'x，名义 ' + fmtAmt(notional) + '）'
      : '仓位 <b>' + fmtAmt(notional) + ' USDT</b>';
    const link = t.chart_path ? ('http://127.0.0.1:8779/trades/' + encodeURIComponent(String(t.chart_path).split('/').pop())) : '';
    const trigger = esc(t.trigger_label || t.trigger_kind || t.kind || '');
    const exitTrigger = esc(t.exit_trigger_label || t.exit_trigger_kind || '');
    const triggerText = ' · 触发 ' + (trigger || '未知') +
      (exitTrigger ? ' · 出场信号 ' + exitTrigger : '');
    return '<div class="qtrade">' +
      '<div class="qtrade-h"><b>' + esc(t.symbol || '') + '</b> <span class="qdim">' +
      esc(t.interval || '') + ' · ' + esc(t.side === 'short' ? '空' : '多') + ' · ' + esc(t.reason || '') +
      triggerText + '</span>' +
      '<span class="qpnl ' + col2 + '">' + (pnl >= 0 ? '+' : '') + pnl.toFixed(2) +
        ' <small>(' + (pct >= 0 ? '+' : '') + pct.toFixed(2) + '% · ' +
        Number(t.r_multiple || 0).toFixed(2) + 'R)</small></span></div>' +
      '<div class="qtrade-pos">' + pos + ' · 数量 ' + fmtQty(qty) +
        ' · 手续费 <b>' + fmtAmt(fee) + ' USDT</b></div>' +
      '<div class="qdim">' + qTime(t.entry_ts) + ' → ' + qTime(t.exit_ts) +
      (link ? ' · <a href="' + link + '" target="_blank">快照</a>' : '') + '</div></div>';
  }

  function renderQuant() {
    const main = $('#screen');
    if (!S.quant) {
      main.innerHTML = '<div class="qhead"><h2>量化</h2><span class="qdim">加载中…</span></div>' +
        (S.quantErr ? errBlock('量化数据读取失败', S.quantErr) : '<div class="qempty">正在读取量化状态…</div>');
      return;
    }
    const d = S.quant;
    if (!d.available) {
      main.innerHTML = '<div class="qhead"><h2>量化</h2><span class="qdim">引擎未运行</span></div>' +
        errBlock('没有量化状态', d.reason || 'state/status.json 不存在') +
        '<div class="qempty">先启动 paper 引擎；启动后本页自动刷新。</div>';
      return;
    }
    const e = d.engine || {};
    const a = d.account || {};
    const c = d.equity_curve || {};
    const pos = d.positions || [];
    const trades = d.recent_trades || [];
    const risk = d.risk || {};
    const pnlToday = Number(a.realized_pnl_today || 0);
    const col = Number(a.return_pct || 0) >= 0 ? 'up' : 'down';
    const stateText = e.halted ? ('已暂停：' + esc(e.halt_reason || 'unknown')) :
      e.kill_switch ? 'kill 开关生效' : (e.stale ? '状态过期' : '运行中');
    const stateCls = e.halted || e.kill_switch || e.stale ? 'down' : 'up';
    let html = '<div id="quantScreen">';
    html += '<div class="qhead"><h2>量化</h2>' +
      '<span class="qdot ' + stateCls + '"></span><span class="qdim">' + stateText +
      ' · ' + (e.mode || 'paper') + ' ' + (e.market_type || '') + ' ' + Number(e.leverage || 1) + 'x' +
      ' · 更新 ' + esc(e.dt || '—') + '</span></div>';
    html += '<div class="qmetrics">' +
      '<div class="qm"><span>权益</span><b>' + fmtPrice(a.equity) + '</b><i class="' + col + '">' +
        (Number(a.return_pct || 0) >= 0 ? '+' : '') + Number(a.return_pct || 0).toFixed(2) + '%</i></div>' +
      '<div class="qm"><span>今日已实现</span><b class="' + (pnlToday >= 0 ? 'up' : 'down') + '">' +
        (pnlToday >= 0 ? '+' : '') + pnlToday.toFixed(2) + '</b><i class="qdim">' + (a.day || '') + '</i></div>' +
      '<div class="qm"><span>持仓</span><b>' + pos.length + '</b><i class="qdim">/ ' + (risk.max_positions || '—') + ' 仓</i></div>' +
      '<div class="qm"><span>信号源</span><b class="' + (e.signal_ok ? 'up' : 'down') + '">' + (e.signal_ok ? '正常' : '异常') + '</b><i class="qdim">' + (e.stale ? '状态过期' : '实时') + '</i></div>' +
    '</div>';
    // equity curve
    html += qEquityCard(c);
    // positions
    html += '<div class="qtitle">持仓 <span class="qdim">' + pos.length + ' 个</span></div>';
    html += pos.length ? pos.map(qPosCard).join('') :
      '<div class="qempty">空仓。等待段 1/2/3 类买卖点信号。</div>';
    // stats
    html += '<div class="qcard"><div class="qtitle">交易统计</div>' +
      qStatRow('全部', d.stats) + qStatRow('有效正式单', d.stats_clean) +
      '<div class="qdim" style="margin-top:5px">有效正式单排除 void / invalid_structure / kill / daily_stop / manual。</div></div>';
    // all closed trades: newest 20 visible, older trades folded
    const visibleTrades = trades.slice(0, 20);
    const olderTrades = trades.slice(20);
    html += '<div class="qcard"><div class="qtitle">全部交易 <span class="qdim">' + trades.length + ' 笔' +
      (olderTrades.length ? ' · 默认显示最近 20 笔' : '') + '</span></div>';
    if (!trades.length) html += '<div class="qempty">还没有已平仓交易。</div>';
    else {
      html += visibleTrades.map(qTradeRow).join('');
      if (olderTrades.length) {
        const open = S.quantTradesOpen;
        html += '<div class="qtrades-more' + (open ? ' open' : '') + '">' +
          '<button type="button" class="qtrades-toggle" data-qtrades-toggle aria-expanded="' +
            (open ? 'true' : 'false') + '">' +
            '<span class="more-open">展开其余 ' + olderTrades.length + ' 笔</span>' +
            '<span class="more-close">收起其余 ' + olderTrades.length + ' 笔</span>' +
            '<span class="qtrades-chevron" aria-hidden="true">▾</span>' +
          '</button>' +
          '<div class="qtrades-extra"><div class="qtrades-extra-inner">' +
            olderTrades.map(qTradeRow).join('') +
          '</div></div></div>';
      }
    }
    html += '</div>';
    // risk / limits
    html += '<div class="qcard"><div class="qtitle">风控参数</div><div class="qkv">' +
      '<span>单笔风险 <b>' + (risk.risk_per_trade_pct ?? '—') + '%</b></span>' +
      '<span>最多持仓 <b>' + (risk.max_positions ?? '—') + '</b></span>' +
      '<span>同方向 ≤ <b>' + (risk.max_same_direction ?? '—') + '</b></span>' +
      '<span>总保证金 ≤ <b>' + (risk.max_gross_exposure_pct ?? '—') + '%</b></span>' +
      '<span>日亏上限 <b>' + (risk.daily_loss_limit_pct ?? '—') + '%</b></span>' +
      '<span>ATR×<b>' + (risk.atr_stop_mult ?? '—') + '</b></span>' +
      '<span>止盈 <b>' + (Number(risk.take_profit_rr || 0) > 0 ? (risk.take_profit_rr + 'R') : '不设（仅移动止损）') + '</b></span>' +
      '<span>移动保护 <b>' + esc(risk.trailing || '—') + '</b></span>' +
      '</div></div>';
    html += '</div>';
    main.innerHTML = html;
  }

  async function refreshQuant() {
    try {
      // days=0 取全部权益历史；trades_limit=0 取全部已平仓交易（页面默认只渲染最近 20 笔/点）
      S.quant = await api('/quant/overview?days=0&trades_limit=0');
      S.quantErr = null;
    } catch (e) {
      S.quantErr = e.message || '请求失败';
    }
    if (S.screen === 'quant') renderQuant();
  }

  // ---------------------------------------------------------------- 路由 / 生命周期
  function stopTimers() {
    if (S.timer) { clearInterval(S.timer); S.timer = null; }
    pipeStop();
    if (window.ChartScreen && window.ChartScreen.stop) window.ChartScreen.stop();
  }

  function render() {
    const { screen, args } = parseHash();
    S.screen = screen;
    S.args = args;
    stopTimers();
    if (S.sheet && S.sheet.open) closeSheet();   // 换屏关掉详情 sheet
    renderTabbar();
    const main = $('#screen');
    main.className = '';
    // 图表页会给自己挂 screen.onclick；换屏时必须清掉，否则上一个屏的
    // 处理函数会继续吃点击（`#screen` 元素本身是复用的，innerHTML 换了但属性还在）
    main.onclick = null;

    if (screen === 'chart') {
      main.className = 'nopad';
      window.ChartScreen.render(args);
      return;
    }
    if (screen === 'signals') {
      renderSignals();
      if (!S.sig.items.length && !S.sig.loading) loadSignals(true);
      loadSignalAlerts();
      return;
    }
    if (screen === 'quant') {
      S.quantEquityAll = false;
      S.quantTradesOpen = false;
      S.quantTradesAnimating = false;
      clearTimeout(S.quantTradesTimer);
      renderQuant();
      refreshQuant();
      S.timer = setInterval(() => {
        if (document.visibilityState === 'visible' && S.screen === 'quant') {
          const busy = S.quantTradesOpen || S.quantTradesAnimating ||
            document.querySelector('#quantScreen details[open]') ||
            (document.activeElement && /^(INPUT|TEXTAREA)$/.test(document.activeElement.tagName));
          if (!busy) refreshQuant();
        }
      }, 10000);
      return;
    }
    if (screen === 'pipeline') {
      renderPipeline();
      pipeStart();
      return;
    }
    if (screen === 'settings') {
      renderSettings();
      return;
    }
    renderOverview();
    refreshOverview();
    S.timer = setInterval(() => {
      if (document.visibilityState === 'visible' && S.screen === 'overview') {
        refreshOverview();
      }
    }, 5000);
  }

  async function refreshOverview() {
    try {
      S.overview = await api('/overview?recent=8');
      S.ovErr = null;
      // 图表页要按"已启用组合"给快捷芯片，这里顺手把最新一份共享出去
      window.__targets = S.overview.targets || [];
    } catch (e) {
      S.ovErr = e.message;
    }
    if (S.screen === 'overview') renderOverview();
    else if (S.screen === 'settings' && !S.overview) renderSettings();
  }

  function originalLabel(el, action) {
    if (el.dataset.qadd !== undefined) return '加仓';
    if (el.dataset.qreduce !== undefined) return '减仓';
    if (el.dataset.qaddGo !== undefined) return '加仓提交';
    if (el.dataset.qreduceGo !== undefined) return '减仓提交';
    return action === 'add' ? '加仓' : '减仓';
  }

  // ---------------------------------------------------------------- 事件绑定
  document.addEventListener('click', (ev) => {
    const t = ev.target.closest(
      '[data-go],[data-pushed],[data-log],[data-toggle],[data-sig],#more,#pause,#grp,' +
      '#symAdd,[data-pick],[data-mon-toggle],[data-mon-remove],' +
      '[data-sig-detail],[data-fb],[data-sheet-close],[data-qclose],[data-qsave],[data-qadd],[data-qreduce],[data-qadd-go],[data-qreduce-go],[data-qtrades-toggle],[data-qequity-toggle]');
    if (!t) return;
    if (t.dataset.sheetClose) { closeSheet(); return; }
    if (t.dataset.qequityToggle !== undefined) {
      S.quantEquityAll = !S.quantEquityAll;
      const card = document.getElementById('qEquityCard');
      if (card && S.quant && S.quant.equity_curve) {
        card.outerHTML = qEquityCard(S.quant.equity_curve);
      }
      return;
    }
    if (t.dataset.qtradesToggle !== undefined) {
      const box = t.closest('.qtrades-more');
      if (!box) return;
      const open = !box.classList.contains('open');
      box.classList.toggle('open', open);
      t.setAttribute('aria-expanded', open ? 'true' : 'false');
      S.quantTradesOpen = open;
      S.quantTradesAnimating = true;
      clearTimeout(S.quantTradesTimer);
      S.quantTradesTimer = setTimeout(() => {
        S.quantTradesAnimating = false;
        if (!S.quantTradesOpen && S.screen === 'quant') refreshQuant();
      }, 320);
      return;
    }
    if (t.dataset.qadd || t.dataset.qreduce || t.dataset.qaddGo || t.dataset.qreduceGo) {
      const isAdd = !!(t.dataset.qadd || t.dataset.qaddGo);
      const action = isAdd ? 'add' : 'reduce';
      const label = isAdd ? '加仓' : '减仓';
      const sym = t.dataset.qadd || t.dataset.qreduce ||
        t.dataset.qaddGo || t.dataset.qreduceGo;
      const explicit = !!(t.dataset.qaddGo || t.dataset.qreduceGo);
      let amount = null;
      if (explicit) {
        const inp = document.getElementById((isAdd ? 'qaddq-' : 'qredp-') + sym);
        amount = Number(inp && inp.value);
        if (!amount || !(amount > 0)) {
          toast(isAdd ? '请填写加仓金额(USDT)' : '请填写减仓比例(%)');
          return;
        }
        if (!isAdd && amount >= 100) { toast('减仓比例须小于 100%'); return; }
      } else if (isAdd) {
        amount = 100;
      } else {
        amount = 25;
      }
      // 与平仓一致：页内二次点击确认，避免 WebView 吞掉 window.confirm。
      if (t.dataset.qarmed !== '1') {
        t.dataset.qarmed = '1';
        t.dataset.qamount = String(amount);
        t.textContent = '再点一次确认';
        t.style.borderColor = isAdd ? '#3FB950' : '#e5484d';
        t.style.color = isAdd ? '#56d364' : '#ff6b6b';
        toast('再点一次确认 ' + sym + ' ' + label +
          (isAdd ? ' ' + amount + ' USDT' : ' ' + amount + '%'));
        clearTimeout(t._qarmTimer);
        t._qarmTimer = setTimeout(() => {
          if (!document.body.contains(t)) return;
          delete t.dataset.qarmed;
          delete t.dataset.qamount;
          t.textContent = originalLabel(t, action);
          t.style.borderColor = '';
          t.style.color = '';
        }, 4000);
        return;
      }
      clearTimeout(t._qarmTimer);
      delete t.dataset.qarmed;
      const qty = Number(t.dataset.qamount || amount);
      delete t.dataset.qamount;
      t.disabled = true;
      t.textContent = '提交中…';
      t.style.borderColor = '';
      t.style.color = '';
      api('/quant/' + action, { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: sym,
          [isAdd ? 'quote' : 'pct']: qty, reason: 'manual' }) })
        .then(() => {
          toast('已提交' + label + '，≤20 秒生效');
          setTimeout(refreshQuant, 2500);
          setTimeout(refreshQuant, 7000);
          setTimeout(refreshQuant, 22000);
        })
        .catch((e) => { toast(label + '失败：' + (e.message || '网络错误')); })
        .finally(() => {
          if (!document.body.contains(t)) return;
          t.disabled = false;
          t.textContent = originalLabel(t, action);
        });
      return;
    }
    if (t.dataset.qclose) {
      const sym = t.dataset.qclose;
      // 部分手机 WebView 会吞掉 window.confirm（弹窗不出现，点击表现为无反应）。
      // 改成页内二次点击确认：第一次把按钮变成「再点一次确认」，4 秒内再点才提交。
      if (t.dataset.qarmed !== '1') {
        t.dataset.qarmed = '1';
        t.textContent = '再点一次确认';
        t.style.borderColor = '#e5484d';
        t.style.color = '#ff6b6b';
        toast('再点一次确认平仓 ' + sym);
        clearTimeout(t._qarmTimer);
        t._qarmTimer = setTimeout(() => {
          if (!document.body.contains(t)) return;
          delete t.dataset.qarmed;
          t.textContent = '平仓';
          t.style.borderColor = '';
          t.style.color = '';
        }, 4000);
        return;
      }
      clearTimeout(t._qarmTimer);
      delete t.dataset.qarmed;
      t.disabled = true;
      t.textContent = '提交中…';
      t.style.borderColor = '';
      t.style.color = '';
      api('/quant/close', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol: sym, reason: 'manual' }) })
        .then(() => {
          toast('已提交平仓，≤20 秒生效');
          setTimeout(refreshQuant, 2500);
          setTimeout(refreshQuant, 7000);
          setTimeout(refreshQuant, 22000);
        })
        .catch((e) => { toast('平仓失败：' + (e.message || '网络错误')); })
        .finally(() => {
          if (!document.body.contains(t)) return;
          t.disabled = false;
          t.textContent = '平仓';
        });
      return;
    }
    if (t.dataset.qsave) {
      const sym = t.dataset.qsave;
      const stopEl = document.getElementById('qstop-' + sym);
      const tpEl = document.getElementById('qtp-' + sym);
      const body = { symbol: sym };
      if (stopEl && String(stopEl.value).trim() !== '') body.stop = Number(stopEl.value);
      if (tpEl && String(tpEl.value).trim() !== '') body.take_profit = Number(tpEl.value);
      if (body.stop === undefined && body.take_profit === undefined) { toast('没有填价格'); return; }
      t.disabled = true;
      api('/positions/adjust', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) })
        .then(() => { toast('已提交，≤20 秒生效'); setTimeout(refreshQuant, 2500); setTimeout(refreshQuant, 7000); })
        .catch((e) => { toast('调整失败：' + (e.message || '网络错误')); })
        .finally(() => { t.disabled = false; });
      return;
    }
    if (t.dataset.sigDetail) { openSigDetail(t.dataset.sigDetail); return; }
    if (t.dataset.fb) { submitFeedback(t.dataset.fb); return; }
    if (t.id === 'symAdd') { addMonitor(); return; }
    if (t.dataset.pick) {
      const inp = $('#symInput');
      if (inp) inp.value = t.dataset.pick;
      const box = $('#symSuggest');
      if (box) box.innerHTML = '';
      return;
    }
    if (t.dataset.monToggle) {
      const on = !t.classList.contains('on');
      t.classList.toggle('on', on);
      const [sym, iv] = t.dataset.monToggle.split('|');
      monAction({ action: on ? 'enable' : 'disable', symbol: sym, interval: iv },
        on ? '已启用 ' + sym : '已暂停 ' + sym);
      return;
    }
    if (t.dataset.monRemove) {
      const [sym2, iv2] = t.dataset.monRemove.split('|');
      monAction({ action: 'remove', symbol: sym2, interval: iv2 },
        '已移除 ' + sym2 + ' ' + iv2);
      return;
    }
    if (t.dataset.go) { go(t.dataset.go); return; }
    if (t.dataset.pushed) {
      S.sig.pushed = t.dataset.pushed;
      S.sig.items = [];
      loadSignals(true);
      return;
    }
    if (t.id === 'grp') {
      S.sig.grouped = !S.sig.grouped;
      S.sig.items = [];
      loadSignals(true);
      return;
    }
    if (t.dataset.log) {
      S.pipe.name = t.dataset.log;
      pipeStart();
      renderPipeline();
      return;
    }
    if (t.id === 'pause') {
      S.pipe.paused = !S.pipe.paused;
      renderPipeline();
      return;
    }
    if (t.dataset.toggle) { toggleSetting(t.dataset.toggle, t); return; }
    if (t.id === 'more') { loadSignals(false); return; }
    if (t.dataset.sig) {
      const [sym, iv] = t.dataset.sig.split('|');
      go('chart/' + encodeURIComponent(sym) + '/' + encodeURIComponent(iv));
    }
  });

  window.addEventListener('hashchange', render);
  document.addEventListener('keydown', (ev) => {
    if (ev.key === 'Escape' && S.sheet && S.sheet.open) closeSheet();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && S.screen === 'overview') refreshOverview();
  });

  window.__boot = function () {
    if (!location.hash) location.hash = '#/overview';
    render();
    loadAppVer();
  };

  // 供 chart.js 复用
  window.M = { api, apiRaw, authToken, withToken, esc, fmtPrice, fmtMD, fmtHMS, relTime, toast, $, go };
})();
