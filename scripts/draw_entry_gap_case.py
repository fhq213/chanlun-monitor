"""实例图：**买卖点标识 / 触发K线 / 真实入场** 三者的位置关系（真实K线）。

## 为什么要这张图
看图的人会本能地把「**图上那个箭头**」当成「**我买入的价**」。实际不是：
- **标识**画在 `signal_price`（笔的极值 / 锚定段 `end_px`）——那是**过去**某根K线上的价；
- **触发根**是信号真正成立的那根K线（`segment_formed` 档下 = 段成型/分型确立那根）；
- **真实入场**只能是**触发根的收盘价**。

三者依次错开，实测中位要「追」**+0.346%（= 0.254R）**，且 2772 笔里 **2771 笔**
都是朝不利方向追。这张图就是把这 0.25R 画出来。

## 数据口径（与长周期回测报告一致）
- K线：`data/backtest_cache/{sym}_{iv}_{n}.json.gz`（离线、零缺口）
- 案例：`data/backtest/trade_rules_trades_*_long.csv` 的逐笔明细（含 `ref`/`entry`/`risk_pct`）
- 标识落点：`chart._snap_marker_time`（**与线上图表同一条规则**，不是自己另写一套）

## 版面约定（改前先读，避免踩过的坑）
- 🔴 **所有垫色矩形必须画在蜡烛之前**：PNG 渲染器的 `rect` 是**实心填充**，
  画在蜡烛之后会把**触发根那根K线（= 入场K线）整个盖住**（用户实测反馈过）。
  触发根高亮只做「背景垫色 + 一条细竖虚线」，**不要画左右边界竖线**——标识根只隔 1 根，
  多画两条线会把三者搅在一起，分不清哪条是标识根。
- 价格刻度放**左侧**（`PL` 左边），右侧整块留给「追价」标注，否则两者必撞。
- 顶部 3 行说明 + 2 行行标签，故 `PT=138`；`PL/PR` 之间才是K线区。
- 水平线标签：**上面那条线标签放线上、下面那条放线下**，否则两条贴近的线（标识价 vs 入场价，
  常常只差 0.3%）标签会叠在一起。
- 标记箭头方向按方向取：买点（标识价在下方）从上方**向下**指；卖点从下方**向上**指。

用法：
    python scripts/draw_entry_gap_case.py --list
    python scripts/draw_entry_gap_case.py --pick med --level seg
    python scripts/draw_entry_gap_case.py --pick p90 --level bi
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import statistics as st
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from backtest_signals import convert_to_raw_bars  # noqa: E402

from chart import _dt_index, _snap_marker_time  # noqa: E402

W, H = 700, 596
PL, PR, PT, PB = 62, 604, 138, 462      # 绘图区；右侧 [PR, W] 留给刻度与说明
UP, DN = "#A32D2D", "#0F6E56"           # 涨红跌绿（国内习惯）
INK, MUT, LINE = "#2C2C2A", "#5F5E5A", "#B4B2A9"
GOLD, ORANGE, BLUE, RED, GREEN = "#B8860B", "#C25A16", "#1F4E79", "#A32D2D", "#0F6E56"
BAND = "#EFE0C0"

_CACHE = os.path.join(_BASE, "data", "backtest_cache")
_TRADES_DIR = os.path.join(_BASE, "data", "backtest")
_IVN = {"1h": 17520, "15m": 35040}


# ================================================================ 数据
def newest_trades() -> str:
    fs = sorted(f for f in os.listdir(_TRADES_DIR)
                if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))
    if not fs:
        raise SystemExit("找不到逐笔明细 CSV（先跑 backtest_trade_rules_long.py）")
    return os.path.join(_TRADES_DIR, fs[-1])


def load_cases() -> list[dict]:
    with open(newest_trades(), encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        try:
            out.append({
                "sym": r["sym"], "iv": r["iv"], "dt": r["dt"],
                "kind": r["kind"], "level": r["level"],
                "side": int(r["side"]), "entry": float(r["entry"]),
                "ref": float(r["ref"]), "risk_pct": float(r["risk_pct"]),
                "R": float(r["R"]),
            })
        except (KeyError, ValueError):
            continue
    return out


def load_bars(sym: str, iv: str):
    n = _IVN.get(iv, 2500)
    p = os.path.join(_CACHE, f"{sym}_{iv}_{n}.json.gz")
    if not os.path.exists(p):
        cand = [f for f in os.listdir(_CACHE) if f.startswith(f"{sym}_{iv}_")]
        if not cand:
            raise SystemExit(f"缺少缓存 {p}")
        p = os.path.join(_CACHE, sorted(cand)[-1])
    with gzip.open(p, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return convert_to_raw_bars(raw, sym, iv)


def gap_pct(c: dict) -> float:
    return (c["entry"] - c["ref"]) * c["side"] / c["ref"] * 100.0


def gap_R(c: dict) -> float:
    return (c["entry"] - c["ref"]) * c["side"] / (c["entry"] * c["risk_pct"] / 100.0)


def _est_w(s: str, size: int) -> float:
    return sum((1.0 if ord(ch) > 0x2E80 else 0.56) for ch in s) * size


# ================================================================ 图元
def build(c: dict, bars, n_bars: int = 64):
    dts = [b.dt for b in bars]
    n_all = len(dts)
    idx_of = _dt_index(dts)
    i_t = next((k for k, d in enumerate(dts) if d.isoformat() == c["dt"]), None)
    if i_t is None:
        raise SystemExit(f'触发根 {c["dt"]} 不在K线序列里')
    marker_dt = _snap_marker_time(dts[i_t], c["ref"], bars, idx_of)
    i_m = next((k for k, d in enumerate(dts) if d == marker_dt), i_t)

    side, e, ref = c["side"], c["entry"], c["ref"]
    risk = e * c["risk_pct"] / 100.0
    stop, tp = e - side * risk, e + side * 3 * risk
    gp, gr = gap_pct(c), gap_R(c)

    # 视野：触发根放在 ~70% 处，右侧留出建仓后的走势
    lo = max(0, i_t - int(n_bars * 0.70))
    hi = min(n_all - 1, i_t + max(10, int(n_bars * 0.30)))
    nb = hi - lo + 1
    prices = [float(x) for b in bars[lo:hi + 1] for x in (b.low, b.high)]
    p_lo = min([*prices, e, ref, stop])
    p_hi = max([*prices, e, ref])
    pad = (p_hi - p_lo) * 0.09 or 1e-6
    p_lo, p_hi = p_lo - pad, p_hi + pad

    def xs(i):
        return PL + (i - lo + 0.5) * (PR - PL) / nb

    def ys(p):
        return PB - (p - p_lo) / (p_hi - p_lo) * (PB - PT)

    x_t, x_m = xs(i_t), xs(i_m)
    P: list = []

    # ---------- 标题带（3 行，截止 y≈84，PT=138 起是行标签）----------
    P.append(("text", 20, 30, "买卖点标识 · 触发K线 · 真实入场 —— 三者的位置关系",
              INK, 17, "start"))
    P.append(("text", 20, 52,
              f'{c["sym"]} {c["iv"]}  ·  {c["kind"]}  ·  '
              f'触发 {c["dt"][:16].replace("T", " ")} UTC', MUT, 12, "start"))
    P.append(("text", 20, 74,
              f'图上标识在锚定价 {ref:.2f}，真正能成交的是触发根收盘 {e:.2f}，'
              f'相差 {gp:+.3f}%（{gr:+.3f}R）', ORANGE, 12, "start"))

    # ---------- 背景层：差距带 + 触发根高亮 ----------
    # 🔴 必须画在**蜡烛之前**：PNG 渲染器的 rect 是**实心填充**，
    #    画在蜡烛之后会把触发根那根K线（= 入场K线）整个盖住（用户实测反馈）。
    #    这里只做背景垫色，轮廓与竖线留到蜡烛之后用细线补。
    half = (PR - PL) / nb * 0.60
    P.append(("rect", x_t - half, PT, x_t + half, PB, "#FBEBD9", None, 0))
    P.append(("rect", min(x_m, x_t) - 4, ys(max(e, ref)), max(x_m, x_t) + 4,
              ys(min(e, ref)), BAND, None, 0))

    # ---------- 蜡烛 ----------
    bw = (PR - PL) / nb * 0.62
    for i in range(lo, hi + 1):
        b = bars[i]
        o, cl, hi_, lo_ = float(b.open), float(b.close), float(b.high), float(b.low)
        y1, y2 = ys(max(o, cl)), ys(min(o, cl))
        P.append(("candle", xs(i), ys(hi_), ys(lo_), y1, max(y1 + 0.8, y2), bw,
                  cl >= o))

    # ---------- 触发根 / 标识根：细竖线（在蜡烛之上，但足够细，不遮挡K线实体）----------
    # ⚠️ 标识根与触发根**只隔 1 根**（实测中位），两条竖线必然贴近 ⇒
    #    · 不再画「橙带左右边界线」（垫色已经表达了范围，多画只会把两条线搅在一起）；
    #    · 标识根改用**金色**（与 ① 同色），与橙色触发根一眼可分。
    P.append(("line", x_t, PT, x_t, PB, ORANGE, 1.4, (4, 3)))
    P.append(("line", x_m, PT, x_m, PB, GOLD, 1.4, (5, 4)))

    # ---------- 水平线（标签：上线放线上、下线放下）----------
    lines = [(e, BLUE, "③ 真实入场", None, 1.7),
             (ref, GOLD, "① 图上标识价", (5, 4), 1.7),
             (stop, RED, "止损 −1R", (4, 4), 1.1)]
    tp_visible = PT - 4 <= ys(tp) <= PB + 4
    if tp_visible:
        lines.append((tp, GREEN, "止盈 +3R", (4, 4), 1.1))
    for val, col, lab, dash, wd in lines:
        y = ys(val)
        if not (PT - 4 <= y <= PB + 4):
            continue
        P.append(("line", PL, y, PR, y, col, wd, dash))
        P.append(("text", PL + 5, y - 5, f"{lab} {val:.2f}", col, 11, "start"))

    # ---------- 双向尺寸标注（标识价 ↔ 入场价）----------
    # 标注文字**不放箭头上**（那里必然压K线）→ 用引线引到右上角空白区
    x_d = min(x_t + 14, PR - 8)
    y_a, y_b = ys(ref), ys(e)
    P.append(("line", x_m + 5, y_a, x_d, y_a, GOLD, 1.0, (3, 3)))
    P.append(("line", x_t, y_b, x_d, y_b, BLUE, 1.0, (3, 3)))
    if abs(y_a - y_b) > 6:
        P.append(("line", x_d, y_a, x_d, y_b, INK, 1.3, None))
        for yy in (y_a, y_b):
            P.append(("line", x_d - 4, yy, x_d + 4, yy, INK, 1.3, None))
    ymid = (y_a + y_b) / 2
    x_lead = x_d + 18
    P.append(("line", x_d, ymid, x_lead, ymid, LINE, 1.0, None))
    P.append(("line", x_lead, ymid, x_lead, PT + 50, LINE, 1.0, (3, 3)))
    P.append(("text", x_lead + 5, PT + 32, f"①→③ 追价 {gp:+.3f}%", ORANGE, 11,
              "start"))
    P.append(("text", x_lead + 5, PT + 48, f"= {gr:+.3f}R", ORANGE, 11, "start"))

    # ---------- 标识箭头（买点向下指、卖点向上指）----------
    if side == 1:                        # 买点：标识价在下，从上方往下指
        P.append(("tri", x_m, ys(ref) - 2, GOLD, False))
    else:                                # 卖点：标识价在上，从下方往上指
        P.append(("tri", x_m, ys(ref) + 2, GOLD, True))

    # ---------- 顶部行标签（② 单独一行；①/③ 同一行但一左一右）----------
    P.append(("text", min(max(x_t, PL + 60), PR - 60), PT - 26,
              "② 触发根：信号在这一根收盘才成立", ORANGE, 11, "middle"))
    lm = f'① 标识落点（{i_t - i_m} 根前）'
    if x_m - 6 - _est_w(lm, 11) >= PL:
        P.append(("text", x_m - 6, PT - 7, lm, GOLD, 11, "end"))
    else:
        P.append(("text", x_m + 6, PT - 7, lm, GOLD, 11, "start"))
    rl = "③ 真实入场 = 此根收盘"
    if x_t + 6 + _est_w(rl, 11) <= PR:
        P.append(("text", x_t + 6, PT - 7, rl, BLUE, 11, "start"))
    else:
        P.append(("text", x_t - 6, PT - 7, rl, BLUE, 11, "end"))

    # ---------- 右侧价格刻度（左移不了就跟K线区右边界对齐）----------
    for k in range(5):
        v = p_lo + (p_hi - p_lo) * k / 4
        P.append(("line", PR, ys(v), PR + 4, ys(v), LINE, 1.0, None))
        P.append(("text", PR + 6, ys(v) + 4, f"{v:.2f}", MUT, 10, "start"))

    # ---------- 底部说明 ----------
    tr_lo, tr_hi = float(bars[i_t].low), float(bars[i_t].high)
    contains = tr_lo <= ref <= tr_hi
    if contains:
        proof = f"自证：标识价 {ref:.2f} 落在触发根区间 [{tr_lo:.2f}, {tr_hi:.2f}] 内 → 同根"
    else:
        proof = (f"自证：标识价 {ref:.2f} 不在触发根区间 [{tr_lo:.2f}, {tr_hi:.2f}] 内 "
                 f"→ 向前回贴到 {bars[i_m].dt.strftime('%m-%d %H:%M')}")
    P.append(("text", PL, PB + 28, proof, INK, 11, "start"))
    P.append(("text", PL, PB + 48,
              "金色虚线＋箭头＝图上标识（锚定价） · 橙带＝触发根 · "
              "蓝色＝真实入场（触发根收盘）", MUT, 11, "start"))
    P.append(("text", PL, PB + 68,
              f'该笔回测结果 {c["R"]:+.2f}R · 1R = {risk:.4f}（{c["risk_pct"]:.3f}%） · '
              f'止损 {stop:.2f} · 止盈 +3R {tp:.2f}'
              f'{"（图中绿虚线）" if tp_visible else "（视野外，未画）"}',
              MUT, 11, "start"))
    P.append(("text", PL, PB + 88,
              "全样本 2772 笔：标识根→触发根中位只差 1 根（97.3% 在 3 根内）",
              ORANGE, 11, "start"))
    P.append(("text", PL, PB + 106,
              "但标识价从不落在触发根那根里；追价中位 +0.346%（0.254R）。",
              ORANGE, 11, "start"))
    meta = dict(kind=c["kind"], i_t=i_t, i_m=i_m, gap_p=gp, gap_r=gr,
                contains=contains, lo=lo, hi=hi, nb=nb, sym=c["sym"], iv=c["iv"])
    return meta, P


# ================================================================ 渲染器
def to_svg(meta, prims) -> str:
    o = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
         f'xmlns="http://www.w3.org/2000/svg">']
    o.append('<title>买卖点标识 / 触发K线 / 真实入场 —— 三者位置关系（真实K线）</title>')
    o.append('<desc>金色为图上标识所在的锚定价，橙色竖带为触发根，蓝色为触发根收盘价即真实入场价。</desc>')
    o.append(f'<rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF"/>')
    up_d, dn_d = [], []
    for p in prims:
        if p[0] == "text":
            _, x, y, s, col, size, anc = p
            esc = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            o.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{col}" '
                     f'font-family="Microsoft YaHei,SimHei,sans-serif" '
                     f'text-anchor="{anc}" paint-order="stroke" stroke="#FFFFFF" '
                     f'stroke-width="{size * 0.22:.1f}" stroke-linejoin="round">{esc}</text>')
        elif p[0] == "line":
            _, x1, y1, x2, y2, col, wdt, dash = p
            da = f' stroke-dasharray="{dash[0]} {dash[1]}"' if dash else ""
            o.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="{col}" stroke-width="{wdt}"{da}/>')
        elif p[0] == "rect":
            _, x1, y1, x2, y2, fill, outline, wd = p
            st_ = f' stroke="{outline}" stroke-width="{wd}"' if outline else ""
            o.append(f'<rect x="{x1:.1f}" y="{y1:.1f}" width="{max(0.1, x2 - x1):.1f}" '
                     f'height="{max(0.1, y2 - y1):.1f}" fill="{fill}"{st_} '
                     f'fill-opacity="0.6"/>')
        elif p[0] == "candle":
            _, x, yh, yl, y1, y2, bwc, up = p
            d = up_d if up else dn_d
            d.append(f"M{x:.1f} {yh:.1f}V{yl:.1f}")
            d.append(f"M{x - bwc / 2:.1f} {y1:.1f}h{bwc:.2f}v{max(0.8, y2 - y1):.2f}"
                     f"h-{bwc:.2f}Z")
        elif p[0] == "tri":
            _, x, y, col, up = p
            ty = y + 9 if up else y - 9
            o.append(f'<polygon points="{x - 4.5:.1f},{ty:.1f} {x + 4.5:.1f},{ty:.1f} '
                     f'{x:.1f},{y:.1f}" fill="{col}"/>')
    o.append(f'<path d="{"".join(up_d)}" stroke="{UP}" fill="{UP}" stroke-width="1"/>')
    o.append(f'<path d="{"".join(dn_d)}" stroke="{DN}" fill="{DN}" stroke-width="1"/>')
    o.append('</svg>')
    return "\n".join(o)


def _dashed(dr, x1, y1, x2, y2, col, w, on):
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

    fp = next((p for p in (r"C:\Windows\Fonts\msyh.ttc",
                           r"C:\Windows\Fonts\simhei.ttf") if os.path.exists(p)), None)
    cache: dict[int, object] = {}

    def F(sz):
        if sz not in cache:
            cache[sz] = (ImageFont.truetype(fp, sz * scale) if fp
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
        elif p[0] == "rect":
            _, x1, y1, x2, y2, fill, outline, wd = p
            dr.rectangle((x1 * S, y1 * S, x2 * S, y2 * S), fill=fill,
                         outline=outline, width=max(1, int(round(wd * S))))
        elif p[0] == "candle":
            _, x, yh, yl, y1, y2, bwc, up = p
            col = UP if up else DN
            dr.line((x * S, yh * S, x * S, yl * S), fill=col,
                    width=max(1, int(round(bwc * S * 0.30))))
            dr.rectangle((x * S - bwc * S / 2, y1 * S, x * S + bwc * S / 2,
                          max(y1 * S + 1, y2 * S)), fill=col)
        elif p[0] == "tri":
            _, x, y, col, up = p
            ty = y + 9 if up else y - 9
            dr.polygon([(x * S - 4.5 * S, ty * S), (x * S + 4.5 * S, ty * S),
                        (x * S, y * S)], fill=col)
    img.save(path)


# ================================================================ CLI
def pick(cases: list[dict], which: str) -> dict | None:
    cand = [c for c in cases if abs(gap_R(c)) < 3]
    if not cand:
        return None
    cand.sort(key=lambda c: gap_R(c))
    k = {"idx": 0, "med": len(cand) // 2, "p75": int(len(cand) * 0.75),
         "p90": int(len(cand) * 0.90)}.get(which, len(cand) // 2)
    return cand[min(k, len(cand) - 1)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pick", default="med", choices=("med", "p75", "p90", "idx"))
    ap.add_argument("--level", default="", choices=("", "bi", "seg"))
    ap.add_argument("--bars", type=int, default=64)
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    allc = load_cases()
    print(f"[样本] {len(allc)} 笔 | 追价中位 {st.median([gap_R(c) for c in allc]):+.3f}R"
          f" | 中位% {st.median([gap_pct(c) for c in allc]):+.3f}%")
    lvl = a.level or None
    cases = [c for c in allc if lvl is None or c["level"] == lvl]
    have = [c for c in cases if os.path.exists(
        os.path.join(_CACHE, f'{c["sym"]}_{c["iv"]}_{_IVN.get(c["iv"], 2500)}.json.gz'))]

    if a.list:
        have.sort(key=lambda c: gap_R(c))
        print(f'{"#":>5} {"品种":<11}{"周期":<5}{"类型":<11}{"触发":<18}'
              f'{"标识价":>11}{"入场价":>11}{"追价R":>8}{"追价%":>8}')
        for k in (0, len(have) // 4, len(have) // 2, int(len(have) * 0.75),
                  int(len(have) * 0.9), len(have) - 1):
            c = have[k]
            print(f'{k:>5} {c["sym"]:<11}{c["iv"]:<5}{c["kind"]:<11}'
                  f'{c["dt"][:16]:<18}{c["ref"]:>11.2f}{c["entry"]:>11.2f}'
                  f'{gap_R(c):>8.3f}{gap_pct(c):>8.3f}')
        return 0

    # 按目标分位取候选，但要求触发根**右侧还有 ≥10 根**（否则看不到建仓后的走势）
    have.sort(key=lambda c: gap_R(c))
    start = {"idx": 0, "med": len(have) // 2, "p75": int(len(have) * 0.75),
             "p90": int(len(have) * 0.90)}.get(a.pick, len(have) // 2)
    case, bars = None, None
    barmap: dict[tuple, object] = {}
    for step in range(0, 120):
        k = start + step
        if k >= len(have):
            break
        cand = have[k]
        key = (cand["sym"], cand["iv"])
        if key not in barmap:
            barmap[key] = load_bars(*key)
        cb = barmap[key]
        i_t = next((j for j, b in enumerate(cb) if b.dt.isoformat() == cand["dt"]), None)
        if i_t is not None and i_t + 10 <= len(cb) - 1:
            case, bars = cand, cb
            break
    if case is None:
        print("没有可用案例（右侧留白不足）")
        return 1
    meta, prims = build(case, bars, a.bars)

    out = os.path.join(_BASE, "OUT")
    os.makedirs(out, exist_ok=True)
    stamp = f'{case["sym"]}_{case["iv"]}_{case["kind"]}_{a.pick}_{case["dt"][:10]}'
    svg = os.path.join(out, f"entry_gap_{stamp}.svg")
    png = os.path.join(out, f"entry_gap_{stamp}.png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(meta, prims))
    to_png(meta, prims, png)

    print(f'[案例] {case["sym"]} {case["iv"]} {case["kind"]} | 标识价 {case["ref"]:.2f} '
          f'| 入场价 {case["entry"]:.2f} | 追价 {gap_pct(case):+.3f}% '
          f'({gap_R(case):+.3f}R) | 标的根数差 {meta["i_t"] - meta["i_m"]} 根')
    print(f'[自证] 标识价 {case["ref"]:.2f} 在触发根 '
          f'[{float(bars[meta["i_t"]].low):.2f}, {float(bars[meta["i_t"]].high):.2f}] 内？'
          f'{"是" if meta["contains"] else "否 → 回贴到标识根"}')
    print(f"文件 {png}")
    print(f"文件 {svg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
