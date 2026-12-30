"""实例图：**出场之后行情走对了** —— 为什么「看图」像赚、「账户」却是亏。

## 为什么需要这张图

用户反馈：随手截图就是两个盈利的卖点。两边都没看错，是**结算口径不同**：

- **看图看的是「全程」** —— 标记画在锚定价（局部极值），而局部极值后面**必然**会朝反方向
  走一段；而卖点被止损（=「作废」的产物）之后，价格常常还会朝信号方向走一大段。
  那一段**看得见、吃不到**，但它占据了图上最大的视觉面积。
- **账户结算的是「到场」** —— 止损/作废那一刻就结算了。

本图把两者画在**同一根K线**上：
  ① 图上标识（锚定价） · ③ 真实入场（触发根收盘） · ④ 止损 −1R 与**出局点 ×**
  ⑤ 出局之后才发生的行情（标注极值与折算 R）——「这段与你无关」

## 数据口径（与长周期回测报告一致）
- K线：`data/backtest_cache/{sym}_{iv}_{n}.json.gz`
- 案例：`data/backtest/trade_rules_trades_*_long.csv`（逐笔，含 `exit_kind`/`bars_held`）
- 出局点用**止损价首次被触及的那根**定位（不直接用 `bars_held`，更稳）

## 版面约定（沿用 draw_entry_gap_case，坑见该文件头）
- 🔴 **所有垫色矩形必须画在蜡烛之前**（PNG 的 rect 是实心填充，画在后面会把K线盖住）。
- 价格刻度放右侧 `[PR, W]`，左侧 `[0, PL]` 留白，避免与行标签撞。
- 底部说明行从 `PB+28` 起，行距 18，故 `H` 放到 648 留 6 行。

用法：
    python scripts/draw_stopout_case.py --list
    python scripts/draw_stopout_case.py --auto
    python scripts/draw_stopout_case.py --sym ETHUSDT --iv 1h --dt 2025-06-20T01:00
"""
from __future__ import annotations

import argparse
import csv
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import draw_entry_gap_case as D  # noqa: E402

from chart import _dt_index, _snap_marker_time  # noqa: E402

# 画布加高：底部要放 6 行说明
D.W, D.H = 700, 648
W, H = D.W, D.H
PL, PR, PT, PB = D.PL, D.PR, D.PT, D.PB
INK, MUT, LINE = D.INK, D.MUT, D.LINE
GOLD, ORANGE, BLUE, RED = D.GOLD, D.ORANGE, D.BLUE, D.RED
DARK = "#7A1F1F"

OUT_DIR = os.path.join(_BASE, "OUT")
MAX_HOURS = {"15m": 48, "1h": 96}
BAR_SEC = {"15m": 900, "1h": 3600}


def _wrap(s: str, size: int, maxw: float) -> list[str]:
    """按估算宽度贪心换行（CJK 按 1.0em、ASCII 按 0.56em，见 `D._est_w`）。"""
    out, cur = [], ""
    for ch in s:
        if cur and D._est_w(cur + ch, size) > maxw:
            out.append(cur)
            cur = ch
        else:
            cur += ch
    if cur:
        out.append(cur)
    return out


def load_cases() -> list[dict]:
    path = D.newest_trades()
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        try:
            out.append({
                "sym": r["sym"], "iv": r["iv"], "dt": r["dt"],
                "kind": r["kind"], "level": r["level"], "side": int(r["side"]),
                "entry": float(r["entry"]), "ref": float(r["ref"]),
                "risk_pct": float(r["risk_pct"]), "R": float(r["R"]),
                "exit_kind": r["exit_kind"], "bars_held": int(r["bars_held"]),
                "hold_h": float(r["hold_h"]),
            })
        except (KeyError, ValueError):
            continue
    return out


def find_exit(bars, i0: int, entry: float, side: int, stop: float, nb: int):
    """止损价首次被触及的那根（同根内不判止盈，保守）。返回 (根号, 是否真被止损)。"""
    for j in range(i0 + 1, min(i0 + nb + 1, len(bars))):
        b = bars[j]
        if side == 1 and float(b.low) <= stop:
            return j, True
        if side == -1 and float(b.high) >= stop:
            return j, True
    return min(i0 + nb, len(bars) - 1), False


