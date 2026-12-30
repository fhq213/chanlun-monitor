"""回答：为什么"图上看着赚"与"回测算亏"能同时成立。

用户截图里的两个「段三卖(作废)」，之后价格都大跌。要量三件事：
① 亏损单里有多少是「先赚后亏」/「几乎平价出场」（即并非被反打穿）；
② 被判出局的单子，出场之后行情又有多少走回了原方向（"事后看是对的"）；
③ 挑出真实可画的案例。
"""
from __future__ import annotations

import csv
import gzip
import json
import os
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
print(f"样本 {len(rows)} 笔 | {F}\n")

g = defaultdict(list)
for r in rows:
    g[(r["sym"], r["iv"])].append(r)

for r in rows:
    r["mfe"] = r["mae"] = r["post_mfe"] = None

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
        risk = r["entry"] * r["risk_pct"] / 100.0
        if risk <= 0:
            continue
        side = r["side"]
        end = min(i0 + nb, len(bars) - 1)
        mfe = mae = 0.0
        for j in range(i0 + 1, end + 1):
            mfe = max(mfe, (float(bars[j].high) - r["entry"]) * side / risk)
            mae = min(mae, (float(bars[j].low) - r["entry"]) * side / risk)
        r["mfe"], r["mae"] = mfe, mae
        # 出场之后：再看 2 倍窗口，行情有没有走回原方向
        i_x = min(i0 + r["bars_held"], len(bars) - 1)
        p_end = min(i_x + 2 * nb, len(bars) - 1)
        pm = 0.0
        for j in range(i_x + 1, p_end + 1):
            pm = max(pm, (float(bars[j].high) - r["entry"]) * side / risk)
        r["post_mfe"] = pm
    del bars, pos

ok = [r for r in rows if r["mfe"] is not None]
print(f"可算路径 {len(ok)} 笔\n")

print("══ ① 亏损单的真实构成：是「被反打穿」还是「先赚/平价」 ══")
sl = [r for r in ok if r["exit_kind"] == "sl"]
print(f'止损出场 {len(sl)} 笔，其最终 R 分布：')
for lo, hi, lbl in ((-9, -0.9, "≤ −0.9R（真被反打穿）"), (-0.9, -0.25, "−0.9 ~ −0.25R"),
                    (-0.25, 0.05, "−0.25 ~ 0R（近平价出场）"), (0.05, 9, ">0R（居然还是正的）")):
    n = sum(1 for r in sl if lo < r["R"] <= hi)
    print(f"  {lbl:<26}{n:>5} = {n / len(sl) * 100:5.1f}%")
print(f'\n止损单里，出场前**到过 +1R** 的比例：'
      f'{sum(1 for r in sl if r["mfe"] >= 1) / len(sl) * 100:.1f}%'
      f'（= 先赚后亏）  |  到过 +0.5R：'
      f'{sum(1 for r in sl if r["mfe"] >= 0.5) / len(sl) * 100:.1f}%')

print("\n══ ② 全样本：出场之后行情有没有走回原方向（'事后看是对的'）══")
print(f'{"":<26}{"n":>6}{"占比%":>8}')
for lbl, fn in (("被止损 且 之后 ≥ +1R", lambda r: r["exit_kind"] == "sl" and r["post_mfe"] >= 1),
                ("被止损 且 之后 ≥ +2R", lambda r: r["exit_kind"] == "sl" and r["post_mfe"] >= 2),
                ("被止损 且 之后 ≥ +3R", lambda r: r["exit_kind"] == "sl" and r["post_mfe"] >= 3),
                ("全部 且 之后 ≥ +3R", lambda r: r["post_mfe"] >= 3)):
    n = sum(1 for r in ok if fn(r))
    print(f"{lbl:<26}{n:>6}{n / len(ok) * 100:>8.1f}")
print("\n注：'之后'= 出场后再看 2 倍持仓窗口（15m=96 根、1h=192 根）")

print("\n══ ③ 入场后盘中最大浮盈分布（用户直觉的来源）══")
for k in (0.5, 1, 1.5, 2, 3):
    n = sum(1 for r in ok if r["mfe"] >= k)
    print(f"  盘中到过 +{k}R：{n:>5} 笔 = {n / len(ok) * 100:5.1f}%")

print("\n══ ④ 可画案例：段级卖点、被止损、但之后 ≥ +3R ══")
cand = [r for r in ok if r["level"] == "seg" and "sell" in r["kind"]
        and r["exit_kind"] == "sl" and r["post_mfe"] >= 3]
cand.sort(key=lambda r: -r["post_mfe"])
print(f"共 {len(cand)} 笔，前 10：")
for r in cand[:10]:
    print(f'  {r["sym"]:<10}{r["iv"]:<5}{r["kind"]:<10}{r["dt"][:16]}  '
          f'结果 {r["R"]:+.2f}R  盘中最高 {r["mfe"]:+.2f}R  '
          f'出场后最高 {r["post_mfe"]:+.2f}R  持仓 {r["bars_held"]}根')
