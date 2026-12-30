"""决定性实验：用户直觉「入场点合理，只是止损（作废）太严」对不对？

设计：**入场价不变、止盈目标不变（均为原始 1R 的 3 倍），只把止损放宽 k 倍**。
盈亏一律换算回**原始风险 R0**，直接可比：
  - 摸到止盈 → +3  (R0)
  - 摸到止损 → −k  (R0)
  - 超时     → 按当时收盘价折算
另附：MFE 严格只算到**出场那根为止**（上一版把出场后的走势算进了"盘中浮盈"，是错的）。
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
FEE = 0.0005          # 单边 5bp
RR = 3.0
KS = (1, 1.5, 2, 3, 4, 6, 99)     # 99 = 几乎不止损

F = sorted(f for f in os.listdir(TRA)
           if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))[-1]
with open(os.path.join(TRA, F), encoding="utf-8-sig") as _f:
    rows = list(csv.DictReader(_f))
for r in rows:
    r["entry"] = float(r["entry"])
    r["R"] = float(r["R"])
    r["risk_pct"] = float(r["risk_pct"])
    r["side"] = int(r["side"])
    r["bars_held"] = int(r["bars_held"])
print(f"样本 {len(rows)} 笔 | {F}")
print(f"原始口径：止损 −1R0 / 止盈 +{RR}R0 / 单边 {FEE*1e4:.0f}bp\n")

g = defaultdict(list)
for r in rows:
    g[(r["sym"], r["iv"])].append(r)


def walk(bars, i0, entry, side, risk0, k, nb, tp_mult: float = RR):
    """返回 (出场价, 原因)；同一根内两边都碰到 → 保守算止损。

    `tp_mult` 是「止盈 ＝ 入场 ± tp_mult × (k × 原始风险)」：
      · 变体 A（默认 tp_mult=RR/k）→ 止盈**绝对价位不动**
      · 变体 B（tp_mult=RR）      → **盈亏比 3:1 保持不变**，止盈随止损一起外移
    """
    stop = entry - k * risk0 * side
    tp = entry + tp_mult * k * risk0 * side
    for j in range(i0 + 1, min(i0 + nb + 1, len(bars))):
        b = bars[j]
        hi, lo = float(b.high), float(b.low)
        if side == 1:
            if lo <= stop:
                return stop, "sl"
            if hi >= tp:
                return tp, "tp"
        else:
            if hi >= stop:
                return stop, "sl"
            if lo <= tp:
                return tp, "tp"
    j = min(i0 + nb, len(bars) - 1)
    return float(bars[j].close), "timeout"


res = {k: [] for k in KS}          # 变体 A：止盈绝对价位不动
res2 = {k: [] for k in KS}         # 变体 A + timeout 放宽到 2 倍
KS_RR = (1, 1.5, 2, 3, 4, 6)       # 变体 B 的倍数（不含 99：RR 保持不变时它永远摸不到止盈）
res_rr = {k: [] for k in KS_RR}    # 变体 B：盈亏比 3:1 保持不变
mfe_x, mae_x = {}, {}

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
        risk0 = r["entry"] * r["risk_pct"] / 100.0
        if risk0 <= 0:
            continue
        side = r["side"]
        for k in KS:
            for store, mult in ((res, 1), (res2, 2)):
                # ⚠️ 必须显式传 tp_mult=RR/k：默认值是 RR（变体 B），漏传会把
                #    变体 A 的目标也算成「随止损外移」，两表数字就串了（实测踩过）。
                px, why = walk(bars, i0, r["entry"], side, risk0, k, nb * mult,
                               tp_mult=RR / k)
                net = (px - r["entry"]) * side - FEE * r["entry"] * 2
                store[k].append({"sym": sym, "iv": iv, "why": why,
                                 "pnl": net / risk0, "dt": r["dt"]})
            if k in KS_RR:
                px, why = walk(bars, i0, r["entry"], side, risk0, k, nb,
                               tp_mult=RR)
                net = (px - r["entry"]) * side - FEE * r["entry"] * 2
                res_rr[k].append({"why": why, "pnl": net / (k * risk0)})
        # MFE/MAE：严格算到**出场那根**（原 k=1 口径）为止
        i_x = min(i0 + r["bars_held"], len(bars) - 1)
        m, a = 0.0, 0.0
        for j in range(i0 + 1, i_x + 1):
            m = max(m, (float(bars[j].high) - r["entry"]) * side / risk0)
            a = min(a, (float(bars[j].low) - r["entry"]) * side / risk0)
        mfe_x[(sym, iv, r["dt"])] = m
        mae_x[(sym, iv, r["dt"])] = a
    del bars, pos

print("══ 实验：只放宽止损、止盈目标不动（单位＝原始 R0）══")
print(f'{"止损倍数":<10}{"原始超时":>10}{"":>6}{"胜率%":>7}{"止盈%":>7}{"均R0":>9}{"PF":>7}'
      f'{"":>4}{"2倍超时 均R0":>13}')
for k in KS:
    for store, mult in ((res, 1), (res2, 2)):
        d = store[k]
        w = [x["pnl"] for x in d if x["pnl"] > 0]
        loss = [x["pnl"] for x in d if x["pnl"] < 0]
        gl = -sum(loss)
        if mult == 1:
            line = (f'{"不止损" if k == 99 else f"−{k}R0":<10}{len(d):>10}{"":>6}'
                    f'{len(w)/len(d)*100:>7.1f}'
                    f'{sum(1 for x in d if x["why"]=="tp")/len(d)*100:>7.1f}'
                    f'{st.mean([x["pnl"] for x in d]):>9.3f}'
                    f'{(sum(w)/gl if gl else 9.9):>7.2f}')
        else:
            line += f'{st.mean([x["pnl"] for x in d]):>13.3f}'
    print(line)

print("\n══ 变体 B：宽幅止损 **且盈亏比 3:1 保持不变**（止盈随之外移）══")
print("   单位＝该档自己的新风险 k·R0（策略内部可比的 R）")
print(f'{"止损倍数":<10}{"止盈 = 3×新风险":>16}{"胜率%":>8}{"止盈%":>8}'
      f'{"均R(新)":>9}{"PF":>7}')
for k in KS_RR:
    d = res_rr[k]
    w = [x["pnl"] for x in d if x["pnl"] > 0]
    loss = [x["pnl"] for x in d if x["pnl"] < 0]
    gl = -sum(loss)
    print(f'−{k}R0{"":<5}{f"入场 ± {3 * k:.1f}×R0":>16}{len(w)/len(d)*100:>8.1f}'
          f'{sum(1 for x in d if x["why"] == "tp")/len(d)*100:>8.1f}'
          f'{st.mean([x["pnl"] for x in d]):>9.3f}'
          f'{(sum(w)/gl if gl else 9.9):>7.2f}')

print("\n══ 修正后的 MFE（严格只算到出场那根为止）══")
ms = [mfe_x[(r["sym"], r["iv"], r["dt"])] for r in rows
      if (r["sym"], r["iv"], r["dt"]) in mfe_x]
print(f"样本 {len(ms)}")
for k in (0.5, 1, 1.5, 2, 3):
    n = sum(1 for m in ms if m >= k)
    print(f"  出场前到过 +{k}R：{n:>5} = {n/len(ms)*100:5.1f}%")

sl_rows = [r for r in rows if r["exit_kind"] == "sl"
           and (r["sym"], r["iv"], r["dt"]) in mfe_x]
print(f"\n止损出场 {len(sl_rows)} 笔里，出场前到过："
      f"+0.5R {sum(1 for r in sl_rows if mfe_x[(r['sym'],r['iv'], r['dt'])]>=0.5)/len(sl_rows)*100:.1f}%  "
      f"+1R {sum(1 for r in sl_rows if mfe_x[(r['sym'],r['iv'], r['dt'])]>=1)/len(sl_rows)*100:.1f}%")
