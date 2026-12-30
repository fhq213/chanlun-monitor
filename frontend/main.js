/* 档2 前端（P5：全套图元 + MACD 副图 + 图层开关 + 实时 WS + 信号/段背驰/窗口/片区/趋势 + 暂定笔）。
 * 数据直连 chartapi（/api/klines + /api/structures + /ws），不经 Streamlit 回传。
 * 缠论图层全部为自研 ISeriesPrimitive；K线/MACD 用内置 series。
 */
import { PALETTE, setDark, CHART_STYLE } from "./palette.js";
import { createFxMarkers } from "./primitives/fxMarkers.js";
import { createBiSegments } from "./primitives/biSegments.js";
import { createFakeBi } from "./primitives/fakeBi.js";   // 次级别笔（BI.fake_bis，纯显示层）
import { createBiTentative } from "./primitives/biTentative.js";
import { createZsBoxes } from "./primitives/zsBoxes.js";
import { createSegLines } from "./primitives/segLines.js";
import { createSegZsBands } from "./primitives/segZsBands.js";
import { createHlZsBoxes } from "./primitives/hlZsBoxes.js";
import { createSegDivMarkers } from "./primitives/segDivMarkers.js";
import { createSegMarkLinks } from "./primitives/segMarkLinks.js";
import { createSignalMarkersApi } from "./markers.js";   // 买卖点改走原生 markers
import { createDivBands } from "./primitives/divBands.js";

