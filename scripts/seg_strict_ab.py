#!/usr/bin/env python3
"""race vs strict（严格 67 课）段口径 A/B：段结构 + 段背驰 + 段中枢。

只读：进程内临时覆盖 config.SEG_MODE / config.SEG_FEATURE_SEQ_STRICT，
不写缓存、不重启服务、不改生产 .env。

指标（同一批真实 K 线、同一 warmup，逐根回放）：
  · 段结构：段数 / broadening / 非极值段 / 段中枢数（方向）
  · 段背驰：逐根 `check_segment_divergence` 出现的总次数（top/bot × trend/consolidation）
  · 段买卖点：segpoint_replay 的 buy1..3 / sell1..3 / fill（未取消 vs ever-broken）

用法：
  .venv/bin/python scripts/seg_strict_ab.py BTCUSDT:4h ETHUSDT:15m
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def _mode(m: str) -> None:
    if m == "race":
        config.SEG_MODE = "race"
        config.SEG_FEATURE_SEQ_STRICT = False
    else:
        config.SEG_MODE = "feature_seq"
        config.SEG_FEATURE_SEQ_STRICT = True


def _seg_stats(eng) -> dict:
    segs = list(eng.seg_list)
    bis = list(eng.bi_list)
    kinds = Counter(getattr(s, "kind", "") for s in segs)
    bad = 0
    for s in segs:
        i0, i1 = s.bi_indices
        mem = bis[i0:i1 + 1]
        if not mem:
            continue
        lo = min(float(b.low) for b in mem)
        hi = max(float(b.high) for b in mem)
        if (float(s.end_px) - lo if s.direction == "down" else hi - float(s.end_px)) > 1e-6:
            bad += 1
    zs = list(getattr(eng, "seg_zs_list", None) or [])
    zdir = Counter(getattr(z, "direction", "") for z in zs)
    return {"segments": len(segs), "broadening": kinds.get("broadening", 0),
            "provisional": kinds.get("provisional", 0),
            "break": kinds.get("break", 0),
            "non_extreme": bad,
            "seg_zs": len(zs), "zs_up": zdir.get("up", 0), "zs_down": zdir.get("down", 0)}


def _segdiv_count(symbol, interval, bars, warmup=500) -> Counter:
    """逐根回放，统计段背驰事件总次数（按 div_type × level）。"""
    eng = ChanlunEngine(symbol, interval, list(bars[:warmup]))
    c = Counter()
    for b in bars[warmup:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
        try:
            r = eng.check_segment_divergence()
        except Exception:  # noqa: BLE001
            continue
        if r is not None and getattr(r, "has_divergence", False):
            t = getattr(r, "div_type", "?")
            lv = getattr(r, "div_level", "?")
            c[f"{t}@{lv}"] += 1
    return c


def _point_counts(symbol, interval, bars) -> dict:
    import segpoint_replay
    pts = segpoint_replay._replay_seg_point_history(
        symbol, interval, bars, keep_broken=True)
    c = Counter(p.get("div_type") for p in pts)
    return {"points": len(pts),
            "buy1": c.get("seg_buy1", 0), "sell1": c.get("seg_sell1", 0),
            "buy2": c.get("seg_buy2", 0), "sell2": c.get("seg_sell2", 0),
            "buy3": c.get("seg_buy3", 0), "sell3": c.get("seg_sell3", 0),
            "fill": c.get("seg_fill_buy", 0) + c.get("seg_fill_sell", 0)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+", help="如 BTCUSDT:4h ETHUSDT:15m")
    ap.add_argument("--bars", type=int, default=5000)
    args = ap.parse_args()

    result = {}
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, args.bars)
        row = {"bars": len(bars), "period": [str(bars[0].dt), str(bars[-1].dt)],
               "modes": {}}
        for m in ("race", "strict"):
            _mode(m)
            t0 = time.time()
            eng = ChanlunEngine(symbol, interval, list(bars))
            seg = _seg_stats(eng)
            segdiv = dict(_segdiv_count(symbol, interval, bars))
            pts = _point_counts(symbol, interval, bars)
            row["modes"][m] = {"seg": seg, "segdiv": segdiv, "points": pts,
                               "cost_s": round(time.time() - t0, 1)}
            print(f"[ab] {symbol} {interval} {m}: seg={seg['segments']} "
                  f"non_extreme={seg['non_extreme']} zs={seg['seg_zs']} "
                  f"segdiv={segdiv} pts={pts['points']} "
                  f"({row['modes'][m]['cost_s']}s)", flush=True)
        result[f"{symbol}@{interval}"] = row

    out = Path("/root/workspace/acceptance/seg-strict-ab.json")
    out.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[ab] 写出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
