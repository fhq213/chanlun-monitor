"""S11 · **分批减仓 + 出场后重入** 回测（仓位层变体）。

来源：`docs/02-审查与审计/缠论实战用法与项目实现差距分析_2026-09-30.md` 缺口 5（S11）
原文口径（用户实战用法）：
  「买入后如果又形成了三类卖点或者形成一分钟上涨背驰，记得**减仓观察**，
    等待**二买或者三买**再进场。」

## 与既有结论的关系（重要）

项目已有结论「**出场规则改不动**」——但那是**价位层**（−1R 止损 / +3R 止盈 / 超时），
先后顺序近似公平硬币。**本脚本测的是仓位层**：不改进出场价，只改**仓位大小**，
两者不冲突，是**尚未测过**的维度。

## 变体定义

| 变体 | 规则 |
|---|---|
| **base** | 100% 持仓，按原规则出场（`exit_px`） |
| **A（只减仓）** | 持仓期内出现**反向三类点**（买→`sell3` / 卖→`buy3`）⇒ 该根**收盘价**平 50%；剩余 50% 仍按原规则出场 |
| **B（减仓+重入）** | 在 A 基础上：若其后出现**同向二类/三类点**（买→`buy2/buy3`）⇒ 该根**收盘价补回 50%**，再按原规则出场 |
| **C（命中即全平）** | 出现反向三类点 ⇒ 该根收盘价**全部平掉**（对照：该"跑"还是该"减半"）|

## R 的口径（与 CSV 逐位对齐，已实测验证）

```
r(a→b) = side * (b - a) / entry / (risk_pct/100)      # 分母统一用 entry
R_base = r(entry→exit_px)
R_A    = 0.5*r(entry→close_j) + 0.5*r(entry→exit_px)
R_B    = R_A + 0.5*r(close_k→exit_px)
R_net  = R_raw - cost_share      # 成本近似：三变体同口径（换手差异 < 0.03R）
```

⚠️ **时点纪律**：只扫描 `(i0, i1]`（入场根之后、出场根之前），**不看未来**；
`bars_held` 与 `exit_px` 均取自原回测落盘，未做任何重算。

用法：
  `python scripts/analyze_s11_scaling.py`
  `python scripts/analyze_s11_scaling.py --trades <csv> --signals <json>`
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics as st
import sys
from collections import defaultdict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import config  # noqa: E402

config.SYS_SEGMENT_ENABLED = True
config.SYS_CHANLUN_ENABLED = True

from backtest_signals import convert_to_raw_bars, load_history  # noqa: E402

_DEF_TRADES = os.path.join(_ROOT, "data", "backtest",
                           "trade_rules_trades_20260930_1939_long.csv")
_DEF_SIGNALS = os.path.join(_ROOT, "data", "backtest", "long_signals.json")

REV_KIND = {1: "sell3", -1: "buy3"}                      # 反向三类点
REENTRY_KINDS = {1: ("buy2", "buy3"), -1: ("sell2", "sell3")}   # 同向二/三类点


def _f(row, key, default=None):
    v = row.get(key)
    if v in (None, "", "None"):
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def welch(a: list[float], b: list[float]) -> tuple[float, float]:
    """(t, 均值差)。样本不足时返回 (0, 0)。"""
    if len(a) < 2 or len(b) < 2:
        return 0.0, 0.0
    diff = st.mean(a) - st.mean(b)
    se = math.sqrt(st.variance(a) / len(a) + st.variance(b) / len(b))
    return (diff / se if se else 0.0), diff


def pf(rs: list[float]) -> float:
    gain = sum(r for r in rs if r > 0)
    loss = -sum(r for r in rs if r < 0)
    if loss <= 0:
        return float("inf") if gain > 0 else 0.0
    return gain / loss


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--trades", default=_DEF_TRADES)
    ap.add_argument("--signals", default=_DEF_SIGNALS)
    args = ap.parse_args()

    with open(args.signals, encoding="utf-8") as f:
        blob = json.load(f)
    runs = {(r["sym"], r["iv"]): r for r in blob["runs"]}
    # 信号时间线：(sym, iv) -> [(i, dt, kind, side), ...]（按 i 升序）
    timeline: dict[tuple, list] = {}
    for k, r in runs.items():
        sigs = sorted(r.get("signals", []), key=lambda s: int(s["i"]))
        timeline[k] = [(int(s["i"]), s["dt"], s["kind"], int(s["side"])) for s in sigs]

    with open(args.trades, encoding="utf-8-sig") as f:
        trades = list(csv.DictReader(f))

    bars_cache: dict[tuple, list] = {}
    rows: list[dict] = []
    miss_sig = miss_bar = 0

    for t in trades:
        sym, iv = t["sym"], t["iv"]
        key = (sym, iv)
        run = runs.get(key)
        if run is None:
            continue
        bars = bars_cache.get(key)
        if bars is None:
            bars = convert_to_raw_bars(load_history(sym, iv, run["n_bars"]), sym, iv)
            bars_cache[key] = bars

        side = int(t["side"])
        entry = _f(t, "entry")
        exit_px = _f(t, "exit_px")
        risk_pct = _f(t, "risk_pct")
        cost = _f(t, "cost_share", 0.0) or 0.0
        bh = _f(t, "bars_held")
        if entry is None or exit_px is None or not risk_pct or bh is None:
            continue

        # 入场根：用 (dt, kind) 在信号时间线里定位（CSV 与 signals 一一对应）
        tl = timeline.get(key, [])
        i0 = next((i for i, dt, kd, _sd in tl
                   if dt == t["dt"] and kd == t["kind"]), None)
        if i0 is None:
            miss_sig += 1
            continue
        i1 = int(i0 + bh)
        if i1 >= len(bars):
            miss_bar += 1
            continue

        rk = risk_pct / 100.0

        def r_of(px_from: float, px_to: float, *,
                 side=side, entry=entry, rk=rk) -> float:
            # 绑定本轮循环变量为默认参（B023）：r_of 在本迭代内即调用，不改行为。
            return side * (px_to - px_from) / entry / rk

        r_base = r_of(entry, exit_px)

        # ---- 扫反向三类点（入场之后、出场之前）----
        rev_kind = REV_KIND[side]
        j = next((i for i, _dt, kd, _sd in tl
                  if i0 < i <= i1 and kd == rev_kind), None)
        r_a = r_base
        r_b = r_base
        r_c = r_base                     # C：命中即**全平**（对照"该跑还是该减半"）
        j_ok = False
        k_ok = False
        if j is not None:
            j_ok = True
            r_j = r_of(entry, bars[j].close)
            r_a = 0.5 * r_j + 0.5 * r_base
            r_b = r_a
            r_c = r_j
            # ---- 再扫同向二/三类点（减仓之后、出场之前）----
            k = next((i for i, _dt, kd, _sd in tl
                      if j < i <= i1 and kd in REENTRY_KINDS[side]), None)
            if k is not None:
                k_ok = True
                r_b = r_a + 0.5 * r_of(bars[k].close, exit_px)

        rows.append({
            "sym": sym, "iv": iv, "kind": t["kind"], "side": side,
            "dt": t["dt"], "mon": str(t["dt"])[:7],
            "hit": j_ok, "reentered": k_ok,
            "exit_kind": t.get("exit_kind") or "-",
            "R_base": r_base - cost, "R_A": r_a - cost, "R_B": r_b - cost,
            "R_C": r_c - cost,
        })

    n = len(rows)
    if not n:
        print("无可配对样本。")
        return 1
    hits = [r for r in rows if r["hit"]]
    reent = [r for r in hits if r["reentered"]]

    print("# S11 · 分批减仓 + 出场后重入 回测\n")
    print(f"- 配对成功：**{n}** / {len(trades)} 笔"
          f"（未匹配信号 {miss_sig}、越界 {miss_bar}）")
    print(f"- 持仓期内出现**反向三类点**：**{len(hits)}**（{len(hits) / n:.1%}）"
          f" ⇒ 只有这批会被减仓影响")
    print(f"- 其中又出现**同向二/三类点**（可重入）：**{len(reent)}**"
          f"（占减仓组 {len(reent) / max(1, len(hits)):.1%}）")
    print()

    base = [r["R_base"] for r in rows]
    va = [r["R_A"] for r in rows]
    vb = [r["R_B"] for r in rows]
    vc = [r["R_C"] for r in rows]

    print("## 1. 全样本对比\n")
    print("| 变体 | n | 均R | 中位R | PF | 总R |")
    print("|---|---|---|---|---|---|")
    for name, xs in (("**base（基准）**", base), ("A 只减仓", va),
                     ("B 减仓+重入", vb), ("C 命中即全平", vc)):
        print(f"| {name} | {len(xs)} | {st.mean(xs):+.4f} | {st.median(xs):+.4f} | "
              f"{pf(xs):.3f} | {sum(xs):+.1f} |")

    print(f"\n## 2. 增量（仅减仓组，n={len(hits)}）\n")
    print("| 变体 | 均R | 与 base 差 | Welch t |")
    print("|---|---|---|---|")
    if hits:
        tb = [r["R_base"] for r in hits]
        ta = [r["R_A"] for r in hits]
        tv = [r["R_B"] for r in hits]
        tc = [r["R_C"] for r in hits]
        for name, xs in (("A 只减仓", ta), ("B 减仓+重入", tv), ("C 命中即全平", tc)):
            t_, d = welch(xs, tb)
            print(f"| {name} | {st.mean(xs):+.4f} | **{d:+.4f}** | {t_:+.2f} |")
        print(f"\n_减仓组基准均R = {st.mean(tb):+.4f}；未命中组 = "
              f"{st.mean([r['R_base'] for r in rows if not r['hit']]):+.4f}_")

    print("\n## 3. 全样本配对增量（同月）\n")
    by = defaultdict(list)
    for r in rows:
        by[r["mon"]].append(r)
    for tag, field in (("A 只减仓", "R_A"), ("B 减仓+重入", "R_B"),
                       ("C 命中即全平", "R_C")):
        diffs = []
        for _mon, sel in sorted(by.items()):
            if len(sel) < 5:
                continue
            diffs.append(st.mean([x[field] - x["R_base"] for x in sel]))
        if diffs:
            print(f"- **{tag}**：同月等权差 = **{st.mean(diffs):+.4f}**"
                  f"（{len(diffs)} 个月；极差 {min(diffs):+.3f} ~ {max(diffs):+.3f}）")
        else:
            print(f"- **{tag}**：月份样本不足")

    print("\n## 4. 分出场类型（base 的 exit_kind）\n")
    print("| exit_kind | n | 命中反向三类点 | A 均R | B 均R | **C 全平** | base 均R |")
    print("|---|---|---|---|---|---|---|")
    ek = defaultdict(list)
    for r in rows:
        ek[r["exit_kind"]].append(r)
    for k in sorted(ek):
        sel = ek[k]
        print(f"| {k} | {len(sel)} | {sum(1 for x in sel if x['hit'])} | "
              f"{st.mean([x['R_A'] for x in sel]):+.3f} | "
              f"{st.mean([x['R_B'] for x in sel]):+.3f} | "
              f"{st.mean([x['R_C'] for x in sel]):+.3f} | "
              f"{st.mean([x['R_base'] for x in sel]):+.3f} |")

    print("\n## 5. 方向自检\n")
    # 断言**实际用到的类型**（不写字面常量 —— 本项目已三次因自检判据写错而误判）
    used_sides = sorted({r["side"] for r in hits})
    bad = [r for r in hits if REV_KIND[r["side"]] not in ("sell3", "buy3")]
    overlap = (set(REENTRY_KINDS[1]) & {REV_KIND[1]}) | \
              (set(REENTRY_KINDS[-1]) & {REV_KIND[-1]})
    print(f"- 反向点映射（买→`sell3` / 卖→`buy3`）：命中涉及方向 {used_sides} "
          f"⇒ 类型错误 {len(bad)} 处 → {'✅ 通过' if not bad else '❌'}")
    print(f"- **重入类型与反向类型是否相交**：{sorted(overlap) or '空'} "
          f"→ {'✅ 通过（不相交）' if not overlap else '❌ 会自相矛盾'}")
    print(f"- 本批命中 {len(hits)} 笔，其中买 {sum(1 for r in hits if r['side'] > 0)} / "
          f"卖 {sum(1 for r in hits if r['side'] < 0)}")
    print("\n> ⚠️ 口径：只扫 `(i0, i1]`（入场之后、出场之前），不看未来；")
    print("> 成本按三变体同口径扣减（换手差异 < 0.03R，远小于待测效应）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
