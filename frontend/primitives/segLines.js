/* 线段图层：固化段=实线(宽 3.5)；**末端虚线段（预判）**=点线(宽 3.0) + 端点空心圆。
 * 数据项：[{i, dir, a:{t,p}, b:{t,p}, kind, confirmed, tailExt:{t,p}|null}]
 * 口径逐字对齐 chart.py::_add_segment_layer（第 983-1054 行）：
 *   · 固化段：width 3.5、实线
 *   · 末段 provisional：width 3.0、dash="dot"；`mode="lines+markers"` → **起点/终点**
 *     各一个空心圆（size 7）；若尾部极值越过结构端点（延展中），再画到该极值并**多一个圆**
 */
import { createPrimitive } from "./base.js";

export function createSegLines(palette) {
  return createPrimitive({
    zOrder: "normal",
    project(s, ctx) {
      if (!s || !s.a || !s.b) return null;
      const x0 = ctx.x(s.a.t);
      const y0 = ctx.y(s.a.p);
      const x1 = ctx.x(s.b.t);
      const y1 = ctx.y(s.b.p);
      if (x0 == null || y0 == null || x1 == null || y1 == null) return null;
      let ext = null;
      const t = s.tailExt;
      if (t && t.t > s.b.t) {
        const ex = ctx.x(t.t);
        const ey = ctx.y(t.p);
        // 仅当延展真的越过结构端点时才画（与 chart.py 的 _extended 判据一致）
        if (ex != null && ey != null &&
            (s.dir === "up" ? t.p > s.b.p : t.p < s.b.p)) {
          ext = { x: ex, y: ey };
        }
      }
      return {
        x0, y0, x1, y1,
        up: s.dir === "up",
        provisional: s.kind === "provisional" || s.confirmed === false,
        ext,
      };
    },
    draw(c2d, items, pr) {
      const k = Math.min(pr.hr, pr.vr);
      for (const it of items) {
        c2d.strokeStyle = it.up ? palette.segUp : palette.segDown;
        c2d.lineWidth = Math.max(1, (it.provisional ? 3.0 : 3.5) * pr.hr);
        // dash="dot" 观感：短点 + 短间隔
        c2d.setLineDash(it.provisional
          ? [Math.max(1, 1.6 * pr.hr), Math.max(2, 3.2 * pr.hr)] : []);
        c2d.beginPath();
        c2d.moveTo(it.x0 * pr.hr, it.y0 * pr.vr);
        c2d.lineTo(it.x1 * pr.hr, it.y1 * pr.vr);
        if (it.ext) c2d.lineTo(it.ext.x * pr.hr, it.ext.y * pr.vr);
        c2d.stroke();
        c2d.setLineDash([]);

        // 预判段：起点/终点（+延展 tip）各一个空心圆（marker circle-open size 7）
        if (it.provisional) {
          c2d.lineWidth = Math.max(1, 1.4 * pr.hr);
          const pts = [[it.x0, it.y0], [it.x1, it.y1]];
          if (it.ext) pts.push([it.ext.x, it.ext.y]);
          for (const [px, py] of pts) {
            c2d.beginPath();
            c2d.arc(px * pr.hr, py * pr.vr, 3.5 * k, 0, Math.PI * 2);
            c2d.stroke();
          }
        }
      }
      c2d.setLineDash([]);
    },
  });
}
