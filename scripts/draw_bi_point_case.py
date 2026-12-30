"""画**某个笔级买卖点**的「触发时刻 vs 图上标记」实例K线图（真实数据），同时输出 SVG 与 PNG。

要讲清的一件事（用户 2026-09-29 追问的核心）：

    一条笔级信号记录里，**时间与价格来自两个不同时刻** ——
      · 时间 = 判定成立的那根K线（触发根，收盘即判、推送用它）
      · 价格 = 笔的极值（signal_price）
    图为了让标记贴在K线上，用**价格反推时间**（`chart._snap_marker_time` 往左回溯），
    所以「图上画的位置」通常比「推送时刻」**早 1~2 根**（实测中位 1 根、98.8% 早于）。

图上的元素（与 `_scratch/probe_gap_current_engine.py` 打印的数字一一对应）：
  · 真实K线（标记根 ~ 触发根 前后若干根，涨红跌绿）
  · 全部**笔**（灰色折线）＋ **信号锚定的那根笔**（紫色加粗）
  · **极值价 P**（`signal_price`，蓝色水平虚线）
  · **标记根 M** = `_snap_marker_time` 的回溯结果（蓝色实心三角）—— 「图上画在这里」
  · **触发根 T** = 判定成立那根（橙色竖虚线）—— 「此刻推送」
  · 底部的 M→T 跨度标注（相差几根K线）
  · 可核对的自证行：触发根 [low, high] 是否包含 P（不包含才需要回贴）

为什么同时出两种格式：SVG 矢量、便于精读；PNG **一定能被查看器渲染**
（本机 Edge 无头截图目前不产文件，Pillow 是唯一可靠的位图路径）。

用法：
    .venv/Scripts/python.exe scripts/draw_bi_point_case.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/draw_bi_point_case.py BTCUSDT 15m --kind sell3 --bars 100
    .venv/Scripts/python.exe scripts/draw_bi_point_case.py BTCUSDT 15m --at "09-27 14:00"
    .venv/Scripts/python.exe scripts/draw_bi_point_case.py --list        # 只列候选案例
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chart import _dt_index, _snap_marker_time  # noqa: E402
from data_feed import convert_to_raw_bars, drop_unclosed  # noqa: E402
from segment import _bi_dir_up  # noqa: E402

W, H = 680, 550                       # 逻辑画布（SVG 用）
# ⚠️ 标题带必须给 3 行留够（首行 24 / 次行 44），绘图区从 PT=104 起；
#    底部从 PB 到 H 要放 5 行（跨度括号+跨度文字 / 自证 / 图例 / message 两行）＝140px。
#    首版 PB 只留 96px，橙色跨度文字直接压住了图例行（且右端被裁）—— 行距必须拉开。
PL, PR, PT, PB = 62, 640, 104, 404    # 绘图区
UP, DN = "#A32D2D", "#0F6E56"         # 涨红跌绿（国内习惯）
INK, MUT, LINE = "#2C2C2A", "#5F5E5A", "#B4B2A9"
VIOLET, ORANGE, BLUE = "#7F77DD", "#993C1D", "#1F4E79"

_CN = {"buy1": "一买", "buy2": "二买", "buy3": "三买",
       "sell1": "一卖", "sell2": "二卖", "sell3": "三卖"}


# ================================================================ 数据
def load_bars(sym: str, iv: str):
    """优先读离线缓存（OUT/_probe_klines），缺失才走 chartapi service。"""
    for name in (f"{sym}_{iv}.json.gz", f"{sym}_{iv}_2700.json.gz"):
        p = os.path.join(_BASE, "OUT", "_probe_klines", name)
        if os.path.exists(p):
            with gzip.open(p, "rt", encoding="utf-8") as f:
                raw = json.load(f)
            return convert_to_raw_bars(drop_unclosed(raw, interval=iv), sym, iv), p
    from chartapi import service

    return service.get_bars(sym, iv), "<chartapi service>"


def collect(sym: str, iv: str, mode: str, playback: int):
    """逐根回放，收集笔级买卖点：触发根 / 标记根 / 距离 / 价格 / 锚定笔。

    与生产同口径：`check_buy_point` / `check_sell_point` 每根收盘调一次；
    「同一笔只报一次」用 `(类型, bi_sdt)` 去重（与推送层一致）。
    """
    bars, src = load_bars(sym, iv)
    n = len(bars)
    warm = max(600, n - max(200, playback))
    dts = [b.dt for b in bars]
    idx_of = _dt_index(dts)

    def _exact(dt_):
        i = idx_of(dt_)
        return i if 0 <= i < n and dts[i] == dt_ else None

    eng = ChanlunEngine(sym, iv, list(bars[:warm]))
    eng.set_bi_engine(mode)
    seen: set = set()
    out: list[dict] = []
    for i in range(warm, n):
        eng.update(bars[i])
        for r, attr in ((eng.check_buy_point(), "buy_type"),
                        (eng.check_sell_point(), "sell_type")):
            if not getattr(r, "has_signal", False):
                continue
            t = getattr(r, attr, None)
            if not t:
                continue
            key = (str(t), str(getattr(r, "bi_sdt", "")))
            if key in seen:
                continue
            seen.add(key)
            trig = bars[i].dt
            px = float(getattr(r, "signal_price", None) or 0)
            if px <= 0 or _exact(trig) is None:
                continue
            mk = _snap_marker_time(trig, px, bars, idx_of)
            i_m, i_t = _exact(mk), _exact(trig)
            if i_m is None or i_t is None:
                continue
            out.append({
                "kind": str(t), "trig": trig, "marker": mk,
                "dist": i_t - i_m, "px": px,
                "msg": getattr(r, "message", "") or "",
                "prov": bool(getattr(r, "provisional", False)),
                "conf": getattr(r, "confidence", ""),
                "bi_sdt": getattr(r, "bi_sdt", None),
                "bis": list(eng.bi_list),
                "trig_lo": float(bars[i_t].low), "trig_hi": float(bars[i_t].high),
                "_sym": sym, "_iv": iv,
            })
    print(f"[数据] {os.path.basename(src)} | {n} 根K线 | 预热 {warm} 根、回放 {n - warm} 根 | "
          f"信号 {len(out)} 条")
    return bars, out


# ================================================================ 图元（与渲染器无关）
def _wrap(s: str, width_em: float, size: int) -> list[str]:
    """按估算宽度折行；**数字/英文词当原子 token**（否则 78828.1500 会被劈成两截）。"""
    toks = [t for t in re.findall(r"[0-9][0-9.,:]*|[A-Za-z_]+|\s+|.", s) if t.strip()]
    lines, cur, w = [], "", 0.0
    for t in toks:
        tw = (1.0 if ord(t[0]) > 0x2E80 else 0.56) * size * len(t)
        if w + tw > width_em and cur:
            lines.append(cur)
            cur, w = t, tw
        else:
            cur, w = cur + t, w + tw
    if cur:
        lines.append(cur)
    return lines


def _est_w(s: str, size: int) -> float:
    """估算渲染宽度（CJK≈1em、ASCII≈0.56em）—— 用于居中后的边界钳制。"""
    return sum((1.0 if ord(c) > 0x2E80 else 0.56) for c in s) * size


def _prims(case: dict, bars, n_bars: int = 80):
    dts = [b.dt for b in bars]
    n_all = len(dts)
    idx_of = _dt_index(dts)
    i_m, i_t = idx_of(case["marker"]), idx_of(case["trig"])

    lo = max(0, min(i_m, i_t) - 24)
    hi = min(n_all - 1, max(i_m, i_t) + 12)
    if hi - lo + 1 < n_bars:
        pad = (n_bars - (hi - lo + 1)) // 2 + 1
        lo, hi = max(0, lo - pad), min(n_all - 1, hi + pad)
    win = bars[lo:hi + 1]
    n = len(win)

    xs = lambda i: PL + i * (PR - PL) / max(1, n - 1)              # noqa: E731
    pmin = min([float(b.low) for b in win] + [case["px"]])
    pmax = max([float(b.high) for b in win] + [case["px"]])
    span = max(pmax - pmin, 1e-9)
    pmin -= span * 0.07
    pmax += span * 0.07
    ys = lambda p: PB - (float(p) - pmin) / (pmax - pmin) * (PB - PT)   # noqa: E731

    P: list[tuple] = []
    kind_cn = _CN.get(case["kind"], case["kind"])
    # ---- 标题带（3 行）----
    P.append(("text", 40, 24,
              f'{config.BI_ENGINE} 笔引擎 · {case["_sym"]} {case["_iv"]} · {kind_cn}信号 '
              f'实例（触发与标记）', INK, 14, "start"))
    P.append(("text", 40, 44,
              f'信号价 {case["px"]:.2f}（笔的极值）  ·  置信 {case["conf"]}  ·  '
              f'暂定={"是" if case["prov"] else "否"}  ·  锚定笔起于 '
              f'{case["bi_sdt"]:%m-%d %H:%M}  ·  相差 {case["dist"]} 根K线',
              MUT, 12, "start"))

    # ---- 网格与价格刻度 ----
    for frac in (0.0, 0.5, 1.0):
        p = pmin + frac * (pmax - pmin)
        y = ys(p)
        P.append(("line", PL, y, PR, y, LINE, 0.5, (2, 4)))
        P.append(("text", PL - 6, y + 4, f"{p:.2f}", MUT, 11, "end"))

    # ---- K线 ----
    step = (PR - PL) / max(1, n)
    bw = max(1.2, step * 0.62)
    for i, b in enumerate(win):
        up = float(b.close) >= float(b.open)
        P.append(("candle", xs(i), ys(b.high), ys(b.low),
                  ys(max(float(b.open), float(b.close))),
                  ys(min(float(b.open), float(b.close))), bw, up))

    # ---- 笔（灰色细线；锚定笔紫色加粗）----
    for bi in case["bis"]:
        g0, g1 = idx_of(bi.sdt), idx_of(bi.edt)
        if not (0 <= g0 < n_all and dts[g0] == bi.sdt):
            continue
        if not (0 <= g1 < n_all and dts[g1] == bi.edt):
            continue
        if g1 < lo or g0 > hi:
            continue
        up = _bi_dir_up(bi)
        p0 = float(bi.low) if up else float(bi.high)
        p1 = float(bi.high) if up else float(bi.low)
        # 端点落在窗口外 → 按比例插值取价（否则会画出一条"凭空横过来"的假线）
        if g0 < lo:
            k = (lo - g0) / max(1, g1 - g0)
            p0 = p0 + (p1 - p0) * k
            g0 = lo
        if g1 > hi:
            k = (hi - g0) / max(1, g1 - g0)
            p1 = p0 + (p1 - p0) * k
            g1 = hi
        anchor = (case["bi_sdt"] is not None and bi.sdt == case["bi_sdt"])
        P.append(("line", xs(g0 - lo), ys(p0), xs(g1 - lo), ys(p1),
                  VIOLET if anchor else MUT, 3.0 if anchor else 1.0, None))
        for gx, pv in ((g0, p0), (g1, p1)):
            P.append(("dot", xs(gx - lo), ys(pv),
                      VIOLET if anchor else MUT, 3.4 if anchor else 1.8))

    # ---- 极值价 P 水平虚线 ----
    y_p = ys(case["px"])
    P.append(("line", PL, y_p, PR, y_p, BLUE, 1.0, (5, 3)))
    P.append(("text", PL + 4, y_p - 4, f'笔极值 {case["px"]:.2f}', BLUE, 11, "start"))

    # ---- 标记根 M（图上画在这里）----
    x_m = xs(i_m - lo)
    P.append(("tri", x_m, y_p, BLUE))
    P.append(("line", x_m, y_p - 14, x_m, PT + 26, BLUE, 0.8, (2, 3)))
    P.append(("text", x_m, PT + 36,
              f'标记根 {case["marker"]:%m-%d %H:%M}', BLUE, 11, "middle"))

    # ---- 触发根 T（此刻判定成立 → 推送）----
    x_t = xs(i_t - lo)
    P.append(("line", x_t, PT - 12, x_t, PB, ORANGE, 1.4, (4, 3)))
    t_lab = f'触发根 {case["trig"]:%m-%d %H:%M}（收盘判定成立，推送用它）'
    if x_t + 6 + len(t_lab) * 11 * 0.62 > PR:
        P.append(("text", x_t - 6, PT - 18, t_lab, ORANGE, 11, "end"))
    else:
        P.append(("text", x_t + 6, PT - 18, t_lab, ORANGE, 11, "start"))

    # ---- M → T 跨度标注 ----
    yb = PB + 14
    P.append(("line", x_m, yb, x_t, yb, ORANGE, 1.6, None))
    for xx in (x_m, x_t):
        P.append(("line", xx, yb - 6, xx, yb + 6, ORANGE, 1.6, None))
    same = case["dist"] == 0
    span_lab = ("极值就在触发根内，无需回贴" if same
                else f'图上标记比推送早 {case["dist"]} 根K线')
    xc = (x_m + x_t) / 2                       # 居中，但**钳制在绘图区内**（否则会被裁掉）
    half = _est_w(span_lab, 12) / 2
    xc = min(max(xc, PL + half), PR - half)
    P.append(("text", xc, yb + 20, span_lab, ORANGE, 12, "middle"))

    # ---- 底部 3 段：自证行 / 图例 / message 原文 ----
    contains = case["trig_lo"] <= case["px"] <= case["trig_hi"]
    P.append(("text", PL, PB + 68,
              f'自证：触发根区间 [{case["trig_lo"]:.2f}, {case["trig_hi"]:.2f}] '
              f'{"包含" if contains else "不包含"}信号价 {case["px"]:.2f} → '
              f'{"不回贴（同根）" if contains else "必须往左回贴到极值真实出现的那根"}',
              INK, 11, "start"))
    P.append(("text", PL, PB + 88,
              '紫色粗线＝信号锚定的笔 · 灰细线＝其他笔 · 蓝三角＝图上标记 · 橙竖线＝推送时刻',
              MUT, 11, "start"))
    msg = (case["msg"] or "").replace("\n", " ")
    for k, line in enumerate(_wrap(msg, 46, 11)[:2]):
        P.append(("text", PL, PB + 108 + k * 17, ("判据：" if k == 0 else "      ") + line,
                  MUT, 11, "start"))

    meta = dict(kind=case["kind"], at=case["trig"], price=case["px"],
                dist=case["dist"], marker=case["marker"], trig=case["trig"],
                lo=lo, hi=hi, contains=contains)
    return meta, P


# ================================================================ 渲染器
def to_svg(meta, prims) -> str:
    o = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
         f'xmlns="http://www.w3.org/2000/svg">']
    o.append(f'<title>{_CN.get(meta["kind"], meta["kind"])} 触发与标记实例 '
             f'{meta["trig"]:%Y-%m-%d %H:%M} {meta["price"]}</title>')
    o.append('<desc>真实K线图：笔、信号锚定笔、极值价、图上标记根与推送触发根，以及两者的根数差。</desc>')
    o.append(f'<rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF"/>')
    up_d, dn_d = [], []
    for p in prims:
        if p[0] == "text":
            _, x, y, s, col, size, anc = p
            esc = (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
            o.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{col}" '
                     f'font-family="Microsoft YaHei,SimHei,sans-serif" '
                     f'text-anchor="{anc}" paint-order="stroke" stroke="#FFFFFF" '
                     f'stroke-width="{size * 0.22:.1f}" stroke-linejoin="round">{esc}</text>')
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
            o.append(f'<polygon points="{x - 6:.1f},{y - 13:.1f} {x + 6:.1f},{y - 13:.1f} '
                     f'{x:.1f},{y - 1:.1f}" fill="{col}"/>')
        elif p[0] == "dot":
            _, x, y, col, r = p
            o.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r:.1f}" fill="{col}"/>')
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
            dr.text((dx, y * S - size * S * 0.80), s, fill=col, font=f,
                    stroke_width=max(1, int(round(size * S * 0.16))),
                    stroke_fill="#FFFFFF")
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
            dr.polygon([(x * S - 6 * S, (y - 13) * S), (x * S + 6 * S, (y - 13) * S),
                        (x * S, (y - 1) * S)], fill=col)
        elif p[0] == "dot":
            _, x, y, col, r = p
            dr.ellipse((x * S - r * S, y * S - r * S, x * S + r * S, y * S + r * S),
                       fill=col)
    img.save(path)


# ================================================================ CLI
def pick(cases: list[dict], kind: str | None, at: str | None):
    cand = [c for c in cases if kind is None or c["kind"] == kind]
    if at:
        want = datetime.strptime(at, "%m-%d %H:%M")
        hit = [c for c in cand
               if (c["trig"].month, c["trig"].day, c["trig"].hour, c["trig"].minute)
               == (want.month, want.day, want.hour, want.minute)]
        cand = hit or cand
    if not cand:
        return None
    # 优先「有回贴（dist>=1）且距离小」—— 这正是要展示的错位；同类取最近一条
    rel = [c for c in cand if c["dist"] >= 1] or cand
    return sorted(rel, key=lambda c: (c["dist"], -c["trig"].timestamp()))[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", nargs="?", default="BTCUSDT")
    ap.add_argument("interval", nargs="?", default="15m")
    ap.add_argument("--kind", default="buy3", help="buy1~3 / sell1~3 / all")
    ap.add_argument("--at", default="", help='触发时间 "MM-DD HH:MM"；留空自动挑')
    ap.add_argument("--bars", type=int, default=88, help="窗口最少多少根K线")
    ap.add_argument("--playback", type=int, default=900, help="回放最近多少根（越大越慢）")
    ap.add_argument("--mode", default=config.BI_ENGINE, help="笔引擎 czsc/refined")
    ap.add_argument("--list", action="store_true", help="只列出候选案例，不画图")
    a = ap.parse_args()

    sym, iv = a.symbol.upper(), a.interval
    bars, cases = collect(sym, iv, a.mode, a.playback)
    if not cases:
        print("没有收集到笔级买卖点信号（可加大 --playback）")
        return 1

    if a.list:
        print(f'{"类型":<7}{"触发":<17}{"标记":<17}{"距离":>4}  {"价格":>11}  锚定笔起')
        for c in sorted(cases, key=lambda x: x["trig"]):
            print(f'{c["kind"]:<7}{c["trig"]:%m-%d %H:%M}    {c["marker"]:%m-%d %H:%M}    '
                  f'{c["dist"]:>4}  {c["px"]:>11.2f}  {c["bi_sdt"]:%m-%d %H:%M}')
        return 0

    case = pick(cases, None if a.kind == "all" else a.kind, a.at or None)
    if case is None:
        kinds = ", ".join(sorted({c["kind"] for c in cases}))
        print(f"没有匹配的 {a.kind}（可选：{kinds}）")
        return 1

    meta, prims = _prims(case, bars, a.bars)
    out_dir = os.path.join(_BASE, "OUT")
    os.makedirs(out_dir, exist_ok=True)
    stamp = f"{sym}_{iv}_{case['kind']}_{case['trig']:%Y%m%d_%H%M}"
    svg = os.path.join(out_dir, f"bi_case_{stamp}.svg")
    png = os.path.join(out_dir, f"bi_case_{stamp}.png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(meta, prims))
    to_png(meta, prims, png)

    print(f'{_CN.get(case["kind"], case["kind"])} | 信号价 {case["px"]:.2f} '
          f'| 触发 {case["trig"]:%m-%d %H:%M} | 标记 {case["marker"]:%m-%d %H:%M} '
          f'| 相差 {case["dist"]} 根')
    print(f'[自证] 触发根区间 [{case["trig_lo"]:.2f}, {case["trig_hi"]:.2f}] '
          f'{"包含" if meta["contains"] else "不包含"} {case["px"]:.2f} → '
          f'{"同根" if meta["contains"] else "回贴"}')
    print(f'[视图] {bars[meta["lo"]].dt:%m-%d %H:%M} ~ {bars[meta["hi"]].dt:%m-%d %H:%M}'
          f'（{meta["hi"] - meta["lo"] + 1} 根）')
    print(f"文件 {svg}")
    print(f"文件 {png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
