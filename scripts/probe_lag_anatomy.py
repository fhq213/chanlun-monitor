"""**引导线跨度的解剖**：那个"极值点"到底是哪一笔的终点？（2026-09-27 用户追问）

用户追问（逻辑很硬）：

> 报出根怎么会在极值点之后呢？按照虚拟笔分型报出的逻辑，要么出现更极值的分型把原先的
> 报出取消，要么就是没有更极值的分型则一直维持原来的报出点，怎么会出现先出极值点后
> 十几根再出报出点呢？

关键在一个容易忽略的事实：**`Segment.end_dt / end_px` 锚在"区间内同向笔的极值笔"上**
（2026-09-26 用户自己定的数据模型，为的是让「段线斜率 ≡ 段方向」恒成立），
而那支极值笔**未必是段的末笔** —— 段完全可能"第 1 笔冲到最高 → 第 2 笔回落 →
第 3 笔再上但没创新高"，此时段的最高点落在**第 1 笔**，而段要等**第 3 笔终点分型**
才成立 ⇒ 报出根天然晚于"那个最高点"十几根。

本脚本对每个段点问三件事：
  1. `end_dt == end_fx_dt` ？（＝ 极值笔就是末笔 → 用户模型下跨度应为 1 根）
  2. 极值笔是成员笔里的第几笔 / 共几笔？
  3. 跨度的构成（极值笔终点 → 末笔终点 → 报出根）

用法：
    .venv/Scripts/python.exe scripts/probe_lag_anatomy.py
    .venv/Scripts/python.exe scripts/probe_lag_anatomy.py --symbols BTCUSDT --top 3
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402
from segment import _bi_dir_up  # noqa: E402

DEF_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT"]
DEF_INTERVALS = ["15m", "1h"]


def one(sym: str, iv: str) -> list[dict]:
    bars = service.get_bars(sym, iv)
    idx = {b.dt: i for i, b in enumerate(bars)}
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    first: dict[tuple, dict] = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        segs, bis = eng.seg_list, eng.bi_list
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if r is None or not getattr(r, "has_signal", False):
                continue
            si = getattr(r, "seg_idx", -1)
            if not (0 <= si < len(segs)):
                continue
            s = segs[si]
            k = (str(r.point_type), str(getattr(s, "start_dt", None)))
            if k in first:
                continue
            i0, i1 = s.bi_indices
            up = str(s.direction).lower().startswith("up")
            memb, ext_j, ext_px = [], i0, None
            for j in range(i0, min(i1, len(bis) - 1) + 1):
                b = bis[j]
                bup = _bi_dir_up(b)
                memb.append((j, bup, b.sdt, b.edt, float(b.high), float(b.low)))
                # 段方向上的极值：向上段比 high、向下段比 low
                v = float(b.high) if up else float(b.low)
                if ext_px is None or (v > ext_px if up else v < ext_px):
                    ext_px, ext_j = v, j
            ie = idx.get(getattr(s, "end_dt", None))
            ifx = idx.get(getattr(s, "end_fx_dt", None))
            first[k] = dict(
                sym=sym, iv=iv, ptype=str(r.point_type), i=i, price=r.signal_price,
                rep_dt=bars[i].dt,
                up=up, n_bi=len(memb), memb=memb,
                ext_pos=ext_j - i0 + 1, ext_j=ext_j, ext_px=ext_px,
                kind=str(getattr(s, "kind", "")),
                prov=bool(getattr(r, "provisional", False)),
                end=ie, end_fx=ifx,
                lag_line=(i - ie) if ie is not None else None,
                lag_rep=(i - ifx) if ifx is not None else None,
                mid=(ifx - ie) if (ie is not None and ifx is not None) else None,
                end_dt=getattr(s, "end_dt", None), end_fx_dt=getattr(s, "end_fx_dt", None),
                seg_start=getattr(s, "start_dt", None),
            )
    return list(first.values())


def _fmt(dt) -> str:
    return f"{dt:%m-%d %H:%M}" if dt is not None else "—"


def window(sym: str, iv: str, target_start, lo: int, hi: int) -> None:
    """打印「极值点 → 报出根」逐根状态：那几根里目标段存在吗？引擎在报什么？

    这一栏回答用户的关键追问："极值点分型都出来了，为什么不当根报？"
    —— 因为**那时那段还没凑齐 3 笔**（`provisional` 活段不足三笔不成段），
    或者笔自身还在等分型确认（`bi_list` 里还没有最后一笔）。
    """
    bars = service.get_bars(sym, iv)
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    print("   逐根窗口（极值点 → 报出根）：")
    print("     时刻          段数  目标段（成员笔 / kind / conf / 末笔终点）"
          "                  背驰类型      卖点结果")
    for i in range(_SEG_REPLAY_WARMUP, min(hi + 1, len(bars))):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        if i < lo:
            continue
        segs = eng.seg_list
        hit = next(((j, s) for j, s in enumerate(segs)
                    if getattr(s, "start_dt", None) == target_start), None)
        if hit is None:
            desc = "（无）"
        else:
            j, s = hit
            i0, i1 = s.bi_indices
            desc = (f"段{j} 笔{i0}..{i1}（{i1 - i0 + 1}笔,{getattr(s, 'kind', '')},"
                    f"conf={int(bool(getattr(s, 'confirmed', False)))},"
                    f"末笔终={_fmt(getattr(s, 'end_fx_dt', None))}）")
        sdiv = eng.check_segment_divergence()
        r = eng.check_segment_sell_point()
        sig = (f"{r.point_type}@{float(r.signal_price or 0):.2f}"
               if getattr(r, "has_signal", False) else "—")
        print(f"     {_fmt(bars[i].dt)}  {len(segs):3}  {desc:46} "
              f"{str(getattr(sdiv, 'div_type', None)) or '—':10} {sig}")
    print()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEF_SYMBOLS))
    ap.add_argument("--intervals", default=",".join(DEF_INTERVALS))
    ap.add_argument("--top", type=int, default=3, help="每个品种打印跨度最大的几条明细")
    ap.add_argument("--window", type=int, default=1,
                    help="其中前 N 条再打印「极值点→报出根」逐根窗口（0=不打印）")
    a = ap.parse_args()

    rows: list[dict] = []
    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            try:
                rows += one(sym, iv)
            except Exception as e:                                    # noqa: BLE001
                print(f"  [skip] {sym} {iv}: {type(e).__name__} {e}")

    if not rows:
        return 1
    same = [x for x in rows if x["mid"] == 0]
    n = len(rows)
    print(f"合计 {n} 个段点 | **极值笔就是末笔**（`end_dt == end_fx_dt`）的：{len(same)}"
          f"（{100.0 * len(same) / n:.0f}%）"
          f" | 极值笔**不是**末笔的：{n - len(same)}（{100.0 * (n - len(same)) / n:.0f}%）")
    lag1 = [x for x in rows if x["lag_line"] == 1]
    print(f"  引导线跨度 = 1 根的：{len(lag1)}（{100.0 * len(lag1) / n:.0f}%）"
          f" → 这就是用户模型说的那种情形（无回撤、一笔走到顶）")
    pos = [x["ext_pos"] for x in rows]
    print(f"  极值笔在成员中的位置：中位第 {statistics.median(pos):.0f} 笔"
          f"（成员笔数中位 {statistics.median([x['n_bi'] for x in rows]):.0f}）")
    print("  ⇒ 跨度大 ≠ 报点晚：是**段内最高点出现在靠前的那一笔**，段还没结束。\n")

    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            sub = [x for x in rows if x["sym"] == sym and x["iv"] == iv
                   and x["lag_line"] is not None]
            sub.sort(key=lambda x: -x["lag_line"])
            for k, x in enumerate(sub[:a.top]):
                print(f"── {x['sym']} {x['iv']} {x['ptype']}　价位 {x['price']:.2f}　"
                      f"锚定段 {_fmt(x['seg_start'])} 起（{x['kind']}，{x['n_bi']} 笔）")
                print(f"   报出根 {_fmt(x['rep_dt'])}　Δ：极值点→末笔终点 {x['mid']} 根"
                      f" ＋ 末笔终点→报出 {x['lag_rep']} 根 ＝ 引导线跨度 {x['lag_line']} 根")
                print(f"   段的极值笔 = 成员第 {x['ext_pos']}/{x['n_bi']} 笔"
                      f"（{'**就是末笔** → 跨度应为 1' if x['mid'] == 0 else '**不是末笔** → 跨度必然大'}"
                      f"）　极值 {x['ext_px']:.2f}")
                for (j, bup, sdt, edt, hi, lo) in x["memb"]:
                    mark = "  ← 极值笔" if j == x["ext_j"] else ""
                    mark += "  ← 末笔" if j == x["memb"][-1][0] else ""
                    print(f"     {'↑' if bup else '↓'} 笔{j} "
                          f"{_fmt(sdt)}→{_fmt(edt)}  高 {hi:.2f} 低 {lo:.2f}{mark}")
                print()
                if k < a.window and x["end"] is not None:
                    window(x["sym"], x["iv"], x["seg_start"], x["end"], x["i"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
