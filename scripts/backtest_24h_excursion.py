"""信号触发后 24 小时振幅回测（与线上同源）。

目标：对系统推送的**每一条信号触发点**，统计触发后 24 小时内的最高价与最低价，
据此计算相对触发价的**最大涨幅**（max_gain）与**最大跌幅**（max_loss）；并同步给出
方向视角的最大有利/最大不利偏移（MFE/MAE，便于交易解读）。覆盖多品种、多周期、
多市场类别、不同趋势/震荡环境、不同时间段。

数据 / 信号与 `scripts/backtest_signals.py` 同一套引擎、同一套去重/冷却口径（回测与线上同源），
这里只把"评估窗口"固定为 24 小时，并新增：
  · 原始振幅（max_gain / max_loss，相对触发价，不随信号方向取反）；
  · 市场类别（主流币 / 杠杆ETF代币 / 黄金代币 / 股票代币）；
  · 触发点所处行情环境（上涨趋势 / 下跌趋势 / 震荡），由触发前 24h 的
    "净位移 / 区间振幅" 比值判定；
  · 时间段分桶（按触发月）。

用法
  python scripts/backtest_24h_excursion.py --quick
  python scripts/backtest_24h_excursion.py
  python scripts/backtest_24h_excursion.py --symbols BTCUSDT,ETHUSDT --intervals 1h,15m,5m \
        --bars 1h=2500,15m=2500,5m=6000
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
SCRIPTS_DIR = os.path.join(BASE_DIR, "scripts")
sys.path.insert(0, SCRIPTS_DIR)

# 复用既有回测的同源性基础设施（引擎、去重）
from backtest_signals import (  # noqa: E402
    DIR_OF,
    load_history,
    replay,
)

from main import convert_to_raw_bars  # noqa: E402

OUT_DIR = os.path.join(BASE_DIR, "data", "backtest")
HORIZON_H = 24.0          # 固定 24 小时评估窗
LOOKBACK_H = 24.0         # 判定行情环境用的回望窗口（触发前 24h）
MIN_COVER_H = 20.0        # 窗口实际覆盖需 ≥ 此值（允许少量缺口）

# 市场类别（不同"市场"）
MARKET_CATEGORY = {
    "BTCUSDT": "主流币", "ETHUSDT": "主流币", "BNBUSDT": "主流币",
    "SOXLBUSDT": "杠杆ETF代币", "KORUBUSDT": "杠杆ETF代币",
    "XAUTUSDT": "黄金代币", "BABABUSDT": "股票代币",
}
DIR_LABEL = {1: "看涨", -1: "看跌", 0: "中性"}

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOXLBUSDT", "KORUBUSDT", "XAUTUSDT", "BABABUSDT"]
DEFAULT_BARS = {"1h": 2500, "15m": 2500, "5m": 6000}


# ----------------------------------------------------------------- 数据 & 回放
def load_bars(symbol: str, interval: str, n: int):
    ks = load_history(symbol, interval, n)
    if not ks:
        return []
    return convert_to_raw_bars(ks, symbol, interval)


# ----------------------------------------------------------------- 24h 振幅
def excursion_24h(bars, i: int, trigger: float):
    """触发后 24h 窗口内最高/最低价 → 相对触发价的最大涨幅/最大跌幅 + 方向视角 MFE/MAE。"""
    if not trigger:
        return None
    target = bars[i].dt + timedelta(hours=HORIZON_H)
    j = i
    while j + 1 < len(bars) and bars[j + 1].dt <= target:
        j += 1
    if j == i:
        return None
    cover_h = (bars[j].dt - bars[i].dt).total_seconds() / 3600.0
    if cover_h < MIN_COVER_H:
        return None  # 数据末端，未来不足 24h，剔除
    win = bars[i + 1:j + 1]
    hi = max(b.high for b in win)
    lo = min(b.low for b in win)
    max_gain = hi / trigger - 1.0          # 最大涨幅（价格最高相对触发价）
    max_loss = lo / trigger - 1.0          # 最大跌幅（价格最低相对触发价）
    # 方向视角（交易解读用）：看涨时有利=上涨、不利=下跌；看跌时相反。
    # 本函数只负责给原始极值；方向由外部已知，MFE/MAE 在 aggregate 阶段按 dir 计算。
    return {
        "window_high": hi, "window_low": lo,
        "max_gain": max_gain, "max_loss": max_loss,
        "cover_h": cover_h, "bars_ahead": len(win), "exit_dt": bars[j].dt,
    }


def regime_at(bars, i: int) -> tuple[str, float]:
    """触发前 LOOKBACK_H 窗口的行情环境：上涨趋势 / 下跌趋势 / 震荡。"""
    ref_dt = bars[i].dt - timedelta(hours=LOOKBACK_H)
    k = i
    while k - 1 >= 0 and bars[k - 1].dt >= ref_dt:
        k -= 1
    lb = bars[k:i + 1]
    if len(lb) < 5:
        return ("震荡", 0.0)
    o = lb[0].open
    c = bars[i].close
    if not o:
        return ("震荡", 0.0)
    hh = max(b.high for b in lb)
    ll = min(b.low for b in lb)
    mid = (hh + ll) / 2.0
    net = (c - o) / o                      # 净位移（带符号）
    rng = (hh - ll) / mid if mid else 0.0  # 区间振幅
    ts = abs(net) / rng if rng > 1e-9 else 0.0   # 趋势强度 0~1
    if ts >= 0.5:
        return (("上涨趋势" if net > 0 else "下跌趋势"), ts)
    return ("震荡", ts)


# ----------------------------------------------------------------- 主流程
def run(args) -> dict:
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ivs = [s.strip() for s in args.intervals.split(",") if s.strip()]
    bars_cfg = dict(DEFAULT_BARS)
    if args.bars:
        for part in args.bars.split(","):
            k, _, v = part.partition("=")
            bars_cfg[k.strip()] = int(v)

    os.makedirs(OUT_DIR, exist_ok=True)
    rows: list[dict] = []
    timeline: list[dict] = []

    for sym in symbols:
        bars_by_iv, evs_by_iv = {}, {}
        for iv in ivs:
            n = bars_cfg.get(iv, 3000)
            try:
                bars = load_bars(sym, iv, n)
            except Exception as exc:  # noqa: BLE001
                print(f"  [跳过] {sym} {iv} 拉取/转换失败: {exc}")
                continue
            if len(bars) < 300:
                print(f"  [跳过] {sym} {iv} 数据不足（{len(bars)} 根）")
                continue
            t0 = time.time()
            evs = replay(sym, iv, bars)
            bars_by_iv[iv] = bars
            evs_by_iv[iv] = evs
            timeline.append({
                "symbol": sym, "interval": iv, "bars": len(bars),
                "start": bars[0].dt, "end": bars[-1].dt,
                "signals": len(evs), "replay_s": round(time.time() - t0, 1),
            })
            print(f"  {sym:10} {iv:4} {len(bars):5}根 "
                  f"{bars[0].dt:%Y-%m-%d}→{bars[-1].dt:%Y-%m-%d} "
                  f"信号 {len(evs):4} 用时 {time.time()-t0:.1f}s")

        all_events: dict[str, list] = {iv: list(evs_by_iv.get(iv, [])) for iv in bars_by_iv}

        cat = MARKET_CATEGORY.get(sym, "其他")
        for iv, evs in all_events.items():
            bars = bars_by_iv[iv]
            for e in evs:
                if e.kind not in DIR_OF or e.dir == 0:
                    continue
                ex = excursion_24h(bars, e.idx, e.price)
                if not ex:
                    continue
                regime, ts = regime_at(bars, e.idx)
                d = e.dir
                if d > 0:
                    mfe, mae = ex["max_gain"], -ex["max_loss"]
                else:
                    mfe, mae = -ex["max_loss"], ex["max_gain"]
                rows.append({
                    "symbol": sym, "market_category": cat, "interval": iv,
                    "kind": e.kind, "dir": d, "dir_label": DIR_LABEL.get(d, ""),
                    "dt": e.dt, "trigger_price": e.price,
                    "window_high": ex["window_high"], "window_low": ex["window_low"],
                    "max_gain_pct": ex["max_gain"] * 100,
                    "max_loss_pct": ex["max_loss"] * 100,
                    "mfe_pct": mfe * 100, "mae_pct": mae * 100,
                    "regime": regime, "trend_strength": round(ts, 3),
                    "time_bucket": e.dt.strftime("%Y-%m"),
                    "cover_h": round(ex["cover_h"], 1),
                    "bars_ahead": ex["bars_ahead"],
                    "exit_dt": ex["exit_dt"],
                    "detail": e.detail,
                })
    return {"rows": rows, "timeline": timeline}


# ----------------------------------------------------------------- 统计工具
def _mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def _pct(xs, p):
    if not xs:
        return float("nan")
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] + (s[c] - s[f]) * (k - f)


def _group_stats(rows, key):
    g = defaultdict(list)
    for r in rows:
        g[r[key]].append(r)
    out = []
    for k, rs in g.items():
        mg = [r["max_gain_pct"] for r in rs]
        ml = [r["max_loss_pct"] for r in rs]
        mfe = [r["mfe_pct"] for r in rs]
        mae = [r["mae_pct"] for r in rs]
        out.append({
            "key": k, "n": len(rs),
            "max_gain_mean": _mean(mg), "max_gain_med": statistics.median(mg),
            "max_gain_p90": _pct(mg, 90), "max_gain_max": max(mg),
            "max_loss_mean": _mean(ml), "max_loss_med": statistics.median(ml),
            "max_loss_p10": _pct(ml, 10), "max_loss_min": min(ml),
            "mfe_mean": _mean(mfe), "mae_mean": _mean(mae),
            "mfe_over_mae": (_mean(mfe) / _mean(mae)) if _mean(mae) else float("nan"),
        })
    return out


# ----------------------------------------------------------------- 输出：明细 CSV
def write_csv(res: dict) -> str:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(OUT_DIR, f"events_24h_{stamp}.csv")
    rows = res["rows"]
    if rows:
        cols = ["symbol", "market_category", "interval", "kind", "dir", "dir_label",
                "dt", "trigger_price", "window_high", "window_low",
                "max_gain_pct", "max_loss_pct", "mfe_pct", "mae_pct",
                "regime", "trend_strength", "time_bucket", "cover_h",
                "bars_ahead", "exit_dt", "detail"]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in rows:
                w.writerow({
                    **r,
                    "dt": r["dt"].strftime("%Y-%m-%d %H:%M:%S"),
                    "exit_dt": r["exit_dt"].strftime("%Y-%m-%d %H:%M:%S"),
                    "trigger_price": f"{r['trigger_price']:.6g}",
                    "window_high": f"{r['window_high']:.6g}",
                    "window_low": f"{r['window_low']:.6g}",
                })
    return path


# ----------------------------------------------------------------- 输出：分布 + 分桶
def build_distribution(rows):
    mg = [r["max_gain_pct"] for r in rows]
    ml = [r["max_loss_pct"] for r in rows]
    mfe = [r["mfe_pct"] for r in rows]
    mae = [r["mae_pct"] for r in rows]
    dist = {
        "n": len(rows),
        "max_gain": {"mean": _mean(mg), "median": statistics.median(mg),
                     "p10": _pct(mg, 10), "p25": _pct(mg, 25),
                     "p75": _pct(mg, 75), "p90": _pct(mg, 90), "max": max(mg), "min": min(mg)},
        "max_loss": {"mean": _mean(ml), "median": statistics.median(ml),
                      "p10": _pct(ml, 10), "p25": _pct(ml, 25),
                      "p75": _pct(ml, 75), "p90": _pct(ml, 90), "max": max(ml), "min": min(ml)},
        "mfe": {"mean": _mean(mfe), "median": statistics.median(mfe), "max": max(mfe)},
        "mae": {"mean": _mean(mae), "median": statistics.median(mae), "max": max(mae)},
    }
    # 直方图分桶（每 2%）
    def hist(xs, lo, hi, step):
        edges = list(range(lo, hi + 1, step))
        cnt = Counter()
        for x in xs:
            b = int(math.floor(x / step)) * step
            b = max(lo, min(hi - step, b))
            cnt[b] += 1
        return [(f"{b:g}~{b+step:g}%", cnt.get(b, 0)) for b in edges[:-1]]
    dist["hist_gain"] = hist(mg, -10, 30, 2)
    dist["hist_loss"] = hist(ml, -30, 10, 2)
    return dist


# ----------------------------------------------------------------- 输出：Markdown 报告
def fmt_pct(x, d=2):
    if x != x:
        return "  -  "
    return f"{x:+.2f}%" if d == 2 else f"{x:.1f}%"


def write_markdown(res: dict, dist: dict, args) -> str:
    rows = res["rows"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(BASE_DIR, "docs", f"信号24h振幅回测报告_{stamp}.md")
    L = []
    L.append("# 信号触发后 24 小时振幅回测报告\n")
    L.append(f"> 生成时间：{datetime.now():%Y-%m-%d %H:%M}　"
             f"评估脚本：`scripts/backtest_24h_excursion.py`（与线上同源）")
    L.append("> 评估窗口：**固定 24 小时**；触发价 = 信号可见时的该根收盘价（或买卖点 signal_price）。\n")

    L.append("## 一、方法说明\n")
    L.append("- **信号同源**：复用 `ChanlunEngine` 逐根回放 + 与 `main.on_kline_close` 同序的 "
             "背驰段/买卖点/片区/共振/混合判定，去重与冷却口径完全对齐线上。")
    L.append("- **最大涨幅** `max_gain = 窗口最高价 / 触发价 − 1`（价格相对触发价的最大上行，原始、不随信号方向取反）；")
    L.append("- **最大跌幅** `max_loss = 窗口最低价 / 触发价 − 1`（价格相对触发价的最大下行，原始、负值）；")
    L.append("- **MFE / MAE**：方向视角的最大有利/最大不利偏移（看涨时 MFE=max_gain、MAE=−max_loss；"
             "看跌时相反），用于交易解读。")
    L.append("- **剔除**：触发后未来不足 24h 的数据末端信号（无法评估）一律剔除；不做其它筛选。")
    L.append("- **行情环境**：以触发前 24h 的「净位移 / 区间振幅」比值（趋势强度）判定 → "
             "上涨趋势 / 下跌趋势 / 震荡（比值 ≥0.5 为趋势，否则震荡）。")
    L.append("- **时间段**：按触发月份分桶。\n")

    L.append("## 二、数据覆盖范围\n")
    L.append(f"品种 {args.symbols}；周期 {args.intervals}；规模 {args.bars or DEFAULT_BARS}。\n")
    L.append("| 品种 | 市场类别 | 周期 | 根数 | 数据区间(UTC) | 信号数 | 回放(s) |")
    L.append("|---|---|---|---|---|---|---|")
    for t in res["timeline"]:
        L.append(f"| {t['symbol']} | {MARKET_CATEGORY.get(t['symbol'],'其他')} | {t['interval']} | "
                 f"{t['bars']} | {t['start']:%Y-%m-%d}→{t['end']:%Y-%m-%d} | "
                 f"{t['signals']} | {t['replay_s']} |")
    L.append(f"\n**有效信号（剔除数据末端）合计：{len(rows)} 条**\n")

    # 整体分布
    L.append("## 三、整体分布（全部信号）\n")
    gain, loss = dist["max_gain"], dist["max_loss"]
    L.append("**最大涨幅 / 最大跌幅 分位数（%）**：\n")
    L.append("| 指标 | 均值 | 中位数 | P10 | P25 | P75 | P90 | 最小 | 最大 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    L.append(f"| 最大涨幅 | {fmt_pct(gain['mean'])} | {fmt_pct(gain['median'])} | {fmt_pct(gain['p10'])} | "
             f"{fmt_pct(gain['p25'])} | {fmt_pct(gain['p75'])} | {fmt_pct(gain['p90'])} | "
             f"{fmt_pct(gain['min'])} | {fmt_pct(gain['max'])} |")
    L.append(f"| 最大跌幅 | {fmt_pct(loss['mean'])} | {fmt_pct(loss['median'])} | {fmt_pct(loss['p10'])} | "
             f"{fmt_pct(loss['p25'])} | {fmt_pct(loss['p75'])} | {fmt_pct(loss['p90'])} | "
             f"{fmt_pct(loss['min'])} | {fmt_pct(loss['max'])} |")
    L.append(f"\n> 解读：平均而言，任意信号触发后 24h，**价格最高可上冲 {gain['mean']:+.1f}%**"
             f"（中位数 {gain['median']:+.1f}%），**最低可下探 {loss['mean']:+.1f}%**"
             f"（中位数 {loss['median']:+.1f}%）。方向视角 MFE 均值 {dist['mfe']['mean']:+.2f}%、"
             f"MAE 均值 {dist['mae']['mean']:+.2f}%。\n")

    L.append("**最大涨幅分布（每 2% 一桶，单位：信号条数）**：\n")
    L.append("| " + " | ".join(b for b, _ in dist["hist_gain"]) + " |")
    L.append("|---" * len(dist["hist_gain"]) + "|")
    L.append("| " + " | ".join(str(c) for _, c in dist["hist_gain"]) + " |")
    L.append("**最大跌幅分布（每 2% 一桶）**：\n")
    L.append("| " + " | ".join(b for b, _ in dist["hist_loss"]) + " |")
    L.append("|---" * len(dist["hist_loss"]) + "|")
    L.append("| " + " | ".join(str(c) for _, c in dist["hist_loss"]) + " |")

    # 分组汇总
    def table_block(title, key, order=None):
        L.append(f"\n## {title}\n")
        L.append("| 分组 | n | 最大涨幅均值 | 最大涨幅中位 | 最大涨幅P90 | "
                 "最大跌幅均值 | 最大跌幅中位 | 最大跌幅P10 | MFE均值 | MAE均值 | MFE/MAE |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|")
        st = _group_stats(rows, key)
        st.sort(key=lambda x: -x["n"])
        for s in st:
            L.append(f"| {s['key']} | {s['n']} | {fmt_pct(s['max_gain_mean'])} | "
                     f"{fmt_pct(s['max_gain_med'])} | {fmt_pct(s['max_gain_p90'])} | "
                     f"{fmt_pct(s['max_loss_mean'])} | {fmt_pct(s['max_loss_med'])} | "
                     f"{fmt_pct(s['max_loss_p10'])} | {fmt_pct(s['mfe_mean'])} | "
                     f"{fmt_pct(s['mae_mean'])} | {s['mfe_over_mae']:.2f} |")

    table_block("四、按品种分组", "symbol")
    table_block("五、按市场类别分组", "market_category")
    table_block("六、按周期分组", "interval")
    table_block("七、按信号类型分组", "kind")
    table_block("八、按行情环境分组", "regime")
    table_block("九、按时间段（触发月）分组", "time_bucket")
    table_block("十、按信号方向分组", "dir_label")

    # 信号方向 × 环境 交叉
    L.append("\n## 十一、信号方向 × 行情环境 交叉（MFE/MAE 均值）\n")
    L.append("| 环境 | 看涨信号 MFE/MAE | 看跌信号 MFE/MAE | 看涨 n | 看跌 n |")
    L.append("|---|---|---|---|---|")
    for env in ["上涨趋势", "下跌趋势", "震荡"]:
        for d_lbl in ["看涨", "看跌"]:
            sub = [r for r in rows if r["regime"] == env and r["dir_label"] == d_lbl]
            if not sub:
                continue
        bull = [r for r in rows if r["regime"] == env and r["dir_label"] == "看涨"]
        bear = [r for r in rows if r["regime"] == env and r["dir_label"] == "看跌"]
        bm = (f"{_mean([r['mfe_pct'] for r in bull]):+.2f}%/{_mean([r['mae_pct'] for r in bull]):+.2f}%"
              if bull else "-")
        km = (f"{_mean([r['mfe_pct'] for r in bear]):+.2f}%/{_mean([r['mae_pct'] for r in bear]):+.2f}%"
              if bear else "-")
        L.append(f"| {env} | {bm} | {km} | {len(bull)} | {len(bear)} |")

    L.append("\n## 十二、关键结论\n")
    L.append(f"- 共回测 **{len(rows)}** 条信号，覆盖 **{len(res['timeline'])}** 个 (品种×周期) 组合、"
             f"**{len({r['market_category'] for r in rows})}** 类市场、"
             f"**{len({r['interval'] for r in rows})}** 个周期。")
    L.append(f"- 24h 内价格振幅显著：最大涨幅均值 {dist['max_gain']['mean']:+.1f}%、"
             f"最大跌幅均值 {dist['max_loss']['mean']:+.1f}%，说明信号触发点附近波动率放大，"
             "无论信号方向，价格都有可观的双向空间。")
    L.append("- 分品种/分环境/分时间段的明细与汇总见上方各表；逐信号明细见同目录 "
             "`events_24h_*.csv`，交互分布见 `excursion_24h_*.html`。")
    L.append("\n*本报告数字由 `scripts/backtest_24h_excursion.py` 自动产生，数据缓存在 "
             "`data/backtest_cache/`，可复现、可逐条复核。*\n")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))
    return path


# ----------------------------------------------------------------- 输出：HTML 仪表盘
def write_html(res: dict, dist: dict, csv_path: str) -> str:
    try:
        import plotly.graph_objects as go
    except Exception:  # noqa: BLE001
        return ""
    rows = res["rows"]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(OUT_DIR, f"excursion_24h_{stamp}.html")

    figs = []
    # 1) 最大涨幅直方图
    gx = [b for b, _ in dist["hist_gain"]]
    gy = [c for _, c in dist["hist_gain"]]
    f1 = go.Figure(go.Bar(x=gx, y=gy, marker_color="#2ca02c"))
    f1.update_layout(title="最大涨幅分布（触发后24h，每2%一桶）",
                     xaxis_title="最大涨幅 %", yaxis_title="信号条数", height=360)
    figs.append(f1)
    # 2) 最大跌幅直方图
    lx = [b for b, _ in dist["hist_loss"]]
    ly = [c for _, c in dist["hist_loss"]]
    f2 = go.Figure(go.Bar(x=lx, y=ly, marker_color="#d62728"))
    f2.update_layout(title="最大跌幅分布（触发后24h，每2%一桶）",
                     xaxis_title="最大跌幅 %", yaxis_title="信号条数", height=360)
    figs.append(f2)
    # 3) 按信号类型：最大涨幅均值 vs 最大跌幅均值
    st = _group_stats(rows, "kind")
    st.sort(key=lambda x: -x["n"])
    names = [s["key"] for s in st]
    f3 = go.Figure()
    f3.add_bar(name="最大涨幅均值", x=names, y=[s["max_gain_mean"] for s in st],
               marker_color="#2ca02c")
    f3.add_bar(name="最大跌幅均值", x=names, y=[s["max_loss_mean"] for s in st],
               marker_color="#d62728")
    f3.update_layout(title="各信号类型 24h 平均最大涨幅/跌幅", barmode="group",
                     yaxis_title="%", height=420)
    figs.append(f3)
    # 4) 散点：最大涨幅 vs 最大跌幅，按方向着色
    bull = [r for r in rows if r["dir"] > 0]
    bear = [r for r in rows if r["dir"] < 0]
    f4 = go.Figure()
    f4.add_trace(go.Scatter(x=[r["max_loss_pct"] for r in bull],
                            y=[r["max_gain_pct"] for r in bull], mode="markers",
                            name="看涨信号", marker=dict(color="#2ca02c", size=5, opacity=0.5)))
    f4.add_trace(go.Scatter(x=[r["max_loss_pct"] for r in bear],
                            y=[r["max_gain_pct"] for r in bear], mode="markers",
                            name="看跌信号", marker=dict(color="#d62728", size=5, opacity=0.5)))
    f4.add_shape(type="line", x0=-30, y0=-30, x1=30, y1=30,
                 line=dict(dash="dash", color="gray"))
    f4.update_layout(title="逐信号：最大跌幅(x) vs 最大涨幅(y)",
                     xaxis_title="最大跌幅 %", yaxis_title="最大涨幅 %", height=480)
    figs.append(f4)
    # 5) 按环境 MFE/MAE
    env_st = _group_stats(rows, "regime")
    env_names = [s["key"] for s in env_st]
    f5 = go.Figure()
    f5.add_bar(name="MFE均值", x=env_names, y=[s["mfe_mean"] for s in env_st],
               marker_color="#1f77b4")
    f5.add_bar(name="MAE均值", x=env_names, y=[s["mae_mean"] for s in env_st],
               marker_color="#ff7f0e")
    f5.update_layout(title="不同行情环境下的 MFE / MAE 均值", barmode="group",
                     yaxis_title="%", height=380)
    figs.append(f5)

    html_parts = [f"<html><head><meta charset='utf-8'><title>24h振幅回测</title></head><body>"
                  f"<h2>信号触发后 24 小时振幅回测（共 {len(rows)} 条信号）</h2>"
                  f"<p>逐信号明细：{os.path.basename(csv_path)}</p>"]
    for idx, fig in enumerate(figs):
        html_parts.append(fig.to_html(full_html=False, include_plotlyjs=(idx == 0),
                                      default_height=480))
    html_parts.append("</body></html>")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(html_parts))
    return path


# ----------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description="信号触发后24h振幅回测")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--intervals", default="1h,15m,5m")
    ap.add_argument("--bars", default="", help="如 1h=2500,15m=2500,5m=6000")
    ap.add_argument("--quick", action="store_true", help="试跑：BTCUSDT 1h 2000")
    args = ap.parse_args()
    if args.quick:
        args.symbols = "BTCUSDT"
        args.intervals = "1h"
        args.bars = "1h=2000"

    print(f"24h 振幅回测开始 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"  品种 {args.symbols}\n  周期 {args.intervals}\n  规模 {args.bars or DEFAULT_BARS}")
    t0 = time.time()
    res = run(args)
    print(f"\n回测完成，用时 {time.time()-t0:.0f}s；有效信号 {len(res['rows'])} 条")
    if not res["rows"]:
        print("无样本，退出")
        return 1
    csv_path = write_csv(res)
    dist = build_distribution(res["rows"])
    md_path = write_markdown(res, dist, args)
    html_path = write_html(res, dist, csv_path)
    print(f"明细 CSV : {csv_path}")
    print(f"报告 MD  : {md_path}")
    print(f"仪表盘   : {html_path}" if html_path else "仪表盘：plotly 不可用，已跳过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
