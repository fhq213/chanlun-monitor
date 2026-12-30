"""结构止损 × 5:1 盈亏比 —— 初步回测探针（2026-10-17，用户需求）。

规则（与 `docs/04-回测与数据结论/买卖点_结构止损_5比1盈亏比_回测计划_2026-10-17.md` 一致）：
  · 入场 = **触发根收盘价**（可成交口径）
  · 结构位 = min(锚定段.low, 中枢.zd)（买点）/ max(锚定段.high, 中枢.zg)（卖点）
  · 止损 = 结构位 ∓ buffer；buffer = max(0.1×ATR, 入场价×0.05%)
  · ATR 夹逼：risk < 1.5×ATR → 放宽；risk > 3×ATR → **放弃该笔**
  · 止盈：3R / 5R / 不设（时间止损）
  · 不移动止损（既有结论：移保本只把胜率做好看）

用法：python scripts/backtest_rr5_probe.py [sym] [iv] [n]
默认 BTCUSDT 15m 10000（缓存已有，避免静默联网）。
"""
from __future__ import annotations

import statistics as st
import sys
from datetime import timedelta

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")

from backtest_signals import ChanlunEngine, convert_to_raw_bars, load_history  # noqa: E402
from backtest_trade_rules import atr_series  # noqa: E402

FEE = 0.0005
MAX_HOURS = {"15m": 48, "1h": 96, "4h": 168}
ATR_N = 14
FLOOR_K = 1.5
CAP_K = 3.0


def collect(sym: str, iv: str, bars) -> list[dict]:
    """逐根回放收集**段级六类**信号 + 结构位（先跑段级，笔级后续加）。"""
    init = max(100, len(bars) // 3)
    eng = ChanlunEngine(sym, iv, bars[:init])
    seen: set = set()
    out: list[dict] = []
    for i in range(init, len(bars)):
        if not eng.update(bars[i]):
            continue
        segs = eng.seg_list
        for is_buy, res in ((True, eng.check_segment_buy_point()),
                            (False, eng.check_segment_sell_point())):
            if not getattr(res, "has_signal", False):
                continue
            kind = getattr(res, "point_type", None)
            anchor = getattr(res, "seg_start_dt", None)
            key = (str(kind), str(anchor))
            if not kind or key in seen:
                continue
            seen.add(key)
            si = getattr(res, "seg_idx", -1)
            seg = segs[si] if isinstance(si, int) and 0 <= si < len(segs) else None
            out.append({
                "dt": bars[i].dt, "i": i, "kind": str(kind),
                "side": 1 if is_buy else -1,
                "entry": float(bars[i].close),
                "ref": float(getattr(res, "signal_price", None) or bars[i].close),
                "seg_low": float(seg.low) if seg is not None else None,
                "seg_high": float(seg.high) if seg is not None else None,
                "zs_zd": getattr(res, "zs_zd", None),
                "zs_zg": getattr(res, "zs_zg", None),
            })
    return out


def simulate(bars, atr, sig: dict, rr: float | None, iv: str) -> dict:
    """返回 {} 表示「结构位太远 → 放弃」。R 已扣双边手续费。"""
    i0, side, e = sig["i"], sig["side"], sig["entry"]
    a = atr[i0] if i0 < len(atr) else 0.0
    if a <= 0:
        return {}
    buf = max(0.1 * a, e * 0.0005)

    if side == 1:
        # 2026-10-17 修正：只取「入场价下方」的候选，并选**离入场价最近**的那个（max）。
        # 用户说的"明显的支撑"是**最近**的；原实现 `min()` 会把几周前的中枢下沿选进来
        # ⇒ 实测 BTC 18/19、ETH 18/18 笔因 risk>3×ATR 被全部放弃。
        cand = [x for x in (sig["seg_low"], sig["zs_zd"]) if x and 0 < x < e]
        struct = max(cand) if cand else sig["ref"]
        risk = e - (struct - buf)
        if risk < FLOOR_K * a:
            risk = FLOOR_K * a
        if risk > CAP_K * a:
            return {"skipped": True}
        stop = e - risk
    else:
        cand = [x for x in (sig["seg_high"], sig["zs_zg"]) if x and x > e]
        struct = min(cand) if cand else sig["ref"]
        risk = (struct + buf) - e
        if risk < FLOOR_K * a:
            risk = FLOOR_K * a
        if risk > CAP_K * a:
            return {"skipped": True}
        stop = e + risk
    if risk <= 1e-12:
        return {}

    tp = (e + side * rr * risk) if rr else None
    deadline = bars[i0].dt + timedelta(hours=MAX_HOURS.get(iv, 96))
    cost = e * FEE * 2.0
    j = i0
    while j + 1 < len(bars):
        j += 1
        b = bars[j]
        if b.dt > deadline:
            px = float(b.close)
            return {"exit": "timeout", "R": (((px - e) if side == 1 else (e - px)) - cost) / risk,
                    "risk": risk, "risk_pct": risk / e * 100.0, "bars": j - i0}
        if side == 1:
            if b.low <= stop:
                return {"exit": "sl", "R": (-risk - cost) / risk, "risk": risk,
                        "risk_pct": risk / e * 100.0, "bars": j - i0}
            if tp is not None and b.high >= tp:
                return {"exit": "tp", "R": (rr * risk - cost) / risk, "risk": risk,
                        "risk_pct": risk / e * 100.0, "bars": j - i0}
        else:
            if b.high >= stop:
                return {"exit": "sl", "R": (-risk - cost) / risk, "risk": risk,
                        "risk_pct": risk / e * 100.0, "bars": j - i0}
            if tp is not None and b.low <= tp:
                return {"exit": "tp", "R": (rr * risk - cost) / risk, "risk": risk,
                        "risk_pct": risk / e * 100.0, "bars": j - i0}
    px = float(bars[-1].close)
    return {"exit": "eod", "R": (((px - e) if side == 1 else (e - px)) - cost) / risk,
            "risk": risk, "risk_pct": risk / e * 100.0, "bars": j - i0}


def summarize(rows: list[dict], label: str, skipped: int, total: int) -> None:
    if not rows:
        print(f"{label:12s} n=0")
        return
    rs = [r["R"] for r in rows]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r < 0]
    gw, gl = sum(wins), -sum(losses)
    pf = gw / gl if gl > 0 else float("inf")
    t = 0.0
    if len(rs) >= 3:
        sd = st.stdev(rs)
        t = st.mean(rs) / (sd / (len(rs) ** 0.5)) if sd > 0 else 0.0
    tp_rate = sum(1 for r in rows if r["exit"] == "tp") / len(rows) * 100
    risk_pct = st.median([r["risk_pct"] for r in rows])
    print(f"{label:12s} n={len(rows):4d}  胜率={len(wins)/len(rows)*100:5.1f}%  "
          f"均R={st.mean(rs):+6.3f}  PF={pf:4.2f}  t={t:+5.2f}  "
          f"止盈触发={tp_rate:5.1f}%  风险中位={risk_pct:5.2f}%  "
          f"放弃={skipped}/{total}")


