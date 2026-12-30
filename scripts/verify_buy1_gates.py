#!/usr/bin/env python3
"""一买两道严格门 A/B：趋势门（分型候选）+ DIF 回抽 0 轴。

四个组合对 41 数据集逐根回放，统计 buy1 数量 / 级别分布 / 未取消率 / 终值。

组合：
  baseline        fractal_trend=0, dif_retrace=0   （当前生产）
  fractal_trend   fractal_trend=1, dif_retrace=0   过滤盘整背驰候选
  dif_retrace     fractal_trend=0, dif_retrace=1   DIF 回抽 0 轴前置
  both            两者都开

用法：.venv/bin/python scripts/verify_buy1_gates.py
"""
from __future__ import annotations

import glob
import gzip
import json
import os
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402


def replay(path: str, ft: bool, dr: bool) -> list[dict]:
    config.SEG_MODE = "race"
    config.SEG_BP_FRACTAL_REQUIRE_TREND = ft
    config.SEG_DIV_REQUIRE_DIF_RETRACE = dr
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    name = os.path.basename(path)[:-8]
    sym, iv = name.split("_")[0], name.split("_")[1]
    bars = convert_to_raw_bars(raw, sym, iv)
    if len(bars) <= 500:
        return []
    warmup = 500
    eng = ChanlunEngine(sym, iv, list(bars[:warmup]))
    out: list[dict] = []
    seen: set = set()
    for b in bars[warmup:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
        try:
            r = eng.check_segment_buy_point()
        except Exception:  # noqa: BLE001
            r = None
        if r is not None and getattr(r, "has_signal", False) \
                and getattr(r, "point_type", None) == "seg_buy1":
            key = getattr(r, "seg_start_dt", None)
            if key is not None and key not in seen:
                seen.add(key)
                anchor = float(r.signal_price)
                out.append({"anchor": anchor, "entry": float(b.close),
                            "level": getattr(r, "level", None),
                            "broke": False, "mfe_hi": float(b.high)})
        hi = float(b.high)
        lo = float(b.low)
        for a in out:
            a["mfe_hi"] = max(a["mfe_hi"], hi)
            if not a["broke"] and lo < a["anchor"]:
                a["broke"] = True
    for a in out:
        entry = a["entry"]
        a["final"] = (float(bars[-1].close) / entry - 1) * 100 if entry else 0.0
        a["not_cancel"] = not a["broke"]
    return out


def _med(xs):
    return statistics.median(xs) if xs else 0.0


def main() -> int:
    paths = sorted(glob.glob("data/backtest_cache/*.json.gz"))
    combos = [("baseline", False, False), ("fractal_trend", True, False),
              ("dif_retrace", False, True), ("both", True, True)]
    for label, ft, dr in combos:
        rows: list[dict] = []
        for p in paths:
            rows.extend(replay(p, ft, dr))
        lv = Counter(r["level"] for r in rows)
        nc = sum(1 for r in rows if r["not_cancel"])
        finals = [r["final"] for r in rows]
        print(f"\n=== {label} (fractal_trend={ft}, dif_retrace={dr}) ===")
        print(f"  buy1 数 {len(rows)}  级别分布 {dict(lv)}")
        print(f"  未取消率 {100*nc/max(1,len(rows)):.1f}%")
        print(f"  终值中位 {_med(finals):+.2f}%  终值>0 占比 "
              f"{100*sum(1 for x in finals if x>0)/max(1,len(finals)):.0f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
