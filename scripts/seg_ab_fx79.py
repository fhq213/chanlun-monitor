#!/usr/bin/env python3
"""段划分 A/B：旧 race（生产） vs 新 71/67/78 状态机（fx79）。

对比：段数 / 段中枢 / 段背驰 / 段买卖点 / 段长分布 / 结构完整性。

用法：.venv/bin/python scripts/seg_ab_fx79.py BTCUSDT:4h BTCUSDT:15m
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def _struct_stats(bis, segs) -> dict:
    covered = set()
    lens = []
    for s in segs:
        i0, i1 = s.bi_indices
        lens.append(i1 - i0 + 1)
        for k in range(i0, i1 + 1):
            covered.add(k)
    mid_orphan = 0
    if covered:
        fc, lc = min(covered), max(covered)
        mid_orphan = sum(1 for k in range(len(bis)) if k not in covered and fc < k < lc)
    pricedisc = sum(1 for a, b in zip(segs, segs[1:], strict=False)
                    if abs(float(b.start_px) - float(a.end_px)) > 0.01)
    ext_beyond = 0
    for s in segs:
        if s.direction == "up" and float(s.high) > float(s.end_px) + 0.01 or s.direction == "down" and float(s.low) < float(s.end_px) - 0.01:
            ext_beyond += 1
    return {
        "segments": len(segs),
        "len_median": sorted(lens)[len(lens) // 2] if lens else 0,
        "len_max": max(lens) if lens else 0,
        "mid_orphan": mid_orphan,
        "price_disc": pricedisc,
        "ext_beyond": ext_beyond,
        "even_len": sum(1 for n in lens if n % 2 == 0),
    }


def _run(mode: str, sym: str, iv: str, bars) -> dict:
    """用给定段口径建引擎，取段/中枢/背驰/买卖点。"""
    if mode == "old":
        # 显式 seg_mode="race" 绕过 SEG_LAYERED（分层会复用 strict 路径，已随新代码变化）
        config.SEG_MODE = "race"
        config.SEG_FEATURE_SEQ_STRICT = False
        eng = ChanlunEngine(sym, iv, bars, seg_mode="race", seg_layered=False)
    else:
        config.SEG_MODE = "feature_seq"
        config.SEG_FEATURE_SEQ_STRICT = True
        eng = ChanlunEngine(sym, iv, bars, seg_mode="feature_seq", seg_strict=True)
    segs = list(eng.seg_list)
    zss = list(eng.seg_zs_list)
    try:
        div = eng.check_segment_divergence()
        has_div = bool(getattr(div, "has_divergence", False))
        div_key = (f"{getattr(div, 'div_type', '')}@{getattr(div, 'div_level', '')}"
                   if has_div else "")
    except Exception:  # noqa: BLE001
        has_div, div_key = False, ""
    bp = {}
    for side in ("buy", "sell"):
        try:
            r = (eng.check_segment_buy_point() if side == "buy"
                 else eng.check_segment_sell_point())
        except Exception:  # noqa: BLE001
            r = None
        if r is not None and getattr(r, "has_signal", False):
            bp[side] = getattr(r, "point_type", "")
    return {
        "struct": _struct_stats(eng.bi_list, segs),
        "seg_zs": len(zss),
        "seg_zs_upgraded": sum(1 for z in zss if getattr(z, "upgraded", False)),
        "div": has_div, "div_key": div_key,
        "bp": bp,
        "bi": len(eng.bi_list),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    ap.add_argument("--bars", type=int, default=5000)
    args = ap.parse_args()
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, args.bars)
        old = _run("old", symbol, interval, bars)
        new = _run("new", symbol, interval, bars)
        print(f"\n=== {symbol} {interval}（笔 {old['bi']}）===")
        for k in ("segments", "len_median", "len_max", "mid_orphan",
                  "price_disc", "ext_beyond", "even_len"):
            print(f"  {k:12s} 旧 {old['struct'][k]:>5}  →  新 {new['struct'][k]:>5}")
        print(f"  {'seg_zs':12s} 旧 {old['seg_zs']:>5}  →  新 {new['seg_zs']:>5}"
              f"   (upgraded {old['seg_zs_upgraded']} → {new['seg_zs_upgraded']})")
        print(f"  {'段背驰':12s} 旧 {old['div_key'] or '无':>5}  →  新 {new['div_key'] or '无':>5}")
        print(f"  {'段买卖点':12s} 旧 {old['bp'] or '无'}  →  新 {new['bp'] or '无'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