def main() -> int:
    sym = sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT"
    iv = sys.argv[2] if len(sys.argv) > 2 else "15m"
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 10000
    bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
    print(f"{sym} {iv} {len(bars)} 根 | 回放中…", flush=True)
    sigs = collect(sym, iv, bars)
    print(f"信号 {len(sigs)} 条 | 结构止损/ATR 夹逼模拟中…", flush=True)
    atr = atr_series(bars, ATR_N)
    # 诊断：前 5 条信号的结构位与 ATR 关系（确认「最近支撑」选取是否合理）
    if sigs:
        print("  诊断（前5条）：")
        for s in sigs[:5]:
            a = atr[s["i"]]
            print(f"    {s['dt']:%m-%d %H:%M} {s['kind']:12s} side={s['side']:+d} "
                  f"entry={s['entry']:.2f} seg_low={s['seg_low']} zs_zd={s['zs_zd']} "
                  f"ATR={a:.2f}({a / s['entry'] * 100:.2f}%)")
    print(f"\n=== {sym} {iv}（{len(bars)} 根，段级六类）===")
    for rr, label in ((3.0, "3R"), (5.0, "5R"), (8.0, "8R"), (None, "不设止盈")):
        rows, skipped = [], 0
        for s in sigs:
            r = simulate(bars, atr, s, rr, iv)
            if not r:
                continue
            if r.get("skipped"):
                skipped += 1
                continue
            rows.append(r)
        summarize(rows, label, skipped, len(sigs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
