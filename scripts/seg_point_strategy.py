#!/usr/bin/env python3
"""入场点 × 出场规则 网格回测：找出「哪类点数最适合什么策略」。

输入：`seg_point_quality.py` 产出的 CSV（每条 = 一个入场点，含类型/方向/时间/ATR）。
输出：每种「点类型 × 出场规则」的权益级指标（胜率/期望/盈亏比/最大回撤/连亏/持仓时长）。

## 为什么分开两步
第一步（质量统计）回答「点本身的好坏」；这一步回答「**配什么出场才赚钱**」。
很多点单纯持有是负期望，但配 ATR 止损 + 移动止盈就能转正 —— 这两件事必须分开看。

## 出场规则（互相对照）
  · hold_N         固定持有 N 根
  · atr_tp_sl      止盈 a×ATR / 止损 b×ATR（先到先算）
  · reverse        遇反向同类点平仓（需要该点仍有效）
  · chandelier     吊灯止损：最高点回撤 k×ATR 出场（只跟对己方有利的一侧）
  · time_exit      超时 M 根强制平仓（配合 atr_tp_sl）

## 指标
  n / 胜率 / 平均净收益 / 中位 / 盈亏比 / 期望 / 累计 / 最大回撤 / 最大连亏 / 中位持仓根数

用法：
    .venv/bin/python scripts/seg_point_strategy.py --csv /tmp/pq_full.csv \
        --data '/root/workspace/acceptance/data/*.json' --out /tmp/ps.md
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


# ──────────────────── 数据加载（只取价格，不建引擎）────────────────────
def _load_prices(path: str) -> tuple[str, str, list[tuple[datetime, float, float, float]]]:
    """返回 (sym, iv, [(dt, high, low, close)])。"""
    name = os.path.basename(path)
    if name.endswith(".json"):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        sym = d.get("symbol") or name.split("_")[0]
        iv = d.get("interval") or (name.split("_")[1] if "_" in name else "15m")
        out = []
        def _g(_r, *ns, default=0.0):
            for n in ns:
                if n in _r and _r[n] is not None:
                    return _r[n]
            return default

        for r in d.get("bars") or []:
            out.append((datetime.fromisoformat(r["dt"]),
                        float(_g(r, "h", "high")), float(_g(r, "l", "low")),
                        float(_g(r, "c", "close"))))
        return sym, iv, out
    # gz 币安原始
    import gzip
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    rows = raw if isinstance(raw, list) else raw.get("bars") or []
    sym, iv = name[:-8].split("_")[0], name[:-8].split("_")[1]
    out = []
    for r in rows:
        try:
            out.append((datetime.utcfromtimestamp(int(r[0]) / 1000.0),
                        float(r[2]), float(r[3]), float(r[4])))
        except (TypeError, ValueError, IndexError):
            continue
    return sym, iv, out


# ──────────────────── 单点模拟 ────────────────────
def simulate(bars, k, is_buy, atr, *, rule, fee_bps,
             hold_n=20, tp_atr=3.0, sl_atr=1.5, chand_atr=2.0,
             time_exit=40, max_h=200) -> dict | None:
    """从 bars[k] 收盘入场，按规则出场。返回 {ret_pct, bars_held, reason}。"""
    if atr is None or atr <= 0:
        return None
    entry = float(bars[k][3])
    if entry <= 0:
        return None
    sgn = 1.0 if is_buy else -1.0
    n = len(bars)
    end = min(n, k + 1 + max_h)
    tp = entry + sgn * tp_atr * atr
    sl = entry - sgn * sl_atr * atr
    best = entry
    cost = 2 * fee_bps / 100.0

    for i in range(k + 1, end):
        h, lo_, c = float(bars[i][1]), float(bars[i][2]), float(bars[i][3])

        if rule == "hold_N":
            if i - k >= hold_n:
                return {"ret_pct": ((c - entry) / entry * 100.0 * sgn) - cost,
                        "bars_held": i - k, "reason": "hold"}
            continue

        if rule in ("atr_tp_sl", "time_exit"):
            hit_tp = (h >= tp) if is_buy else (lo_ <= tp)
            hit_sl = (lo_ <= sl) if is_buy else (h >= sl)
            # 同根先判止损（保守，避免用未来信息美化）
            if hit_sl:
                return {"ret_pct": -sl_atr * atr / entry * 100.0 - cost,
                        "bars_held": i - k, "reason": "sl"}
            if hit_tp:
                return {"ret_pct": tp_atr * atr / entry * 100.0 - cost,
                        "bars_held": i - k, "reason": "tp"}
            if rule == "time_exit" and i - k >= time_exit:
                return {"ret_pct": ((c - entry) / entry * 100.0 * sgn) - cost,
                        "bars_held": i - k, "reason": "time"}
            continue

        if rule == "chandelier":
            best = max(best, h) if is_buy else min(best, lo_)
            trail = (best - chand_atr * atr) if is_buy else (best + chand_atr * atr)
            if (lo_ <= trail) if is_buy else (h >= trail):
                px = trail
                return {"ret_pct": ((px - entry) / entry * 100.0 * sgn) - cost,
                        "bars_held": i - k, "reason": "trail"}
            continue

    # 到 max_h 未出场
    j = min(n - 1, end - 1)
    if j <= k:
        return None
    return {"ret_pct": ((float(bars[j][3]) - entry) / entry * 100.0 * sgn) - cost,
            "bars_held": j - k, "reason": "timeout"}


# ──────────────────── 指标 ────────────────────
def metrics(trades: list[dict]) -> dict:
    if not trades:
        return {"n": 0}
    rets = [t["ret_pct"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    eq, peak, mdd, streak, max_streak = 0.0, 0.0, 0.0, 0, 0
    for r in rets:
        eq += r
        peak = max(peak, eq)
        mdd = max(mdd, peak - eq)
        if r <= 0:
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            streak = 0
    return {
        "n": len(rets),
        "win": 100.0 * len(wins) / len(rets),
        "mean": sum(rets) / len(rets),
        "median": statistics.median(rets),
        "pf": (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else None,
        "cum": eq,
        "mdd": mdd,
        "max_loss_streak": max_streak,
        "hold_med": statistics.median([t["bars_held"] for t in trades]),
        "tp_rate": 100.0 * sum(1 for t in trades if t["reason"] == "tp") / len(trades),
        "sl_rate": 100.0 * sum(1 for t in trades if t["reason"] == "sl") / len(trades),
    }


RULES = [
    ("hold_20", {"rule": "hold_N", "hold_n": 20}),
    ("hold_40", {"rule": "hold_N", "hold_n": 40}),
    ("atr 1.5/3", {"rule": "atr_tp_sl", "tp_atr": 3.0, "sl_atr": 1.5}),
    ("atr 2/2", {"rule": "atr_tp_sl", "tp_atr": 2.0, "sl_atr": 2.0}),
    ("atr 3/1", {"rule": "atr_tp_sl", "tp_atr": 3.0, "sl_atr": 1.0}),
    ("atr 2/1 + 超时40", {"rule": "time_exit", "tp_atr": 2.0, "sl_atr": 1.0,
                          "time_exit": 40}),
    ("吊灯 2ATR", {"rule": "chandelier", "chand_atr": 2.0}),
    ("吊灯 3ATR", {"rule": "chandelier", "chand_atr": 3.0}),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="/tmp/pq_full.csv")
    ap.add_argument("--data", default="/root/workspace/acceptance/data/*.json,"
                                      "data/backtest_cache/*.json.gz")
    ap.add_argument("--out", default="/tmp/ps.md")
    ap.add_argument("--fee-bps", type=float, default=10.0)
    ap.add_argument("--min-n", type=int, default=15)
    args = ap.parse_args()

    # 载入价格表（按 sym|iv 索引 dt -> 下标）
    paths: list[str] = []
    for pat in [x.strip() for x in args.data.split(",") if x.strip()]:
        paths.extend(glob.glob(pat))
    price: dict = {}
    idxmap: dict = {}
    for p in sorted(set(paths)):
        try:
            sym, iv, bars = _load_prices(p)
        except Exception:  # noqa: BLE001
            continue
        if len(bars) < 200:
            continue
        key = f"{sym}|{iv}"
        # 同名不同长度：保留更长的
        if key in price and len(price[key]) >= len(bars):
            continue
        price[key] = bars
        idxmap[key] = {b[0]: i for i, b in enumerate(bars)}
    print(f"价格表 {len(price)} 组")

    # 载入入场点
    with open(args.csv, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    print(f"入场点 {len(rows)} 个")

    # 按 (类型, 规则) 汇总
    buckets: dict = defaultdict(list)
    skipped = 0
    for r in rows:
        key = f"{r['symbol']}|{r['interval']}"
        bars = price.get(key)
        if not bars:
            skipped += 1
            continue
        dt = datetime.fromisoformat(r["bar_dt"])
        k = idxmap[key].get(dt)
        if k is None or k + 2 >= len(bars):
            skipped += 1
            continue
        atr = float(r["atr"]) if r["atr"] else 0.0
        is_buy = r["ptype"].endswith("buy") or r["ptype"].startswith("seg_buy")
        for name, kw in RULES:
            res = simulate(bars, k, is_buy, atr, fee_bps=args.fee_bps, **kw)
            if res:
                buckets[(r["ptype"], name)].append(res)
    print(f"跳过 {skipped} 个（无价格表/时间对不上）\n")

    L = ["# 入场点 × 出场规则 网格回测\n"]
    L.append(f"入场点 {len(rows)} 个 / 价格表 {len(price)} 组 / 跳过 {skipped}\n")
    L.append(f"成本：单边 {args.fee_bps:g} bps（往返已扣）\n")

    types = sorted({k[0] for k in buckets})
    for rule_name, _ in RULES:
        L.append(f"\n## 出场规则：{rule_name}\n")
        L.append("| 类型 | N | 胜率 | 均值 | 中位 | 盈亏比 | 累计 | 最大回撤 | 最大连亏 | 中位持仓 | TP率 | SL率 |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for t in types:
            m = metrics(buckets.get((t, rule_name), []))
            if m["n"] < args.min_n:
                continue
            pf = f"{m['pf']:.2f}" if m["pf"] is not None else "-"
            L.append(f"| {t} | {m['n']} | {m['win']:.0f}% | {m['mean']:+.2f}% | "
                     f"{m['median']:+.2f}% | {pf} | {m['cum']:+.0f}% | "
                     f"{m['mdd']:.1f}% | {m['max_loss_streak']} | "
                     f"{m['hold_med']:.0f} | {m['tp_rate']:.0f}% | {m['sl_rate']:.0f}% |")

    # 最佳组合总排
    L.append("\n## 全部「类型 × 规则」按均值排序（N≥%d）\n" % args.min_n)
    ranked = [(k, metrics(v)) for k, v in buckets.items()
              if metrics(v)["n"] >= args.min_n]
    ranked.sort(key=lambda kv: -kv[1]["mean"])
    L.append("| 排名 | 类型 | 规则 | N | 胜率 | 均值 | 盈亏比 | 累计 | 最大回撤 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for i, ((t, rn), m) in enumerate(ranked[:30], 1):
        pf = f"{m['pf']:.2f}" if m["pf"] is not None else "-"
        L.append(f"| {i} | {t} | {rn} | {m['n']} | {m['win']:.0f}% | "
                 f"{m['mean']:+.2f}% | {pf} | {m['cum']:+.0f}% | {m['mdd']:.1f}% |")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    print(f"完成 → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
