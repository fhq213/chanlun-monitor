/* 配色常量：由 theme.py 导出，保证前端与 Plotly 面板同色。
 * · 浅色（默认）：涨=柔砖红 / 跌=柔松绿；笔中枢=沙金|钢蓝；段=深红|深绿；段中枢=紫|青；
 *   高等级中枢=金(#B8860B 第2层)|暗金(#8A6A24 第3层)。
 * · 深色：结构色板换成 theme.py 的 dark 变体（亮红/亮绿、提亮的金|蓝、紫|青）。
 *
 * ⚠️ 图元在创建时即持有 `PALETTE` 这个**对象引用**，绘制时按属性名取色 ——
 * 因此 `setDark()` **就地改写**这些属性即可让所有图层在下一帧换色，无需重建图元。
 */
export const PALETTE = {
  up: "#B25549",
  down: "#3D7A60",

  // 笔中枢
  zsUpLine: "#9C7434",
  zsDownLine: "#4A7098",
  zsUpFill: "rgba(156,116,52,0.08)",
  zsDownFill: "rgba(74,112,152,0.08)",

  // 线段（更深更粗，压在笔之上）
  segUp: "#A03A44",
  segDown: "#1F7A54",

  // 段中枢（紫/青，与笔中枢零冲突）
  segZsUpLine: "#6B4FA0",
  segZsDownLine: "#0F766E",
  segZsUpFill: "rgba(107,79,160,0.08)",
  segZsDownFill: "rgba(15,118,110,0.08)",

  // 高等级中枢（第 2 层点线+填充 / 第 3 层虚线无填充）—— 面板为硬编码色，日/夜同值
  hlLine2: "#B8860B",
  hlFill2: "rgba(184,134,11,0.06)",
  hlLine3: "#8A6A24",

  // 分型描边（面板无暗色变体，日/夜同值）
  fxTop: "#7A3A32",
  fxBot: "#27503F",

  // MACD 副图
  macdDif: "#4A7098",

  // 段背驰三角：趋势=紫 / 盘整=橙（chart.py 硬编码值）
  segDivTrend: "#9B59B6",
  segDivCons: "#E67E22",
  segDivEdgeReson: "#C0392B",
  segDivEdgeZoneOk: "#B8860B",
  segDivEdgeZoneOl: "#16A085",
  white: "#FFFFFF",
  expandMark: "#D4A017",
  biNumBadge: "#5C6B96",

  // 已作废标记（中性灰，避开买卖语义色）
  broken: "#888780",

  // 笔段共振（2026-09-29）：段级标记底色 —— 取「片区坐实」同款金
  // （`segDivEdgeZoneOk` / `segMarkDot` 也是它），表达"两级同向」这类强确认，
  // 与普通段点的买卖色拉开距离（避免被误读成另一种买卖信号）。
  resonance: "#B8860B",

  // 段点「实线连接」（标记 → 价格真正出现的那根 K 线）——
  // 用中性棕灰，避开涨跌语义色与中枢色，否则会被误读成"支撑/阻力位"
  segMarkLink: "#8A6A24",
  segMarkDot: "#B8860B",


  // 背驰窗口 / 片区背离：透明度按「进行中 / 已封闭」
  bandOpenAlpha: 0.13,
  bandClosedAlpha: 0.07,
};

/* ---------- 深/浅两套覆盖（只列有差异的键） ---------- */
const OVERRIDE_LIGHT = {
  up: "#B25549",
  down: "#3D7A60",
  zsUpLine: "#9C7434",
  zsDownLine: "#4A7098",
  zsUpFill: "rgba(156,116,52,0.08)",
  zsDownFill: "rgba(74,112,152,0.08)",
  segUp: "#A03A44",
  segDown: "#1F7A54",
  segZsUpLine: "#6B4FA0",
  segZsDownLine: "#0F766E",
  segZsUpFill: "rgba(107,79,160,0.08)",
  segZsDownFill: "rgba(15,118,110,0.08)",
  macdDif: "#4A7098",
  biNumBadge: "#5C6B96",
};

