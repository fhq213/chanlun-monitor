"""最小复现：`_close_tail`（P6 收尾对齐）绕过 P2 成笔门槛。

场景：有效分型序列末尾 3 个分型，前两个够距成笔，最后一个（反向）**距前一个只隔 1 个 NewBar**。
期望：不成笔（P2 要求 gap>=4）。
实测：`_close_tail` 无条件补上 → 造出 gap=1 的"残笔"。
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from datetime import datetime, timedelta  # noqa: E402

from bi_build import MIN_GAP, build_bi  # noqa: E402
from bi_fx import BOTTOM, FX, TOP  # noqa: E402
from bi_include import NewBar  # noqa: E402

_T0 = datetime(2026, 1, 1)


def mk_fx(i: int, kind: str, px: float) -> FX:
    return FX(i=i, dt=_T0 + timedelta(minutes=15 * i), price=px, kind=kind,
              high=px + 1, low=px - 1)


def mk_nb(n: int) -> list[NewBar]:
    return [NewBar(dt=_T0 + timedelta(minutes=15 * k), high=100 + k * 0.1,
                   low=99 + k * 0.1, n=1, elements=[]) for k in range(n)]


def show(tag: str, fxs: list[FX], nb: list[NewBar]) -> None:
    bis = build_bi(fxs, nb)
    print(f"\n【{tag}】分型 NewBar 下标 = {[f.i for f in fxs]}")
    for k, b in enumerate(bis):
        gap = b.fx_b.i - b.fx_a.i
        flag = "  <-- 违反 P2！gap<div" if gap < MIN_GAP else ""
        print(f"  笔{k}: {b.fx_a.kind}@{b.fx_a.i} -> {b.fx_b.kind}@{b.fx_b.i}  "
              f"gap={gap}  length={b.length}  provisional={b.provisional}{flag}")


# 场景 A：末分型反向且距前一个仅 1 个 NewBar（= 图中虚线笔的情形）
fxs_a = [mk_fx(0, BOTTOM, 90), mk_fx(12, TOP, 100), mk_fx(13, BOTTOM, 95)]
show("A 末分型反向 gap=1", fxs_a, mk_nb(20))

# 场景 B：末分型反向且距前一个 4 个 NewBar（合法成笔）
fxs_b = [mk_fx(0, BOTTOM, 90), mk_fx(12, TOP, 100), mk_fx(16, BOTTOM, 95)]
show("B 末分型反向 gap=4", fxs_b, mk_nb(20))

# 场景 C：末分型反向且距前一个 2 个 NewBar
fxs_c = [mk_fx(0, BOTTOM, 90), mk_fx(12, TOP, 100), mk_fx(14, BOTTOM, 95)]
show("C 末分型反向 gap=2", fxs_c, mk_nb(20))

print(f"\nMIN_GAP = {MIN_GAP}（P2 成笔门槛，gap<{MIN_GAP} 不应成笔）")
