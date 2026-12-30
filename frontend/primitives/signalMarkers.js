/* 信号图层：笔级/段级买卖点 + 背驰段三角 + **已作废 ×**。
 * 数据项：[{t, p, kind, provisional, broken}]
 * 画法对齐 chart.py::_add_signal_markers：
 *   · top/bot（背驰段）→ 涨/跌色实心三角（14）。
 *     ⚠️ 2026-09-29 起**默认不可达**：`visibleSignals()` 早已 `continue` 掉 top/bot
 *     （改走 `divBands` 区间带），而该区间带现由 `flags.visibility.biDiv` 门控、默认关。
 *     即：**图上不再出现任何笔级背驰标记**（用户口径）。本分支保留备恢复。
 *   · 买卖点 → 按 kind 取形状（circle/diamond/star）与语义色，**只描边无填充**
 *   · 段级（seg_*）大一号（16 vs 13）；暂定 provisional 更小（11）+ 文案后缀「(预判)」
 *   · 已作废 broken → 中性灰 + 文案后缀「(已作废)」+ **灰色 × 覆盖层**（面板的"已作废·失效标记"）
 * 文案位置：买点在下、卖点在上（方向一眼可辨）。
 */
import { createPrimitive } from "./base.js";
import { SIGNAL, signalAbove } from "../palette.js";

function drawShape(c2d, x, y, size, shape, color) {
  c2d.strokeStyle = color;
  c2d.lineWidth = Math.max(1, size * 0.16);
  c2d.beginPath();
  if (shape === "diamond") {
    const r = size * 0.5;
    c2d.moveTo(x, y - r);
    c2d.lineTo(x + r, y);
    c2d.lineTo(x, y + r);
    c2d.lineTo(x - r, y);
    c2d.closePath();
  } else if (shape === "star") {
    const r = size * 0.55;
    const r2 = r * 0.45;
    for (let i = 0; i < 10; i++) {
      const ang = -Math.PI / 2 + (i * Math.PI) / 5;
      const rr = i % 2 === 0 ? r : r2;
      const px = x + Math.cos(ang) * rr;
      const py = y + Math.sin(ang) * rr;
      if (i === 0) c2d.moveTo(px, py);
      else c2d.lineTo(px, py);
    }
    c2d.closePath();
  } else {
    c2d.arc(x, y, size * 0.5, 0, Math.PI * 2);
  }
  c2d.stroke();
}

export function createSignalMarkers(palette) {
  return createPrimitive({
    zOrder: "normal",   // 用 normal + 最后挂载来保证"画在最上层"（"top" 未在本版本验证）
    project(s, ctx) {
      if (!s || s.t == null || s.p == null) return null;
      const x = ctx.x(s.t);
      const y = ctx.y(s.p);
      if (x == null || y == null) return null;
      return {
        x, y, kind: String(s.kind || ""),
        provisional: !!s.provisional,
        broken: !!s.broken,
        // 「嵌套确认」（2026-10-01）：嵌套落库行 `source='nest'`。它**借用**
        // `seg_buy1`/`seg_sell1` 的类型名 —— 不带 source 就与普通段级点**完全无法区分**
        // （只有 hover 的 message 写着"嵌套确认：…"）。带上后由 draw() 加虚线圈 + 后缀。
        nest: String(s.source || "") === "nest",
      };
    },
    draw(c2d, items, pr) {
      const k = Math.min(pr.hr, pr.vr);
      c2d.font = `${Math.round(11 * pr.vr)}px system-ui, "Microsoft YaHei", sans-serif`;
      c2d.textAlign = "center";
      const brokenPts = [];

      for (const it of items) {
        const x = it.x * pr.hr;
        const y = it.y * pr.vr;

        if (it.kind === "top" || it.kind === "bot") {
          const s = 7 * k;
          c2d.fillStyle = it.kind === "top" ? palette.up : palette.down;
          c2d.beginPath();
          if (it.kind === "top") {
            c2d.moveTo(x, y + s);
            c2d.lineTo(x - s, y - s * 0.9);
            c2d.lineTo(x + s, y - s * 0.9);
          } else {
            c2d.moveTo(x, y - s);
            c2d.lineTo(x - s, y + s * 0.9);
            c2d.lineTo(x + s, y + s * 0.9);
          }
          c2d.closePath();
          c2d.fill();
          continue;
        }

        const color = it.broken
          ? palette.broken
          : (SIGNAL.color[it.kind] || "#6E6E6E");
        const base = SIGNAL.label[it.kind] || it.kind;
        // 「嵌套确认」后缀：只加在**未作废**的点上（作废是终态，已有「(已作废)」）
        const nestTag = (!it.broken && it.nest) ? "·嵌套" : "";
        const label = it.broken ? `${base}(已作废)`
          : (it.provisional ? `${base}(预判)` : base) + nestTag;
        const size = (it.provisional ? 11 : (it.kind.startsWith("seg_") ? 16 : 13)) * k;

        drawShape(c2d, x, y, size, SIGNAL.shape[it.kind] || "circle", color);
        // 「嵌套确认」外环（虚线）：语义＝「这个点被**次级别**复核过」。
        // 形状与颜色保持与同类点一致（类型/方向语义不变），只在最外面套一道虚线圈。
        // ⚠️ setLineDash 有状态污染 ⇒ 必须 save/restore 包住。
        if (it.nest && !it.broken) {
          c2d.save();
          c2d.setLineDash([Math.max(2, size * 0.18), Math.max(2, size * 0.14)]);
          c2d.strokeStyle = color;
          c2d.lineWidth = Math.max(1, size * 0.1);
          c2d.beginPath();
          c2d.arc(x, y, size * 0.85, 0, Math.PI * 2);
          c2d.stroke();
          c2d.restore();
        }
        if (size > 13 * k && !it.broken) {   // 段级：中心点，强化层级
          c2d.fillStyle = color;
          c2d.beginPath();
          c2d.arc(x, y, Math.max(1, size * 0.1), 0, Math.PI * 2);
          c2d.fill();
        }
        c2d.fillStyle = color;
        const above = signalAbove(it.kind);
        c2d.textBaseline = above ? "bottom" : "top";
        // 嵌套点外面多了一道虚线圈 ⇒ 文字必须**让开圈的半径**，否则会压在圈上。
        // （真机截图实测：沿用 size*0.7 时「段一买·嵌套」与虚线圈重叠。）
        const dy = size * (it.nest && !it.broken ? 1.0 : 0.7);
        c2d.fillText(label, x, above ? y - dy : y + dy);

        if (it.broken) brokenPts.push([x, y]);
      }

      // 「已作废」× 覆盖层（chart.py 的「已作废·失效标记」：灰色 x、size 12、宽 2）
      if (brokenPts.length) {
        c2d.strokeStyle = palette.broken;
        c2d.lineWidth = Math.max(1, 2 * pr.hr);
        const r = 5 * k;
        c2d.beginPath();
        for (const [bx, by] of brokenPts) {
          c2d.moveTo(bx - r, by - r);
          c2d.lineTo(bx + r, by + r);
          c2d.moveTo(bx + r, by - r);
          c2d.lineTo(bx - r, by + r);
        }
        c2d.stroke();
      }

      c2d.textAlign = "start";
      c2d.textBaseline = "alphabetic";
    },
  });
}
