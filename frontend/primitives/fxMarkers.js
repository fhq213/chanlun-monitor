/* 分型图层：**仅画构成笔端点的分型**（与 chart.py::_add_fx_markers 同口径）。
 * 数据项：[{t, p, type:'top'|'bot'}]
 * 画法：实心圆（半径 3 ≈ 面板 size 6），填充 = 涨色(顶)/跌色(底)，描边 = FX_TOP/FX_BOT_EDGE。
 */
import { createPrimitive } from "./base.js";

export function createFxMarkers(palette) {
  return createPrimitive({
    zOrder: "normal",   // 用 normal + 挂载顺序保证层级（"top" 未在本版本验证）
    project(f, ctx) {
      if (!f || f.t == null || f.p == null) return null;
      const x = ctx.x(f.t);
      const y = ctx.y(f.p);
      if (x == null || y == null) return null;
      return { x, y, top: f.type === "top" };
    },
    draw(c2d, items, pr) {
      const r = 3 * Math.min(pr.hr, pr.vr);
      c2d.lineWidth = Math.max(1, 1 * pr.hr);
      for (const it of items) {
        const x = it.x * pr.hr;
        const y = it.y * pr.vr;
        c2d.fillStyle = it.top ? palette.up : palette.down;
        c2d.strokeStyle = it.top ? palette.fxTop : palette.fxBot;
        c2d.beginPath();
        c2d.arc(x, y, r, 0, Math.PI * 2);
        c2d.fill();
        c2d.stroke();
      }
    },
  });
}
