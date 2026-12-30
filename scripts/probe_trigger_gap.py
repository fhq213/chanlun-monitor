"""**触发档位时间差探查**：新档（`segment_formed`）比旧档（`reversed_bi`）到底早多少？

四联过程图要选样本，就得先知道两个「事件时刻」的分布：
  · `gap1 = t2 − t1` —— 虚线段诞生 → 新档报点（理论上 0：段成型即报）
  · `gap2 = t3 − t2` —— 新档报点 → 旧档报点（= 反向笔走完耗掉的根数，即"提前量"）

用法：
    .venv/Scripts/python.exe scripts/probe_trigger_gap.py
    .venv/Scripts/python.exe scripts/probe_trigger_gap.py --symbols BTCUSDT,SOLUSDT --intervals 15m,1h

输出：按 `gap2` 降序的表（提前量最大的样本最有教学价值），以及两列分布统计。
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

from draw_trigger_sequence import _CN, _events  # noqa: E402

from chartapi import service  # noqa: E402

DEF_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
               "DOGEUSDT", "LINKUSDT", "AVAXUSDT", "LTCUSDT", "ADAUSDT"]
DEF_INTERVALS = ["15m", "1h", "4h"]


def one(sym: str, iv: str) -> list[dict]:
    bars = service.get_bars(sym, iv)
    f_new, born, _conf, _sdts = _events(sym, iv, bars, "segment_formed")
    f_old, _b2, _c2, _d2 = _events(sym, iv, bars, "reversed_bi")
    # ⚠️ 同一根锚定段上引擎可能产出**多个类型**（三卖先报、二卖后报…），且
    #     `check_segment_*_point()` 每根只返回一个（优先级 一 → 三 → 二）。
    #     所以按「类型」算延迟会把"优先级排队"误读成"卡住了"。
    #     这里额外按「锚定段」算一次 first-report —— 那才是用户真正收到提醒的时刻。
    anchor_first: dict[str, int] = {}
    for k, i in f_new.items():
        sd = k[1]
        anchor_first[sd] = min(anchor_first.get(sd, i), i)
    n_types: dict[str, int] = {}
    for k in f_new:
        n_types[k[1]] = n_types.get(k[1], 0) + 1
    out = []
    for k in sorted(set(f_new) & set(f_old), key=lambda k: f_new[k]):
        t2, t3 = f_new[k], f_old[k]
        t1 = born.get(k[1], t2)
        af = anchor_first.get(k[1], t2)
        out.append(dict(sym=sym, iv=iv, kind=k[0], seg=k[1], t1=t1, t2=t2, t3=t3,
                        gap1=t2 - t1, gap2=t3 - t2,
                        n_types=n_types.get(k[1], 1),
                        gap1_anchor=af - t1,
                        anchor_first_idx=af,
                        is_anchor_first=(af == t2),
                        at1=f"{bars[t1].dt:%m-%d %H:%M}",
                        at2=f"{bars[t2].dt:%m-%d %H:%M}",
                        at3=f"{bars[t3].dt:%m-%d %H:%M}"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEF_SYMBOLS))
    ap.add_argument("--intervals", default=",".join(DEF_INTERVALS))
    ap.add_argument("--top", type=int, default=40)
    a = ap.parse_args()

    rows: list[dict] = []
    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            try:
                r = one(sym, iv)
            except Exception as e:                                    # noqa: BLE001
                print(f"  [skip] {sym} {iv}: {type(e).__name__} {e}")
                continue
            print(f"  {sym:9} {iv:4}  两档共有段点 {len(r):3} 个")
            rows += r

    if not rows:
        print("没有样本")
        return 1
    rows.sort(key=lambda r: -r["gap2"])
    print(f"\n{'品种':9} {'周期':4} {'类型':8} {'锚定段起点':12} "
          f"{'①虚线段诞生':12} {'②新档':12} {'③旧档':12} {'gap1':>5} {'gap2':>5} "
          f"{'段上类型数':>6} {'段首次报':>6}")
    for r in rows[:a.top]:
        print(f"{r['sym']:9} {r['iv']:4} {_CN.get(str(r['kind']), r['kind']):8} "
              f"{r['seg'][5:16]:12} {r['at1']:12} {r['at2']:12} {r['at3']:12} "
              f"{r['gap1']:>5} {r['gap2']:>5} {r['n_types']:>6} "
              f"{(str(r['gap1_anchor']) + ('✓' if r['is_anchor_first'] else '')):>6}")

    g1 = sorted(r["gap1"] for r in rows)
    g2 = sorted(r["gap2"] for r in rows)
    ga = sorted(r["gap1_anchor"] for r in rows)
    multi = [r for r in rows if r["n_types"] > 1]
    late = [r for r in rows if r["gap1"] > 0]
    late_not_first = [r for r in late if not r["is_anchor_first"]]
    print(f"\ngap1 = 虚线段诞生 → 该**类型**报点：中位 {statistics.median(g1):.0f} / "
          f"最大 {g1[-1]} / >0 的样本 {len(late)}/{len(g1)}")
    print(f"gap1_anchor = 虚线段诞生 → 该**锚定段**上任意类型首次报点"
          f"（＝用户真正收到提醒）：中位 {statistics.median(ga):.0f} / "
          f"最大 {ga[-1]} / >0 的样本 {sum(1 for x in ga if x > 0)}/{len(ga)}")
    if late:
        print(f"  ⤷ gap1>0 的 {len(late)} 个里，{len(late_not_first)} 个其实是"
              f"「同一条段上已有更高优先级类型先报了」= 优先级排队，不是卡住；"
              f"真正「段成型了但判据还没成立」的只有 {len(late) - len(late_not_first)} 个")
    if multi:
        print(f"  同一锚定段上产出过 >1 个类型的样本：{len(multi)}/{len(rows)}"
              f"（最多 {max(r['n_types'] for r in rows)} 个）")
    print(f"gap2 = 新档报点 → 旧档报点：中位 {statistics.median(g2):.0f} / "
          f"平均 {sum(g2) / len(g2):.1f} / 范围 {g2[0]}~{g2[-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
