"""「作废」到底是假破还是真破？——决定能不能止盈的，是破锚定价的**深度**。

判废（point_broken）是**零容差**：价格碰一下锚定价就算。
止损却在锚定价**之外约 1%**。
⇒ 两者之间那条缝，才是「能不能活到止盈」的分水岭。

本脚本对每一笔算「建仓后破锚定价的最大深度」，换算成「止损缓冲的倍数」，
再交叉最终出场结果。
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
print(f"样本 {len(rows)} 笔 | {F}\n")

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
        e, ref, side = r["entry"], r["ref"], r["side"]
        risk_px = r["risk_pct"] / 100 * e
        stop0 = e - side * risk_px
        r["buf_pct"] = abs(ref - stop0) / ref * 100        # 锚定价 → 初始止损（%）
        i_x = min(i0 + r["bars_held"], len(bars) - 1)
        depth = 0.0
        for j in range(i0 + 1, i_x + 1):
            px = float(bars[j].low) if side == 1 else float(bars[j].high)
            # ⚠️ 不利方向＝朝**逆信号**走：买点看跌到锚定价之下、卖点看涨到之上。
            #    写成 (px − ref) × side 会变成「朝信号方向越过锚定价」（实测踩过：
            #    那样算出来「未破」档 99.2% 止损，一眼就该看出不对）。
            depth = max(depth, (ref - px) * side / ref * 100)
        r["depth_pct"] = depth                             # 破锚定价的最大深度（%）
        r["ratio"] = depth / r["buf_pct"] if r["buf_pct"] else 0.0
        # 再算「出场之后」的破锚深度 —— 拆出「作废发生在止盈之后」的那一批
        d_after = 0.0
        for j in range(i_x + 1, min(i_x + 2 * nb, len(bars) - 1) + 1):
            px = float(bars[j].low) if side == 1 else float(bars[j].high)
            d_after = max(d_after, (ref - px) * side / ref * 100)
        r["b_in"] = depth > 0
        r["b_after_only"] = depth <= 0 < d_after
        r["b_never"] = depth <= 0 and d_after <= 0
    del bars, pos

ok = [r for r in rows if "ratio" in r]
print(f'可算 {len(ok)} 笔 | 止损缓冲中位 {st.median([r["buf_pct"] for r in ok]):.3f}%\n')

# ---- 自检：止损出局的笔，深度应当 ≈ 缓冲（1.0×）；若明显不是，说明方向/口径错了 ----
_sl = [r["ratio"] for r in ok if r["exit_kind"] == "sl"]
print(f'自检 · 止损单的深度/缓冲 中位 = {st.median(_sl):.2f}× （应≈1.0；'
      f'显著偏离即口径有错）')
print(f'自检 · 未破锚定价的笔中，止损占比 = '
      f'{sum(1 for r in ok if r["ratio"] <= 0 and r["exit_kind"] == "sl") / max(1, sum(1 for r in ok if r["ratio"] <= 0)) * 100:.1f}%'
      f'（应很低：没破就不该被止损）\n')

print("══ 破锚定价的深度 ÷ 止损缓冲  →  出场结果 ══")
BUCK = ((0.0, 1e-9, "未破（=没作废）"), (0.0, 0.25, "≤0.25×缓冲（浅破）"),
        (0.25, 0.5, "0.25~0.5×"), (0.5, 1.0, "0.5~1.0×"),
        (1.0, 1.5, "1.0~1.5×（已越止损）"), (1.5, 99, ">1.5×"))
print(f'{"破锚深度":<20}{"n":>6}{"占比%":>7}{"止盈%":>8}{"止损%":>8}{"超时%":>8}{"均R":>8}')
for lo, hi, lbl in BUCK:
    if lo == 0.0 and hi == 1e-9:
        sel = [r for r in ok if r["ratio"] <= 0]
    else:
        sel = [r for r in ok if lo < r["ratio"] <= hi]
    if not sel:
        continue
    n = len(sel)
    tp = sum(1 for r in sel if r["exit_kind"] == "tp") / n * 100
    sl = sum(1 for r in sel if r["exit_kind"] == "sl") / n * 100
    to = sum(1 for r in sel if r["exit_kind"] == "timeout") / n * 100
    print(f'{lbl:<20}{n:>6}{n/len(ok)*100:>7.1f}{tp:>8.1f}{sl:>8.1f}{to:>8.1f}'
          f'{st.mean([r["R"] for r in sel]):>8.3f}')

print("\n══ 换个问法：破了锚定价、但没越止损缓冲 —— 活下来的概率 ══")
light = [r for r in ok if 0 < r["ratio"] <= 1.0]
print(f'  「浅破」（0 < 深度 ≤ 1×缓冲，即作废了但没到止损）：{len(light)} 笔 '
      f'= {len(light)/len(ok)*100:.1f}%')
if light:
    print(f'    其中止盈 {sum(1 for r in light if r["exit_kind"]=="tp")/len(light)*100:.1f}%  '
          f'止损 {sum(1 for r in light if r["exit_kind"]=="sl")/len(light)*100:.1f}%  '
          f'均R {st.mean([r["R"] for r in light]):+.3f}')
deep = [r for r in ok if r["ratio"] > 1.0]
print(f'  「真破」（深度 > 1×缓冲）：{len(deep)} 笔 = {len(deep)/len(ok)*100:.1f}%  '
      f'均R {st.mean([r["R"] for r in deep]):+.3f}')

print("\n══ 破锚定价发生在什么时候（「作废」到底是不是这笔的判词）══")
print(f'{"出场方式":<10}{"n":>6}{"持仓中破":>10}{"仅出场后破":>12}{"从未破":>9}{"均R":>8}')
for k, lbl in (("tp", "止盈"), ("timeout", "超时"), ("sl", "止损")):
    sel = [r for r in ok if r["exit_kind"] == k]
    if not sel:
        continue
    a = sum(1 for r in sel if r["b_in"])
    b = sum(1 for r in sel if r["b_after_only"])
    c = sum(1 for r in sel if r["b_never"])
    print(f'{lbl:<10}{len(sel):>6}{a/len(sel)*100:>9.1f}%{b/len(sel)*100:>11.1f}%'
          f'{c/len(sel)*100:>8.1f}%{sum(r["R"] for r in sel)/len(sel):>8.3f}')
_tp = [r for r in ok if r["exit_kind"] == "tp" and r["b_after_only"]]
print(f'▶ 止盈单里 **{len(_tp)} 笔（{len(_tp)/max(1,len([r for r in ok if r["exit_kind"]=="tp"]))*100:.1f}%）'
      f'是在「止盈之后」才破锚定价** ⇒ 图上照样标「作废」，账户里是 +3R 赢单。')
_ao = [r for r in ok if r["b_after_only"]]
print(f'▶ 全样本 {len(_ao)} 笔（{len(_ao)/len(ok)*100:.1f}%）属此类，均R '
      f'{sum(r["R"] for r in _ao)/len(_ao):+.3f} ⇒ **「作废」二字判断不了盈亏**。')

print("\n══ 样本：段级买点、「浅破」且最终止盈（像图1/图2）══")
for r in sorted([x for x in ok if x["level"] == "seg" and "buy" in x["kind"]
                 and 0 < x["ratio"] <= 0.5 and x["exit_kind"] == "tp"],
                key=lambda x: -x["R"])[:5]:
    print(f'  {r["sym"]:<10}{r["iv"]:<5}{r["kind"]:<10}{r["dt"][:16]}  '
          f'破锚 {r["depth_pct"]:.3f}% = {r["ratio"]:.2f}×缓冲  结果 {r["R"]:+.2f}R')

print("\n══ 样本：段级买点、「真破」出局、之后却大涨（陷阱型）══")
sel = [x for x in ok if x["level"] == "seg" and "buy" in x["kind"]
       and x["ratio"] > 1.0 and x["exit_kind"] == "sl" and x["R"] < -0.9]
sel.sort(key=lambda x: x["depth_pct"])
for r in sel[:5]:
    print(f'  {r["sym"]:<10}{r["iv"]:<5}{r["kind"]:<10}{r["dt"][:16]}  '
          f'破锚 {r["depth_pct"]:.3f}% = {r["ratio"]:.2f}×缓冲  结果 {r["R"]:+.2f}R')
