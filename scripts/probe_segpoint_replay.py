"""探针：段级历史买卖点回放的**真实成本**与产出规模（只读，不改任何生产文件）。

目的：决定 chartapi 是否/如何承载 `panels.data._replay_seg_point_history`
（面板里段级买卖点的**唯一来源**；DB `signals` 表从不存 seg_buy*/seg_sell*）。

用法：
    .venv/Scripts/python.exe scripts/probe_segpoint_replay.py [symbol] [interval]

输出：取数耗时 / 预热根数 / 回放耗时 / 产出点数 / kind 分布 / 作废数。
"""
from __future__ import annotations

import sys
import time

sys.path.insert(0, ".")

import config  # noqa: E402


def main() -> None:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"

    limit = int(getattr(config, "CHART_COMPUTE_BARS", 5000))
    print(f"symbol={symbol} interval={interval} compute_bars={limit}")

    from chartapi import service  # noqa: E402  复用服务层取数口径（保证同源）

    t0 = time.perf_counter()
    bars = service.get_bars(symbol, interval)
    t_bars = time.perf_counter() - t0
    print(f"[取数] {len(bars)} 根  耗时 {t_bars:.2f}s")

    from panels.data import _SEG_REPLAY_WARMUP, _replay_seg_point_history

    print(f"[预热] {_SEG_REPLAY_WARMUP} 根")

    t0 = time.perf_counter()
    pts = _replay_seg_point_history(symbol, interval, bars, keep_broken=False)
    t_replay = time.perf_counter() - t0
    print(f"[回放] 耗时 {t_replay:.2f}s  产出 {len(pts)} 个段级买卖点")

    kinds: dict[str, int] = {}
    for p in pts:
        kinds[p["div_type"]] = kinds.get(p["div_type"], 0) + 1
    print(f"[分布] {dict(sorted(kinds.items()))}")
    print(f"[作废] broken={sum(1 for p in pts if p.get('broken'))}")

    for p in pts[:5]:
        print("   ", p["bar_dt"], p["div_type"], p["price"],
              "broken" if p.get("broken") else "")

    t0 = time.perf_counter()
    pts2 = _replay_seg_point_history(symbol, interval, bars, keep_broken=True)
    print(f"[回放·keep_broken] 耗时 {time.perf_counter() - t0:.2f}s  产出 {len(pts2)} 个")


if __name__ == "__main__":
    main()