def analyse(c: dict, bars):
    dts = [b.dt for b in bars]
    idx = _dt_index(dts)
    i_t = next((k for k, d in enumerate(dts) if d.isoformat() == c["dt"]), None)
    if i_t is None:
        return None
    mk = _snap_marker_time(dts[i_t], c["ref"], bars, idx)
    i_m = next((k for k, d in enumerate(dts) if d == mk), i_t)
    side, e = c["side"], c["entry"]
    risk = e * c["risk_pct"] / 100.0
    stop = e - side * risk
    nb = int(MAX_HOURS[c["iv"]] * 3600 / BAR_SEC[c["iv"]])
    i_x, hit = find_exit(bars, i_t, e, side, stop, nb)
    # 出局之后的行情：找最有利极值（卖点取最低、买点取最高）
    look = 2 * nb
    i_e = min(i_x + look, len(bars) - 1)
    if i_e <= i_x:
        return None
    # 朝信号方向的极值：买点取最高、卖点取最低。
    # ⚠️ 必须用 (px − entry) × side 求有利幅度——写成 (entry − px) × side 会把符号搞反
    #    （实测踩过：卖点图被标成「出局后再涨 = 朝信号方向 +8.7R」）。
    best_i = max(range(i_x + 1, i_e + 1),
                 key=lambda j: ((float(bars[j].low) if side == -1
                                 else float(bars[j].high)) - e) * side)
    px = float(bars[best_i].low) if side == -1 else float(bars[best_i].high)
    post_r = (px - e) * side / risk       # 朝信号方向的幅度（R，正=走对）
    return dict(i_t=i_t, i_m=i_m, i_x=i_x, hit=hit, stop=stop, risk=risk,
                i_best=best_i, best_px=px, post_r=post_r,
                best_lag=best_i - i_x, nb=nb)


