"""对照实测：段买卖点触发档位 `SEG_BP_TRIGGER` 到底改变了什么。

## 为什么要这个脚本
2026-09-26 用户拍板把 `SEG_BP_TRIGGER` 从 `reversed_bi`（等反向笔走完）切到
`segment_formed`（段成型即报）。此后常有人（包括 AI）误以为"这一档还没开"或
"提前一点就能拿到标注价"。本脚本用**同一份K线、同一套引擎**跑两个档位，把差异量化：
  · 段点数量变化
  · **报出延迟**（锚定段 end_dt → 报出根，以根数计）
  · **追价幅度**（标注价 → 成交价，以 % 与 R 计）
  · 同规则下的交易结果（均 R / PF）

## 用法
    python scripts/compare_bp_trigger_modes.py
    python scripts/compare_bp_trigger_modes.py --combos BTCUSDT:15m:5000 --playback 400

⚠️ 两档的差异**只作用于段级的 provisional（虚线段）信号**：笔级信号、已确认段信号、
笔/段划分、中枢/背驰/历史都不受影响（见 config.py 该开关的注释）。
"""
from __future__ import annotations

import argparse
import os
import statistics as st
import sys
import time
from datetime import timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

from backtest_signals import (  # noqa: E402
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)
from backtest_trade_rules import (  # noqa: E402
    ATR_FLOOR_K,
    ATR_N,
    MAX_HOURS,
    atr_series,
)

import config  # noqa: E402

MODES = ("segment_formed", "reversed_bi")
DEFAULT_COMBOS = [("BTCUSDT", "15m", 5000), ("ETHUSDT", "1h", 2500),
                  ("BNBUSDT", "15m", 2500)]
TOL, RR, FEE = 0.010, 3.0, 0.0005


