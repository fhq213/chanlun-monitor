#!/usr/bin/env python3
"""分层段划分 A/B：strict 确认段 + race 虚拟段（阶段1：拼接）。

对比 race / strict / layered 三者的：
  · 段数、非极值段（分确认段/虚拟段）
  · 末段及时性（末段终点笔 vs 最新笔的差距）
  · 虚拟段数（覆盖「当下」的程度）

用法：.venv/bin/python scripts/seg_layered_ab.py BTCUSDT:4h ETHUSDT:4h
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import segment  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def _seg_stats(segs, bis):
    """段统计：非极值段、kinds。"""
    kinds = {}
    non_ext = 0
    for s in segs:
        kinds[s.kind] = kinds.get(s.kind, 0) + 1
        i0, i1 = s.bi_indices
        mem = bis[i0:i1 + 1]
        if not mem:
            continue
        lo = min(float(b.low) for b in mem)
        hi = max(float(b.high) for b in mem)
        ep = float(s.end_px)
        if (ep - lo if s.direction == 'down' else hi - ep) > 1e-6:
            non_ext += 1
    return {"segments": len(segs), "non_extreme": non_ext, "kinds": kinds}


def derive_layered(bis):
    """分层段划分：确认段 strict（正确）+ 虚拟段 race（及时）。

    拼接：strict confirmed 段 + race 里「起点笔 > strict 最后确认段终点笔」的段。
    实测：两者笔连续、价格连续、方向交替（BTC 4h 边界笔 339/340 精确对齐）。
    """
    strict_segs = segment.derive_segments(bis, mode='feature_seq', strict_fx=True)
    confirmed = [s for s in strict_segs if s.confirmed]
    if not confirmed:
        return segment.derive_segments(bis, mode='race'), {'confirmed': 0, 'virtual': len([])}
    boundary = confirmed[-1].bi_indices[1]
    # 虚拟段用 anchor_extreme=True：终点钳极值，消除 broadening
    # （用户口径：虚拟段不允许次高次低点成段）
    race_segs = segment.derive_segments(bis, mode='race', anchor_extreme=True)
    virtual = [s for s in race_segs if s.bi_indices[0] > boundary]
    # 标记虚拟段（加一个临时属性，不改 Segment 类）
    for s in virtual:
        s._layered_virtual = True
    for s in confirmed:
        s._layered_virtual = False
    return confirmed + virtual, {'confirmed': len(confirmed), 'virtual': len(virtual)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+", help="如 BTCUSDT:4h")
    args = ap.parse_args()
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, 5000)
        eng = ChanlunEngine(symbol, interval, bars)
        bis = eng.bi_list
        n_bi = len(bis)

        # race
        config.SEG_MODE = 'race'
        config.SEG_FEATURE_SEQ_STRICT = False
        race = segment.derive_segments(bis, mode='race')
        # strict
        config.SEG_MODE = 'feature_seq'
        config.SEG_FEATURE_SEQ_STRICT = True
        strict = segment.derive_segments(bis, mode='feature_seq', strict_fx=True)
        # layered
        config.SEG_MODE = 'race'
        config.SEG_FEATURE_SEQ_STRICT = False
        layered, split = derive_layered(bis)

        def tail_lag(segs, total=n_bi):
            """末段终点笔 vs 最新笔的差距（及时性）。"""
            if not segs:
                return 0
            return total - 1 - segs[-1].bi_indices[1]

        rs = _seg_stats(race, bis)
        ss = _seg_stats(strict, bis)
        # layered 分开统计确认段/虚拟段
        ls_conf = _seg_stats([s for s in layered if not getattr(s, '_layered_virtual', False)], bis)
        ls_virt = _seg_stats([s for s in layered if getattr(s, '_layered_virtual', False)], bis)

        print(f"\n=== {symbol} {interval}（笔 {n_bi}）===")
        print(f"race   : 段{rs['segments']} 非极值{rs['non_extreme']} 末段滞后{tail_lag(race)}笔")
        print(f"strict : 段{ss['segments']} 非极值{ss['non_extreme']} 末段滞后{tail_lag(strict)}笔")
        print(f"layered: 段{len(layered)} 确认段{split['confirmed']}(非极值{ls_conf['non_extreme']}) "
              f"+ 虚拟段{split['virtual']}(非极值{ls_virt['non_extreme']}) 末段滞后{tail_lag(layered)}笔")
        print(f"        虚拟段kinds={ls_virt['kinds']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
