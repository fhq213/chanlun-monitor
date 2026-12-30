/* 背驰**区间带**（整幅高的半透明矩形）。承载两类"持续状态"：
 *
 *  1. 段背驰**窗口**（`seg_win_top` / `seg_win_bot`）—— 口径对齐 chart.py::_add_seg_window_band：
 *     顶窗口取「涨」色、底窗口取「跌」色；进行中 alpha 0.13 / 已封闭 0.07。
 *  2. 笔级**背驰段**（`div_top` / `div_bot`）—— 用户口径（2026-09-25）：
 *     **不用点位三角**，而把整段（首次触发 → 末次触发 + 一根K线）用整幅区间带标出；
 *     颜色统一为 **深紫 `#4A2E7A`**（浅底与深底都可辨，故不随主题变化）。
 *     ⚠️ **2026-09-29 起默认不再产生**：`main.js::visibleSpans()` 由
 *        `flags.visibility.biDiv`（= `config.CHART_SHOW_BI_DIV`）门控，默认 false 返回空。
 *        本分支保留以便 `CHART_SHOW_BI_DIV=1` 原样恢复。
 *
 * 数据项：[{start, end|None, divType, open}]
 * 画在**最底层**（zOrder=bottom），不遮价格、不压标记。
 */
import { createPrimitive, visible, clampX } from "./base.js";

const SPAN_KINDS = new Set(["div_top", "div_bot"]);
const SPAN_PURPLE = "#4A2E7A";   // 背驰段区间带颜色（两套主题统用）

export function createDivBands(palette) {
  return createPrimitive({
    zOrder: "bottom",
    project(w, ctx) {
      if (!w || w.start == null) return null;
      const endT = (w.end == null) ? null : w.end;
      if (!visible(ctx, w.start, endT == null ? Number.MAX_SAFE_INTEGER : endT)) return null;
      const x0 = clampX(ctx.x(w.start), ctx);
      if (x0 == null) return null;
      const x1 = (endT == null) ? ctx.width + 8 : clampX(ctx.x(endT), ctx);
      if (x1 == null) return null;
      const span = SPAN_KINDS.has(w.divType);
      return {
        x0, x1,
        top: w.divType === "seg_win_top" || w.divType === "div_top",
        open: !!w.open,
        span,
      };
    },
    draw(c2d, items, pr) {
      const { hr } = pr;
      for (const b of items) {
        const x = b.x0 * hr;
        const w = Math.max(1, (b.x1 - b.x0) * hr);

        if (b.span) {
          // ---- 笔级背驰段：整段深紫（填充 + 描边）----
          c2d.globalAlpha = b.open ? 0.22 : 0.13;
          c2d.fillStyle = SPAN_PURPLE;
          c2d.fillRect(x, 0, w, pr.h);
          c2d.globalAlpha = b.open ? 0.85 : 0.55;
          c2d.strokeStyle = SPAN_PURPLE;
          c2d.lineWidth = Math.max(1, 1.2 * hr);
          c2d.strokeRect(x, 0, w, pr.h);
          c2d.globalAlpha = 1;
          continue;
        }

        // ---- 段背驰窗口：涨/跌色（面板口径）----
        c2d.globalAlpha = b.open ? palette.bandOpenAlpha : palette.bandClosedAlpha;
        c2d.fillStyle = b.top ? palette.up : palette.down;
        c2d.fillRect(x, 0, w, pr.h);
      }
      c2d.globalAlpha = 1;
    },
  });
}
