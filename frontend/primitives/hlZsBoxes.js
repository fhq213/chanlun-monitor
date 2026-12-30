/* 高等级中枢（双层模型，箱体用波动区间 [dd, gg]）。
 * 第 2 层（level=2）：金 #B8860B、点线(宽 1.5)、半透明填充；标签 `高级{i}·[dd,gg]`
 *                      + `·合并N`（来源>1 时）。
 * 第 3 层（level=3）：暗金 #8A6A24、虚线(宽 1.2)、无填充；标签 `高3·{i}·[dd,gg]`。
 * 口径对齐 chart.py 第 1146-1230 行（坐标一律 `.0f` 取整）。
 * 数据项：[{i, dir, zg(=gg), zd(=dd), t0, t1, level, nSrc}]
 */
import { createPrimitive, visible, clampX } from "./base.js";

export function createHlZsBoxes(palette) {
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
      const l3 = z.level === 3;
      const rng = `[${z.zd.toFixed(0)},${z.zg.toFixed(0)}]`;
      let label = l3 ? `高3·${z.i}·${rng}` : `高级${z.i}·${rng}`;
      if (!l3 && (z.nSrc || 1) > 1) label += `·合并${z.nSrc}`;
      return {
        x0, x1,
        yTop: Math.min(yA, yB),
        yBot: Math.max(yA, yB),
        l3, label,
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
        if (!b.l3) {
          c2d.fillStyle = palette.hlFill2;
          c2d.fillRect(x, y, w, h);
        }
        c2d.strokeStyle = b.l3 ? palette.hlLine3 : palette.hlLine2;
        c2d.lineWidth = Math.max(1, (b.l3 ? 1.2 : 1.5) * hr);
        // 第2层 dash="dot"；第3层 dash="dash"
        c2d.setLineDash(b.l3 ? [6 * hr, 4 * hr] : [2 * hr, 3 * hr]);
        c2d.strokeRect(x, y, w, h);
        c2d.setLineDash([]);
        c2d.fillStyle = c2d.strokeStyle;
        c2d.fillText(b.label, x + 3 * hr, y - 2 * vr);
      }
    },
  });
}
