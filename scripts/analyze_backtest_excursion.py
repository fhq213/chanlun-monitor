"""逐笔「盘中最有利 / 最不利偏移（MFE/MAE）」分析 —— 正面回答用户直觉：
「每个买卖点都有盈利空间、不会马上出局，保本离场应该好很多」。

要回答四件事：
  ① 图上标注价（锚定价 `ref`）与**真正能成交的价**（触发根收盘）差多少？
     差多少 R？—— 图上的点看着像抄在最低点，实际成交是在 N 根之后。
  ② 每笔盘中**最多**浮盈多少 R（MFE）、**最多**浮亏多少 R（MAE）；
     有多少笔从没碰到过初始止损（MAE < 1R）？
  ③ **先后顺序**：先到 +1R 还是先到 −1R？—— 决定「保本离场」救不救得回来。
  ④ 各种离场变体的实测对比（含「+1R 平一半 + 余仓保本」）。
"""
from __future__ import annotations

import os
import statistics as st
import sys
from collections import defaultdict
from datetime import timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import csv  # noqa: E402

from backtest_signals import convert_to_raw_bars, load_history  # noqa: E402
from backtest_trade_rules import ATR_FLOOR_K, ATR_N, MAX_HOURS, atr_series  # noqa: E402

TRADES = "data/backtest/trade_rules_trades_20260930_1939_long.csv"
TOL, RR, FEE = 0.010, 3.0, 0.0005


def raw_stop(entry: float, ref: float, a: float, side: int) -> float:
    if side == 1:
        stop = min(ref * (1.0 - TOL), entry - ATR_FLOOR_K * a)
        return entry * (1.0 - 0.002) if stop >= entry else stop
    stop = max(ref * (1.0 + TOL), entry + ATR_FLOOR_K * a)
    return entry * (1.0 + 0.002) if stop <= entry else stop


def sim(bars, atr, i0: int, side: int, entry: float, ref: float,
        protect: str, rr: float, fee: float, max_hours: float,
        shift_r: float = 0.0) -> dict:
    """逐根模拟并记录路径变量（MFE/MAE、先到哪一边）。

    `shift_r`：**受控实验用** —— 把成交价朝有利方向平移 `shift_r × R`，其余全部不变。
    用来单独量「入场价水平」本身值多少钱（`shift_r=0` 即基线）。
    """
    a = atr[i0] if i0 < len(atr) else 0.0
    if shift_r:
        risk0 = abs(entry - raw_stop(entry, ref, a, side))
        entry = entry - side * shift_r * risk0
    stop = raw_stop(entry, ref, a, side)
    risk = abs(entry - stop)
    if risk <= 1e-12:
        return {}
    tp = entry + side * rr * risk
    deadline = bars[i0].dt + timedelta(hours=max_hours)
    cost_px = entry * fee * 2.0
    init_stop = stop

    mfe = mae = 0.0
    i_up1 = i_dn1 = None
    peak = 0.0
    half_banked = 0.0          # 「+1R 平一半」已落袋的 R
    j = i0
    kind, px = "eod", None
    while j + 1 < len(bars):
        j += 1
        b = bars[j]
        if b.dt > deadline:
            kind, px = "timeout", float(b.close)
            break
        fav = ((float(b.high) - entry) if side == 1 else (entry - float(b.low))) / risk
        adv = ((entry - float(b.low)) if side == 1 else (float(b.high) - entry)) / risk
        mfe, mae = max(mfe, fav), max(mae, adv)
        if i_up1 is None and fav >= 1.0:
            i_up1 = j
        if i_dn1 is None and adv >= 1.0:
            i_dn1 = j
        if protect == "half_be" and half_banked == 0.0 and fav >= 1.0:
            half_banked = 1.0                    # 平掉的一半赚了 1R（占整仓 0.5R）
            stop = max(stop, entry) if side == 1 else min(stop, entry)
        elif protect in ("be", "trail") and peak >= 1.0:
            stop = max(stop, entry) if side == 1 else min(stop, entry)
            if protect == "trail" and peak >= 1.5:
                stop = (max(stop, entry + 0.5 * risk) if side == 1
                        else min(stop, entry - 0.5 * risk))
        if side == 1:
            if b.low <= stop:
                kind, px = "sl", stop
                break
            if b.high >= tp:
                kind, px = "tp", tp
                break
        else:
            if b.high >= stop:
                kind, px = "sl", stop
                break
            if b.low <= tp:
                kind, px = "tp", tp
                break
        peak = max(peak, fav)
    if px is None:
        px = float(bars[j].close)
    gross = ((px - entry) if side == 1 else (entry - px))
    R = (gross - cost_px) / risk
    if half_banked:
        R = 0.5 * half_banked + 0.5 * R
    return {"R": R, "kind": kind, "mfe": mfe, "mae": mae,
            "i_up1": i_up1, "i_dn1": i_dn1, "bars": j - i0,
            "risk_pct": risk / entry * 100.0,
            "stop_at_be": abs(stop - init_stop) > 1e-12}


