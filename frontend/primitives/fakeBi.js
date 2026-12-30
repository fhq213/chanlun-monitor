/* 「次级别笔」图层（`BI.fake_bis`）—— czsc 自己算的、被主笔吞掉的那些摆动。
 *
 * 为什么要有这一层（用户 2026-09-25 报障）：
 *   本系统成笔要求「顶底分型**不共用K线**」+ 无包含K线数 ≥ `min_bi_len`(6)。
 *   密集震荡区里相邻分型大多只隔 1~5 根 → **谁都成不了笔** → 整片震荡被**一笔吞掉**
 *   （实测 BTCUSDT 15m：笔#415 跨 104 根、内含 32 个分型，只有 3 对间隔 ≥6）。
 *   czsc 把这些被吞掉的摆动算成了 `BI.fake_bis`（笔的内部分型连接 ≈ 次级别笔），
 *   本图层只是把它**画出来**（全量 416 笔 → 1688 个次级别笔）。
 *
 * 样式刻意比「笔」**更细**（1.3 vs 2.2）、同色系、不画端点圆与序号 ——
 * 这样和「笔」同开时一眼能分层级，单独开时就是用户想要的那种细笔。
 * 数据项：[{i, dir, a:{t,p}, b:{t,p}}]
 */
import { createPrimitive } from "./base.js";

export function createFakeBi(palette) {
  return createPrimitive({
    zOrder: "normal",
    project(f, ctx) {
      if (!f || !f.a || !f.b) return null;
      const x0 = ctx.x(f.a.t);
      const y0 = ctx.y(f.a.p);
      const x1 = ctx.x(f.b.t);
      const y1 = ctx.y(f.b.p);
      if (x0 == null || y0 == null || x1 == null || y1 == null) return null;
      return { x0, y0, x1, y1, up: f.dir === "up" };
    },
    draw(c2d, items, pr) {
      c2d.lineWidth = Math.max(1, 1.3 * pr.hr);
      for (const it of items) {
        c2d.strokeStyle = it.up ? palette.up : palette.down;
        c2d.beginPath();
        c2d.moveTo(it.x0 * pr.hr, it.y0 * pr.vr);
        c2d.lineTo(it.x1 * pr.hr, it.y1 * pr.vr);
        c2d.stroke();
      }
    },
  });
}
