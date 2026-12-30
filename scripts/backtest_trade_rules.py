"""买卖点信号的**出入场规则**回测（2026-09-30 用户需求）。

## 为什么做这个
用户观察：**大部分买卖点入场点位本身较合理，但受「打破即作废」原则影响，
许多信号被判定为取消**。⇒ 系统的作废判据（价格越过锚定价位、零容差）对交易过紧，
需要一套**略宽松的止损 + 明确盈亏比 + 盈利后保护性止损**的实战规则，并用数据验证。

## ⚠️ v1 → v2 的方法论修正（重要，别退回 v1）
v1 直接拿「信号的结构位」（`signal_price`＝笔极值/段端点）当止损，实测
**风险距离中位仅 0.21%、持仓中位 0.5 小时**（BTC 15m）——那已是**噪声尺度**：
回测胜率/均R 会被随机波动支配，且未计手续费，实盘不可复现。
⇒ v2 三处修正：
  1. **止损取「结构位」与「入场价 ∓ k×ATR」中更远者**（ATR(14)）——给风险距离一个
     波动率下限，这才叫「合理且略宽松」；
  2. **计双边手续费**（默认单边 5bp，`--fee-bps` 可调），R 用净收益算；
  3. 输出 **风险距离 / 成本占风险比**，让「这笔信号值不值得做」可见。

## 规则（全部参数化可回退）

| 环节 | 规则 |
|---|---|
| 入场 | 信号当根**收盘价**（信号收盘后才可见，收盘价可实现） |
| 方向 | **顺势**：买点做多 / 卖点做空（与 `backtest_reverse_pnl` 的反向刻意不同） |
| 止损 | `max(结构位放宽 tol, k×ATR)` 的**更远者**；k=0 即退回纯结构位（v1 对照） |
| 止盈 | `入场价 ± RR × 风险` 固定盈亏比，RR ∈ {1.5, 2, 3} |
| 保护性止损 | `be`：浮盈峰值 ≥1R → 移止损到**保本**；`trail`：≥1R 保本、≥1.5R **锁定 0.5R** |
| 超时 | 按周期设最大持有（5m→24h、15m→48h、1h→96h…）→ 收盘平仓 |

**保守假设**：同一根K线内止损与止盈都被触及时，一律**先算止损**。

用法：
    python scripts/backtest_trade_rules.py --quick
    python scripts/backtest_trade_rules.py
    python scripts/backtest_trade_rules.py --symbols BTCUSDT,ETHUSDT --intervals 15m
"""
from __future__ import annotations

