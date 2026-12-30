"""用户三张图都显示「行情走了远超 +3R」，而我此前所有回测都把止盈钉死在 +3R。
本脚本补测**「不设固定止盈，让利润奔跑」**这一族出场方式（此前唯一没测过的方向）。

变体（止损一律 = 初始的 入场 ∓1×R0）：
  base : 止盈 +3R0                          （现行基准，用于自检）
  T0   : 无止盈，只有初始止损 + 超时
  T1/T2/T3 : 无止盈，改用**移动止损**（从最有利点回撤 1/2/3 × R0 就走）
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import statistics as st
import sys
from collections import defaultdict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
from backtest_signals import convert_to_raw_bars  # noqa: E402

CACHE = os.path.join(_ROOT, "data", "backtest_cache")
TRA = os.path.join(_ROOT, "data", "backtest")
IVN = {"1h": 17520, "15m": 35040}
MAX_HOURS = {"15m": 48, "1h": 96}
BAR_SEC = {"15m": 900, "1h": 3600}
FEE = 0.0005
RR = 3.0

F = sorted(f for f in os.listdir(TRA)
           if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))[-1]
with open(os.path.join(TRA, F), encoding="utf-8-sig") as f:
    rows = list(csv.DictReader(f))
for r in rows:
    r["entry"] = float(r["entry"])
    r["risk_pct"] = float(r["risk_pct"])
    r["side"] = int(r["side"])
    r["R"] = float(r["R"])
print(f"样本 {len(rows)} 笔 | {F}\n")


def walk_run(bars, i0, entry, side, r0, nb, tp_r: float | None, trail_r: float | None):
    """tp_r=None → 无止盈；trail_r=None → 不移动止损。

    ⚠️ 同一根内：先用**上一根为止**的止损判触发（保守），再更新最有利极值、
       最后重算移动止损 —— 这样不会用同一根的最值去触发同一根的止损。
    """
    stop = entry - r0 * side
    tp = entry + tp_r * r0 * side if tp_r else None
    ext = entry
    for j in range(i0 + 1, min(i0 + nb + 1, len(bars))):
        b = bars[j]
        hi, lo = float(b.high), float(b.low)
        if side == 1:
            if lo <= stop:
                return stop, "sl"
            if tp is not None and hi >= tp:
                return tp, "tp"
            ext = max(ext, hi)
            if trail_r:
                stop = max(stop, ext - trail_r * r0)
        else:
            if hi >= stop:
                return stop, "sl"
            if tp is not None and lo <= tp:
                return tp, "tp"
            ext = min(ext, lo)
            if trail_r:
                stop = min(stop, ext + trail_r * r0)
    j = min(i0 + nb, len(bars) - 1)
    return float(bars[j].close), "timeout"


VARIANTS = {
    "base 止盈+3R0": dict(tp_r=RR, trail_r=None, nm=1),
    "T0 无止盈/不移动": dict(tp_r=None, trail_r=None, nm=1),
    "T1 无止盈/回撤1R0": dict(tp_r=None, trail_r=1.0, nm=1),
    "T2 无止盈/回撤2R0": dict(tp_r=None, trail_r=2.0, nm=1),
    "T3 无止盈/回撤3R0": dict(tp_r=None, trail_r=3.0, nm=1),
    "T0 +超时×2": dict(tp_r=None, trail_r=None, nm=2),
    "T0 +超时×4": dict(tp_r=None, trail_r=None, nm=4),
    "T3 +超时×2": dict(tp_r=None, trail_r=3.0, nm=2),
    "T3 +超时×4": dict(tp_r=None, trail_r=3.0, nm=4),
}
out = {k: [] for k in VARIANTS}

g = defaultdict(list)
for r in rows:
    g[(r["sym"], r["iv"])].append(r)

for (sym, iv), rs in g.items():
    p = os.path.join(CACHE, f"{sym}_{iv}_{IVN.get(iv, 2500)}.json.gz")
    if not os.path.exists(p):
        continue
    with gzip.open(p, "rt", encoding="utf-8") as f:
        bars = convert_to_raw_bars(json.load(f), sym, iv)
    pos = {b.dt.isoformat(): i for i, b in enumerate(bars)}
    nb = int(MAX_HOURS[iv] * 3600 / BAR_SEC[iv])
    for r in rs:
        i0 = pos.get(r["dt"])
        if i0 is None:
            continue
        r0 = r["entry"] * r["risk_pct"] / 100.0
        if r0 <= 0:
            continue
        for name, kw in VARIANTS.items():
            px, why = walk_run(bars, i0, r["entry"], r["side"], r0,
                               nb * kw["nm"], kw["tp_r"], kw["trail_r"])
            net = (px - r["entry"]) * r["side"] - FEE * r["entry"] * 2
            out[name].append({"pnl": net / r0, "why": why})
    del bars, pos

print("══ 让利润奔跑（单位＝原始 R0；止损恒为 入场 ∓1R0）══")
print(f'{"变体":<18}{"胜率%":>7}{"止损%":>7}{"超时%":>7}'
      f'{"均R0":>9}{"t":>7}{"最大R0":>9}{"PF":>7}')
for name in VARIANTS:
    d = out[name]
    w = [x["pnl"] for x in d if x["pnl"] > 0]
    loss = [x["pnl"] for x in d if x["pnl"] < 0]
    gl = -sum(loss)
    vals = [x["pnl"] for x in d]
    t = st.mean(vals) / (st.stdev(vals) / len(vals) ** 0.5) if len(vals) > 2 else 0
    print(f'{name:<18}{len(w)/len(d)*100:>7.1f}'
          f'{sum(1 for x in d if x["why"]=="sl")/len(d)*100:>7.1f}'
          f'{sum(1 for x in d if x["why"]=="timeout")/len(d)*100:>7.1f}'
          f'{st.mean(vals):>9.3f}{t:>7.2f}'
          f'{max(vals):>9.1f}'
          f'{(sum(w)/gl if gl else 9.9):>7.2f}')
print("\n自检：base 的均R0 应 ≈ −0.019（与 §10c 表一致）")
