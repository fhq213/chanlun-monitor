"""回测明细分析：成本敏感性 / 三重障碍口径 / 关键切片（2026-09-16）。

读取 `data/backtest/events_*.csv`（最新一份）做二次聚合，输出报告所需的数字：
  1. 成本敏感性：0 / 12 / 26 bps 三档下的净胜率与期望收益（EV/笔）；
  2. 三重障碍口径（±2%）成功率（含路径判定）；
  3. 关键切片：分周期、分信号族。

运行：python scripts/backtest_analyze.py
"""
from __future__ import annotations

import glob
import math
import os

import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - r) / d, (c + r) / d)


def main() -> None:
    files = sorted(glob.glob(os.path.join(BASE_DIR, "data", "backtest",
                                          "events_*.csv")),
                   key=os.path.getmtime)
    if not files:
        print("未找到明细 CSV")
        return
    path = files[-1]
    df = pd.read_csv(path)
    print(f"明细：{os.path.basename(path)}  共 {len(df)} 行（信号×horizon）")


    # ---------------------------------------------------------- 1) 成本敏感性
    for H in (4, 24):
        sub = df[df.horizon_h == H]
        if sub.empty:
            continue
        print(f"\n{'='*96}\n① 成本敏感性  H={H}h（净胜率% / EV笔均%）\n{'='*96}")
        head = f"{'信号':15}{'n':>5} | {'0bps':>16} | {'12bps(合约)':>16} | {'26bps(现货)':>16}"
        print(head)
        print("-" * 96)
        order = sub.groupby("kind").size().sort_values(ascending=False)
        for kind in order.index:
            g = sub[sub.kind == kind]
            cells = []
            for bps in (0, 12, 26):
                net = g.dir_ret - bps / 10000
                cells.append(f"{(net > 0).mean()*100:5.1f}% / {net.mean()*100:+5.2f}%")
            print(f"{kind:15}{len(g):>5} | " + " | ".join(f"{c:>16}" for c in cells))

    # ---------------------------------------------------------- 2) 三重障碍
    for H in (4, 24):
        sub = df[df.horizon_h == H]
        if sub.empty:
            continue
        print(f"\n{'='*96}\n② 三重障碍口径（±2%，先到者胜；同根双触按失败）H={H}h\n{'='*96}")
        print(f"{'信号':15}{'n':>5}{'成功率':>9}{'95%CI':>18}{'vs 净终点胜率':>14}")
        print("-" * 96)
        for kind in sub.groupby("kind").size().sort_values(ascending=False).index:
            g = sub[sub.kind == kind]
            k = int(g.hit_barrier.sum())
            n = len(g)
            lo, hi = wilson(k, n)
            net_end = (g.net_ret > 0).mean() * 100
            print(f"{kind:15}{n:>5}{k/n*100:>8.1f}%{f'[{lo*100:.1f}%, {hi*100:.1f}%]':>18}"
                  f"{k/n*100 - net_end:>+13.1f}pp")

    # ---------------------------------------------------------- 3) 分周期切片
    for H, title in ((4, "1m/15m/1h 均覆盖"), (24, "1h 与 15m 覆盖")):
        sub = df[df.horizon_h == H]
        if sub.empty:
            continue
        print(f"\n{'='*96}\n③ 分周期（H={H}h，{title}）：净胜率% / EV% / n\n{'='*96}")
        piv_hit = sub.assign(hit=(sub.net_ret > 0)).pivot_table(
            index="kind", columns="interval", values="hit", aggfunc="mean") * 100
        piv_ev = sub.pivot_table(index="kind", columns="interval",
                                 values="net_ret", aggfunc="mean") * 100
        piv_n = sub.pivot_table(index="kind", columns="interval",
                                values="net_ret", aggfunc="count")
        order = sub.groupby("kind").size().sort_values(ascending=False).index
        for kind in order:
            parts = []
            for iv in ("1m", "15m", "1h"):
                if iv in piv_n.columns and not pd.isna(piv_n.loc[kind, iv]):
                    nn = int(piv_n.loc[kind, iv])
                    if nn >= 5:
                        parts.append(f"{iv}={piv_hit.loc[kind, iv]:.0f}%"
                                     f"({piv_ev.loc[kind, iv]:+.2f}%,n={nn})")
            if parts:
                print(f"  {kind:14} " + "  ".join(parts))

    # ---------------------------------------------------------- 4) 长窗口走势
    print(f"\n{'='*96}\n④ 长窗口（1h 周期）：净胜率% / EV% / n\n{'='*96}")
    one_h = df[df.interval == "1h"]
    for kind in one_h.groupby("kind").size().sort_values(ascending=False).index:
        g = one_h[one_h.kind == kind]
        if len(g) < 20:
            continue
        parts = []
        for H in sorted(g.horizon_h.unique()):
            gg = g[g.horizon_h == H]
            if len(gg) >= 5:
                parts.append(f"H{int(H)}h={(gg.net_ret>0).mean()*100:.0f}%"
                             f"({gg.net_ret.mean()*100:+.2f}%,n={len(gg)})")
        print(f"  {kind:14} " + "  ".join(parts))

    # ---------------------------------------------------------- 5) MFE/MAE
    print(f"\n{'='*96}\n⑤ 方向视角 MFE / MAE（H=24h，用于止损止盈参考）\n{'='*96}")
    sub = df[df.horizon_h == 24]
    print(f"{'信号':15}{'n':>5}{'MFE均值':>10}{'MAE均值':>10}{'MFE/MAE':>10}")
    print("-" * 96)
    for kind in sub.groupby("kind").size().sort_values(ascending=False).index:
        g = sub[sub.kind == kind]
        if len(g) < 20:
            continue
        mfe, mae = g.mfe.mean() * 100, g.mae.mean() * 100
        print(f"{kind:15}{len(g):>5}{mfe:>9.2f}%{mae:>9.2f}%{mfe/mae:>10.2f}")


if __name__ == "__main__":
    main()
