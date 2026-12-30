#!/usr/bin/env python3
"""实时回溯离线验证：逐根回放（分层口径），跟踪买卖点锚定段，检测段重划导致的消失。

模拟：分层引擎逐根 update，每根：
  · 检测买卖点（锚定段 start_dt）
  · 检查已报出的点，锚定段是否还在当前 seg_list 段集合里
  · 锚定段消失 → 作废（保留标记）

输出：报出 / 稳定 / 作废（锚定段被 strict 重划）的统计。

用法：.venv/bin/python scripts/seg_traceback_realtime.py BTCUSDT:4h
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    args = ap.parse_args()
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, 5000)
        config.SEG_MODE = "race"
        config.SEG_LAYERED = True
        eng = ChanlunEngine(symbol, interval, list(bars[:500]))
        reported = {}   # key=(type, anchor_seg) -> {"bar_dt": 报出时间, "voided": bool}
        voided = []     # 被作废的点
        for b in bars[500:]:
            try:
                if not eng.update(b):
                    continue
            except Exception:  # noqa: BLE001
                continue
            # 检测买卖点
            for is_buy in (True, False):
                try:
                    r = eng.check_segment_buy_point() if is_buy else eng.check_segment_sell_point()
                except Exception:  # noqa: BLE001
                    r = None
                if r is None or not getattr(r, "has_signal", False):
                    continue
                seg_dt = str(getattr(r, "seg_start_dt", None))
                if not seg_dt or seg_dt == "None":
                    continue
                key = (getattr(r, "point_type", None), seg_dt)
                if key not in reported:
                    reported[key] = {"bar_dt": str(getattr(b, "dt", "")), "voided": False}
            # 检查已报出的点，锚定段是否还在当前 seg_list
            seg_starts = {str(s.start_dt) for s in eng.seg_list}
            for key, rec in reported.items():
                if not rec["voided"] and key[1] not in seg_starts:
                    rec["voided"] = True
                    voided.append((key[0], key[1], rec["bar_dt"], str(getattr(b, "dt", ""))))
        n = len(reported)
        stable = sum(1 for rec in reported.values() if not rec["voided"])
        print(f"\n=== {symbol} {interval}（分层口径，逐根回放）===")
        print(f"报出买卖点 {n} 个，类型 {dict(Counter(k[0] for k in reported))}")
        print(f"  · 稳定（锚定段始终存活）: {stable} ({100*stable/max(1,n):.0f}%)")
        print(f"  · 作废（锚定段被 strict 重划）: {len(voided)} ({100*len(voided)/max(1,n):.0f}%)")
        for t, seg, bar, void_bar in voided[:8]:
            print(f"    作废 {t} 锚定段 {seg[:19]} 报出@{bar[:16]} 作废@{void_bar[:16]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
