#!/usr/bin/env python3
"""阶段2：买卖点回溯对账（race 报出 vs strict 重划）。

验证：race 报出的买卖点，锚定段在 strict 重划后：
  · 锚定段存活 → 稳定（不变）
  · 锚定段消失 → 判作废（保留作废标记）
  · strict 结构上的对应新点 → 标「回溯」

用法：.venv/bin/python scripts/seg_buypoint_reconcile.py BTCUSDT:4h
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
import segment  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def collect_points(bars, interval, mode, strict):
    """逐根回放，收集买卖点（含锚定段 start_dt / 锚定价 / 类型 / 报出时间）。"""
    config.SEG_MODE = mode
    config.SEG_FEATURE_SEQ_STRICT = strict
    eng = ChanlunEngine(bars[0].symbol, interval, list(bars[:500]))
    pts = []
    seen = set()
    for b in bars[500:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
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
            if key in seen:
                continue
            seen.add(key)
            pts.append({
                "type": getattr(r, "point_type", None),
                "anchor_seg": seg_dt,
                "price": float(getattr(r, "signal_price", 0) or 0),
                "bar_dt": str(getattr(b, "dt", "")),
            })
    return pts


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    args = ap.parse_args()
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, 5000)
        race_pts = collect_points(bars, interval, "race", False)
        strict_pts = collect_points(bars, interval, "feature_seq", True)

        # strict 段集合
        config.SEG_MODE = "feature_seq"
        config.SEG_FEATURE_SEQ_STRICT = True
        eng = ChanlunEngine(symbol, interval, bars)
        strict_segs = segment.derive_segments(eng.bi_list, mode="feature_seq", strict_fx=True)
        strict_starts = {str(s.start_dt) for s in strict_segs}

        # 对账
        stable = [p for p in race_pts if p["anchor_seg"] in strict_starts]
        voided = [p for p in race_pts if p["anchor_seg"] not in strict_starts]
        # 回溯点 = strict 结构上的买卖点，其锚定段不在 race 的稳定段里
        race_stable_anchors = {p["anchor_seg"] for p in stable}
        traced = [p for p in strict_pts if p["anchor_seg"] not in race_stable_anchors]

        print(f"\n=== {symbol} {interval} ===")
        print(f"race 报出买卖点 {len(race_pts)} 个，类型 {dict(Counter(p['type'] for p in race_pts))}")
        print(f"  · 稳定（锚定段存活）: {len(stable)} ({100*len(stable)/max(1,len(race_pts)):.0f}%)")
        print(f"  · 作废（锚定段消失）: {len(voided)} ({100*len(voided)/max(1,len(race_pts)):.0f}%)")
        print(f"strict 结构买卖点 {len(strict_pts)} 个，其中「回溯」点 {len(traced)} 个")
        for p in traced[:6]:
            print(f"    回溯 {p['type']} 锚定段 {p['anchor_seg'][:19]} 价 {p['price']:.0f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