import argparse
import csv
import os
import statistics as st
import sys
import time
from collections import defaultdict
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backtest_signals import (  # noqa: E402
    DEFAULT_SYMBOLS,
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(BASE_DIR, "data", "backtest")

# ---- 参数网格 -------------------------------------------------------------
TOL_GRID = (0.005, 0.010, 0.015, 0.020)  # 结构位**放宽幅度**（主网格，对应"略宽松"）
ATR_FLOOR_K = 1.5                        # 止损的波动率**兜底**下限（×ATR14），仅当结构位更近时生效
RR_GRID = (1.5, 2.0, 3.0)                # 盈亏比
PROTECT_GRID = ("none", "be", "trail")   # 保护性止损档
ATR_N = 14
MAX_HOURS = {"1m": 8, "5m": 24, "15m": 48, "30m": 72, "1h": 96, "4h": 168}
PROTECT_CN = {"none": "无", "be": "保本@1R", "trail": "保本@1R+锁0.5R@1.5R"}


# ---------------------------------------------------------------- ATR
def atr_series(bars, n: int = ATR_N) -> list[float]:
    """真实波幅均值（Wilder 的简单均值版，足够用于止损尺度）。"""
    out: list[float] = []
    buf: list[float] = []
    prev_close = None
    for b in bars:
        h, low, c = float(b.high), float(b.low), float(b.close)
        tr = h - low if prev_close is None else max(
            h - low, abs(h - prev_close), abs(low - prev_close))
        prev_close = c
        buf.append(tr)
        if len(buf) > n:
            buf.pop(0)
        out.append(sum(buf) / len(buf))
    return out


# ---------------------------------------------------------------- 信号收集
def collect_signals(sym: str, iv: str, bars) -> list[dict]:
    """逐根回放收集**笔级 + 段级全部买卖点**（与推送同口径的按笔/按段去重）。

    ⚠️ 只调 4 个买卖点判定，**不调片区背离**（`zone_divergence` 每根 O(n²) 重算，
    会把耗时抬到不可接受）；本策略只用买卖点，不损口径。
    """
    init = max(100, len(bars) // 3)
    eng = ChanlunEngine(sym, iv, bars[:init])
    seen: set = set()
    out: list[dict] = []
    for i in range(init, len(bars)):
        if not eng.update(bars[i]):
            continue
        checks = (
            ("bi", True, eng.check_buy_point()),
            ("bi", False, eng.check_sell_point()),
            ("seg", True, eng.check_segment_buy_point()),
            ("seg", False, eng.check_segment_sell_point()),
        )
        for level, is_buy, res in checks:
            if not getattr(res, "has_signal", False):
                continue
            if level == "bi":
                kind = getattr(res, "buy_type" if is_buy else "sell_type", None)
                anchor = getattr(res, "bi_sdt", None)
            else:
                kind = getattr(res, "point_type", None)
                anchor = getattr(res, "seg_start_dt", None)
            if not kind:
                continue
            key = (level, str(kind), str(anchor))
            if key in seen:
                continue
            seen.add(key)
            ref = getattr(res, "signal_price", None)
            out.append({
                "sym": sym, "iv": iv, "i": i, "dt": bars[i].dt,
                "kind": str(kind), "level": level,
                "side": 1 if is_buy else -1,
                "entry": float(bars[i].close),
                "ref": float(ref) if ref else float(bars[i].close),
            })
    return out


# ---------------------------------------------------------------- 单笔模拟
def simulate(bars, atr, sig: dict, tol: float, rr: float, protect: str,
             max_hours: float, fee: float) -> dict:
    """按规则模拟一笔（**净 R**，已扣双边手续费）。"""
    i0 = sig["i"]
    side = sig["side"]
    e = sig["entry"]
    ref = sig["ref"]
    a = atr[i0] if i0 < len(atr) else 0.0

    # 止损 = 结构位放宽 `tol` 之后的价位；再用 ATR 兜底（取**更远者**）
    if side == 1:
        stop = min(ref * (1.0 - tol), e - ATR_FLOOR_K * a)
        if stop >= e:
            stop = e * (1.0 - 0.002)
    else:
        stop = max(ref * (1.0 + tol), e + ATR_FLOOR_K * a)
        if stop <= e:
            stop = e * (1.0 + 0.002)
    risk = abs(e - stop)
    if risk <= 1e-12:
        return {}
    tp = e + side * rr * risk
    deadline = bars[i0].dt + timedelta(hours=max_hours)
    cost_px = e * fee * 2.0                       # 双边成本（按入场价折算）

    peak = 0.0
    j = i0
    exit_kind, exit_px = "eod", None
    while j + 1 < len(bars):
        j += 1
        b = bars[j]
        if b.dt > deadline:
            exit_kind, exit_px = "timeout", float(b.close)
            break
        if side == 1:
            if protect == "be" and peak >= 1.0:
                stop = max(stop, e)
            elif protect == "trail":
                if peak >= 1.0:
                    stop = max(stop, e)
                if peak >= 1.5:
                    stop = max(stop, e + 0.5 * risk)
        else:
            if protect == "be" and peak >= 1.0:
                stop = min(stop, e)
            elif protect == "trail":
                if peak >= 1.0:
                    stop = min(stop, e)
                if peak >= 1.5:
                    stop = min(stop, e - 0.5 * risk)

        if side == 1:
            if b.low <= stop:
                exit_kind, exit_px = "sl", stop
                break
            if b.high >= tp:
                exit_kind, exit_px = "tp", tp
                break
        else:
            if b.high >= stop:
                exit_kind, exit_px = "sl", stop
                break
            if b.low <= tp:
                exit_kind, exit_px = "tp", tp
                break

        fav = ((float(b.high) - e) if side == 1 else (e - float(b.low))) / risk
        peak = max(peak, fav)

    if exit_px is None:
        exit_px = float(bars[j].close)
    gross = ((exit_px - e) if side == 1 else (e - exit_px))
    R = (gross - cost_px) / risk
    return {
        "exit_kind": exit_kind, "exit_px": exit_px, "R": R,
        "bars_held": j - i0,
        "hold_h": (bars[j].dt - bars[i0].dt).total_seconds() / 3600.0,
        "risk_pct": risk / e * 100.0,
        "cost_share": cost_px / risk,
        "atr_pct": a / e * 100.0,
    }


# ---------------------------------------------------------------- 统计
def _maxdd(rs: list[float]) -> float:
    peak = cum = 0.0
    mdd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    return -mdd


def summarize(rows: list[dict], span_days: float) -> dict:
    n = len(rows)
    if not n:
        return {}
    rows = sorted(rows, key=lambda r: r["dt"])
    rs = [r["R"] for r in rows]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r < 0]
    gw, gl = sum(wins), -sum(losses)
    avg_w = st.mean(wins) if wins else 0.0
    avg_l = st.mean(losses) if losses else 0.0
    kinds = defaultdict(int)
    for r in rows:
        kinds[r["exit_kind"]] += 1
    return {
        "n": n,
        "win_rate": len(wins) / n * 100,
        "avg_R": st.mean(rs),
        "sum_R": sum(rs),
        "pf": (gw / gl) if gl > 0 else float("inf"),
        "pl_ratio": (avg_w / abs(avg_l)) if avg_l else float("inf"),
        "maxdd_R": _maxdd(rs),
        "avg_hold_h": st.mean([r["hold_h"] for r in rows]),
        "avg_bars": st.mean([r["bars_held"] for r in rows]),
        "trades_per_week": (n / span_days * 7) if span_days > 0 else 0.0,
        "risk_pct": st.median([r["risk_pct"] for r in rows]),
        "cost_share": st.median([r["cost_share"] for r in rows]),
        "tp": kinds.get("tp", 0), "sl": kinds.get("sl", 0),
        "timeout": kinds.get("timeout", 0) + kinds.get("eod", 0),
    }


# ---------------------------------------------------------------- 主流程
def run(symbols: list[str], intervals: list[str], bars_cfg: dict) -> tuple[list[dict], dict]:
    signals: list[dict] = []
    spans: list[float] = []
    bar_index: dict[tuple, tuple] = {}
    t_all = time.time()
    for sym in symbols:
        for iv in intervals:
            n = bars_cfg.get(iv, 2500)
            try:
                ks = load_history(sym, iv, n)
            except Exception as exc:  # noqa: BLE001
                print(f"  [跳过] {sym} {iv}: {exc}")
                continue
            if len(ks) < 300:
                print(f"  [跳过] {sym} {iv} 数据不足 {len(ks)}")
                continue
            bars = convert_to_raw_bars(ks, sym, iv)
            t0 = time.time()
            sig = collect_signals(sym, iv, bars)
            signals += sig
            spans.append((bars[-1].dt - bars[0].dt).total_seconds() / 86400)
            bar_index[(sym, iv)] = (bars, atr_series(bars))
            print(f"  {sym:10} {iv:4} {len(bars):6}根 "
                  f"{bars[0].dt:%Y-%m-%d}→{bars[-1].dt:%Y-%m-%d} "
                  f"信号 {len(sig):4}  {time.time() - t0:5.1f}s", flush=True)
    print(f"\n[收集] 信号 {len(signals)} 条 / {len(bar_index)} 组合，"
          f"耗时 {time.time() - t_all:.0f}s")
    return signals, {"spans": spans, "bars": bar_index}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--intervals", default="5m,15m,1h")
    ap.add_argument("--bars", default="5m=6000,15m=2500,1h=2500")
    ap.add_argument("--fee-bps", type=float, default=5.0, help="单边手续费（基点）")
    ap.add_argument("--quick", action="store_true")
    a = ap.parse_args()

    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    ivs = [s.strip() for s in a.intervals.split(",") if s.strip()]
    bars_cfg = {}
    for part in a.bars.split(","):
        if "=" in part:
            k, v = part.split("=")
            bars_cfg[k.strip()] = int(v)
    if a.quick:
        syms, ivs = syms[:1], ivs[:1]
        bars_cfg = {ivs[0]: 2500}
    fee = a.fee_bps / 10000.0

    os.makedirs(OUT_DIR, exist_ok=True)
    signals, meta = run(syms, ivs, bars_cfg)
    if not signals:
        print("无信号，退出")
        return 1
    span_days = st.mean(meta["spans"]) if meta["spans"] else 0.0
    print(f"[区间] 平均跨度 {span_days:.1f} 天 | 信号 买 "
          f"{sum(1 for s in signals if s['side'] == 1)} / 卖 "
          f"{sum(1 for s in signals if s['side'] == -1)} | 笔级 "
          f"{sum(1 for s in signals if s['level'] == 'bi')} / 段级 "
          f"{sum(1 for s in signals if s['level'] == 'seg')} | 手续费 {a.fee_bps}bp/边")

    grid: list[dict] = []
    best_rows: list[dict] = []
    best_key = None
    print(f"\n[模拟] 网格 {len(TOL_GRID)}×{len(RR_GRID)}×{len(PROTECT_GRID)} 组 ...")
    t0 = time.time()
    for tol in TOL_GRID:
        for rr in RR_GRID:
            for prot in PROTECT_GRID:
                rows = []
                for s in signals:
                    bars, atr = meta["bars"][(s["sym"], s["iv"])]
                    r = simulate(bars, atr, s, tol, rr, prot,
                                 MAX_HOURS.get(s["iv"], 48), fee)
                    if not r:
                        continue
                    rows.append({**s, **r, "tol": tol, "rr": rr, "protect": prot})
                stt = summarize(rows, span_days)
                if not stt:
                    continue
                grid.append({"tol": tol, "rr": rr, "protect": prot, **stt})
                if best_key is None or stt["avg_R"] > best_key:
                    best_key = stt["avg_R"]
                    best_rows = rows
    print(f"[模拟] 完成，耗时 {time.time() - t0:.0f}s")

    stamp = time.strftime("%Y%m%d_%H%M")
    grid_csv = os.path.join(OUT_DIR, f"trade_rules_grid_{stamp}.csv")
    with open(grid_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(grid[0].keys()))
        w.writeheader()
        w.writerows(grid)
    trades_csv = os.path.join(OUT_DIR, f"trade_rules_trades_{stamp}.csv")
    with open(trades_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, extrasaction="ignore", fieldnames=[
            "sym", "iv", "dt", "kind", "level", "side", "entry", "ref", "risk_pct",
            "atr_pct", "cost_share", "exit_kind", "exit_px", "R", "bars_held",
            "hold_h", "tol", "rr", "protect"])
        w.writeheader()
        w.writerows(best_rows)

    grid.sort(key=lambda g: -g["avg_R"])
    print(f'\n{"止损放宽":>8}{"RR":>5}{"保护":>7}{"n":>6}{"胜率%":>7}{"均R":>8}'
          f'{"总R":>9}{"PF":>7}{"盈亏比":>7}{"回撤R":>7}{"持仓h":>7}{"风险%":>7}'
          f'{"成本比":>7}{"笔/周":>7}')
    for g in grid[:12]:
        print(f'{g["tol"] * 100:>7.1f}%{g["rr"]:>5.1f}{g["protect"]:>8}'
              f'{g["n"]:>6}{g["win_rate"]:>7.1f}{g["avg_R"]:>8.3f}'
              f'{g["sum_R"]:>9.1f}{g["pf"]:>7.2f}{g["pl_ratio"]:>7.2f}'
              f'{g["maxdd_R"]:>7.1f}{g["avg_hold_h"]:>7.1f}{g["risk_pct"]:>7.3f}'
              f'{g["cost_share"]:>7.2f}{g["trades_per_week"]:>7.2f}')
    print(f"\n文件: {grid_csv}\n      {trades_csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