def replay(sym: str, iv: str, n: int, mode: str, playback: int | None) -> list[dict]:
    """把引擎切到 `mode` 后回放，收**段级**买卖点（含锚定段 end_dt，用于算延迟）。"""
    old = config.SEG_BP_TRIGGER
    config.SEG_BP_TRIGGER = mode
    try:
        bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
        init = max(100, len(bars) // 3)
        if playback:
            init = max(init, len(bars) - playback)
        eng = ChanlunEngine(sym, iv, bars[:init])
        idx = {b.dt: k for k, b in enumerate(bars)}
        seen: set = set()
        out: list[dict] = []
        for i in range(init, len(bars)):
            if not eng.update(bars[i]):
                continue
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
                # 锚定段的**终点**时间（= 标注价所在那根）—— 用来算真实延迟
                segs = eng.seg_list
                si = getattr(res, "seg_idx", -1)
                end_dt = (segs[si].end_dt if isinstance(si, int)
                          and 0 <= si < len(segs) else None)
                j = idx.get(end_dt) if end_dt is not None else None
                ref = getattr(res, "signal_price", None)
                out.append({
                    "sym": sym, "iv": iv, "i": i, "dt": bars[i].dt,
                    "kind": str(kind), "side": 1 if is_buy else -1,
                    "entry": float(bars[i].close),
                    "ref": float(ref) if ref else float(bars[i].close),
                    "delay_bars": (i - j) if j is not None else None,
                    "provisional": bool(getattr(res, "provisional", False)),
                })
        return out
    finally:
        config.SEG_BP_TRIGGER = old


def trade_stats(sigs: list[dict], bars_by: dict, atr_by: dict) -> dict:
    """用统一的交易规则算均 R（止损结构位放宽 1% + ATR 兜底；止盈 3R）。"""
    rs = []
    for s in sigs:
        bars, atr = bars_by[(s["sym"], s["iv"])], atr_by[(s["sym"], s["iv"])]
        i0, side, e, ref = s["i"], s["side"], s["entry"], s["ref"]
        if i0 >= len(bars):
            continue
        a = atr[i0]
        stop = (min(ref * (1 - TOL), e - ATR_FLOOR_K * a) if side == 1
                else max(ref * (1 + TOL), e + ATR_FLOOR_K * a))
        risk = abs(e - stop)
        if risk <= 1e-12:
            continue
        tp = e + side * RR * risk
        dl = bars[i0].dt + timedelta(hours=MAX_HOURS.get(s["iv"], 48))
        j, px = i0, None
        while j + 1 < len(bars):
            j += 1
            b = bars[j]
            if b.dt > dl:
                px = float(b.close)
                break
            if side == 1:
                if b.low <= stop:
                    px = stop
                    break
                if b.high >= tp:
                    px = tp
                    break
            else:
                if b.high >= stop:
                    px = stop
                    break
                if b.low <= tp:
                    px = tp
                    break
        if px is None:
            px = float(bars[j].close)
        gross = (px - e) if side == 1 else (e - px)
        rs.append((gross - e * FEE * 2) / risk)
    if not rs:
        return {"n": 0}
    w = [x for x in rs if x > 0]
    lo = [x for x in rs if x < 0]
    return {"n": len(rs), "wr": len(w) / len(rs) * 100, "avg": st.mean(rs),
            "tot": sum(rs), "r": rs,
            "pf": (sum(w) / -sum(lo)) if lo else float("inf")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--combos", default="", help='如 "BTCUSDT:15m:5000,ETHUSDT:1h:2500"')
    ap.add_argument("--playback", type=int, default=0, help="只回放最后 N 根（加速）")
    a = ap.parse_args()
    combos = DEFAULT_COMBOS
    if a.combos:
        combos = []
        for part in a.combos.split(","):
            s, iv, n = part.split(":")
            combos.append((s.strip(), iv.strip(), int(n)))

    print(f"[当前 .env 实际值] SEG_BP_TRIGGER = {config.SEG_BP_TRIGGER!r}"
          f"（代码默认 {config.SEG_BP_TRIGGER_DEFAULT!r}）\n")

    bars_by, atr_by = {}, {}
    for sym, iv, n in combos:
        b = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
        bars_by[(sym, iv)] = b
        atr_by[(sym, iv)] = atr_series(b, ATR_N)

    result: dict[str, list[dict]] = {}
    for mode in MODES:
        allsig = []
        t0 = time.time()
        for sym, iv, n in combos:
            sig = replay(sym, iv, n, mode, a.playback or None)
            print(f"  [{mode:15}] {sym:10} {iv:4} 段点 {len(sig):4}  "
                  f"（{time.time() - t0:5.1f}s）", flush=True)
            allsig += sig
        result[mode] = allsig

    print(f"\n{'档位':<18}{'段点数':>7}{'暂定占比':>9}{'延迟中位(根)':>13}"
          f"{'追价中位%':>11}{'追价中位R':>11}")
    for mode in MODES:
        sig = result[mode]
        dl = [s["delay_bars"] for s in sig if s["delay_bars"] is not None]
        gp = [(s["entry"] - s["ref"]) * s["side"] / s["ref"] * 100 for s in sig]
        gr = []
        for s in sig:
            bars, atr = bars_by[(s["sym"], s["iv"])], atr_by[(s["sym"], s["iv"])]
            if s["i"] >= len(bars):
                continue
            a_ = atr[s["i"]]
            stop = (min(s["ref"] * (1 - TOL), s["entry"] - ATR_FLOOR_K * a_)
                    if s["side"] == 1
                    else max(s["ref"] * (1 + TOL), s["entry"] + ATR_FLOOR_K * a_))
            rk = abs(s["entry"] - stop)
            if rk > 1e-12:
                gr.append((s["entry"] - s["ref"]) * s["side"] / rk)
        prov = sum(1 for s in sig if s["provisional"]) / len(sig) * 100 if sig else 0
        print(f"{mode:<18}{len(sig):>7}{prov:>8.0f}%"
              f"{(st.median(dl) if dl else 0):>13.0f}"
              f"{(st.median(gp) if gp else 0):>11.3f}"
              f"{(st.median(gr) if gr else 0):>11.3f}")

    print(f"\n{'档位':<18}{'n':>6}{'胜率%':>8}{'均R':>9}{'总R':>9}{'PF':>7}")
    for mode in MODES:
        s = trade_stats(result[mode], bars_by, atr_by)
        if s["n"]:
            print(f'{mode:<18}{s["n"]:>6}{s["wr"]:>8.1f}{s["avg"]:>9.3f}'
                  f'{s["tot"]:>9.1f}{s["pf"]:>7.2f}')
    print("\n注：两档的差异**只作用于段级 provisional 信号**；笔级与已确认段信号不受影响。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
