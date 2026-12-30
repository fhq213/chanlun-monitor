#!/usr/bin/env python3
"""用真实 /api/structures 数据构建走势类型 + 走势必完美校验 + 高级别三合一。

用法：
    python scripts/check_trend_types.py [SYMBOL] [INTERVAL]
    python scripts/check_trend_types.py BTCUSDT 15m
"""
from __future__ import annotations

import json
import sys
import urllib.request

sys.path.insert(0, "/opt/chanlun")

import perfection
import trend_type as tt


def fetch(symbol: str, interval: str) -> dict:
    url = f"http://127.0.0.1:8765/api/structures?symbol={symbol}&interval={interval}"
    with urllib.request.urlopen(url, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    symbol = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"
    data = fetch(symbol, interval)
    zss = data.get("segZs") or []
    divs = data.get("segDiv") or []
    print(f"{symbol} {interval}: seg={len(data.get('seg') or [])} segZs={len(zss)} segDiv={len(divs)}")
    if not zss:
        print("没有段中枢，无法构建走势类型")
        return 1

    trends = tt.build_trend_types(zss, level=0, divergences=divs)
    print(f"走势类型 {len(trends)} 个：")
    for i, u in enumerate(trends):
        print(f"  [{i}] {u.kind:13s} {u.direction:4s} zs={u.zs_count:2d} "
              f"state={u.state:9s} {u.start_dt:%Y-%m-%d %H:%M} ~ {u.end_dt:%Y-%m-%d %H:%M} "
              f"range={u.low:.2f}~{u.high:.2f}"
              + ("  [暂定]" if u.tentative else "")
              + ("  [背驰]" if u.divergence else ""))

    rep = perfection.validate(trends, strict_divergence=False)
    print("\n走势必完美:", "PASS" if rep.ok else "FAIL")
    print("  ", rep.summary())
    for v in rep.violations[:8]:
        print("  违规:", v)
    for v in rep.warnings[:5]:
        print("  提示:", v)

    groups = tt.build_higher_level_zss(trends)
    print(f"\n高级别中枢（3 个走势类型区间重叠）: {len(groups)} 个")
    for i, g in enumerate(groups, 1):
        print(f"  [{i}] {g.start_dt:%Y-%m-%d %H:%M} ~ {g.end_dt:%Y-%m-%d %H:%M} "
              f"ZD={g.low:.2f} ZG={g.high:.2f} 成员={g.leaf_count}")

    levels = tt.build_hierarchy(zss, max_levels=3, divergences=divs)
    print(f"\n级别树: {len(levels)} 层；每层走势类型数: {[len(x) for x in levels]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
