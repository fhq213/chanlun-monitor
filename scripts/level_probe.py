#!/usr/bin/env python3
"""LevelGraph Phase 1 手工探针：为单标的建级别图并打印 payload/summary。

用法：
  .venv/bin/python scripts/level_probe.py --symbol BTCUSDT --interval 15m
  .venv/bin/python scripts/level_probe.py --symbol BTCUSDT --interval 15m \
      --chain '["1h","15m","5m"]'
说明：只为演示/验收，会按 chain 各周期拉 500 根历史（网络）；不改变线上监控。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402,F401
import engine_factory  # noqa: E402
import level_graph  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--chain", default="", help="JSON 数组，默认 config.LEVEL_CHAIN")
    ap.add_argument("--bars", type=int, default=500)
    args = ap.parse_args()
    chain = tuple(json.loads(args.chain)) if args.chain else level_graph.chain_intervals()
    ctx_map = {}
    for iv in chain:
        try:
            eng = engine_factory.build_engine(args.symbol, iv, args.bars,
                                              timeout=5, retries=1)
            ctx_map[iv] = SimpleNamespace(engine=eng)
            print(f"[probe] {iv} 可用 bars={len(eng.bars)} last={eng.last_dt}")
        except Exception as exc:  # noqa: BLE001
            print(f"[probe] {iv} 不可用: {type(exc).__name__}: {exc}")
    g = level_graph.build(args.symbol, args.interval, ctx_map, chain=chain)
    print(json.dumps(g.payload(), ensure_ascii=False, indent=1))
    print("[summary]", g.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
