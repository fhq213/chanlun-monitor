"""30m + 5m 双周期底背离策略回测（2026-09-16）。

策略定义（本题指定的组合）
    30 分钟级别出现**底背离**，同时 5 分钟级别也出现**底背离** ⇒ 做多。
    术语澄清：项目里"混合信号"特指「背离窗口 + 一买/一卖」；本策略实际属于
    **多周期共振**的一个特例（两个周期同向处于底背驰状态），按题目要求单独回测。

底背离判据（与线上完全同一套代码与参数）
    `ChanlunEngine.check_divergence()` 返回 `has_divergence=True and div_type=='bot'`
    ⇒ 该周期当前**处于底背驰段**。状态机口径（与线上一致）：
      · 趋势前提：已确认中枢数 ≥ `TREND_MIN_ZS_COUNT`（默认 2），不足则不判；
      · 力度：`ratio = 离开段 MACD 面积 / 进入段 MACD 面积 < DIV_AREA_RATIO`（默认 1.0）保持背驰段；
      · 离开条件：`ratio ≥ 阈值` 则脱离，状态结束。
    **不采用**片区级 DIF 背离（`zone_bot`）：该判定每根 K 线全量重算（O(n²)），
    在 5m 长区间上不可行；且笔级背驰是缠论"底背离"的正统定义。

信号触发（入场）
    仅在 5m 出现**新进入底背驰**（rising edge）且该时刻 **30m 也处于底背驰**时买入。
    · 30m 状态取「最后一根已收盘的 30m」的状态（dt ≤ 当前 5m 时间），无未来信息；
    · rising edge 保证同一段背驰不重复入场（区别于每根都触发）；
    · 持仓期间出现的新信号一律忽略（不重叠、单笔满仓）。

出场（先到者成交，保守处理同根双触）
    ① 止盈：价格触及 `entry × (1 + TP)`  → 以 TP 价成交
    ② 止损：价格触及 `entry × (1 − SL)`  → 以 SL 价成交（**同根同时触及两侧按止损计**）
    ③ 超时：持有达到 `--max-hold` 小时 → 以该时刻 5m 收盘价成交
    用 5m 的 high/low 判定触及；出场判定从入场次根开始。

成本
    双边 `--cost-bps`（默认 26 = 现货 taker 10bps×2 + 滑点 3bps×2），从每笔收益中扣除。

资金曲线
    单笔满仓、不重叠、复利；收益率 = 期末权益 − 1；最大回撤 = 权益曲线峰谷最大跌幅。

用法
  python scripts/backtest_dual_divergence.py                    # 全品种默认参数
  python scripts/backtest_dual_divergence.py --symbols BTCUSDT   # 单品种
  python scripts/backtest_dual_divergence.py --sensitivity       # 附参数敏感性
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import fetch_klines  # noqa: E402
from main import convert_to_raw_bars  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, "data", "backtest_cache")
OUT_DIR = os.path.join(BASE_DIR, "data", "backtest_dual")

# ⚠️ main.py 在模块级就 setup_logging（写 logs/monitor.log、INFO）——回放数万根会打
# 几十万行并拖慢 5~10 倍。立刻重定向到本回测自己的日志（WARNING 级）。
from logger import setup_logging as _setup_logging  # noqa: E402

os.makedirs(OUT_DIR, exist_ok=True)
_setup_logging(os.path.join(OUT_DIR, "logs"), "WARNING",
               filename="backtest_dual.log", force=True)

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOXLBUSDT",
                   "KORUBUSDT", "XAUTUSDT", "BABABUSDT"]


# ---------------------------------------------------------------- 数据
def load_history(symbol: str, interval: str, n: int) -> list[list]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{symbol}_{interval}_{n}.json.gz")
    if os.path.exists(path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    ks = fetch_klines(symbol, interval, n)
    if ks:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump(ks, f)
    return ks


# ---------------------------------------------------------------- 回放
def replay_states(symbol: str, interval: str, bars) -> list[tuple]:
    """逐根回放底背驰状态：返回 [(dt, high, low, close, in_bot, enter_bot)]。

    只调 `check_divergence()`（不调 buy/sell/zone）——本策略只需要底背驰状态，
    省掉片区判定的 O(n²) 全量重算，使 5m 长区间回放可行。
    """
    init_n = max(100, len(bars) // 3)
    eng = ChanlunEngine(symbol, interval, bars[:init_n])
    out: list[tuple] = []
    prev = False
    for i in range(init_n, len(bars)):
        bar = bars[i]
        if not eng.update(bar):
            continue
        d = eng.check_divergence()
        in_bot = (bool(getattr(d, "has_divergence", False))
                  and getattr(d, "div_type", None) == "bot")
        out.append((bar.dt, float(bar.high), float(bar.low), float(bar.close),
                    in_bot, in_bot and not prev))
        prev = in_bot
    return out


# ---------------------------------------------------------------- 交易模拟
def simulate(symbol: str, s30: list[tuple], s5: list[tuple], *,
             tp: float, sl: float, max_hold_h: float, cost: float) -> list[dict]:
    """按「5m 新进入底背驰 ∧ 30m 处于底背驰」入场，TP/SL/超时出场。"""
    trades: list[dict] = []
    j = 0
    in30 = False
    i = 0
    n5 = len(s5)
    while i < n5:
        dt5, _h5, _l5, c5, _in5, enter5 = s5[i]
        while j < len(s30) and s30[j][0] <= dt5:      # 只看到已收盘的 30m
            in30 = s30[j][4]
            j += 1
        if not (enter5 and in30):
            i += 1
            continue

        entry = c5
        tp_px, sl_px = entry * (1 + tp), entry * (1 - sl)
        deadline = dt5 + timedelta(hours=max_hold_h)
        exit_px, exit_dt, reason, k = None, None, "", i + 1
        while k < n5:
            dtk, hk, lk = s5[k][0], s5[k][1], s5[k][2]
            if dtk > deadline:
                exit_px, exit_dt, reason = s5[k - 1][3], s5[k - 1][0], "timeout"
                break
            if lk <= sl_px:                            # 保守：同根双触按止损
                exit_px, exit_dt, reason = sl_px, dtk, "sl"
                break
            if hk >= tp_px:
                exit_px, exit_dt, reason = tp_px, dtk, "tp"
                break
            k += 1
        if exit_px is None:                            # 数据末端未平仓 → 不记
            break
        gross = exit_px / entry - 1.0
        trades.append({
            "symbol": symbol, "entry_dt": dt5, "entry": entry,
            "exit_dt": exit_dt, "exit": exit_px, "reason": reason,
            "gross_ret": gross, "net_ret": gross - cost,
            "hold_h": (exit_dt - dt5).total_seconds() / 3600.0,
        })
        i = max(k, i + 1)                              # 持仓期间忽略新信号
    return trades


def curve_stats(rets: list[float]) -> tuple[float, float]:
    """收益序列 → (累计收益率, 最大回撤)。单笔满仓复利。"""
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= (1 + r)
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1.0)
    return eq - 1.0, mdd


def summarize(trades: list[dict]) -> dict:
    if not trades:
        return {"n": 0, "win_rate": None, "total_ret": None, "max_dd": None,
                "avg_ret": None, "pl_ratio": None, "avg_hold_h": None,
                "first": None, "last": None}
    rets = [t["net_ret"] for t in trades]
    total, mdd = curve_stats(rets)
    wins = [r for r in rets if r > 0]
    losses = [-r for r in rets if r <= 0]
    return {
        "n": len(trades),
        "win_rate": len(wins) / len(trades),
        "total_ret": total,
        "max_dd": mdd,
        "avg_ret": sum(rets) / len(rets),
        "pl_ratio": (sum(wins) / len(wins)) / (sum(losses) / len(losses))
        if wins and losses else None,
        "avg_hold_h": sum(t["hold_h"] for t in trades) / len(trades),
        "first": min(t["entry_dt"] for t in trades),
        "last": max(t["exit_dt"] for t in trades),
        "trades": trades,
    }


# ---------------------------------------------------------------- 主流程
def run(symbols: list[str], n30: int, n5: int, tp: float, sl: float,
        hold: float, cost: float) -> dict:
    results: dict[str, dict] = {}
    all_trades: list[dict] = []
    spans: dict[str, tuple] = {}
    states: dict[str, tuple] = {}
    for sym in symbols:
        try:
            ks30 = load_history(sym, "30m", n30)
            ks5 = load_history(sym, "5m", n5)
        except Exception as exc:  # noqa: BLE001
            print(f"  [跳过] {sym}: {exc}")
            continue
        if len(ks30) < 300 or len(ks5) < 300:
            print(f"  [跳过] {sym}: 数据不足（30m {len(ks30)} / 5m {len(ks5)}）")
            continue
        bars30 = convert_to_raw_bars(ks30, sym, "30m")
        bars5 = convert_to_raw_bars(ks5, sym, "5m")
        t0 = time.time()
        s30 = replay_states(sym, "30m", bars30)
        s5 = replay_states(sym, "5m", bars5)
        states[sym] = (s30, s5)          # 供敏感性分析复用，避免重复回放
        trades = simulate(sym, s30, s5, tp=tp, sl=sl, max_hold_h=hold, cost=cost)
        st = summarize(trades)
        results[sym] = st
        all_trades.extend(trades)
        spans[sym] = (s30[0][0] if s30 else None, s5[0][0] if s5 else None,
                      s5[-1][0] if s5 else None)
        print(f"  {sym:11} 30m {len(bars30):5}根 / 5m {len(bars5):6}根 | "
              f"交易 {st['n']:3} 笔 | 胜率 "
              f"{(st['win_rate']*100 if st['win_rate'] is not None else 0):5.1f}% | "
              f"累计 {(st['total_ret']*100 if st['total_ret'] is not None else 0):+7.2f}% | "
              f"回撤 {(st['max_dd']*100 if st['max_dd'] is not None else 0):6.2f}% | "
              f"{time.time()-t0:.0f}s")
    return {"results": results, "trades": all_trades, "spans": spans,
            "states": states}


def print_table(results: dict, tp: float, sl: float, hold: float,
                cost: float) -> None:
    print(f"\n{'='*104}")
    print(f"各品种结果（TP +{tp*100:.1f}% / SL −{sl*100:.1f}% / 最长持有 {hold:g}h / "
          f"成本 {cost*10000:.0f}bps 双边 / 单笔满仓不重叠）")
    print(f"{'='*104}")
    print(f"{'品种':12}{'交易数':>7}{'胜率':>9}{'累计收益':>11}{'最大回撤':>10}"
          f"{'单笔均收益':>11}{'盈亏比':>9}{'平均持有':>10}")
    print("-" * 104)
    rows = [r for r in results.values() if r["n"] > 0]
    for sym, r in results.items():
        if r["n"] == 0:
            print(f"{sym:12}{0:>7}{'—':>9}{'—':>11}{'—':>10}{'—':>11}{'—':>9}{'—':>10}")
            continue
        print(f"{sym:12}{r['n']:>7}{r['win_rate']*100:>8.1f}%"
              f"{r['total_ret']*100:>10.2f}%{r['max_dd']*100:>9.2f}%"
              f"{r['avg_ret']*100:>10.2f}%"
              f"{(r['pl_ratio'] if r['pl_ratio'] else float('nan')):>9.2f}"
              f"{r['avg_hold_h']:>9.1f}h")
    print("-" * 104)
    if rows:
        n_tot = sum(r["n"] for r in rows)
        wr = sum(r["win_rate"] * r["n"] for r in rows) / n_tot
        avg = sum(r["avg_ret"] * r["n"] for r in rows) / n_tot
        print(f"{'合计/加权':12}{n_tot:>7}{wr*100:>8.1f}%"
              f"{'—':>11}{'—':>10}{avg*100:>10.2f}%")
        print("\n注：累计收益按每品种独立的单笔满仓复利计算；回撤为该权益曲线的最大峰谷跌幅。")


def print_sensitivity(symbols: list[str], s30_all: dict, s5_all: dict,
                      cost: float) -> None:
    print(f"\n{'='*104}\n参数敏感性（全品种合计：交易数 / 胜率 / 累计收益中位数 / 亏损品种数）\n{'='*104}")
    print(f"{'TP/SL/持有':22}{'交易数':>8}{'胜率':>9}{'累计收益中位':>14}{'亏损品种':>10}")
    print("-" * 104)
    for tp, sl, hold in ((0.02, 0.01, 24), (0.03, 0.015, 24), (0.04, 0.02, 24),
                         (0.03, 0.015, 48), (0.03, 0.015, 72),
                         (0.05, 0.025, 48), (0.02, 0.01, 12)):
        rets_by_sym, n_tot, wins_tot = [], 0, 0
        for sym in symbols:
            if sym not in s30_all:
                continue
            tr = simulate(sym, s30_all[sym], s5_all[sym], tp=tp, sl=sl,
                          max_hold_h=hold, cost=cost)
            if not tr:
                continue
            rets = [t["net_ret"] for t in tr]
            tot, _ = curve_stats(rets)
            rets_by_sym.append(tot)
            n_tot += len(tr)
            wins_tot += sum(1 for r in rets if r > 0)
        if not rets_by_sym:
            continue
        med = sorted(rets_by_sym)[len(rets_by_sym) // 2]
        loss_syms = sum(1 for x in rets_by_sym if x < 0)
        print(f"{f'+{tp*100:.0f}%/-{sl*100:.1f}%/{hold:g}h':22}{n_tot:>8}"
              f"{wins_tot/max(1,n_tot)*100:>8.1f}%{med*100:>13.2f}%"
              f"{loss_syms:>10}/{len(rets_by_sym)}")


def main() -> int:
    ap = argparse.ArgumentParser(description="30m+5m 双周期底背离策略回测")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--bars30", type=int, default=2500, help="30m 根数（2500≈52天）")
    ap.add_argument("--bars5", type=int, default=15000, help="5m 根数（15000≈52天）")
    ap.add_argument("--tp", type=float, default=3.0, help="止盈（%）")
    ap.add_argument("--sl", type=float, default=1.5, help="止损（%）")
    ap.add_argument("--max-hold", type=float, default=24.0, help="最长持有（小时）")
    ap.add_argument("--cost-bps", type=float, default=26.0, help="双边总成本（bps）")
    ap.add_argument("--sensitivity", action="store_true", help="附参数敏感性分析")
    args = ap.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    tp, sl = args.tp / 100.0, args.sl / 100.0
    cost = args.cost_bps / 10000.0

    print(f"回测开始 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"  品种 {symbols}")
    print(f"  周期 30m + 5m | 根数 30m={args.bars30} 5m={args.bars5}")
    print(f"  规则 TP+{args.tp}% / SL-{args.sl}% / 最长持有 {args.max_hold:g}h / "
          f"成本 {args.cost_bps:.0f}bps")
    print("  判据 笔级底背驰段（div_bot）：TREND_MIN_ZS_COUNT="
          f"{config.TREND_MIN_ZS_COUNT}, DIV_AREA_RATIO={config.DIV_AREA_RATIO}")
    t0 = time.time()
    out = run(symbols, args.bars30, args.bars5, tp, sl, args.max_hold, cost)
    print(f"\n回测完成，用时 {time.time()-t0:.0f}s")

    print_table(out["results"], tp, sl, args.max_hold, cost)

    # 区间信息
    print("\n数据区间（各品种首个可用 bar → 末端）：")
    for sym, (dt30, dt5, end5) in out["spans"].items():
        print(f"  {sym:11} 30m 起 {dt30:%Y-%m-%d %H:%M} | 5m 起 {dt5:%Y-%m-%d %H:%M}"
              f" → {end5:%Y-%m-%d %H:%M} UTC")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if out["trades"]:
        path = os.path.join(OUT_DIR, f"trades_{stamp}.csv")
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(out["trades"][0].keys()))
            w.writeheader()
            for t in sorted(out["trades"], key=lambda x: x["entry_dt"]):
                w.writerow({**t,
                            "entry_dt": t["entry_dt"].strftime("%Y-%m-%d %H:%M"),
                            "exit_dt": t["exit_dt"].strftime("%Y-%m-%d %H:%M")})
        print(f"\n明细 CSV: {path}（{len(out['trades'])} 笔）")

    if args.sensitivity:
        # 复用 run() 已算好的状态序列（重新回放会让耗时翻倍）
        s30_all = {s: v[0] for s, v in out["states"].items()}
        s5_all = {s: v[1] for s, v in out["states"].items()}
        print_sensitivity(symbols, s30_all, s5_all, cost)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
