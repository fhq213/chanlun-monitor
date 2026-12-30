"""次级别笔（`BI.fake_bis`）实测剖析 —— 回答"它和笔的区别"与"能不能成段"。

产出：
  ① 规模：笔数 → 次级别笔数
  ② 结构：方向是否交替 / 端点是否连续 / 原始K线间距分布
  ③ 是否满足**成段的前置条件**（段要求「相邻笔方向交替 + 首尾相接」，见 segment._selfcheck 同类不变量）
  ④ 直接把它喂给 `derive_segments` 会得到什么（技术上可行 ≠ 缠论上成立）

用法：.venv/Scripts/python.exe scripts/probe_fake_bi.py [symbol] [interval]
"""
from __future__ import annotations

import os
import sys
from collections import Counter

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))

from engine_factory import build_engine_from_bars  # noqa: E402
from intervals import INTERVAL_SECONDS  # noqa: E402
from segment import derive_segments  # noqa: E402

_SYM = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
_IV = sys.argv[2] if len(sys.argv) > 2 else "15m"


def main() -> int:
    from chartapi import service
    bars = service.get_bars(_SYM, _IV)
    eng = build_engine_from_bars(_SYM, _IV, bars)
    bis = list(eng.bi_list)
    print(f"{_SYM} {_IV}  K线 {len(bars)}  本级别笔 {len(bis)}")

    all_fb = []
    per_bi = Counter()
    for b in bis:
        fbs = list(getattr(b, "fake_bis", None) or [])
        per_bi[len(fbs)] += 1
        all_fb.extend(fbs)

    print(f"\n① 规模：次级别笔合计 {len(all_fb)}（笔 {len(bis)} → 放大 {len(all_fb) / max(1, len(bis)):.1f}×）")
    print(f"   每根本级别笔内部的次级别笔数分布（笔数:根数）: "
          f"{dict(sorted(per_bi.items())[:8])} … 最多 {max(per_bi) if per_bi else 0}")
    print(f"   其中「0 个次级别笔」的本级别笔：{per_bi.get(0, 0)} 根")

    if not all_fb:
        print("（没有次级别笔，无法继续）")
        return 1

    # ② 结构不变量
    sec = INTERVAL_SECONDS.get(_IV, 900)
    alt_bad = sum(1 for a, b in zip(all_fb, all_fb[1:], strict=False)
                  if a.direction == b.direction)
    gap_bad = sum(1 for a, b in zip(all_fb, all_fb[1:], strict=False)
                  if a.edt != b.sdt)
    dur = Counter()
    for f in all_fb:
        n = int((f.edt - f.sdt).total_seconds() // sec) + 1
        dur[n] += 1
    print("\n② 结构不变量（把**所有笔的次级别笔首尾相接**成一条链来看）")
    print(f"   方向不交替的相邻对：{alt_bad} / {len(all_fb) - 1}"
          f"   ← 段要求「相邻笔方向必须交替」")
    print(f"   端点不接续的相邻对：{gap_bad} / {len(all_fb) - 1}"
          f"   ← 段要求「相邻笔首尾相接」")
    tiny = sum(1 for k, v in dur.items() if k <= 3 for _ in range(v))
    print(f"   时长（原始K线根数）分布: {dict(sorted(dur.items())[:10])} …")
    print(f"   ≤3 根原始K线的次级别笔：{tiny} / {len(all_fb)}（{tiny / len(all_fb):.0%}）"
          f"   ← 本级别笔的成笔红线是「分型间至少 1 根独立K线」")

    # ③ 逐笔内部 vs 跨笔边界
    inside_bad = cross_bad = 0
    for b in bis:
        fbs = list(getattr(b, "fake_bis", None) or [])
        inside_bad += sum(1 for x, y in zip(fbs, fbs[1:], strict=False) if x.direction == y.direction)
    for b1, b2 in zip(bis, bis[1:], strict=False):
        f1 = list(getattr(b1, "fake_bis", None) or [])
        f2 = list(getattr(b2, "fake_bis", None) or [])
        if f1 and f2 and f1[-1].direction == f2[0].direction:
            cross_bad += 1
    print("\n③ 不交替发生在哪里：")
    print(f"   同一根本级别笔**内部**：{inside_bad} 处")
    print(f"   跨**两根本级别笔的边界**（上笔末个 vs 下笔首个）：{cross_bad} / {len(bis) - 1} 处")

    # ④ 直接喂 derive_segments
    print("\n④ 直接把它喂给 derive_segments（技术上可行，看结果）")
    try:
        segs = derive_segments(all_fb)
        print(f"   划出段 {len(segs)} 个")
        n_odd = sum(1 for s in segs if (s.bi_indices[1] - s.bi_indices[0] + 1) % 2 == 0)
        print(f"   笔数为偶数的段（段必须奇数笔）：{n_odd} / {len(segs)}")
    except Exception as e:  # noqa: BLE001
        print(f"   抛异常：{type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
