/* 买卖点标记 —— 改用 **lightweight-charts 原生 markers**（`createSeriesMarkers`）。
 *
 * 为什么不再用自研图元画买卖点：
 *   · 原生 marker **绑定在 K 线（time）上**，坐标由库自己算 →
 *     结构上不可能出现"价格不属于该时刻"的**虚空标记**（自研图元是按 (time, price) 自由绘制，需要自己吸附）；
 *   · 由库统一渲染/命中测试，缩放拖动更稳、代码更少；
 *   · 买点 `belowBar` / 卖点 `aboveBar` 自动分侧，不必自己算偏移。
 *
 * 背驰段（top/bot）已改为**整段区间带**（见 divBands），不走这里。
 * `broken`（已作废）用中性灰 + 文案后缀；`provisional`（暂定）用更小 size + 后缀。
 *
 * 对外接口与自研图元保持一致（`setData / inputCount / drawnCount`），便于 main.js 无感替换。
 */
import { SIGNAL } from "./palette.js";

export function createSignalMarkersApi(series, palette) {
  const LWC = window.LightweightCharts;
  const api = LWC.createSeriesMarkers(series, []);
  let held = 0;

  return {
    setData(list) {
      const items = Array.isArray(list) ? list : [];
      held = items.length;
      const markers = items
        .filter((s) => s && s.t != null && s.kind)
        .sort((a, b) => a.t - b.t)
        .map((s) => {
          const kind = String(s.kind);
          const sell = kind.includes("sell");
          const base = SIGNAL.label[kind] || kind;
          const body = s.broken ? `${base}(作废)`
            : (s.provisional ? `${base}(预判)` : base);
          // 笔段共振（2026-09-29）：段级标记的角标 ——
          //   ★ = 同向共振（本级别「段」与次级别「笔」方向一致）
          //   ⚠ = 方向冲突（两级信号方向相反，仅警示、不抑制）
          // 只可能出现在段级点（笔级没有"对侧"可比），故仅对 `seg_` 生效；
          // 缺省（绝大多数点）不加任何前缀 —— 与后端"窗口外不出现该字段"一致。
          const rel = s.biSeg && s.biSeg.rel;
          const tag = kind.startsWith("seg_")
            ? (rel === "sync" ? "★" : (rel === "conflict" ? "⚠" : ""))
            : "";
          const text = tag ? `${tag}${body}` : body;
          return {
            time: s.t,
            position: sell ? "aboveBar" : "belowBar",
            shape: sell ? "arrowDown" : "arrowUp",
            color: rel === "sync"
              ? palette.resonance            // 共振用专属色，和普通段点拉开
              : (s.broken ? palette.broken : (SIGNAL.color[kind] || "#6E6E6E")),
            size: s.provisional ? 0.8 : (kind.startsWith("seg_") ? 1.2 : 1),
            text,
          };
        });
      api.setMarkers(markers);
    },
    inputCount() { return held; },
    // 原生 marker 由库渲染，无法逐帧统计"投影数"；沿用 held 表达"已交给库渲染"
    drawnCount() { return held; },
    detach() { api.detach(); },
  };
}
