/* 中枢矩形图元（笔中枢）。
 * 数据项：[{i, dir:'up'|'down', zg, zd, t0, t1, n}]
 * 口径对齐 chart.py：亮边框 + 半透明填充（不遮价格）+ 左上角 `ZS{i}·n={笔数}`。
 */
import { createPrimitive, visible, clampX } from "./base.js";

export function createZsBoxes(palette) {
  return createPrimitive({
    zOrder: "normal",
    project(z, ctx) {
      if (!z || z.t0 == null || z.t1 == null) return null;
      if (!visible(ctx, z.t0, z.t1)) return null;
      const yA = ctx.y(z.zg);
      const yB = ctx.y(z.zd);
      if (yA == null || yB == null) return null;
      const x0 = clampX(ctx.x(z.t0), ctx);
      const x1 = clampX(ctx.x(z.t1), ctx);
      if (x0 == null || x1 == null) return null;
      return {
        x0, x1,
        yTop: Math.min(yA, yB),
        yBot: Math.max(yA, yB),
        up: z.dir === "up",
        label: `ZS${z.i}·n=${z.n}`,
      };
    },
    draw(c2d, items, pr) {
      const { hr, vr } = pr;
      c2d.font = `${Math.round(9 * vr)}px system-ui, "Microsoft YaHei", sans-serif`;
      c2d.textBaseline = "bottom";
      for (const b of items) {
        const x = b.x0 * hr;
        const y = b.yTop * vr;
        const w = Math.max(1, (b.x1 - b.x0) * hr);
        const h = Math.max(1, (b.yBot - b.yTop) * vr);
        c2d.fillStyle = b.up ? palette.zsUpFill : palette.zsDownFill;
        c2d.fillRect(x, y, w, h);
        c2d.strokeStyle = b.up ? palette.zsUpLine : palette.zsDownLine;
        c2d.lineWidth = Math.max(1, 1.5 * hr);
        c2d.strokeRect(x, y, w, h);
        c2d.fillStyle = c2d.strokeStyle;
        c2d.fillText(b.label, x + 3 * hr, y - 2 * vr);
      }
    },
  });
}
