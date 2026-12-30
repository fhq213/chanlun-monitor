/* 段中枢：箱体填充 + 边框（按 升级/临时 分线型）+ 状态标签 + 「⇔ 扩张」标注。
 * 口径逐字对齐 chart.py::_add_segment_layer 的「段中枢」段（第 1055-1145 行）：
 *   · 填充：up_fill / down_fill（紫/青系）
 *   · 边框：升级 → `dashdot`(宽 2.4)；临时(formal=false) → `dash`(宽 1.8)；正式 → 实线(1.8)
 *   · 标签：`段ZS{i}·n={n}` + `·升级` + `·暂定` + `·待定` + (`·待离开` | `·已离开`/`·未离开`)
 *   · `expandsNext` → 右端标 `⇔ 扩张`
 */
import { createPrimitive, visible, clampX } from "./base.js";

export function createSegZsBands(palette) {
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

      const upgraded = !!z.upgraded;
      const formal = z.formal !== false;      // 缺省视为正式（对齐面板 getattr(..., True)）
      const pending = !!z.pendingLeave;
      let tag = "";
      if (upgraded) tag += "·升级";
      if (z.tentative) tag += "·暂定";
      if (pending) tag += "·待定";
      if (!formal) tag += "·待离开";
      else if (!pending) tag += z.exited ? "·已离开" : "·未离开";

      return {
        x0, x1,
        yTop: Math.min(yA, yB),
        yBot: Math.max(yA, yB),
        up: z.dir === "up",
        upgraded, formal,
        expand: !!z.expandsNext,
        label: `段ZS${z.i}·n=${z.n}${tag}`,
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
        c2d.fillStyle = b.up ? palette.segZsUpFill : palette.segZsDownFill;
        c2d.fillRect(x, y, w, h);

        c2d.strokeStyle = b.up ? palette.segZsUpLine : palette.segZsDownLine;
        c2d.lineWidth = Math.max(1, (b.upgraded ? 2.4 : 1.8) * hr);
        if (b.upgraded) c2d.setLineDash([6 * hr, 3 * hr, 1.5 * hr, 3 * hr]);  // dashdot
        else if (!b.formal) c2d.setLineDash([6 * hr, 4 * hr]);                // dash
        else c2d.setLineDash([]);
        c2d.strokeRect(x, y, w, h);
        c2d.setLineDash([]);

        // 状态标签（左上角内侧）
        c2d.fillStyle = c2d.strokeStyle;
        c2d.textAlign = "start";
        c2d.fillText(b.label, x + 3 * hr, y - 2 * vr);

        // ⇔ 扩张（右端上沿，右对齐）
        if (b.expand) {
          c2d.fillStyle = palette.expandMark;
          c2d.textAlign = "right";
          c2d.fillText("⇔ 扩张", x + w - 2 * hr, y - 2 * vr);
          c2d.textAlign = "start";
        }
      }
    },
  });
}
