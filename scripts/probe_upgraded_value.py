"""upgraded（锚定段中枢 9 段延伸升级）对段级信号后续 R 的区分力体检。

目的：在决定「把 upgraded 接成判定输入」前，先验证这个信息本身有没有预测力
（与 resonance / S10b 体检同法）。信号锚定中枢用 segment_points._zs_before 定位，
R 用 backtest_trade_rules.simulate（固定一组参数，分层比较在同参数下进行）。
只读离线缓存，不发消息、不碰生产库。
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

from backtest_signals import (  # noqa: E402
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)
from backtest_trade_rules import ATR_N, MAX_HOURS, atr_series, simulate  # noqa: E402

import segment_points  # noqa: E402

TOL, RR, PROT = 0.01, 2.0, "none"
FEE = 0.0005


def collect_case(sym, iv, n):
    ks = load_history(sym, iv, n)
    if len(ks) < 300:
        return []
    bars = convert_to_raw_bars(ks, sym, iv)
    init = max(100, len(bars) // 3)
    eng = ChanlunEngine(sym, iv, bars[:init])
    atr = atr_series(bars, ATR_N)
    seen, out = set(), []
    for i in range(init, len(bars)):
        if not eng.update(bars[i]):
            continue
        for is_buy, res in ((True, eng.check_segment_buy_point()),
                            (False, eng.check_segment_sell_point())):
            if not getattr(res, "has_signal", False):
                continue
            kind = getattr(res, "point_type", None)
            anchor = getattr(res, "seg_start_dt", None)
            if not kind:
                continue
            key = (str(kind), str(anchor))
            if key in seen:
                continue
            seen.add(key)
            si = getattr(res, "seg_idx", -1)
            zs = segment_points._zs_before(eng.seg_zs_list, si)
            up = bool(getattr(zs, "upgraded", False))
            sig = {"i": i, "side": 1 if is_buy else -1,
                   "entry": float(bars[i].close),
                   "ref": float(getattr(res, "signal_price", None)
                                or bars[i].close)}
            r = simulate(bars, atr, sig, TOL, RR, PROT,
                         MAX_HOURS.get(iv, 48), FEE)
            if r:
                out.append((str(kind), up, r["R"]))
    return out


def welch(a, b):
    if len(a) < 2 or len(b) < 2:
        return float("nan")
    ma, mb = statistics.mean(a), statistics.mean(b)
    va, vb = statistics.variance(a), statistics.variance(b)
    na, nb = len(a), len(b)
    return (ma - mb) / ((va / na + vb / nb) ** 0.5)


def report(title, items):
    up = [r for _, u, r in items if u]
    no = [r for _, u, r in items if not u]
    if not up or not no:
        print(f"{title}: 升级 n={len(up)} 非 n={len(no)}（一组为空，无法比较）")
        return
    mu, mn = statistics.mean(up), statistics.mean(no)
    print(f"{title:<10} 升级 n={len(up):>3} 均R={mu:+.3f} | "
          f"非 n={len(no):>3} 均R={mn:+.3f} | 差 {mu-mn:+.3f} "
          f"t={welch(up, no):+.2f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols",
                    default="BTCUSDT,ETHUSDT,BNBUSDT,SOXLBUSDT,BABABUSDT,XAUTUSDT,KORUBUSDT")
    ap.add_argument("--bars1h", type=int, default=17520)
    ap.add_argument("--bars15m", type=int, default=10000)
    a = ap.parse_args()
    rows = []
    for sym in a.symbols.split(","):
        sym = sym.strip()
        for iv, n in (("1h", a.bars1h), ("15m", a.bars15m)):
            cs = collect_case(sym, iv, n)
            print(f"{sym} {iv}: {len(cs)} 段信号", flush=True)
            rows += cs
    print("\n# upgraded（锚定段中枢 9 段升级）对段级信号 R 的区分力")
    print(f"# 参数 tol={TOL} rr={RR} protect={PROT} fee={FEE}\n")
    report("段级全体", rows)
    for k in ("seg_buy1", "seg_sell1", "seg_buy3", "seg_sell3",
              "seg_buy2", "seg_sell2"):
        report(k, [x for x in rows if x[0] == k])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
