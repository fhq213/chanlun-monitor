#!/usr/bin/env python3
"""回溯完整闭环离线验证：报出 + 作废 + 回溯标记。

分层引擎逐根回放（SEG_LAYERED），买卖点报出后跟踪锚定段；
锚定段被 strict 重划消失 → 作废（保留标记）；
同时用 strict 结构重新检测对应买卖点 → 标「回溯」。

用法：.venv/bin/python scripts/seg_traceback_full.py BTCUSDT:4h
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
        warmup = 500

        # 分层引擎（报出 + 作废）—— 实例级锁定分层，不依赖全局 config
        config.SEG_MODE = "race"
        eng = ChanlunEngine(symbol, interval, list(bars[:warmup]), seg_layered=True)
        # strict 引擎（回溯检测）
        eng_strict = ChanlunEngine(symbol, interval, list(bars[:warmup]),
                                   seg_mode="feature_seq", seg_strict=True)

        reported = {}   # key=(type, anchor_seg) -> {"price", "voided"}
        strict_pts = {}  # strict 引擎的历史买卖点（持续记录，供回溯对账）
        traced = []     # 回溯点
        for b in bars[warmup:]:
            try:
                eng.update(b)
                eng_strict.update(b)
            except Exception:  # noqa: BLE001
                continue
            # 分层引擎报出买卖点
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
                    reported[key] = {"price": float(getattr(r, "signal_price", 0) or 0),
                                     "voided": False}
            # strict 引擎持续记录买卖点（供回溯对账）
            for is_buy in (True, False):
                try:
                    rr = (eng_strict.check_segment_buy_point() if is_buy
                          else eng_strict.check_segment_sell_point())
                except Exception:  # noqa: BLE001
                    rr = None
                if rr is None or not getattr(rr, "has_signal", False):
                    continue
                seg_dt = str(getattr(rr, "seg_start_dt", None))
                if not seg_dt or seg_dt == "None":
                    continue
                skey = (getattr(rr, "point_type", None), seg_dt)
                if skey not in strict_pts:
                    strict_pts[skey] = float(getattr(rr, "signal_price", 0) or 0)
            # 作废 + 回溯：锚定段是否还在分层 seg_list
            seg_starts = {str(s.start_dt) for s in eng.seg_list}
            for key, rec in reported.items():
                if not rec["voided"] and key[1] not in seg_starts:
                    rec["voided"] = True
                    # 回溯：strict 历史点里找对应（类型相同 + 锚定价相近 ±2%）
                    for skey, spx in strict_pts.items():
                        if skey[0] == key[0] and rec["price"] and \
                                abs(spx - rec["price"]) / rec["price"] < 0.02:
                            traced.append((key[0], skey[1][:19], spx,
                                           str(getattr(b, "dt", ""))[:16]))
                            break

        n = len(reported)
        stable = sum(1 for rec in reported.values() if not rec["voided"])
        voided = sum(1 for rec in reported.values() if rec["voided"])
        print(f"\n=== {symbol} {interval}（回溯完整闭环）===")
        print(f"报出 {n} 个（类型 {dict(Counter(k[0] for k in reported))}）")
        print(f"  · 稳定 {stable} ({100*stable/max(1,n):.0f}%)")
        print(f"  · 作废 {voided} ({100*voided/max(1,n):.0f}%)，其中回溯标记 {len(traced)} 个")
        for t, seg, px, dt in traced[:6]:
            print(f"    回溯 {t} 锚定段 {seg} 价 {px:.0f} @ {dt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
