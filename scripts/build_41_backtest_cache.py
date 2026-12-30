"""补全 41 集回测缓存（2026-11-15 R44）。

41 = 7 个默认品种 × 6 周期 − 1 个（XAUTUSDT 1m：该标的 1m 历史不足，保留为缺项）。
缓存格式与 `scripts/seg_zs_sm_compare.py` / `backtest_signals.load_history` 一致：
`data/backtest_cache/{symbol}_{interval}_{n}.json.gz`，内容是 Binance K 线数组。
"""
from __future__ import annotations

import gzip
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from data_feed import fetch_klines  # noqa: E402

SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOXLBUSDT",
           "KORUBUSDT", "XAUTUSDT", "BABABUSDT"]
INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h"]
SKIP = {("XAUTUSDT", "1m")}
N = 3000
CACHE = ROOT / "data" / "backtest_cache"


def main() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    total = ok = 0
    for iv in INTERVALS:
        for sym in SYMBOLS:
            if (sym, iv) in SKIP:
                continue
            total += 1
            path = CACHE / f"{sym}_{iv}_{N}.json.gz"
            if path.exists() and path.stat().st_size > 0:
                print(f"[{total}/41] {sym:<10} {iv:<4} 缓存命中", flush=True)
                ok += 1
                continue
            t0 = time.time()
            try:
                ks = fetch_klines(sym, iv, N)
            except Exception as exc:  # noqa: BLE001
                print(f"[{total}/41] {sym:<10} {iv:<4} ERR {type(exc).__name__}: {str(exc)[:90]}", flush=True)
                continue
            if not ks or len(ks) < 200:
                print(f"[{total}/41] {sym:<10} {iv:<4} 数据不足 {len(ks) if ks else 0}", flush=True)
                continue
            with gzip.open(path, "wt", encoding="utf-8") as f:
                json.dump(ks, f)
            print(f"[{total}/41] {sym:<10} {iv:<4} n={len(ks)} {time.time()-t0:.1f}s", flush=True)
            ok += 1
    print(f"\nDONE {ok}/{total}")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
