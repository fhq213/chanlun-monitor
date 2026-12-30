"""回答：「打穿锚定价」之后，回测是不是立刻出局？

作废（point_broken，零容差）在锚定价；回测止损在锚定价之外 tol。
本脚本逐笔走过建仓后的K线，判断：
  ① 有没有「打过锚定价」（= 若按作废口径，早该判废）
  ② 打过之后是出局了、还是忍住了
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
TOL = 0.010
ATR_FLOOR_K = 1.5

F = sorted(f for f in os.listdir(TRA)
           if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))[-1]
with open(os.path.join(TRA, F), encoding="utf-8-sig") as f:
    rows = list(csv.DictReader(f))
for r in rows:
    r["entry"] = float(r["entry"])
    r["ref"] = float(r["ref"])
    r["risk_pct"] = float(r["risk_pct"])
    r["side"] = int(r["side"])
    r["bars_held"] = int(r["bars_held"])
    r["R"] = float(r["R"])
    r["atr_pct"] = float(r["atr_pct"])
print(f"样本 {len(rows)} 笔 | {F}\n")

# ---------- 干净地算「锚定价 → 止损」距离 ----------
d_pct, d_R, chase = [], [], []
for r in rows:
    e, ref, side = r["entry"], r["ref"], r["side"]
    risk_px = r["risk_pct"] / 100 * e
    chase_px = abs(e - ref)
    off = risk_px - chase_px            # 止损在锚定价之外的距离（正=更远）
    d_pct.append(off / ref * 100)
    d_R.append(off / risk_px)
    chase.append(chase_px / ref * 100)
print("══ ① 原始回测的止损到底放在哪（tol=1.0% / RR=3.0 / protect=trail）══")
print(f'  追价：锚定价 → 入场      中位 {st.median(chase):.3f}%')
print(f'  缓冲：锚定价 → 止损      中位 **+{st.median(d_pct):.3f}%**'
      f'（= {st.median(d_R):.2f}R），最小 {min(d_pct):+.3f}%')
print(f'  「止损比锚定价更近」的笔数：{sum(1 for x in d_pct if x <= 0)} / {len(rows)}')

# 口径核对：用 tol 候选复算 risk_pct，确认实际生效的那一档
print("  ⚠️ 口径核对（用 tol 候选复算 risk_pct，命中率）：")
for _tol in (0.005, 0.010, 0.015, 0.020):
    _ok = 0
    for r in rows:
        a = r["entry"] * r["atr_pct"] / 100.0 * ATR_FLOOR_K
        if r["side"] == 1:
            s = min(r["ref"] * (1 - _tol), r["entry"] - a)
        else:
            s = max(r["ref"] * (1 + _tol), r["entry"] + a)
        if abs(abs(r["entry"] - s) / r["entry"] * 100 - r["risk_pct"]) < 0.02:
            _ok += 1
    print(f'      tol={_tol*100:.1f}% → {_ok}/{len(rows)} ({_ok/len(rows)*100:.1f}%)')

# ---------- 逐笔路径：有没有打过锚定价 ----------
g = defaultdict(list)
for r in rows:
    g[(r["sym"], r["iv"])].append(r)

touched = {}
for (sym, iv), rs in g.items():
    p = os.path.join(CACHE, f"{sym}_{iv}_{IVN.get(iv, 2500)}.json.gz")
    if not os.path.exists(p):
        continue
    with gzip.open(p, "rt", encoding="utf-8") as f:
        bars = convert_to_raw_bars(json.load(f), sym, iv)
    pos = {b.dt.isoformat(): i for i, b in enumerate(bars)}
    for r in rs:
        i0 = pos.get(r["dt"])
        if i0 is None:
            continue
        ref, side = r["ref"], r["side"]
        i_x = min(i0 + r["bars_held"], len(bars) - 1)
        hit = False
        for j in range(i0 + 1, i_x + 1):
            if side == 1 and float(bars[j].low) < ref:
                hit = True
                break
            if side == -1 and float(bars[j].high) > ref:
                hit = True
                break
        touched[(sym, iv, r["dt"])] = hit
    del bars, pos

print("\n══ ② 建仓后有没有「打过锚定价」（零容差口径，= 若按作废早该判废）══")
for r in rows:
    r["touch"] = touched.get((r["sym"], r["iv"], r["dt"]))

print(f'{"出场方式":<10}{"笔数":>6}{"打过锚定价":>11}{"占比%":>8}   ← 打过却仍持有')
for k in ("sl", "tp", "timeout", "eod"):
    sel = [r for r in rows if r["exit_kind"] == k and r["touch"] is not None]
    if not sel:
        continue
    n = sum(1 for r in sel if r["touch"])
    print(f'{k:<10}{len(sel):>6}{n:>11}{n/len(sel)*100:>8.1f}')

print("\n══ ③ 最关键的对照：没被止损的单子里，有多少「打过锚定价却没出局」══")
alive = [r for r in rows if r["exit_kind"] in ("tp", "timeout")
         and r["touch"] is not None]
surv = [r for r in alive if r["touch"]]
print(f'  未止损单（止盈+超时）{len(alive)} 笔，其中打过锚定价 {len(surv)} 笔 '
      f'= **{len(surv)/len(alive)*100:.1f}%**')
if surv:
    print(f'  这批的最终均R = {st.mean([r["R"] for r in surv]):+.3f}'
      f'（全部未止损单：{st.mean([r["R"] for r in alive]):+.3f}）')
print("\n⇒ 打过锚定价**不等于**出局；回测只在「锚定价再向外 1%」处才止损。")
