/* 笔图层：逐笔折线（上笔红 / 下笔绿，宽 2.2）+ 端点空心圆 + 序号徽章（受开关门控）。
 * 数据项：[{i, dir, a:{t,p}, b:{t,p}}]
 * 口径对齐 chart.py::_add_bi_layer：
 *   · 折线：宽 2.2，红(上)/绿(下)
 *   · **笔端点**：每条笔的**终点**一个空心圆（circle-open size 4，颜色同向）
 *   · **笔序号**：仅当 `CHART_SHOW_BI_NUM`（`flags.biNum`）开启时，在中点画**徽章**
 *     （实心圆 size 18 + 白字）—— 关闭时**不画任何序号**（此前误为常显纯文本，已修）
 */
import { createPrimitive } from "./base.js";

export function createBiSegments(palette, isNumOn = () => false) {
  return createPrimitive({
    zOrder: "normal",
    project(bi, ctx) {
      if (!bi || !bi.a || !bi.b) return null;
      const x0 = ctx.x(bi.a.t);
      const y0 = ctx.y(bi.a.p);
      const x1 = ctx.x(bi.b.t);
      const y1 = ctx.y(bi.b.p);
      if (x0 == null || y0 == null || x1 == null || y1 == null) return null;
      return { x0, y0, x1, y1, up: bi.dir === "up", label: String(bi.i) };
    },
    draw(c2d, items, pr) {
      const k = Math.min(pr.hr, pr.vr);

      // ① 折线
      c2d.lineWidth = Math.max(1, 2.2 * pr.hr);
      for (const it of items) {
        c2d.strokeStyle = it.up ? palette.up : palette.down;
        c2d.beginPath();
        c2d.moveTo(it.x0 * pr.hr, it.y0 * pr.vr);
        c2d.lineTo(it.x1 * pr.hr, it.y1 * pr.vr);
        c2d.stroke();
      }

      // ② 笔端点（终点）空心圆 size 4
      c2d.lineWidth = Math.max(1, 1.2 * pr.hr);
      for (const it of items) {
        c2d.strokeStyle = it.up ? palette.up : palette.down;
        c2d.beginPath();
        c2d.arc(it.x1 * pr.hr, it.y1 * pr.vr, 2 * k, 0, Math.PI * 2);
        c2d.stroke();
      }

      // ③ 序号徽章（仅开关开启时）
      if (isNumOn()) {
        c2d.font = `${Math.round(12 * k)}px system-ui, "Microsoft YaHei", sans-serif`;
        c2d.textAlign = "center";
        c2d.textBaseline = "middle";
        for (const it of items) {
          const mx = ((it.x0 + it.x1) / 2) * pr.hr;
          const my = ((it.y0 + it.y1) / 2) * pr.vr;
          c2d.beginPath();
          c2d.arc(mx, my, 9 * k, 0, Math.PI * 2);
          c2d.fillStyle = palette.biNumBadge;
          c2d.fill();
          c2d.strokeStyle = palette.white;
          c2d.lineWidth = Math.max(1, 1.5 * pr.hr);
          c2d.stroke();
          c2d.fillStyle = palette.white;
          c2d.fillText(it.label, mx, my);
        }
        c2d.textAlign = "start";
        c2d.textBaseline = "alphabetic";
      }
    },
  });
}