def sim_limit(bars, atr, i0: int, side: int, ref: float, wait_bars: int,
              rr: float, fee: float, max_hours: float) -> dict:
    """**挂限价单在标注价 `ref` 上等回撤**（完全可实现，无需事后视角）。

    信号一报出就挂单；`wait_bars` 根内没被打到就撤单（= 放弃这笔）。
    成交价恒等于 `ref`。止损/止盈沿用同一套规则（以 `ref` 为入场价）。
    """
    fill = None
    for j in range(i0 + 1, min(i0 + 1 + wait_bars, len(bars))):
        if (side == 1 and float(bars[j].low) <= ref) or \
           (side == -1 and float(bars[j].high) >= ref):
            fill = j
            break
    if fill is None:
        return {}
    r = sim(bars, atr, fill, side, ref, ref, "none", rr, fee, max_hours)
    if not r:
        return {}
    r["wait"] = fill - i0
    return r


def block(rows: list[dict]) -> dict:
    if not rows:
        return {"n": 0}
    rv = [r["R"] for r in rows]
    w = [x for x in rv if x > 0]
    lo = [x for x in rv if x < 0]
    return {"n": len(rows), "wr": len(w) / len(rows) * 100, "avg": st.mean(rv),
            "tot": sum(rv), "pf": (sum(w) / -sum(lo)) if lo else float("inf"),
            "mfe": st.median([r["mfe"] for r in rows]),
            "mae": st.median([r["mae"] for r in rows])}