# ================================================================ 图元
def build(c: dict, bars, an: dict):
    dts = [b.dt for b in bars]
    n_all = len(dts)
    i_t, i_m, i_x = an["i_t"], an["i_m"], an["i_x"]
    side, e, ref = c["side"], c["entry"], c["ref"]
    stop = an["stop"]

    lo = max(0, i_t - 22)
    hi = min(n_all - 1, max(i_x + 12, an["i_best"] + 6))
    nb = hi - lo + 1
    prices = [float(x) for b in bars[lo:hi + 1] for x in (b.low, b.high)]
    p_lo = min([*prices, e, ref, stop, an["best_px"]])
    p_hi = max([*prices, e, ref, stop])
    pad = (p_hi - p_lo) * 0.08 or 1e-6
    p_lo, p_hi = p_lo - pad, p_hi + pad

    def xs(i):
        return PL + (i - lo + 0.5) * (PR - PL) / nb

    def ys(p):
        return PB - (p - p_lo) / (p_hi - p_lo) * (PB - PT)

    P: list = []
    cny = "卖点" if side == -1 else "买点"

    # ---------- 标题带 ----------
    P.append(("text", 20, 30, "为什么「看图像赚、账户是亏」—— 同一根K线上的两段行情",
              INK, 17, "start"))
    P.append(("text", 20, 52,
              f'{c["sym"]} {c["iv"]}  ·  {c["kind"]}（段级{cny}）  ·  '
              f'触发 {c["dt"][:16].replace("T", " ")} UTC', MUT, 12, "start"))
    P.append(("text", 20, 74,
              f'这笔回测结果 {c["R"]:+.2f}R（止损出局）；但出局之后、价格又朝信号方向走了 '
              f'{an["post_r"]:+.1f}R', DARK, 12, "start"))

    # ---------- 背景层（必须先于蜡烛）----------
    half = (PR - PL) / nb * 0.60
    P.append(("rect", xs(i_t) - half, PT, xs(i_t) + half, PB, "#FBEBD9", None, 0))
    # 出局之后那一段：整段垫灰，视觉上表示「与你无关」
    x_a, x_b = xs(i_x), xs(min(an["i_best"], hi))
    if x_b > x_a:
        P.append(("rect", x_a, PT, x_b, PB, "#EDEDEA", None, 0))

    # ---------- 蜡烛 ----------
    bw = (PR - PL) / nb * 0.62
    for i in range(lo, hi + 1):
        b = bars[i]
        o, cl, h_, l_ = float(b.open), float(b.close), float(b.high), float(b.low)
        y1, y2 = ys(max(o, cl)), ys(min(o, cl))
        P.append(("candle", xs(i), ys(h_), ys(l_), y1, max(y1 + 0.8, y2), bw,
                  cl >= o))

    # ---------- 竖线 ----------
    P.append(("line", xs(i_t), PT, xs(i_t), PB, ORANGE, 1.4, (4, 3)))
    P.append(("line", xs(i_x), PT, xs(i_x), PB, DARK, 1.4, (4, 3)))
    if i_m != i_t:
        P.append(("line", xs(i_m), PT, xs(i_m), PB, GOLD, 1.2, (5, 4)))

    # ---------- 水平线 ----------
    # ⚠️ 标识价与入场价常常只差 0.3%，两条线的标签必须**一上一下**，否则必叠。
    tight = abs(ys(ref) - ys(e)) < 16
    for val, col, lab, dash, wd in ((ref, GOLD, "① 图上标识价", (5, 4), 1.6),
                                    (e, BLUE, "③ 真实入场", None, 1.8),
                                    (stop, RED, "④ 止损 −1R", (4, 4), 1.2)):
        y = ys(val)
        if not (PT - 4 <= y <= PB + 4):
            continue
        P.append(("line", PL, y, PR, y, col, wd, dash))
        dy = -5
        if tight and lab.startswith("③"):
            dy = 15
        elif tight and lab.startswith("①"):
            dy = -6
        P.append(("text", PL + 5, y + dy, f"{lab} {val:.2f}", col, 11, "start"))

    # ---------- 标识箭头 ----------
    P.append(("tri", xs(i_m), ys(ref) + (2 if side == -1 else -2), GOLD,
              side == -1))

    # ---------- 出局点 ×（在止损价上）----------
    x_x, y_x = xs(i_x), ys(stop)
    s = 6.5
    P.append(("line", x_x - s, y_x - s, x_x + s, y_x + s, DARK, 2.4, None))
    P.append(("line", x_x - s, y_x + s, x_x + s, y_x - s, DARK, 2.4, None))
    lab = f'④ 在这里出局 {c["R"]:+.2f}R'
    up = side == -1
    P.append(("text", x_x + 10, y_x + (-14 if up else 20), lab, DARK, 12, "start"))

    # ---------- 出局后的极值 ----------
    x_b = xs(an["i_best"])
    y_b = ys(an["best_px"])
    P.append(("rect", x_b - 4, y_b - 4, x_b + 4, y_b + 4, DARK, None, 0))
    t_lab = (f'⑤ 出局之后才走到这里：{an["best_px"]:.2f}'
             f'（= 朝信号方向 {an["post_r"]:+.1f}R，比出局价多走 '
             f'{an["post_r"] - 1:.1f}R）')
    if x_b + 8 + D._est_w(t_lab, 11) <= PR:
        P.append(("text", x_b + 8, y_b + (20 if up else -8), t_lab, DARK, 11,
                  "start"))
    else:
        P.append(("text", x_b - 8, y_b + (20 if up else -8), t_lab, DARK, 11,
                  "end"))

    # ---------- 顶部行标签 ----------
    P.append(("text", min(max(xs(i_t), PL + 62), PR - 62), PT - 26,
              "② 触发根（信号在这根收盘成立）", ORANGE, 11, "middle"))
    if abs(xs(i_x) - xs(i_t)) > 40:
        P.append(("text", min(max(xs(i_x), PL + 46), PR - 46), PT - 7,
                  "④ 出局根", DARK, 11, "middle"))

    # ---------- 右侧刻度 ----------
    for k in range(5):
        v = p_lo + (p_hi - p_lo) * k / 4
        P.append(("line", PR, ys(v), PR + 4, ys(v), LINE, 1.0, None))
        P.append(("text", PR + 6, ys(v) + 4, f"{v:.2f}", MUT, 10, "start"))

    # ---------- 底部说明 ----------
    # ⚠️ 文字必须**按宽度自动换行**：`_est_w` 估宽（CJK=1.0em、ASCII=0.56em），
    #    否则长句会直接越过右边界被裁掉（实测踩过）。
    tr_lo, tr_hi = float(bars[i_t].low), float(bars[i_t].high)
    inside = tr_lo <= ref <= tr_hi
    top = ('⑤ 那段（灰底）发生在出局**之后**：图上看得见、账户里没有。'
           + (f'标识价 {ref:.2f} 就在触发根区间内 → 同根。' if inside else
              f'标识价 {ref:.2f} 也不在触发根区间 [{tr_lo:.2f}, {tr_hi:.2f}] 内，'
              f'是回贴到 {bars[an["i_m"]].dt.strftime("%m-%d %H:%M")} 的。'))
    f2 = ('全样本 2131 笔止损出局：其中 21.1% 在出局之后确实又走回 +3R，'
          '另外 78.9% 再也没有回来。')
    f3 = ('只放宽止损、止盈目标不动（单位＝原始 R0）：胜率 '
          '33.4%→44.5%→48.1%→49.6%（−1R/−2R/−3R/不止损），但均 R0 = '
          '−0.019→−0.063→−0.088→−0.115 单调变差 ——'
          '「少被打穿」换来的是「每次亏更多」。')
    y = PB + 28
    for s, col in ((top, INK), (f2, MUT), (f3, MUT)):
        for ln in _wrap(s, 11, PR - PL):
            P.append(("text", PL, y, ln, col, 11, "start"))
            y += 18
    P.append(("text", PL, y + 6, "① 标识价 · ② 触发根 · ③ 真实入场 · "
              "④ 出局点（止损 = 「作废」的交易化表达） · ⑤ 出局后才发生的行情",
              ORANGE, 11, "start"))
    return P


