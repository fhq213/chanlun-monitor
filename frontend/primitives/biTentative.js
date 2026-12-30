/* 「暂定笔·进行中」虚线延伸（对齐 chart.py::_add_bi_layer 末段口径）。
 *
 * 背景：czsc 的 `bi_list` **只含已确认的笔** —— 最后一个已确认分型之后的行情
 * 还没有笔，图上会显得"笔断掉了"。面板为此画一条点状虚线：
 *   从**最后一笔的终点** → 最新一根K线在该方向上的极值（最后笔向上→取 low，否则取 high），
 *   颜色取**反向**（因为它代表"下一笔"），`mode="lines+markers"` → **两端**都是空心圆（size 5）。
 * 开关：`SEG_TENTATIVE_ENABLED`（由 /api/structures 的 `flags.tentative` 下发）。
 *
 * 数据项（0 或 1 条）：[{dir:"up"|"down", a:{t,p}(最后一笔终点), b:{t,p}(live 极值)}]
 */
import { createPrimitive } from "./base.js";

export function createBiTentative(palette) {
  return createPrimitive({
    zOrder: "normal",
    project(s, ctx) {
      if (!s || !s.a || !s.b) return null;
      const x0 = ctx.x(s.a.t);
      const y0 = ctx.y(s.a.p);
      const x1 = ctx.x(s.b.t);
      const y1 = ctx.y(s.b.p);
      if (x0 == null || y0 == null || x1 == null || y1 == null) return null;
      return { x0, y0, x1, y1, up: s.dir === "up" };
    },
    draw(c2d, items, pr) {
      const k = Math.min(pr.hr, pr.vr);
      for (const it of items) {
        c2d.strokeStyle = it.up ? palette.up : palette.down;
        c2d.lineWidth = Math.max(1, 1.8 * pr.hr);
        // dash="dot"
        c2d.setLineDash([Math.max(1, 2 * pr.hr), Math.max(2, 3 * pr.hr)]);
        c2d.beginPath();
        c2d.moveTo(it.x0 * pr.hr, it.y0 * pr.vr);
        c2d.lineTo(it.x1 * pr.hr, it.y1 * pr.vr);
        c2d.stroke();
        c2d.setLineDash([]);
        // marker circle-open size 5 → **两端**（mode=lines+markers）
        c2d.lineWidth = Math.max(1, 1.2 * pr.hr);
        for (const [px, py] of [[it.x0, it.y0], [it.x1, it.y1]]) {
          c2d.beginPath();
          c2d.arc(px * pr.hr, py * pr.vr, 2.5 * k, 0, Math.PI * 2);
          c2d.stroke();
        }
      }
    },
  });
}
