/* 买卖点「标记落点 ↔ 报出根」的水平引导线（2026-09-27 用户口径：保留这条线）。
 *
 * 两个端点（**都是同一价位**，所以画出来是一条横线）：
 *   · 左端 **标记落点** `t` = `mark_dt`，口径由 `config.seg_mark_field()` 决定：
 *       - `vertex`（**当前默认**）→ `end_dt` = 段内**同向极值笔**终点（顶/底分型中心根）
 *         —— 这**就是"该价位真实出现的那根K线"**；
 *       - `end` → `end_fx_dt`（末笔终点分型）。
 *   · 右端 **报出根** `t_rep` = 引擎真正产出该点、也就是**预警信息发出的那一根**。
 *
 * 为什么要这条线：让"图上这个标记"与"那条预警"在视觉上钉成**同一件事**
 * （用户口径：只有被取消的买卖点，没有延误的买卖点）。
 *
 * ⚠️ 跨度不是 1 根：实测（BTCUSDT 15m/1h、ETHUSDT 15m）**中位 10~11 根、范围 1~18 根**。
 *    但**这不是"报点延迟"** —— 它 = 「段内最高/最低点 → 这一段结束」的结构走位
 *    + 「段结束 → 报出」的 1 根确认。分解实测（202 个段点）：
 *      · `rep − end_fx_dt`（**真正的延迟**）= 中位 **1** 根；
 *      · `end_fx_dt − end_dt`（极值点 → 段结束的走位）= 中位 9 根；
 *      · 两者相加 = 本条线的跨度（② = ① + ③）。
 *    ⇒ 说"延迟"时**只能**指前者。把这条线的长度叫"延迟"会误导（用户 2026-09-27 明确质疑过）。
 *    早前文档写的"差 1 根、连的不是价格出现处"是 **vertex 档生效前**的口径，已过期。
 * ⚠️ 不画端点小圆点（用户口径：只留这条线）。
 *
 * 数据项：[{ t_rep, t, p }]，由 `main.js::segMarkLinksFrom()` 从段级点筛出
 * —— **只有带 `t_rep` 的点才画**（只有逐根回放的 `/api/segpoints` 知道报出根；
 * `/api/signals` 快照通道的 `t_rep` 由 `mergedSignals()` 借回放条目补上）。
 * 每条独立画：合批成一条折线会把不同段的线连出不存在的斜线。
 */
import { createPrimitive, visible } from "./base.js";

export function createSegMarkLinks(palette) {
  const col = palette.segMarkLink || "#8A6A24";

  return createPrimitive({
    // "normal"：画在 K 线之上、段背驰三角（top）之下 —— 它是"说明性"图元，不该压住信号
    zOrder: "normal",
    project(d, ctx) {
      if (!d || d.t_rep == null || d.t == null || d.p == null) return null;
      if (!visible(ctx, d.t, d.t_rep)) return null;
      const x0 = ctx.x(d.t);
      const x1 = ctx.x(d.t_rep);
      const y = ctx.y(d.p);
      if (x0 == null || x1 == null || y == null) return null;
      if (x0 === x1) return null;                 // 落点与报出根同根 → 无需连线
      return { x0, x1, y };
    },
    draw(c2d, items, pr) {
      if (!items.length) return;
      c2d.save();
      c2d.strokeStyle = col;
      // 2.0 而不是 1.3：线本身只有 1 根（整幅缩放下 ≈0.3px/根），细了会和网格线分不开。
      c2d.lineWidth = Math.max(1, 2.0 * pr.hr);
      for (const it of items) {
        const y = it.y * pr.vr;
        c2d.beginPath();
        c2d.moveTo(it.x0 * pr.hr, y);
        c2d.lineTo(it.x1 * pr.hr, y);
        c2d.stroke();
      }
      c2d.restore();
    },
  });
}