const LWC = window.LightweightCharts;
const statusEl = document.getElementById("status");
const trendEl = document.getElementById("trend");
if (!LWC) {
  statusEl.textContent = "错误：lightweight-charts 未加载";
} else {
  const { createChart, CandlestickSeries, HistogramSeries, LineSeries, ColorType } = LWC;

  const chartEl = document.getElementById("chart");
  const symbolEl = document.getElementById("symbol");
  const intervalEl = document.getElementById("interval");

  const chart = createChart(chartEl, {
    autoSize: true,
    layout: {
      background: { type: ColorType.Solid, color: "#ffffff" },
      textColor: "#5f5e5a",
    },
    grid: {
      vertLines: { color: "#f0f1f3" },
      horzLines: { color: "#f0f1f3" },
    },
    rightPriceScale: { borderColor: "#e6e8eb" },
    timeScale: { borderColor: "#e6e8eb", timeVisible: true, secondsVisible: false },
  });

  // ---- 主图：K 线（pane 0）
  const candle = chart.addSeries(CandlestickSeries, {
    upColor: PALETTE.up, downColor: PALETTE.down,
    borderUpColor: PALETTE.up, borderDownColor: PALETTE.down,
    wickUpColor: PALETTE.up, wickDownColor: PALETTE.down,
  });

  let ST = null;        // 最近一次 /api/structures
  let LASTBAR = null;   // 最新一根K线（优先未收盘 live，其次最后收盘；WS 收盘时替换）
  let TENT = [];        // 当前「暂定笔」数据（0~1 条），供 ?dump=1 自证
  let HIST = [];        // 历史信号（/api/signals，读 SQLite + 已作废判定）
  let SEGPT = [];       // 段级买卖点（/api/segpoints：逐根回放 —— 面板口径下的唯一来源）
  let SEGPT_STAGE = null;   // "tail" | "full"（段点当前是近端档还是全量档）
  let SEGPT_KEY = null;     // SEGPT 对应的 "SYMBOL|interval"
  let SEGPT_SEQ = 0;        // 请求序号：并发/乱序返回时只认最新一次
  let SEGPT_TIMER = null;   // 全量补算的轮询定时器
  // 主图 load() 的请求序号（2026-10-02 审计 F-2）。
  // ⚠️ 此前 `load()` 裸跑 `Promise.all`，快速切标的时**先发后至**的响应会用旧标的的
  //    K线/结构/信号覆盖新标的（`candle.setData` / `BARS=` / `applyStructures` 全无
  //    symbol 校验）⇒ 图上出现"A 的结构画在 B 的 K 线上"，且**静默无报错**。
  //    本守卫与 `SEGPT_SEQ`（:61）同构，两处保护此前不一致。
  let LOAD_SEQ = 0;
  let LOAD_KEY = null;   // 主图当前标的 "SYMBOL|interval"（切标的时用于判断是否清 HIST）

  // ---- 缠论图元（挂 K 线序列；按「底 → 顶」顺序挂载，配合各自 zOrder 分层）
  const divBands = createDivBands(PALETTE);        // 最底：背驰段（深紫）/ 背驰窗口
  const segZsBands = createSegZsBands(PALETTE);
  const hlZsBoxes = createHlZsBoxes(PALETTE);
  const zsBoxes = createZsBoxes(PALETTE);
  const biSegments = createBiSegments(PALETTE, () => !!(ST && ST.flags && ST.flags.biNum));
  const fakeBi = createFakeBi(PALETTE);            // 次级别笔（被主笔吞掉的摆动）
  const biTentative = createBiTentative(PALETTE);  // 暂定笔（进行中，虚线）
  const segLines = createSegLines(PALETTE);
  const fxMarkers = createFxMarkers(PALETTE);
  const segDivMarkers = createSegDivMarkers(PALETTE);   // 段背驰三角
  // 段点引导线：标记落点（= 该价位**真实出现**的那根K线）→ 报出根（预警发出那一根）
  const segMarkLinks = createSegMarkLinks(PALETTE);
  // 买卖点：改用**原生 markers**（绑定在 K 线上，不可能出现"虚空标记"），故不进 attachPrimitive 列表
  const signalMarkers = createSignalMarkersApi(candle, PALETTE);
  for (const p of [divBands, segZsBands, hlZsBoxes, zsBoxes,
                   fakeBi, biSegments, biTentative, segLines, fxMarkers,
                   segDivMarkers, segMarkLinks]) {
    candle.attachPrimitive(p);
  }

  // ---- 副图：MACD（pane 1）
  const macdHist = chart.addSeries(HistogramSeries, {
    priceLineVisible: false, lastValueVisible: false,
  }, 1);
  const macdDif = chart.addSeries(LineSeries, {
    color: PALETTE.macdDif, lineWidth: 1,
    priceLineVisible: false, lastValueVisible: false,
  }, 1);
  try {
    const panes = chart.panes();
    if (panes && panes.length > 1) {
      panes[0].setStretchFactor(4);
      panes[1].setStretchFactor(1);
    }
  } catch (e) {
    console.warn("pane 高度设置跳过：", e);
  }

  // ---- 图层开关
  const LAYER_INPUTS = {
    fx: "ly-fx", bi: "ly-bi", fbi: "ly-fbi", zs: "ly-zs", seg: "ly-seg",
    szs: "ly-szs", hl: "ly-hl", sdiv: "ly-sdiv",
    win: "ly-win",
    // ⚠️ 信号拆成两个门后，**必须把新 id 登记进来**，否则复选框勾了不重绘（踩过）
    sigBi: "ly-sigbi", sigSeg: "ly-sigseg",
  };
  const on = (k) => {
    const el = document.getElementById(LAYER_INPUTS[k]);
    return el ? el.checked : true;
  };

  /** 买卖点「标记 ↔ 报出根」引导线的数据：只取带 `t_rep` 的段级点。
   *
   *  `t_rep` = **报出根**（预警信息发出的那一根）。它只有**逐根回放**
   *  （`/api/segpoints`）发得出来 —— 快照通道（`/api/signals`）拿的是引擎当下状态，
   *  不知道这个点是哪一根报出的。所以 `mergedSignals()` 负责把回放条目的 `t_rep`
   *  互补给胜出的快照条目（否则最新那个点会没有引导线）。
   */
  function segMarkLinksFrom(sigs) {
    return (sigs || []).filter((s) => s.t_rep != null
      && String(s.kind || "").startsWith("seg_"))
      .map((s) => ({ t_rep: s.t_rep, t: s.t, p: s.p }));
  }

  function applyLayers() {
    if (!ST) return;
    fxMarkers.setData(on("fx") ? ST.fx : []);
    biSegments.setData(on("bi") ? ST.bi : []);
    fakeBi.setData(on("fbi") ? (ST.fakeBi || []) : []);
    zsBoxes.setData(on("zs") ? ST.zs : []);
    segLines.setData(on("seg") ? ST.seg : []);
    segZsBands.setData(on("szs") ? ST.segZs : []);
    hlZsBoxes.setData(on("hl") ? ST.hlZs : []);
    segDivMarkers.setData(on("sdiv") ? ST.segDiv : []);
    // 背驰区间带：**段背驰窗口**（涨/跌色）。
    // 2026-09-29：笔级背驰段（原为整段深紫带）已按用户口径**默认不显示** ——
    // `visibleSpans()` 由 `flags.visibility.biDiv` 门控，默认返回空（详见该函数注释）。
    divBands.setData(on("win") ? [...ST.windows, ...visibleSpans()] : []);
    // 买卖点改走原生 markers；笔级/段级的门控在 visibleSignals() 内按 kind 判定
    const _sig = visibleSignals();
    signalMarkers.setData(_sig);
    // 买卖点引导线（标记 → 报出根）：只对带 `t_rep` 的段级点生效。
    segMarkLinks.setData(on("sigSeg") ? segMarkLinksFrom(_sig) : []);
    applyTentative();
    emitDump();          // ?dump=1：每次图层重绘都刷新自证（含勾选开关的交互验证）
  }

  /* 「暂定笔·进行中」：czsc 只报**已确认**的笔，最后一段行情（最后一个已确认分型之后）
   * 没有笔，图上会显得"笔断了"。这里按面板 chart.py::_add_bi_layer 末段口径补一条虚线：
   *   从最后一笔终点 → 最新K线在该方向的极值（最后笔向上→low，否则→high），颜色取反向。
   * 门控：structures.flags.tentative（= config.SEG_TENTATIVE_ENABLED）且「笔」图层开启。 */
  function applyTentative() {
    const enabled = !!(ST && ST.flags && ST.flags.tentative) && on("bi");
    if (!enabled || !ST.bi.length || !LASTBAR) {
      TENT = [];
      biTentative.setData(TENT);
      return;
    }
    const last = ST.bi[ST.bi.length - 1];
    const lastUp = last.dir === "up";
    const a = last.b;                                  // 最后一笔终点
    const p = lastUp ? LASTBAR.l : LASTBAR.h;          // 反向后"下一笔"的当前极值
    if (LASTBAR.t <= a.t || p == null) {
      TENT = [];
    } else {
      TENT = [{ dir: lastUp ? "down" : "up", a, b: { t: LASTBAR.t, p } }];
    }
    biTentative.setData(TENT);
  }

  /* 历史信号（P6-G）+ 段级买卖点（P7）：面板的 signals = 「DB 历史信号 + 段点回放 + 实时暂定点」。
   * · HIST  ← SQLite（/api/signals）—— 只有监控进程落过库的笔级信号；
   * · SEGPT ← 逐根回放（/api/segpoints）—— **段级买卖点只在这里**（DB 无段级买卖点行）。
   * 三者按 (t, kind) 合并去重；`broken`（已作废）由后端复算。
   * 两路都在 `load()` 里与 klines/structures **并发预取**（避免晚到不重绘）。
   * ⚠️ 注释里禁止出现 `seg_buy` + 星号 + 斜杠 这类写法（斜杠星号会提前闭合块注释）。 */
  function mergedSignals() {
    const live = ST.signals || [];
    const seen = new Set();
    const hist = [];
    for (const s of [...HIST, ...SEGPT]) {
      const k = `${s.t}|${s.kind}`;
      if (seen.has(k)) continue;
      seen.add(k);
      hist.push(s);
    }
    if (!hist.length) return live;
    // ⚠️ 字段**互补**：快照通道（/api/structures.signals）拿不到 `t_rep`（它不知道这个点是
    //    哪一根报出的，那是历史事实），只有逐根回放（/api/segpoints）知道。若同一 (t,kind)
    //    两条都有，必须把回放条目的字段补到**胜出的快照条目**上。
    //
    //    ⚠️ 2026-09-28 修（用户报障「图上三买没被作废」）：**`broken` 也必须补**。
    //    快照通道的 `broken` 是**恒 False**（chartapi/serialize.py 注释自述
    //    「作废判定属面板回放逻辑」—— 这条通道不判作废）。旧实现只补 `t_rep`、
    //    漏补 `broken`，于是图上**永远不显示「(已作废)」与灰 ×**，
    //    表现为「图说还在、推送说没了」的分裂。
    //    作废判定的**唯一权威来源**仍是回放通道（`point_broken`），故此处以它为准；
    //    后端 `serialize.py` **刻意保持不变**，不制造第三套口径。
    const byKey = new Map(hist.map((s) => [`${s.t}|${s.kind}`, s]));
    const liveSeen = new Set();
    const merged = live.map((s) => {
      const k = `${s.t}|${s.kind}`;
      liveSeen.add(k);
      const h = byKey.get(k);
      if (!h) return s;
      const patch = {};
      if (h.t_rep != null && s.t_rep == null) patch.t_rep = h.t_rep;
      if (h.broken != null) patch.broken = h.broken;
      // 笔段共振（2026-09-29）：与 `t_rep`/`broken` 同理 —— 只有回放通道知道
      // （它在段点首次报出那根算好并**冻结**），快照通道没有该字段。
      // 不补的话图上永远看不到共振角标（用户报障过同类"图上有/推送没有"）。
      if (h.biSeg != null) patch.biSeg = h.biSeg;
      return Object.keys(patch).length ? { ...s, ...patch } : s;
    });
    return [...merged, ...hist.filter((s) => !liveSeen.has(`${s.t}|${s.kind}`))]
      .sort((a, b) => a.t - b.t);
  }

  /* 段级买卖点（P7）：面板口径下**唯一**来源是逐根回放（`panels/data._replay_seg_point_history`），
   * DB 里从来不存段级买卖点（面板会把 DB 里的段级行主动剔除）。后端是双档：首个请求秒回
   * 「尾部档」（尾部若干根，~1s），同时后台跑全量（~18-24s）；前端轮询同一 URL 直到
   * `stage === "full"` 再替换。期间**旧点保持可见**（后端保证任何时刻都有尾部结果），
   * 不会出现"先消失再出现"的空窗。 */
  async function loadSegPoints(symbol, interval) {
    const key = `${symbol}|${interval}`;
    if (SEGPT_TIMER) { clearTimeout(SEGPT_TIMER); SEGPT_TIMER = null; }
    SEGPT_KEY = key;
    const seq = ++SEGPT_SEQ;
    const q = `symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}`;
    try {
      const d = await getJSON(`/api/segpoints?${q}`);
      if (seq !== SEGPT_SEQ || SEGPT_KEY !== key) return;   // 已切标的/已有更新请求 → 丢弃
      SEGPT = d.points || [];
      SEGPT_STAGE = d.stage;
      applyLayers();
      renderStatus();
      if (d.fullPending) {
        SEGPT_TIMER = setTimeout(() => loadSegPoints(symbol, interval), 3000);
      }
    } catch (err) {
      console.error("段级买卖点加载失败：", err);
    }
  }

  /** 状态行追加：段点档位（尾部/全量），便于一眼看出"近端还是全量"。 */
  function segNote() {
    if (!SEGPT_STAGE) return "";
    return SEGPT_STAGE === "full"
      ? ` · 段点${SEGPT.length}`
      : ` · 段点${SEGPT.length}(尾部·全量补算中)`;
  }

  /* ---------------- 信号层的**显示层校正**（逐条对齐 chart.py）----------------
   * 面板在 build_figure 里对信号做了三件事，缺一就会出现"密密麻麻 / 虚空标记"：
   *   ① 分门：笔级（top/bot 与 buy、sell 类）← show["signals"]；段级（seg_ 前缀）← show["seg_bp"]
   *   ② 吸附：`_snap_marker_time` —— 价格不属于该时刻的标记贴回**该价格真正出现的那根K线**
   *      （落库的"时间=触发K线"与"价格=最后一笔旧极值"取自不同时刻 → 虚空标记）
   *   ③ 去重：`dedup_side_markers` —— 同类标记间距 < CHART_MARKER_DEDUP_BARS 根则只画前一个
   */
  let BARS = [];   // 当前标的K线（升序），供吸附/去重使用

  /** 时间 → K线下标（对齐 `_dt_index`：精确命中优先，否则取首个不早于它的位置）。 */
  function barIndexOf(t) {
    let lo = 0;
    let hi = BARS.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (BARS[mid].t < t) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  /** 把"价格不属于该时刻"的标记贴回价格真实出现的那根K线（对齐 `_snap_marker_time`）。 */
  function snapMarkerTime(t, price) {
    if (!BARS.length || price == null) return t;
    const i = barIndexOf(t);
    if (i < 0 || i >= BARS.length) return t;
    const b = BARS[i];
    if (price >= b.l && price <= b.h) return t;      // 本就在该K线内 → 不校正
    for (let j = i - 1; j >= 0; j--) {
      const bb = BARS[j];
      if (price >= bb.l && price <= bb.h) return bb.t;
    }
    return t;                                        // 回溯不到 → 原样（不假装）
  }

  /** top/bot（背驰段）**按段分组**：同一段背驰会被逐根重复落库（实测 9 条 top 实为 4 段）。
   * 同类且与前一条间隔 < mergeHours 小时 → 归入同一段，返回每段的 [t0, t1] 区间。
   * 用途：背驰段**不再画点位三角**，而是把**整段**用白色区间带标出（用户 2026-09-25 口径）。 */
  function groupStateMarkers(items, mergeHours) {
    const out = [...items].sort((a, b) => a.t - b.t);
    const groups = [];
    const lastT = {};
    const lastIdx = {};
    for (const it of out) {
      const i = lastIdx[it.kind];
      if (i !== undefined && mergeHours > 0
          && (it.t - lastT[it.kind]) < mergeHours * 3600) {
        groups[i].t1 = it.t;
        groups[i].n += 1;
      } else {
        groups.push({ kind: it.kind, t0: it.t, t1: it.t, n: 1 });
        lastIdx[it.kind] = groups.length - 1;
      }
      lastT[it.kind] = it.t;
    }
    return groups;
  }

  /** 标记去重（对齐并**强化** `dedup_side_markers`；dedupBars<=0 不去重）。
   *
   * 语义与 `mergeStateMarkers` 不同：这里按**根数**去重，处理"短时间重启重复落标"；
   * 面板只对买卖点做，本前端**对所有 kind 一律做**（含 top/bot），再叠加状态合并。
   */
  function dedupMarkers(items, dedupBars) {
    if (!items.length) return [];
    const out = [...items].sort((a, b) => a.t - b.t);
    if (!(dedupBars > 0)) return out;
    const kept = [];
    const last = {};
    for (const it of out) {
      const i = barIndexOf(it.t);
      const j = last[it.kind];
      if (j !== undefined && i - j >= 0 && i - j < dedupBars) continue;
      last[it.kind] = i;
      kept.push(it);
    }
    return kept;
  }

  /** 最终交给**信号图元**的买卖点标记（分门 → 吸附 → 根数去重；顺序与面板一致）。
   *
   * 两个门优先取**用户勾选**（`ly-sigbi` / `ly-sigseg`），复选框缺失时
   * 回落 `flags.visibility`（= 后端 config 默认：`CHART_SHOW_SIGNALS` 控笔级、
   * `CHART_SHOW_SEG_BP` 控段级）。
   * ⚠️ 背驰段（top/bot）**不再走这里** —— 按用户口径改为「整段白色区间带」，见 `visibleSpans()`。
   */
  function visibleSignals() {
    const merged = mergedSignals();
    if (!merged.length) return [];
    const vis = (ST && ST.flags && ST.flags.visibility) || {};
    const chk = (id, fallback) => {
      const el = document.getElementById(id);
      return el ? el.checked : fallback;
    };
    const allowBi = chk("ly-sigbi", vis.signalsBi !== false);
    const allowSeg = chk("ly-sigseg", vis.signalsSeg !== false);
    const dedupBars = Number((ST && ST.flags && ST.flags.markerDedupBars) || 0);
    const sides = [];
    for (const s of merged) {
      const kind = String(s.kind || "");
      if (kind === "top" || kind === "bot") continue;      // → visibleSpans()
      const isSeg = kind.startsWith("seg_");
      if (isSeg ? !allowSeg : !allowBi) continue;
      // 段级点：后端在 "end" 口径下已把 `t` 落在「段的结束时刻」（＝该段诞生那根＝首次报出那根），
      // 并给出 `t0`（价格出现处）。此时**绝不能**再 `snapMarkerTime` 回贴 ——
      // 那等于把落点又挪回价格出现处，P0 改动直接失效（2026-09-26 实测踩过）。
      // 笔级点（无 `t0`）保持原样：仍回贴，用于消「虚空标记」。
      const _keepT = isSeg && s.t_rep != null;
      sides.push({ ...s, t: _keepT ? s.t : snapMarkerTime(s.t, s.p) });
    }
    return dedupMarkers(sides, dedupBars).sort((a, b) => a.t - b.t);
  }

  /** 背驰段（top/bot）→ **整段白色区间带**（由 divBands 承载，与段背驰窗口同一图元）。
   *
   * `start/end` = 该段「首次触发 → 末次触发 + 一根K线」；若末次触发距最新K线 < mergeHours
   * 则视为**仍在进行**（`open=true`，end=null → 画到最右端）。
   */
  function visibleSpans() {
    if (!ST || !BARS.length) return [];
    const vis = (ST.flags && ST.flags.visibility) || {};
    // ---- 2026-09-29 用户口径：图上**不再显示笔级背驰** ----
    // 背驰段是「持续状态」→ 每根K线重复报出，图上会被整段深紫区间带铺满；
    // 且它与买卖点/段窗口共用图层门，无法「只关背驰、留买卖点」。
    // 现拆为**独立门**：后端 `flags.visibility.biDiv`（= config.CHART_SHOW_BI_DIV）下发，
    // 默认 false ⇒ 这里直接返回空（不产生任何笔背驰带）。
    // ⚠️ 函数体保留（分组/合并规则照旧），`.env` 置 `CHART_SHOW_BI_DIV=1` 即原样恢复。
    if (vis.biDiv !== true) return [];
    const el = document.getElementById("ly-sigbi");
    const allowBi = el ? el.checked : (vis.signalsBi !== false);
    if (!allowBi) return [];
    const mergeHours = Number((ST.flags && ST.flags.signalMergeHours) || 24);
    const groups = groupStateMarkers(
      mergedSignals().filter((s) => s.kind === "top" || s.kind === "bot"),
      mergeHours);
    if (!groups.length) return [];
    const step = BARS.length > 1 ? Math.max(1, BARS[1].t - BARS[0].t) : 3600;
    const lastBarT = BARS[BARS.length - 1].t;
    return groups.map((g) => {
      const open = (lastBarT - g.t1) < mergeHours * 3600;
      return {
        start: g.t0,
        end: open ? null : g.t1 + step,
        divType: g.kind === "top" ? "div_top" : "div_bot",
        open,
      };
    });
  }

  for (const id of Object.values(LAYER_INPUTS)) {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", applyLayers);
  }

  // ---- 走势类型角标（趋势 → 顶栏文字）
  const TREND_CN = { trend: "趋势", consolidation: "盘整", none: "—" };
  const MOVE_CN = { up: "上", down: "下" };
  function setTrend(trend) {
    if (!trend || !trendEl) return;
    const part = (label, d) => {
      if (!d || d.type === "none") return `${label} —`;
      const mv = d.move ? MOVE_CN[d.move] : "";
      return `${label} ${mv}${TREND_CN[d.type] || d.type}`;
    };
    trendEl.textContent = [part("本", trend.base), part("高", trend.high),
                           part("高3", trend.higher)].join(" · ");
  }

  // ---- 状态栏（基础文案 + 实时状态）
  let statusBase = "…";
  let wsState = "实时未连";
  function renderStatus() {
    statusEl.textContent = `${statusBase}${segNote()} · ${wsState}`;
  }

  async function getJSON(url) {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
    return res.json();
  }

  function setMacd(macd) {
    const hist = [];
    const dif = [];
    for (let i = 0; i < macd.t.length; i++) {
      const t = macd.t[i];
      const h = macd.hist[i];
      const d = macd.dif[i];
      if (h != null) hist.push({ time: t, value: h, color: h >= 0 ? PALETTE.up : PALETTE.down });
      if (d != null) dif.push({ time: t, value: d });
    }
    macdHist.setData(hist);
    macdDif.setData(dif);
  }

  /* `?dump=1` 渲染自证：把每层的「输入数 / 实际投影（会被画）数」写到隐藏 `<pre id="dump">`，
   * 供无头 `--dump-dom` 或 CDP 读取 —— 可验证"收到的 N 条确实投影出了 N 条"，也能验证
   * 「勾选某个图层开关后计数确实变了」这类交互契约。
   * ⚠️ 早期版本只在 `applyStructures` 里生成，于是**开关点击不会刷新自证**（`applyLayers`
   * 不经过它）→ 曾把"开关生效"误判成"没生效"。现在由 `applyLayers()` 在每次重绘后调用。 */
  function emitDump() {
    if (!ST) return;
    if (!new URLSearchParams(location.search).get("dump")) return;
    setTimeout(() => {
        const st = ST;                      // emitDump 可能由图层开关触发，故取当前快照
        const layers = {
          fx: [st.fx, fxMarkers], bi: [st.bi, biSegments], biTent: [TENT, biTentative],
          fbi: [(st.fakeBi || []), fakeBi],
          zs: [st.zs, zsBoxes], seg: [st.seg, segLines], segZs: [st.segZs, segZsBands],
          hlZs: [st.hlZs, hlZsBoxes], segDiv: [st.segDiv, segDivMarkers],
          windows: [st.windows.concat(visibleSpans()), divBands],
          signals: [visibleSignals(), signalMarkers],
          segLinks: [segMarkLinksFrom(visibleSignals()), segMarkLinks],
        };
        const out = {
          symbol: st.symbol, interval: st.interval, rev: st.rev,
          flags: st.flags || null, layers: {},
          // 信号三源计数：DB 历史（HIST）/ 段点回放（SEGPT，含档位）/ 引擎当下（st.signals）
          signalsSource: { hist: HIST.length, segpt: SEGPT.length,
                           segptStage: SEGPT_STAGE, live: (st.signals || []).length },
        };
        for (const [k, pair] of Object.entries(layers)) {
          const data = pair[0] || [];
          const prim = pair[1];
          const drawn = prim.drawnCount();
          const held = prim.inputCount();
          // 说明：框类图元（中枢/段中枢/高级别）按**可视窗**裁剪（视窗之外的框不画，
          // 属预期）；线/标记类不做视窗裁剪，故 drawn == held。
          out.layers[k] = { input: data.length, held, drawn, culled: held - drawn };
        }
        const vr = chart.timeScale().getVisibleRange();
        out.visibleRange = vr ? [Math.round(vr.from), Math.round(vr.to)] : null;
        let el = document.getElementById("dump");
        if (!el) {
          el = document.createElement("pre");
          el.id = "dump";
          el.style.display = "none";
          document.body.appendChild(el);
        }
        el.textContent = JSON.stringify(out);
        console.log("[dump]", out);
      }, 600);
  }

  function applyStructures(st) {
    ST = st;
    applyLayers();          // 内部会调用 emitDump()（?dump=1 时）
    setMacd(st.macd);
    setTrend(st.trend);
  }

  function describe(st) {
    const c = st.counts;
    return `${st.symbol} ${st.interval} · 分型${c.fx} 笔${c.bi} 中枢${c.zs} ` +
           `段${c.seg} 段中枢${c.segZs} 高级${c.hlZs} 段背驰${c.segDiv} 信号${c.signals} · rev=${st.rev}`;
  }

  async function load() {
    const symbol = (symbolEl.value || "BTCUSDT").trim().toUpperCase();
    const interval = intervalEl.value;
    // 请求序号守卫（2026-10-02 审计 F-2，与 SEGPT_SEQ 同构）：
    // 快速切标的 / 回车连击时，先发的慢请求可能后到。`await` 之后先核对序号，
    // 不匹配说明期间已有更新的请求 → 整体丢弃本次结果（**不碰任何图层状态**）。
    const seq = ++LOAD_SEQ;
    const key = `${symbol}|${interval}`;
    // 旧标的的信号立即清空（F-3）：`mergedSignals()` 会把 HIST 参与合并，若等新请求
    // 返回才覆盖，期间图上是「上一标的信号 + 当前标的K线」。此处按 key 判别，
    // 切了才清（同一标的的重复 load 不清，避免闪烁）。
    if (LOAD_KEY !== null && LOAD_KEY !== key) HIST = [];
    LOAD_KEY = key;
    statusBase = `加载 ${symbol} ${interval} …`;
    renderStatus();
    try {
      const q = `symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}`;
      // 四个请求**并发**：K线（快照，与结构同源）、结构、历史信号、段级买卖点。
      // ⚠️ 历史信号与段点必须都在 `applyStructures()` **之前**拿到：否则它们会在首次渲染之后
      // 才异步到达，那一帧不会重绘信号层（实测 dump：signals held>0 但 drawn=0）。
      const [kl, st, hs] = await Promise.all([
        getJSON(`/api/klines?${q}`),
        getJSON(`/api/structures?${q}`),
        getJSON(`/api/signals?${q}&limit=500`).catch(() => ({ signals: [] })),
        loadSegPoints(symbol, interval).catch(() => null),
      ]);
      if (seq !== LOAD_SEQ) return;          // 已有更新的 load() 在飞 → 丢弃本次
      // 双保险：序号之外再核对标的（防将来有人在 await 之间插入其它改动）。
      if (st.symbol !== symbol || st.interval !== interval) return;
      HIST = hs.signals || [];

      candle.setData(kl.bars.map((b) => ({
        time: b.t, open: b.o, high: b.h, low: b.l, close: b.c,
      })));
      BARS = kl.bars;                      // 供「虚空标记吸附 / 标记去重」使用（与面板同源）
      LASTBAR = kl.live || (kl.bars.length ? kl.bars[kl.bars.length - 1] : null);
      if (kl.live) {
        const L = kl.live;
        candle.update({ time: L.t, open: L.o, high: L.h, low: L.l, close: L.c });
      }

      // 按面板 config 口径设置图层默认值（structures.flags.visibility，与 chart.py 的 _show 同算法）。
      // 只在 load()（首载 / 切标的 / 手动加载）时应用 —— WS 的结构刷新不会覆盖用户的手动勾选。
      const vis = st.flags && st.flags.visibility;
      if (vis) {
        const setChk = (id, v) => {
          const el = document.getElementById(id);
          if (el) el.checked = !!v;
        };
        setChk("ly-fx", vis.fx);
        setChk("ly-bi", vis.bi);
        setChk("ly-fbi", vis.fakeBi);
        setChk("ly-zs", vis.zs);
        setChk("ly-seg", vis.seg);
        setChk("ly-szs", vis.segZs);
        setChk("ly-hl", vis.hlZs);
        setChk("ly-sdiv", vis.segDiv);
        setChk("ly-win", vis.segWin);
        // 信号层拆成两个门（对齐面板：笔级 ← CHART_SHOW_SIGNALS；段级 ← CHART_SHOW_SEG_BP）。
        // ⚠️ 笔级信号**前端默认开**（用户 2026-09-25 诉求：买卖点要看得见；
        //    面板 config 里 CHART_SHOW_SIGNALS 默认关，此处有意不跟随，用户可随时取消勾选）。
        setChk("ly-sigbi", true);
        setChk("ly-sigseg", vis.signalsSeg);
      }
      applyStructures(st);
      chart.timeScale().fitContent();

      statusBase = `${describe(st)}（${kl.market} ${kl.bars.length} 根）`;
      renderStatus();
      connectWS(symbol, interval);
    } catch (err) {
      statusBase = "失败：" + err.message;
      wsState = "";
      renderStatus();
      console.error(err);
    }
  }

  // ---------------------------------------------------------------- 实时（P3）
  let ws = null;
  let wsTimer = null;
  let wsKey = null;

  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${location.host}/ws`;
  }

  function connectWS(symbol, interval) {
    const key = `${symbol}|${interval}`;
    if (ws && ws.readyState === WebSocket.OPEN && wsKey === key) return;
    if (ws) { try { ws.close(); } catch (e) { /* ignore */ } ws = null; }
    wsKey = key;
    wsState = "实时连接中…";
    renderStatus();
    ws = new WebSocket(wsUrl());
    ws.onopen = () => {
      wsState = "实时已连";
      renderStatus();
      ws.send(JSON.stringify({ action: "subscribe", symbol, interval }));
    };
    ws.onmessage = (ev) => {
      let m;
      try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === "kline") {
        const b = m.bar; // 收盘K线：更新末根，并作为「暂定笔」的新锚点
        candle.update({ time: b.t, open: b.o, high: b.h, low: b.l, close: b.c });
        LASTBAR = b;
        applyTentative();
      } else if (m.type === "structure") {
        if (ST && m.rev === ST.rev) return; // 结构未变 → 不拉取
        refreshStructures(m.symbol, m.interval);
      } else if (m.type === "status") {
        if (m.feed === "disconnected" || m.feed === "error") {
          wsState = "实时重连中…";
          renderStatus();
        }
      }
    };
    ws.onclose = () => { ws = null; scheduleReconnect(); };
    ws.onerror = () => { /* onclose 会跟着触发 */ };
  }

  function scheduleReconnect() {
    if (wsTimer) return;
    wsState = "实时重连中…";
    renderStatus();
    wsTimer = setTimeout(() => {
      wsTimer = null;
      const symbol = (symbolEl.value || "BTCUSDT").trim().toUpperCase();
      connectWS(symbol, intervalEl.value);
    }, 3000);
  }

  async function refreshStructures(symbol, interval) {
    try {
      const q = `symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}`;
      const st = await getJSON(`/api/structures?${q}`);
      applyStructures(st);
      statusBase = describe(st);
      renderStatus();
      // 新收盘K线 → 段点指纹变化 → 后端会重算尾部并重跑全量；这里重新拉一次并恢复轮询。
      loadSegPoints(symbol, interval);
    } catch (err) {
      console.error("结构刷新失败：", err);
    }
  }

  document.getElementById("load").addEventListener("click", load);
  intervalEl.addEventListener("change", load);
  symbolEl.addEventListener("keydown", (e) => { if (e.key === "Enter") load(); });

  // ---------------------------------------------------------------- 交互（P6）
  // ① Y 轴：双击切换「自适应 / 锁定」（对齐面板「双击 = Y 轴自适应」的手感）
  let yLocked = false;
  const yaxisEl = document.getElementById("yaxis");
  function renderYAxis() {
    if (yaxisEl) yaxisEl.textContent = yLocked ? "Y轴:锁定" : "Y轴:自适应";
  }
  chartEl.addEventListener("dblclick", () => {
    yLocked = !yLocked;
    candle.priceScale().applyOptions({ autoScale: !yLocked });
    renderYAxis();
  });
  renderYAxis();

  // ② 导出 PNG：图元与 K 线画在同一 canvas 上，takeScreenshot 会一并截取
  document.getElementById("export").addEventListener("click", () => {
    try {
      const canvas = chart.takeScreenshot();
      const a = document.createElement("a");
      a.download = `${(symbolEl.value || "chart").trim().toUpperCase()}_${intervalEl.value}.png`;
      a.href = canvas.toDataURL("image/png");
      a.click();
    } catch (err) {
      console.error("导出失败：", err);
      statusBase = "导出失败：" + err.message;
      renderStatus();
    }
  });

  // ③ 深/浅色主题：同时切图表底色 + 所有图元色板（图元持有 PALETTE 引用，下一帧即生效）
  let dark = false;
  const themeBtn = document.getElementById("theme");
  function applyTheme() {
    const stl = dark ? CHART_STYLE.dark : CHART_STYLE.light;
    document.documentElement.classList.toggle("dark", dark);
    setDark(dark);
    chart.applyOptions({
      layout: {
        background: { type: ColorType.Solid, color: stl.background },
        textColor: stl.text,
      },
      grid: { vertLines: { color: stl.grid }, horzLines: { color: stl.grid } },
      rightPriceScale: { borderColor: stl.border },
      timeScale: { borderColor: stl.border },
    });
    // K 线与 MACD 柱的颜色是「创建时/入数据时」固化的，需重apply
    candle.applyOptions({
      upColor: PALETTE.up, downColor: PALETTE.down,
      borderUpColor: PALETTE.up, borderDownColor: PALETTE.down,
      wickUpColor: PALETTE.up, wickDownColor: PALETTE.down,
    });
    if (ST) setMacd(ST.macd);
    if (themeBtn) themeBtn.textContent = dark ? "浅色" : "深色";
  }
  if (themeBtn) themeBtn.addEventListener("click", () => { dark = !dark; applyTheme(); });

  // URL 深链：?symbol=ETHUSDT&interval=1h（便于分享/书签，也便于自动化验收）；?theme=dark 直出深色
  const qs = new URLSearchParams(location.search);
  if (qs.get("symbol")) symbolEl.value = qs.get("symbol").toUpperCase();
  if (qs.get("interval")) intervalEl.value = qs.get("interval");
  if (qs.get("theme") === "dark") { dark = true; applyTheme(); }

  load();
}
