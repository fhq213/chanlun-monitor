"""为长周期回测补足历史K线缓存（2026-09-30 用户需求：12~24 个月、补上涨段）。

缓存 key 与 `backtest_signals.load_history` 完全一致（`{sym}_{iv}_{n}.json.gz`），
因此回测脚本无需任何改动即可命中。

打印实际覆盖区间与缺口统计——**必须核对**：若某品种上市晚（如新币），
它拿不到 24 个月，会被静默截短，导致"看起来有 24 个月、实际只有 8 个月"。
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import time
from datetime import datetime, timezone

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

for _k in ("http_proxy", "https_proxy", "all_proxy",
           "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_k, None)

from data_feed import fetch_klines  # noqa: E402

CACHE = os.path.join(_ROOT, "data", "backtest_cache")

SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOXLBUSDT",
           "KORUBUSDT", "XAUTUSDT", "BABABUSDT"]
PLAN = [("1h", 17520), ("15m", 35040), ("5m", 26000)]


def fmt(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M")


def coverage_gaps(ks: list[list], iv: str) -> tuple[int, float]:
    """返回 (缺口根数, 最大缺口小时数)。缺口＝相邻两根开盘时间差 > 该周期正常间隔。"""
    step = {"5m": 300, "15m": 900, "1h": 3600}[iv] * 1000
    gaps = 0
    maxh = 0.0
    for a, b in zip(ks, ks[1:], strict=False):
        d = b[0] - a[0]
        if d > step * 1.5:
            miss = int(d / step) - 1
            gaps += miss
            maxh = max(maxh, d / 3600000.0)
    return gaps, maxh


def main() -> int:
    os.makedirs(CACHE, exist_ok=True)
    print(f"{'品种':<11}{'周期':<6}{'请求':>7}{'实得':>7}  覆盖区间                      "
          f"{'缺口':>6}{'最大缺口h':>10}{'耗时s':>7}")
    for iv, n in PLAN:
        for sym in SYMBOLS:
            path = os.path.join(CACHE, f"{sym}_{iv}_{n}.json.gz")
            hit = os.path.exists(path)
            t0 = time.time()
            if hit:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    ks = json.load(f)
                tag = "缓存"
            else:
                try:
                    ks = fetch_klines(sym, iv, n)
                except Exception as exc:  # noqa: BLE001
                    print(f"{sym:<11}{iv:<6}{n:>7}  ✗ {type(exc).__name__}: "
                          f"{str(exc)[:70]}")
                    continue
                if ks:
                    with gzip.open(path, "wt", encoding="utf-8") as f:
                        json.dump(ks, f)
                tag = "新拉"
            if not ks:
                print(f"{sym:<11}{iv:<6}{n:>7}  空")
                continue
            g, maxh = coverage_gaps(ks, iv)
            days = (ks[-1][0] - ks[0][0]) / 86400000.0
            print(f"{sym:<11}{iv:<6}{n:>7}{len(ks):>7}  "
                  f"{fmt(ks[0][0])} → {fmt(ks[-1][0])} ({days:5.0f}天) "
                  f"{g:>6}{maxh:>10.1f}{time.time() - t0:>7.1f}  [{tag}]",
                  flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
