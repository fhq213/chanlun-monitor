#!/usr/bin/env python3
"""段级买卖点质量 · 分层分析（读 `seg_point_quality.py` 产出的 CSV）。

把原始逐点数据切成多维切片，找出「哪一类点、在什么条件下、靠近什么周期」才有正期望。

分层维度：
  · 类型（六类严苛点 + 同级别分解两类）
  · 周期（1m/3m/5m/15m/30m/1h/2h/4h/1d）
  · 市场状态（trend / consolidation）
  · 背驰级别（trend / consolidation / -）
  · ATR 归一化后的大/小波动品种
  · 作废率 vs 前向收益的关系

输出 Markdown 报告 + 关键「可操作组合」排序表。
"""
from __future__ import annotations

import argparse
import csv
import statistics
from collections import defaultdict

HORIZONS = [1, 3, 5, 10, 20, 40]
IV_ORDER = ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"]


def _f(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _med(vs):
    vs = [v for v in vs if v is not None]
    return statistics.median(vs) if vs else None


def _mean(vs):
    vs = [v for v in vs if v is not None]
    return sum(vs) / len(vs) if vs else None


def _win(vs):
    vs = [v for v in vs if v is not None]
    return 100.0 * sum(1 for v in vs if v > 0) / len(vs) if vs else None


def load(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            d = {
                "symbol": r["symbol"], "interval": r["interval"],
                "ptype": r["ptype"], "dt": r["bar_dt"],
                "regime": r["regime"] or "none",
                "div_level": r["div_level"] or "-",
                "mae": _f(r["mae"]), "mfe": _f(r["mfe"]),
                "invalidated": r["invalidated"] == "1",
                "inval_bars": _f(r["inval_bars"]),
                "atr": _f(r["atr"]),
                "entry": _f(r["entry"]),
            }
            for h in HORIZONS:
                d[f"h{h}"] = _f(r.get(f"fwd_h{h}"))
            rows.append(d)
    return rows


def group_stats(rows: list[dict], key: str) -> dict:
    g: dict = defaultdict(list)
    for r in rows:
        g[r[key]].append(r)
    out = {}
    for k, sub in g.items():
        n = len(sub)
        st = {"n": n, "inv": 100.0 * sum(1 for r in sub if r["invalidated"]) / n}
        for h in HORIZONS:
            vs = [r[f"h{h}"] for r in sub]
            st[f"h{h}"] = (_mean(vs), _med(vs), _win(vs))
        st["mae"] = _med([r["mae"] for r in sub])
        st["mfe"] = _med([r["mfe"] for r in sub])
        out[k] = st
    return out


def _cell(st, h) -> str:
    m, md, w = st[f"h{h}"]
    if m is None:
        return "-"
    return f"{m:+.2f}%/{md:+.2f}%/{w:.0f}%"


def table(stats: dict, title: str, order=None, min_n: int = 1) -> list[str]:
    keys = [k for k in (order or sorted(stats)) if k in stats and stats[k]["n"] >= min_n]
    if not keys:
        return [f"\n### {title}\n", "（样本不足）\n"]
    L = [f"\n### {title}\n"]
    L.append("| 分组 | N | 作废率 | " + " | ".join(f"H{h}" for h in HORIZONS) + " | MAE中位 | MFE中位 |")
    L.append("|" + "---|" * (4 + len(HORIZONS)))
    for k in keys:
        st = stats[k]
        L.append("| " + " | ".join(
            [str(k), str(st["n"]), f"{st['inv']:.0f}%"]
            + [_cell(st, h) for h in HORIZONS]
            + [f"{st['mae']:+.2f}" if st["mae"] is not None else "-",
               f"{st['mfe']:+.2f}" if st["mfe"] is not None else "-"]
        ) + " |")
    return L


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="/tmp/pq_full.csv")
    ap.add_argument("--out", default="/tmp/pq_analysis.md")
    ap.add_argument("--min-n", type=int, default=20)
    args = ap.parse_args()

    rows = load(args.csv)
    L = ["# 段级买卖点质量 · 分层分析\n"]
    L.append(f"样本：{len(rows)} 个点 / "
             f"{len({r['symbol'] for r in rows})} 个品种 / "
             f"{len({r['interval'] for r in rows})} 个周期\n")
    L.append("每格格式：**均值/中位/胜率**（净收益，已扣往返成本）\n")

    # 总览
    L += table(group_stats(rows, "ptype"), "按类型（全部周期合并）", min_n=args.min_n)

    # 买卖分开
    buy_types = {"seg_buy1", "seg_buy2", "seg_buy3", "sl_buy"}
    sell_types = {"seg_sell1", "seg_sell2", "seg_sell3", "sl_sell"}
    L += table(group_stats([r for r in rows if r["ptype"] in buy_types], "ptype"),
               "只看买点", min_n=args.min_n)
    L += table(group_stats([r for r in rows if r["ptype"] in sell_types], "ptype"),
               "只看卖点", min_n=args.min_n)

    # 按周期
    L += table(group_stats(rows, "interval"), "按周期（全类型合并）",
               order=IV_ORDER, min_n=args.min_n)

    # 类型 × 周期（只挑样本足够的）
    L.append("\n### 类型 × 周期 交叉（N≥%d）\n" % args.min_n)
    cross: dict = defaultdict(list)
    for r in rows:
        cross[f"{r['ptype']}@{r['interval']}"].append(r)
    gs = group_stats([dict(r, _k=f"{r['ptype']}@{r['interval']}") for r in rows], "_k")
    big = {k: v for k, v in gs.items() if v["n"] >= args.min_n}
    L += table(big, "类型 × 周期", min_n=args.min_n)

    # 市场状态
    L += table(group_stats(rows, "regime"), "按市场状态", min_n=args.min_n)
    # 背驰级别
    L += table(group_stats(rows, "div_level"), "按背驰级别", min_n=args.min_n)

    # 作废率 vs 收益关系
    L.append("\n### 作废率 vs 前向收益（看「止损是否有效」）\n")
    L.append("| 类型 | N | 作废率 | 作废组 H20 均值 | 未作废组 H20 均值 |")
    L.append("|---|---|---|---|---|")
    for ptype in sorted({r["ptype"] for r in rows}):
        sub = [r for r in rows if r["ptype"] == ptype]
        if len(sub) < args.min_n:
            continue
        inv = [r["h20"] for r in sub if r["invalidated"]]
        alive = [r["h20"] for r in sub if not r["invalidated"]]
        L.append(f"| {ptype} | {len(sub)} | "
                 f"{100.0*len(inv)/len(sub):.0f}% | "
                 f"{_mean(inv):+.2f}% | {_mean(alive):+.2f}% |")

    # 最佳组合排序（H20 均值最高，且样本够）
    L.append("\n### 组合排序（按 H20 均值，N≥%d）\n" % max(15, args.min_n // 2))
    ranked = sorted(big.items(), key=lambda kv: -(kv[1]["h20"][0] or -999))
    L.append("| 排名 | 组合 | N | H20 均值 | H20 中位 | H20 胜率 | H10 均值 | 作废率 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for i, (k, st) in enumerate(ranked[:25], 1):
        m, md, w = st["h20"]
        m10 = st["h10"][0]
        L.append(f"| {i} | {k} | {st['n']} | {m:+.2f}% | {md:+.2f}% | {w:.0f}% | "
                 f"{m10:+.2f}% | {st['inv']:.0f}% |")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    print(f"分析完成 → {args.out}（{len(rows)} 个点）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
