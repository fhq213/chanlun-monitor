"""量「图上标识根 → 推送触发根」的根数差分布，以及它与追价幅度的关系。

要回答的两个问题：
  ① 追价 0.25R 是「报晚了 N 根」造成的，还是「标注价是某一根的极值价、你只能
     成交下一根收盘」造成的？—— 两者对策完全不同。
  ② 触发根离「分型成立那根」还差几根？（差 1 根 = 触发落在「极值根 + 1」，
     而三K分型的成立本就是「极值根 + 右侧确认 1 根」⇒ 差 1 根即「分型成立当根触发」）

用法：`python scripts/probe_marker_delay.py`
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import statistics as st
import sys
from collections import Counter, defaultdict
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))
from backtest_signals import convert_to_raw_bars  # noqa: E402

from chart import _dt_index, _snap_marker_time  # noqa: E402

CACHE, IVN = os.path.join(_ROOT, "data", "backtest_cache"), {"1h": 17520, "15m": 35040}
TRA = os.path.join(_ROOT, "data", "backtest")

CN_LEVEL = {"bi": "笔级", "seg": "段级"}
CN_KIND = {
    "buy1": "一买", "buy2": "二买", "buy3": "三买",
    "sell1": "一卖", "sell2": "二卖", "sell3": "三卖",
    "seg_buy1": "段一买", "seg_buy2": "段二买", "seg_buy3": "段三买",
    "seg_sell1": "段一卖", "seg_sell2": "段二卖", "seg_sell3": "段三卖",
}

F = sorted(f for f in os.listdir(TRA)
           if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))[-1]
with open(os.path.join(TRA, F), encoding="utf-8-sig") as _f:
    rows = list(csv.DictReader(_f))
print(f"样本 {len(rows)} 笔 | {F}")

by = defaultdict(list)
for r in rows:
    by[(r["sym"], r["iv"])].append(r)

out = []
for (sym, iv), rs in by.items():
    p = os.path.join(CACHE, f"{sym}_{iv}_{IVN.get(iv, 2500)}.json.gz")
    if not os.path.exists(p):
        print(f"  [跳过] 无缓存 {sym} {iv}")
        continue
    with gzip.open(p, "rt", encoding="utf-8") as _g:
        raw = json.load(_g)
    bars = convert_to_raw_bars(raw, sym, iv)
    dts = [b.dt for b in bars]
    pos = {d: k for k, d in enumerate(dts)}
    idx = _dt_index(dts)
    for r in rs:
        i_t = pos.get(datetime.fromisoformat(r["dt"]))
        if i_t is None:
            continue
        ref, e, side = float(r["ref"]), float(r["entry"]), int(r["side"])
        mk = _snap_marker_time(dts[i_t], ref, bars, idx)
        i_m = pos.get(mk, i_t)
        risk = e * float(r["risk_pct"]) / 100.0
        out.append({"level": r["level"], "kind": r["kind"], "d": i_t - i_m,
                    "gapR": (e - ref) * side / risk,
                    "in_trig": float(bars[i_t].low) <= ref <= float(bars[i_t].high)})
    del bars, dts, pos, idx

d = [o["d"] for o in out]
print(f"\n标识根 → 触发根 根数差：中位 {st.median(d):.0f}  均值 {st.mean(d):.1f}  "
      f"范围 {min(d)}~{max(d)}")
print("分布（差几根：笔数）:", dict(sorted(Counter(d).items())[:10]))
print(f"  ≤1 根 {sum(1 for x in d if x <= 1) / len(d) * 100:.1f}%   "
      f"≤3 根 {sum(1 for x in d if x <= 3) / len(d) * 100:.1f}%   "
      f"≥8 根 {sum(1 for x in d if x >= 8) / len(d) * 100:.1f}%")
print("标识价落在触发根本根区间内的比例: "
      f"{sum(1 for o in out if o['in_trig']) / len(out) * 100:.1f}%")

print("\n按级别：")
for lvl in ("bi", "seg"):
    s = [o for o in out if o["level"] == lvl]
    print(f"  {CN_LEVEL[lvl]}：笔数 {len(s):4}  根数差中位 "
          f"{st.median([o['d'] for o in s]):.0f}  "
          f"追价中位 {st.median([o['gapR'] for o in s]):+.3f}R  "
          f"标识价落在触发根内 "
          f"{sum(1 for o in s if o['in_trig']) / len(s) * 100:.1f}%")

print("\n按级别的根数差分布 —— 判断「离分型成立那根还差几根」：")
print("  说明：差 1 根 = 触发落在「极值根 + 1」，而三K分型的成立本就是"
      "「极值根 + 右侧确认 1 根」⇒ 差 1 根 即「分型成立当根触发」")
for lvl in ("bi", "seg"):
    s = [o["d"] for o in out if o["level"] == lvl]
    n = len(s)
    c0 = sum(1 for x in s if x == 0)
    c1 = sum(1 for x in s if x == 1)
    c2 = sum(1 for x in s if x == 2)
    c3 = sum(1 for x in s if x == 3)
    ge4 = sum(1 for x in s if x >= 4)
    print(f"  {CN_LEVEL[lvl]}（n={n}）：同根 {c0 / n * 100:.1f}%  "
          f"差1根 {c1 / n * 100:.1f}%  差2根 {c2 / n * 100:.1f}%  "
          f"差3根 {c3 / n * 100:.1f}%  差≥4根 {ge4 / n * 100:.1f}%")

late = [o for o in out if o["level"] == "bi" and o["d"] >= 2]
if late:
    tot = len(late)
    c = Counter(CN_KIND.get(o["kind"], o["kind"]) for o in late)
    print(f"\n笔级里「比极值根晚 ≥2 根」的 {tot} 笔"
          f"（＝比分型成立更晚，这才是可压缩空间），按类型分布：")
    print("  " + "  ".join(f"{k} {v}（{v / tot * 100:.0f}%）" for k, v in c.most_common(8)))

print("\n按根数差分层（看「晚报」与「追价」是否同向）：")
for lo, hi in ((0, 0), (1, 1), (2, 3), (4, 9), (10, 999)):
    s = [o for o in out if lo <= o["d"] <= hi]
    if s:
        print(f"  差 {lo}~{hi} 根：笔数 {len(s):4}  追价中位 "
              f"{st.median([o['gapR'] for o in s]):+.3f}R")
