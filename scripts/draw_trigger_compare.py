"""画**触发档位对比**的实例K线图：现状(`reversed_bi`) vs 新档(`segment_formed`)。

与 `draw_seg_point_case.py` 的区别：那张图画"一个段点的内部依据"；
这张图画"**同一个段端点，两档分别在哪一刻才报警**"——用于直观评价提前量与其代价。

图上：
  · 真实K线
  · 锚定段结构线（黑虚线＝该段在**最终结构里仍存在**；灰虚线＝**事后已不存在**）
  · 段覆盖的笔（紫）
  · 标记三角 = 该段点报出时的位置与价位（= 面板上那个标记）
  · **橙色竖虚线** = 现状档的产出时刻；**绿色竖虚线** = 新档的产出时刻
  · 两线之间 = 提前量（根）；现状档没有该点则只画绿线并标注「新增」

用法：
    .venv/Scripts/python.exe scripts/draw_trigger_compare.py BTCUSDT 15m "09-19 01:00"
    .venv/Scripts/python.exe scripts/draw_trigger_compare.py BTCUSDT 15m "09-16 07:00"
    .venv/Scripts/python.exe scripts/draw_trigger_compare.py BTCUSDT 15m      # 取提前量最大者
输出 `OUT/trig_cmp_<SYM>_<IV>_<stamp>.svg|png`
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

from draw_seg_point_case import (  # noqa: E402
    INK,
    LINE,
    MUT,
    PB,
    PL,
    PR,
    PT,
    VIOLET,
    H,
    to_png,
    to_svg,
)
from probe_seg_point import _CN, _replay  # noqa: E402

import config  # noqa: E402
from chartapi import service  # noqa: E402
from segment import _bi_dir_up  # noqa: E402

ORANGE = "#993C1D"      # 现状档
GREEN = "#0F6E56"       # 新档


def _key(rec) -> tuple:
    return (rec["kind"], str(getattr(rec["res"], "seg_start_dt", None)))


def _replay_both(sym: str, iv: str, bars):
    """两档各回放一次（`probe_seg_point._replay` 保留 segs/bis/res 快照）。"""
    out = {}
    for trig in ("reversed_bi", "segment_formed"):
        config.SEG_BP_TRIGGER = trig
        pts, eng = _replay(sym, iv, bars)
        out[trig] = ({_key(r): r for r in pts}, eng)
    config.SEG_BP_TRIGGER = "reversed_bi"        # 还原
    return out["reversed_bi"], out["segment_formed"]


def _pick(old: dict, new: dict, at: str):
    both, _extra = set(old) & set(new), set(new) - set(old)
    if at:
        want = datetime.strptime(at, "%m-%d %H:%M")
        for k in sorted(set(old) | set(new), key=lambda k: new[k]["at"]):
            d = new[k]["at"]
            if (d.month, d.day, d.hour, d.minute) == (want.month, want.day, want.hour, want.minute):
                return k
            s = str(k[1])                     # 锚定段起点字符串，形如 "2026-09-19 01:00:00"
            if s[5:16] == at or s[:16] == at:  # 同时接受 "MM-DD HH:MM" 与完整 "YYYY-MM-DD HH:MM"
                return k
        return None
    if not both:
        return None
    return max(both, key=lambda k: old[k]["prod_i"] - new[k]["prod_i"])


def build(sym: str, iv: str, at: str):
    bars = service.get_bars(sym, iv)
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    (old, eng), (new, _eng2) = _replay_both(sym, iv, bars)
    key = _pick(old, new, at)
    if key is None:
        return None, None

    rec = new[key]
    is_extra = key not in old
    adv = 0 if is_extra else old[key]["prod_i"] - rec["prod_i"]
    seg = rec["segs"][rec["si"]]

    # 最终结构里该 (start_dt) 的段是否还在 → 决定结构线颜色
    alive = {str(s.start_dt) for s in eng.seg_list}
    final_seg = next((s for s in eng.seg_list if str(s.start_dt) == key[1]), None)
    show_seg = final_seg or seg
    show_bis = (list(eng.bi_list)[final_seg.bi_indices[0]:final_seg.bi_indices[1] + 1]
                if final_seg else rec["bis"][seg.bi_indices[0]:seg.bi_indices[1] + 1])
    still = key[1] in alive
    old_at = None if is_extra else old[key]["at"]

    core = [idx_of.get(show_seg.start_dt), idx_of.get(show_seg.end_dt), rec["prod_i"]]
    if old_at:
        core.append(idx_of.get(old_at))
    core = [c for c in core if c is not None]
    lo = max(0, min(core) - 14)
    hi = min(len(bars) - 1, max(core) + 14)
    win = bars[lo:hi + 1]
    n = len(win)
    xs = lambda i: PL + i * (PR - PL) / max(1, n - 1)                  # noqa: E731
    pmin = min(float(b.low) for b in win)
    pmax = max(float(b.high) for b in win)
    sp = max(pmax - pmin, 1e-9)
    pmin -= sp * 0.07
    pmax += sp * 0.07
    ys = lambda p: PB - (float(p) - pmin) / (pmax - pmin) * (PB - PT)    # noqa: E731

    P: list[tuple] = []
    kind_cn = _CN.get(str(key[0]), str(key[0]))
    # 标题保持短 —— 右上角还要放「该段事后不存在」的警告，长了会撞（实测撞过）
    P.append(("text", 40, 26, f"{config.BI_ENGINE} · {sym} {iv} · {kind_cn} 触发档位对比",
              INK, 14, "start"))
    if not still:
        P.append(("text", PR, 26, "注意：该锚定段事后已被重画、不存在了", ORANGE, 12, "end"))
    for frac in (0.0, 0.5, 1.0):
        p = pmin + frac * (pmax - pmin)
        yy = ys(p)
        P.append(("line", PL, yy, PR, yy, LINE, 0.5, (2, 4)))
        P.append(("text", PL - 6, yy + 4, f"{p:.0f}", MUT, 11, "end"))

    step = (PR - PL) / max(1, n)
    bw = max(1.2, step * 0.62)
    for i, b in enumerate(win):
        x = xs(i)
        P.append(("candle", x, ys(b.high), ys(b.low),
                  ys(max(float(b.open), float(b.close))),
                  ys(min(float(b.open), float(b.close))), bw,
                  float(b.close) >= float(b.open)))
    for bi in show_bis:
        up = _bi_dir_up(bi)
        p0 = float(bi.low) if up else float(bi.high)
        p1 = float(bi.high) if up else float(bi.low)
        P.append(("line", xs(idx_of[bi.sdt] - lo), ys(p0), xs(idx_of[bi.edt] - lo), ys(p1),
                  VIOLET, 1.6, None))
    P.append(("line", xs(idx_of[show_seg.start_dt] - lo), ys(show_seg.start_px),
              xs(idx_of[show_seg.end_dt] - lo), ys(show_seg.end_px),
              INK if still else "#888780", 2, (6, 3)))

    price = getattr(rec["res"], "signal_price", 0)
    mx, my = xs(idx_of[seg.end_dt] - lo), ys(price)
    P.append(("tri", mx, my, INK))
    P.append(("line", mx, my - 12, mx, PT + 18, MUT, 0.8, (2, 3)))
    P.append(("text", PR, PT + 12, f"标记 {seg.end_dt:%m-%d %H:%M} @ {price:.2f}", INK, 12, "end"))

    yb = PB + 32
    nx = xs(rec["prod_i"] - lo)
    _ty_new, _ty_old = PT - 8, PT - 8        # 标签基线与绘图区留 8px
    P.append(("line", nx, PT - 2, nx, PB, GREEN, 2, (5, 3)))
    if old_at:
        ox = xs(idx_of[old_at] - lo)
        # ⚠️ 两次触发靠得近时标签会叠在一起 → 错开一行（实测提前量小的时候必现）
        if abs(nx - ox) < 110:
            _ty_new, _ty_old = PT - 22, PT - 8
        P.append(("line", ox, PT - 2, ox, PB, ORANGE, 1.6, (4, 3)))
        P.append(("text", ox, _ty_old, f"现状 {old_at:%m-%d %H:%M}", ORANGE, 11, "middle"))
        P.append(("line", nx, yb, ox, yb, ORANGE, 1, None))
        for xx in (nx, ox):
            P.append(("line", xx, yb - 5, xx, yb + 5, ORANGE, 1, None))
        P.append(("text", (nx + ox) / 2, yb + 19, f"提前 {adv} 根K线", ORANGE, 12, "middle"))
    else:
        P.append(("text", nx + 8, yb + 6, "现状档不会报此点（本点是新增）", ORANGE, 12, "start"))
    P.append(("text", nx, _ty_new, f'新档 {rec["at"]:%m-%d %H:%M}', GREEN, 11, "middle"))

    P.append(("text", PL, H - 30,
              f"紫线＝锚定段覆盖的笔；黑虚线＝该段**最终**的结构起止（灰＝该段事后不存在）；"
              f"锚定段起点 {key[1][5:16]}", MUT, 11, "start"))
    tail = "本点是新增" if is_extra else f"本点提前 {adv} 根"
    P.append(("text", PL, H - 12,
              f"现状档 reversed_bi＝等反向笔走完；新档 segment_formed＝段成型即报（{tail}）",
              MUT, 11, "start"))
    meta = dict(kind=kind_cn, adv=adv, is_extra=is_extra, alive=still,
                price=price, at=f"{rec['at']:%m-%d %H:%M}",
                old_at=(f"{old_at:%m-%d %H:%M}" if old_at else "—"),
                stamp=f"{rec['at']:%Y%m%d_%H%M}")
    return meta, P


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("at", nargs="?", default="", help='锚定段起点或产出时间 "MM-DD HH:MM"；留空取提前量最大者')
    a = ap.parse_args()
    meta, prims = build(a.symbol.upper(), a.interval, a.at)
    if meta is None:
        print("❌ 没找到符合条件的段点（试换时间/品种）")
        return 1
    out = os.path.join(_BASE, "OUT")
    os.makedirs(out, exist_ok=True)
    stamp = f"{a.symbol.upper()}_{a.interval}_{meta['stamp']}"
    svg = os.path.join(out, f"trig_cmp_{stamp}.svg")
    png = os.path.join(out, f"trig_cmp_{stamp}.png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(meta, prims))
    to_png(meta, prims, png)
    tail = "（新增点：现状档不会报）" if meta["is_extra"] else f"提前 {meta['adv']} 根"
    print(f"{meta['kind']}  标记 {meta['price']:.2f}")
    print(f"  新档产出 {meta['at']}   现状档产出 {meta['old_at']}   {tail}")
    print(f"  锚定段事后是否仍存在: {meta['alive']}")
    print(f"📄 {svg}\n📄 {png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
