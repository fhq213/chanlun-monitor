"""画**某个段点的实例K线图**（真实数据），同时输出 SVG 与 PNG。

用途：把"这个段点凭什么在这儿、什么时候才判出来"画成一张图。
图上的元素（与 `probe_seg_point.py` 打印的数字一一对应）：
  · 真实K线（该段点前后若干根）
  · 锚定段 a 的**结构起止线**（虚线，端点价 = start_px/end_px）
  · a 覆盖的**笔**（`bi_indices`，含那根"反向笔"—— 它正是触发条件）
  · **标记位置** = 锚定段 end_dt + 段点价（实心三角）
  · **产出时刻** = 信号第一次判出来的那根（竖虚线）＋ **延迟**（几根K线）

为什么同时出两种格式：SVG 矢量、便于精读；PNG **一定能被查看器渲染**
（本机 Edge 无头截图目前不产文件，Pillow 是唯一可靠的位图路径）。

用法：
    .venv/Scripts/python.exe scripts/draw_seg_point_case.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/draw_seg_point_case.py BTCUSDT 15m --kind seg_sell1 --bars 120
    .venv/Scripts/python.exe scripts/draw_seg_point_case.py BTCUSDT 15m --at "08-15 12:00"
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from probe_seg_point import _CN, _replay  # noqa: E402

import config  # noqa: E402
from chartapi import service  # noqa: E402
from segment import _bi_dir_up  # noqa: E402

W, H = 680, 492                       # 逻辑画布（SVG 用）
# ⚠️ H 必须给底部说明留够：跨度标注（yb≈PB+30）＋ 2 行图例说明（H-30 / H-12）。
#    实测 H=470 时"＝走完一根反向笔所需时间"(居中, y=430) 与"紫线＝…"(左, y=440)
#    只差 10px → 文字撞车（且不影响 exit code，只能靠回看图片发现）。
PL, PR, PT, PB = 58, 636, 74, 366     # 绘图区
UP, DN = "#A32D2D", "#0F6E56"         # 涨红跌绿（国内习惯）
INK, MUT, LINE = "#2C2C2A", "#5F5E5A", "#B4B2A9"
VIOLET, ORANGE = "#7F77DD", "#993C1D"


# ================================================================ 图元（与渲染器无关）
def _prims(rec, bars, n_bars: int):
    """产出 (meta, prims)。prims 是纯数据，两种渲染器共用 —— 避免"两套画法画歪"。"""
    seg = rec["segs"][rec["si"]]
    r = rec["res"]
    a0, a1 = seg.bi_indices
    bis = rec["bis"]

    idx = {b.dt: i for i, b in enumerate(bars)}
    core = [i for i in (idx.get(seg.start_dt), idx.get(seg.end_dt), idx.get(rec["at"]))
            if i is not None]
    lo = max(0, min(core) - 12)
    hi = min(len(bars) - 1, max(core) + 12)
    if hi - lo + 1 < n_bars:
        pad = (n_bars - (hi - lo + 1)) // 2 + 1
        lo, hi = max(0, lo - pad), min(len(bars) - 1, hi + pad)
    win = bars[lo:hi + 1]
    n = len(win)
    xs = lambda i: PL + i * (PR - PL) / max(1, n - 1)             # noqa: E731
    pmin = min(float(b.low) for b in win)
    pmax = max(float(b.high) for b in win)
    span = max(pmax - pmin, 1e-9)
    pmin -= span * 0.06
    pmax += span * 0.06
    ys = lambda p: PB - (float(p) - pmin) / (pmax - pmin) * (PB - PT)   # noqa: E731

    P: list[tuple] = []
    P.append(("text", 40, 28, f'{config.BI_ENGINE} · {rec["_sym"]} {rec["_iv"]} · '
                              f'{_CN.get(str(rec["kind"]), rec["kind"])} 实例', INK, 14, "start"))
    lvl = "趋势" if getattr(r, "level", None) == "trend" else "盘整"
    ratio = rec["ratio"]
    P.append(("text", 40, 48,
              f'级别={lvl}  置信={getattr(r, "confidence", "")}  '
              f'ratio={ratio if ratio is None else round(float(ratio), 4)}'
              f'  （阈值 {config.DIV_AREA_RATIO}，小者即背驰）', MUT, 12, "start"))
    for frac in (0.0, 0.5, 1.0):
        p = pmin + frac * (pmax - pmin)
        y = ys(p)
        P.append(("line", PL, y, PR, y, LINE, 0.5, (2, 4)))
        P.append(("text", PL - 6, y + 4, f"{p:.0f}", MUT, 11, "end"))

    step = (PR - PL) / max(1, n)
    bw = max(1.2, step * 0.62)
    for i, b in enumerate(win):
        x = xs(i)
        up = float(b.close) >= float(b.open)
        P.append(("candle", x, ys(b.high), ys(b.low),
                  ys(max(float(b.open), float(b.close))),
                  ys(min(float(b.open), float(b.close))), bw, up))

    for k in range(a0, a1 + 1):
        bi = bis[k]
        up = _bi_dir_up(bi)
        p0 = float(bi.low) if up else float(bi.high)
        p1 = float(bi.high) if up else float(bi.low)
        P.append(("line", xs(idx[bi.sdt] - lo), ys(p0), xs(idx[bi.edt] - lo), ys(p1),
                  VIOLET, 1.6, None))

    P.append(("line", xs(idx[seg.start_dt] - lo), ys(seg.start_px),
              xs(idx[seg.end_dt] - lo), ys(seg.end_px), INK, 2, (6, 3)))

    mx, my = xs(idx[seg.end_dt] - lo), ys(getattr(r, "signal_price", 0))
    P.append(("tri", mx, my, INK))
    # ⚠️ 标签**不要**贴在三角旁边 —— 那里正好是K线密集区（首版就压在一起看不清）。
    #    改为：细点线从三角引到顶部，标签统一放右上角。
    P.append(("line", mx, my - 12, mx, PT + 18, MUT, 0.8, (2, 3)))
    P.append(("text", PR, PT + 12,
              f'标记  {seg.end_dt:%m-%d %H:%M} @ {getattr(r, "signal_price", 0):.2f}'
              f'（{_CN.get(str(rec["kind"]), "")}）', INK, 12, "end"))

    qx = xs(idx[rec["at"]] - lo)
    P.append(("line", qx, PT - 14, qx, PB, ORANGE, 1.4, (4, 3)))
    P.append(("text", qx, PT - 20, f'产出 {rec["at"]:%m-%d %H:%M}', ORANGE, 11, "middle"))

    yb = PB + 30
    P.append(("line", mx, yb, qx, yb, ORANGE, 1, None))
    for xx in (mx, qx):
        P.append(("line", xx, yb - 5, xx, yb + 5, ORANGE, 1, None))
    d = rec.get("delay")
    # 两行合一行：原"延迟 N 根K线"(y≈415) 与"＝走完一根反向笔所需时间"(y≈430)
    # 竖排占位挤掉了底部说明行的空间（见 W/H 处注释）→ 合并为单行居中。
    P.append(("text", (mx + qx) / 2, yb + 20,
              f"延迟 {d} 根K线 ＝ 走完一根反向笔所需时间", ORANGE, 12, "middle"))

    P.append(("text", PL, H - 30,
              f'紫线＝锚定段覆盖的笔（{a1 - a0 + 1} 根，末笔方向与段相反即触发）；'
              f'黑虚线＝段的结构起止', MUT, 11, "start"))
    P.append(("text", PL, H - 12,
              f'锚定段 {seg.direction} {seg.start_dt:%m-%d %H:%M}→{seg.end_dt:%m-%d %H:%M}'
              f'（low={float(seg.low):.2f}）· 产出当时 confirmed='
              f'{getattr(seg, "confirmed", None)}（虚线段）', MUT, 11, "start"))

    meta = dict(price=getattr(r, "signal_price", None), delay=d, n_bi=a1 - a0 + 1,
                seg=seg, at=rec["at"], kind=str(rec["kind"]), lo=lo, hi=hi)
    return meta, P


# ================================================================ 渲染器
def to_svg(meta, prims) -> str:
    # `meta["at"]` 允许是 datetime 或**已格式化字符串**（触发档位对比图传的是字符串）
    _at = meta.get("at")
    _at_s = _at.strftime("%Y-%m-%d %H:%M") if hasattr(_at, "strftime") else str(_at)
    o = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
         f'xmlns="http://www.w3.org/2000/svg">']
    o.append(f'<title>{_CN.get(meta["kind"], meta["kind"])} 实例 {_at_s} '
             f'{meta["price"]}</title>')
    o.append('<desc>真实K线图：锚定段的结构起止、覆盖的笔、标记位置，以及产出时刻的延迟。</desc>')
    o.append(f'<rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF"/>')
    up_d, dn_d = [], []
    for p in prims:
        if p[0] == "text":
            _, x, y, s, col, size, anc = p
            o.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{col}" '
                     f'text-anchor="{anc}">{s}</text>')
        elif p[0] == "line":
            _, x1, y1, x2, y2, col, wdt, dash = p
            da = f' stroke-dasharray="{dash[0]} {dash[1]}"' if dash else ""
            o.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="{col}" stroke-width="{wdt}"{da}/>')
        elif p[0] == "candle":
            _, x, yh, yl, y1, y2, bw, up = p
            d = up_d if up else dn_d
            d.append(f"M{x:.1f} {yh:.1f}V{yl:.1f}")
            h = max(1.0, y2 - y1)
            d.append(f"M{x - bw / 2:.1f} {y1:.1f}h{bw:.2f}v{h:.2f}h-{bw:.2f}Z")
        elif p[0] == "tri":
            _, x, y, col = p
            o.append(f'<polygon points="{x - 6:.1f},{y - 12:.1f} {x + 6:.1f},{y - 12:.1f} '
                     f'{x:.1f},{y - 1:.1f}" fill="{col}"/>')
    o.append(f'<path d="{"".join(up_d)}" stroke="{UP}" fill="{UP}" stroke-width="1"/>')
    o.append(f'<path d="{"".join(dn_d)}" stroke="{DN}" fill="{DN}" stroke-width="1"/>')
    o.append('</svg>')
    return "\n".join(o)


def _dashed(dr, x1, y1, x2, y2, col, w, on):
    """PIL 没有虚线 → 手绘（只用于水平/垂直辅助线）。"""
    import math

    total = math.hypot(x2 - x1, y2 - y1)
    if total <= 0:
        return
    ux, uy = (x2 - x1) / total, (y2 - y1) / total
    t = 0.0
    while t < total:
        e = min(t + on, total)
        dr.line((x1 + ux * t, y1 + uy * t, x1 + ux * e, y1 + uy * e),
                fill=col, width=max(1, int(round(w))))
        t = e + on


def to_png(meta, prims, path: str, scale: int = 2) -> None:
    from PIL import Image, ImageDraw, ImageFont

    font_path = next((p for p in (r"C:\Windows\Fonts\msyh.ttc",
                                  r"C:\Windows\Fonts\simhei.ttf",
                                  r"C:\Windows\Fonts\simsun.ttc")
                      if os.path.exists(p)), None)
    cache: dict[int, object] = {}

    def F(sz: int):
        if sz not in cache:
            cache[sz] = (ImageFont.truetype(font_path, sz * scale) if font_path
                         else ImageFont.load_default())
        return cache[sz]

    S = scale
    img = Image.new("RGB", (W * S, H * S), "#FFFFFF")
    dr = ImageDraw.Draw(img)
    for p in prims:
        if p[0] == "text":
            _, x, y, s, col, size, anc = p
            f = F(size)
            w = dr.textlength(s, font=f)
            dx = x * S - (w / 2 if anc == "middle" else (w if anc == "end" else 0))
            dr.text((dx, y * S - size * S * 0.80), s, fill=col, font=f)
        elif p[0] == "line":
            _, x1, y1, x2, y2, col, wdt, dash = p
            if dash:
                _dashed(dr, x1 * S, y1 * S, x2 * S, y2 * S, col, wdt * S, dash[0] * S)
            else:
                dr.line((x1 * S, y1 * S, x2 * S, y2 * S), fill=col,
                        width=max(1, int(round(wdt * S))))
        elif p[0] == "candle":
            _, x, yh, yl, y1, y2, bw, up = p
            col = UP if up else DN
            dr.line((x * S, yh * S, x * S, yl * S), fill=col,
                    width=max(1, int(round(bw * S * 0.30))))
            dr.rectangle((x * S - bw * S / 2, y1 * S, x * S + bw * S / 2,
                          max(y1 * S + 1, y2 * S)), fill=col)
        elif p[0] == "tri":
            _, x, y, col = p
            dr.polygon([(x * S - 6 * S, (y - 12) * S), (x * S + 6 * S, (y - 12) * S),
                        (x * S, (y - 1) * S)], fill=col)
    img.save(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("--kind", default="seg_buy1", help="seg_buy1~3 / seg_sell1~3")
    ap.add_argument("--at", default="", help='产出时间 "MM-DD HH:MM"；留空取该类型第一个')
    ap.add_argument("--bars", type=int, default=90, help="窗口最少多少根K线")
    a = ap.parse_args()

    sym, iv = a.symbol.upper(), a.interval
    bars = service.get_bars(sym, iv)
    pts, _eng = _replay(sym, iv, bars)
    cand = [p for p in pts if str(p["kind"]) == a.kind]
    if not cand:
        print(f"❌ 没有 {a.kind}（可选：" + ", ".join(sorted({str(p['kind']) for p in pts})) + "）")
        return 1
    if a.at:
        want = datetime.strptime(a.at, "%m-%d %H:%M")
        hit = [p for p in cand if (p["at"].month, p["at"].day, p["at"].hour,
                                   p["at"].minute) == (want.month, want.day, want.hour, want.minute)]
        cand = hit or cand
    rec = sorted(cand, key=lambda p: p["at"])[0]
    rec["_sym"], rec["_iv"] = sym, iv

    meta, prims = _prims(rec, bars, a.bars)
    out_dir = os.path.join(_BASE, "OUT")
    os.makedirs(out_dir, exist_ok=True)
    stamp = f"{sym}_{iv}_{rec['at']:%Y%m%d_%H%M}"
    svg = os.path.join(out_dir, f"seg_case_{stamp}.svg")
    png = os.path.join(out_dir, f"seg_case_{stamp}.png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(meta, prims))
    to_png(meta, prims, png)
    seg = meta["seg"]
    print(f"锚定段 {seg.start_dt:%m-%d %H:%M}→{seg.end_dt:%m-%d %H:%M}  段点价 {meta['price']}  "
          f"段内笔 {meta['n_bi']} 根  延迟 {meta['delay']} 根（产出 {meta['at']:%m-%d %H:%M}）")
    print(f"📄 {svg}")
    print(f"📄 {png}")
    print(f"   窗口 {bars[meta['lo']].dt:%m-%d %H:%M} ~ {bars[meta['hi']].dt:%m-%d %H:%M}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
