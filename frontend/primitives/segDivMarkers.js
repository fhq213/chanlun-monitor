/* 段背驰标记（三角箭头，趋势/盘整分色，含 暂定/共振/片区确认 后缀）。
 * 口径逐字对齐 chart.py::_add_segment_layer 的「段背驰标记」段（第 1231-1293 行）：
 *   · 位置 = 离开段端点（顶背驰用段 high、底背驰用段 low）；顶=triangle-down，底=triangle-up
 *   · 颜色：趋势背驰 = 紫 #9B59B6 / 盘整背驰 = 橙 #E67E22
 *   · 尺寸：共振 19 / 普通 16 / **暂定 11**（暂定另加 opacity 0.55）
 *   · 描边：共振 #C0392B(w3) > 白(w1.5)
 *   · 文案后缀：★共振 / (预判)；位置 顶→上方、底→下方
 * 数据项（0~1 条）：[{t, p, type, level, provisional, resonance}]
 */
import { createPrimitive } from "./base.js";

export function createSegDivMarkers(palette) {
  return createPrimitive({
    zOrder: "top",
    project(d, ctx) {
      if (!d || d.t == null || d.p == null) return null;
      const x = ctx.x(d.t);
      const y = ctx.y(d.p);
      if (x == null || y == null) return null;
      return {
        x, y,
        top: d.type === "top",
        trend: d.level === "trend",
        provisional: !!d.provisional,
        resonance: !!d.resonance,
      };
    },
    draw(c2d, items, pr) {
      const k = Math.min(pr.hr, pr.vr);
      for (const it of items) {
        const color = it.trend ? palette.segDivTrend : palette.segDivCons;
        const size = it.resonance ? 19 : (it.provisional ? 11 : 16);
        const edge = it.resonance ? palette.segDivEdgeReson : palette.white;
        const base = it.trend
          ? (it.top ? "段趋势顶背驰" : "段趋势底背驰")
          : (it.top ? "段盘整顶背驰" : "段盘整底背驰");
        let label = base;
        if (it.resonance) label += "★共振";
        if (it.provisional) label += "(预判)";

        const x = it.x * pr.hr;
        const y = it.y * pr.vr;
        const s = (size / 2) * k;

        c2d.globalAlpha = it.provisional ? 0.55 : 1.0;
        c2d.fillStyle = color;
        c2d.strokeStyle = edge;
        c2d.lineWidth = Math.max(1, (it.resonance ? 3 : 1.5) * pr.hr);
        c2d.beginPath();
        if (it.top) {           // 顶：尖朝下，压在高点上方
          c2d.moveTo(x, y + s * 0.9);
          c2d.lineTo(x - s, y - s);
          c2d.lineTo(x + s, y - s);
        } else {                // 底：尖朝上
          c2d.moveTo(x, y - s * 0.9);
          c2d.lineTo(x - s, y + s);
          c2d.lineTo(x + s, y + s);
        }
        c2d.closePath();
        c2d.fill();
        c2d.stroke();
        c2d.globalAlpha = 1.0;

        c2d.fillStyle = color;
        c2d.font = `${Math.round(10 * pr.vr)}px system-ui, "Microsoft YaHei", sans-serif`;
        c2d.textAlign = "center";
        c2d.textBaseline = it.top ? "bottom" : "top";
        const dy = s * 1.15;
        c2d.fillText(label, x, it.top ? y - dy : y + dy);
      }
      c2d.textAlign = "start";
      c2d.textBaseline = "alphabetic";
    },
  });
}