def pick_auto(cases, cache):
    """挑一个「出局早、出局后走得远」的段级卖点案例。"""
    best = None
    for c in cases:
        if c["level"] != "seg" or "sell" not in c["kind"]:
            continue
        if c["exit_kind"] != "sl":
            continue
        key = (c["sym"], c["iv"])
        if key not in cache:
            cache[key] = D.load_bars(*key)
        bars = cache[key]
        an = analyse(c, bars)
        if not an or not an["hit"]:
            continue
        if not (2 <= an["i_x"] - an["i_t"] <= 20):
            continue
        if an["best_lag"] > 60 or an["post_r"] < 3:
            continue
        score = an["post_r"] - an["best_lag"] * 0.05
        if best is None or score > best[0]:
            best = (score, c, an)
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sym")
    ap.add_argument("--iv")
    ap.add_argument("--dt")
    ap.add_argument("--auto", action="store_true")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    cases = load_cases()
    cache: dict = {}
    if a.list or a.auto or not a.sym:
        best = pick_auto(cases, cache)
        if not best:
            print("没找到合适案例")
            return 1
        score, c, an = best
        print(f'[自动挑选] {c["sym"]} {c["iv"]} {c["kind"]} {c["dt"][:16]}  '
              f'结果 {c["R"]:+.2f}R  出局于第 {an["i_x"] - an["i_t"]} 根  '
              f'出局后 {an["best_lag"]} 根走到 {an["post_r"]:+.1f}R  (score {score:.1f})')
        if a.list:
            return 0
    else:
        hit = [x for x in cases if x["sym"] == a.sym and x["iv"] == a.iv
               and (a.dt is None or x["dt"].startswith(a.dt))]
        if not hit:
            print("未找到指定案例")
            return 1
        c = hit[0]
        an = analyse(c, D.load_bars(c["sym"], c["iv"]))
        if not an:
            print("无法定位出局点")
            return 1

    bars = D.load_bars(c["sym"], c["iv"])
    prims = build(c, bars, an)
    os.makedirs(OUT_DIR, exist_ok=True)
    tag = f'{c["sym"]}_{c["iv"]}_{c["kind"]}_{c["dt"][:10]}'
    png = os.path.join(OUT_DIR, f"stopout_{tag}.png")
    svg = os.path.join(OUT_DIR, f"stopout_{tag}.svg")
    D.to_png({}, prims, png, scale=2)
    with open(svg, "w", encoding="utf-8") as f:
        f.write(D.to_svg({}, prims))
    print(f"文件 {png}")
    print(f"文件 {svg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
