#!/usr/bin/env python3
"""用真实 /api/structures 数据跑「结合律」自检 + 三合一分组。

用法（在项目根目录）：
    python scripts/check_composition.py [SYMBOL] [INTERVAL]
    python scripts/check_composition.py BTCUSDT 15m
    python scripts/check_composition.py ETHUSDT 4h

输出：compose 三元结合律是否全部通过、三合一分组数量、多义性候选、剩余段。
"""
from __future__ import annotations

import json
import sys
import urllib.request

sys.path.insert(0, "/opt/chanlun")

import composition as c


def fetch_structures(symbol: str, interval: str) -> dict:
    url = f"http://127.0.0.1:8765/api/structures?symbol={symbol}&interval={interval}"
    with urllib.request.urlopen(url, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    symbol = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"
    data = fetch_structures(symbol, interval)
    segs = data.get("seg") or []
    units = c.units_from_segments(segs, level=0, confirmed_only=True)
    print(f"{symbol} {interval}: segments={len(segs)} confirmed_units={len(units)}")
    if not units:
        print("没有可用的已确认段")
        return 1

    report = c.associativity_report(units)
    print("结合律自检:", "PASS" if report.ok else "FAIL")
    print("  ", report.summary())

    part = report.partition
    if part.best is None:
        print("  无法形成任何 3 段重叠组")
        return 0
    for i, g in enumerate(part.best.groups, 1):
        print(f"  组{i}: {g.start_dt} ~ {g.end_dt} | ZG={g.high:.4f} ZD={g.low:.4f}"
              f" | 成员段 {g.leaf_count}")
    if part.best.leftovers:
        print(f"  未成组剩余 {len(part.best.leftovers)} 段："
              + ", ".join(f"{u.start_dt:%m-%d %H:%M}" for u in part.best.leftovers[:5])
              + (" ..." if len(part.best.leftovers) > 5 else ""))
    if part.ambiguous:
        print(f"  ⚠ 多义性：另有 {len(part.alternatives)} 种同分分组")
        for alt in part.alternatives[:3]:
            print(f"    候选：{alt.group_count} 组，剩余 {len(alt.leftovers)} 段")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