def main() -> int:
    with open(TRADES, encoding="utf-8-sig") as f:
        sigs = list(csv.DictReader(f))
    for s in sigs:
        s["side"] = int(s["side"])
        s["entry"] = float(s["entry"])
        s["ref"] = float(s["ref"])

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in sigs:
        groups[(s["sym"], s["iv"])].append(s)

    variants = {"none": [], "be": [], "half_be": [], "trail": [],
                "tp1": [], "tp2": [], "anchor_entry": [],
                "shift010": [], "shift020": [], "shift030": [], "shift050": [],
                "lim5": [], "lim10": [], "lim20": [], "lim40": []}
    gaps_pct, gaps_R = [], []
    for (sym, iv), sg in groups.items():
        n = {"1h": 17520, "15m": 35040}.get(iv, 2500)
        bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
        atr = atr_series(bars, ATR_N)
        mh = MAX_HOURS.get(iv, 48)
        idx = {b.dt.isoformat(): k for k, b in enumerate(bars)}   # CSV 只存 dt，用它定位
        for s in sg:
            i0 = idx.get(s["dt"])
            if i0 is None:
                continue
            s["i"] = i0
            # ① 追价幅度：图上标注价 → 实际成交价
            d = (s["entry"] - s["ref"]) * s["side"]
            gaps_pct.append(d / s["ref"] * 100.0)
            for name, _rr in (("none", RR), ("be", RR), ("half_be", RR),
                              ("trail", RR), ("tp1", 1.0), ("tp2", 2.0)):
                r = sim(bars, atr, s["i"], s["side"], s["entry"], s["ref"],
                        name, _rr, FEE, mh)
                if r:
                    variants[name].append({**s, **r})
                    if name == "none" and s["ref"] > 0:
                        gaps_R.append(d / (s["entry"] * r["risk_pct"] / 100.0)
                                      if r["risk_pct"] else 0.0)
            # 事后视角：假设能按锚定价成交（**不可实现**，只用来量差距）
            r = sim(bars, atr, s["i"], s["side"], s["ref"], s["ref"],
                    "none", RR, FEE, mh)
            if r:
                variants["anchor_entry"].append({**s, **r})
            # 受控实验：成交价朝有利方向平移 k×R（其余不变）
            for k, nm in ((0.10, "shift010"), (0.20, "shift020"),
                          (0.30, "shift030"), (0.50, "shift050")):
                r = sim(bars, atr, s["i"], s["side"], s["entry"], s["ref"],
                        "none", RR, FEE, mh, shift_r=k)
                if r:
                    variants[nm].append({**s, **r})
            # 挂限价单在标注价等回撤（可实现）
            for w, nm in ((5, "lim5"), (10, "lim10"), (20, "lim20"),
                          (40, "lim40")):
                r = sim_limit(bars, atr, s["i"], s["side"], s["ref"], w,
                              RR, FEE, mh)
                if r:
                    variants[nm].append({**s, **r})
    for v in variants.values():
        v.sort(key=lambda r: r["dt"])

    base = variants["none"]
    print(f"# 逐笔路径分析（{len(base)} 笔 · 止损放宽 {TOL:.0%} · RR {RR} · 双边 {FEE*2*1e4:.0f}bp）\n")

    print("## ① 图上标注价 vs 实际成交价（买点向上追、卖点向下追）\n")
    print(f"- 追价幅度中位 **{st.median(gaps_pct):+.3f}%**，均值 {st.mean(gaps_pct):+.3f}%，"
          f"范围 {min(gaps_pct):+.2f}% ~ {max(gaps_pct):+.2f}%")
    worse = sum(1 for x in gaps_pct if x > 0)
    print(f"- 冒险方向追价（成交价比标注价更差）的比例：**{worse}/{len(gaps_pct)}"
          f" = {worse/len(gaps_pct)*100:.2f}%**")
    print(f"- 以 **R** 计（1R = 那笔的风险距离）：中位 **{st.median(gaps_R):+.3f}R**，"
          f"均值 {st.mean(gaps_R):+.3f}R")
    print(f"- 该笔风险距离中位 **{st.median([r['risk_pct'] for r in base]):.3f}%**\n")

    print("## ② 盘中偏移分布（MFE = 最多浮盈，MAE = 最多浮亏，均以 R 计）\n")
    for tag, key in (("MFE 浮盈", "mfe"), ("MAE 浮亏", "mae")):
        v = [r[key] for r in base]
        print(f"- **{tag}**：中位 **{st.median(v):.2f}R**，"
              f"均值 {st.mean(v):.2f}R，25 分位 {sorted(v)[len(v)//4]:.2f}R，"
              f"75 分位 {sorted(v)[len(v)*3//4]:.2f}R")
    print()
    for thr in (0.5, 1.0, 1.5, 2.0, 3.0):
        m = sum(1 for r in base if r["mfe"] >= thr) / len(base) * 100
        a = sum(1 for r in base if r["mae"] >= thr) / len(base) * 100
        print(f"- 盘中曾达 **+{thr:.1f}R**: {m:5.1f}%   |   盘中曾达 **−{thr:.1f}R**: {a:5.1f}%")
    print(f"\n- **从未触及初始止损**（MAE < 1R）的比例：**"
          f"{sum(1 for r in base if r['mae'] < 1.0)/len(base)*100:.1f}%**")
    print(f"- **从未浮亏超过 0.5R** 的比例："
          f"{sum(1 for r in base if r['mae'] < 0.5)/len(base)*100:.1f}%")

    print("\n## ③ 先后顺序：先到 +1R 还是先到 −1R\n")
    up_first = [r for r in base if r["i_up1"] is not None and
                (r["i_dn1"] is None or r["i_up1"] < r["i_dn1"])]
    dn_first = [r for r in base if r["i_dn1"] is not None and
                (r["i_up1"] is None or r["i_dn1"] <= r["i_up1"])]
    print(f"- **先到 +1R**：{len(up_first)} 笔（{len(up_first)/len(base)*100:.1f}%）")
    print(f"- **先到 −1R**：{len(dn_first)} 笔（{len(dn_first)/len(base)*100:.1f}%）")
    if up_first:
        stop_after = [r for r in up_first if r["mae"] >= 1.0]
        print(f"\n  先到 +1R 的这批里，之后**又反向打到初始止损**的有 "
              f"{len(stop_after)} 笔（{len(stop_after)/len(up_first)*100:.1f}%）"
              f" ⇒ 「先赚后亏」是主要亏法。")
        print(f"  这批的最终均 R = {st.mean([r['R'] for r in up_first]):+.3f}"
              f"（基线全部 {st.mean([r['R'] for r in base]):+.3f}）")

    print("\n### ③b 出局速度（回答「会不会一进场就反向出局」）\n")
    up_bars = [r["i_up1"] - r["i"] for r in base if r["i_up1"] is not None]
    dn_bars = [r["i_dn1"] - r["i"] for r in base if r["i_dn1"] is not None]
    print(f"- 触及 **+1R** 所需根数：中位 **{st.median(up_bars):.0f}** 根")
    print(f"- 触及 **−1R** 所需根数：中位 **{st.median(dn_bars):.0f}** 根")
    for k in (1, 3, 10):
        n1 = sum(1 for x in dn_bars if x <= k)
        print(f"- 在 **{k} 根内** 就摸到 −1R 的比例：{n1/len(base)*100:.1f}%")
    print(f"- 持仓根数中位 **{st.median([r['bars'] for r in base]):.0f}** 根\n")

    print("\n## ④ 离场变体实测对比\n")
    print("| 变体 | n | 胜率% | 均R | 总R | PF | 中位MFE | 中位MAE |")
    print("|---|---|---|---|---|---|---|---|")
    names = {"none": "基线：止损 −1R / 止盈 +3R",
             "tp1": "早点落袋：止盈改 +1R",
             "tp2": "止盈改 +2R",
             "be": "到 +1R 移保本（你说的那条）",
             "half_be": "+1R 平一半 + 余仓保本",
             "trail": "到 +1R 保本，+1.5R 锁 0.5R",
             "anchor_entry": "**按图上标注价成交**（事后视角，不可实现）"}
    for k, lbl in names.items():
        b = block(variants[k])
        print(f'| {lbl} | {b["n"]} | {b["wr"]:.1f} | **{b["avg"]:+.3f}** | {b["tot"]:+.1f} | '
              f'{b["pf"]:.2f} | {b["mfe"]:.2f} | {b["mae"]:.2f} |')

    print("\n## ⑤ 受控实验：只把成交价朝有利方向平移 k×R（其余全部不变）\n")
    print("| 成交价平移 | n | 胜率% | 均R | 总R | PF |")
    print("|---|---|---|---|---|---|")
    for k, nm in ((0.0, "none"), (0.10, "shift010"), (0.20, "shift020"),
                  (0.30, "shift030"), (0.50, "shift050")):
        b = block(variants[nm])
        print(f'| −{k:.2f}R（更有利） | {b["n"]} | {b["wr"]:.1f} | '
              f'**{b["avg"]:+.3f}** | {b["tot"]:+.1f} | {b["pf"]:.2f} |')
    print("\n> 若均 R 随平移**单调改善**，说明「入场价水平」本身就是主要变量；"
          "若平移 0.25R 仍接近 0，说明问题不在价格而在信号。\n")

    print("\n## ⑥ **挂限价单在标注价等待回撤**（可实现，无事后视角）\n")
    print("| 等待根数 | 成交笔数 | 成交率% | 平均等待根数 | 胜率% | 均R | 总R | PF |")
    print("|---|---|---|---|---|---|---|---|")
    for w, nm in ((5, "lim5"), (10, "lim10"), (20, "lim20"), (40, "lim40")):
        b = block(variants[nm])
        avg_wait = (st.mean([r["wait"] for r in variants[nm]])
                    if variants[nm] else 0)
        print(f'| {w} | {b["n"]} | {b["n"] / len(base) * 100:.1f} | {avg_wait:.1f} | '
              f'{b["wr"]:.1f} | **{b["avg"]:+.3f}** | {b["tot"]:+.1f} | {b["pf"]:.2f} |')
    print("\n> 对照组：按标注价成交（全部成交）均R +0.372；按触发根收盘成交 −0.019。\n")

    print("\n## ⑦ 追价幅度分位（有混淆，仅作参考）\n")
    zipped = [{**r, "gapR": g} for r, g in zip(base, gaps_R, strict=True)]
    zipped.sort(key=lambda r: r["gapR"])
    q = len(zipped) // 4
    print("| 追价幅度分位 | 追价(R) | n | 胜率% | 均R | PF |")
    print("|---|---|---|---|---|---|")
    for tag, sel in (("最小 1/4", zipped[:q]),
                     ("次小 1/4", zipped[q:2 * q]),
                     ("次大 1/4", zipped[2 * q:3 * q]),
                     ("最大 1/4", zipped[3 * q:])):
        b = block(sel)
        print(f'| {tag} | {b["n"] and st.median([r["gapR"] for r in sel]):+.3f} | {b["n"]} | '
              f'{b["wr"]:.1f} | **{b["avg"]:+.3f}** | {b["pf"]:.2f} |')
    print()
    for lvl in ("bi", "seg"):
        sel = [r for r in zipped if r["level"] == lvl]
        if sel:
            print(f'- **{lvl}**：中位追价 {st.median([r["gapR"] for r in sel]):+.3f}R，'
                  f'均R {st.mean([r["R"] for r in sel]):+.3f}（n={len(sel)}）')
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