const OVERRIDE_DARK = {
  up: "#F6465D",                       // theme.UP_DARK
  down: "#0ECB81",                     // theme.DOWN_DARK
  zsUpLine: "#D9B36A",                 // theme.zs_palette(dark)
  zsDownLine: "#8FB3D9",
  zsUpFill: "rgba(217,179,106,0.10)",
  zsDownFill: "rgba(143,179,217,0.10)",
  segUp: "#E88A93",                    // theme.seg_palette(dark)
  segDown: "#57C08E",
  segZsUpLine: "#B9A7E8",              // theme.seg_zs_palette(dark)
  segZsDownLine: "#5EC8B8",
  segZsUpFill: "rgba(185,167,232,0.10)",
  segZsDownFill: "rgba(94,200,184,0.10)",
  macdDif: "#8FB3D9",
  biNumBadge: "#4A5B8C",               // theme.BI_NUM_BADGE_DARK
};

/* 信号色（theme.SIGNAL_COLOR / SIGNAL_COLOR_DARK） */
const SIGNAL_COLOR_LIGHT = {
  buy1: "#8E6F2C", buy2: "#48797B", buy3: "#7566A0",
  sell1: "#A05E4F", sell2: "#96587E", sell3: "#5C6B96",
  seg_buy1: "#41598F", seg_buy2: "#3E6B94", seg_buy3: "#4A5A9B",
  seg_sell1: "#8E4160", seg_sell2: "#7C4A8A", seg_sell3: "#5E4A8F",
};
const SIGNAL_COLOR_DARK = {
  buy1: "#E0AC4B", buy2: "#62B8B6", buy3: "#A08BD8",
  sell1: "#DB8A76", sell2: "#D48AAD", sell3: "#93A7D4",
  seg_buy1: "#7D9AD6", seg_buy2: "#73A9D4", seg_buy3: "#8C9CD8",
  seg_sell1: "#D87AA2", seg_sell2: "#C58CD8", seg_sell3: "#A18DD8",
};

export const SIGNAL = {
  label: {
    buy1: "一买", buy2: "二买", buy3: "三买",
    sell1: "一卖", sell2: "二卖", sell3: "三卖",
    seg_buy1: "段一买", seg_buy2: "段二买", seg_buy3: "段三买",
    seg_sell1: "段一卖", seg_sell2: "段二卖", seg_sell3: "段三卖",
  },
  color: { ...SIGNAL_COLOR_LIGHT },
  shape: {
    buy1: "circle", buy2: "diamond", buy3: "star",
    sell1: "circle", sell2: "diamond", sell3: "star",
    seg_buy1: "circle", seg_buy2: "diamond", seg_buy3: "star",
    seg_sell1: "circle", seg_sell2: "diamond", seg_sell3: "star",
  },
};

/** 图表底层样式（背景/网格/文字/边框）—— 日/夜两套。 */
export const CHART_STYLE = {
  light: {
    background: "#FFFFFF", text: "#5F5E5A",
    grid: "#F0F1F3", border: "#E6E8EB",
  },
  dark: {
    background: "#111111", text: "#E3E6EA",     // theme.TEXT_ON_DARK
    grid: "#2A2A2A", border: "#2A2A2A",
  },
};

/** 就地切换主题（图元持有 PALETTE / SIGNAL.color 的引用，下一帧即生效）。 */
export function setDark(on) {
  Object.assign(PALETTE, on ? OVERRIDE_DARK : OVERRIDE_LIGHT);
  Object.assign(SIGNAL.color, on ? SIGNAL_COLOR_DARK : SIGNAL_COLOR_LIGHT);
}

/** 信号是否画在价格上方（卖点）/ 下方（买点）。 */
export function signalAbove(kind) {
  return String(kind).includes("sell");
}
