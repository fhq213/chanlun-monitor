#!/usr/bin/env python3
"""一买（底背驰）「当前取消判据」vs「原文 DD 判据」对照。

原文（29 课）：「该背驰段出现第一类买点发生反弹，显然，该反弹一定触及
最后一个中枢的 DD=min(dn)……这种只触及 DD 的反弹，就是背驰后最弱的反弹。」
原文（43 课）：「背驰段并不一定演化成背驰，小级别的延伸足以使大级别摆脱背驰。」

当前判据（point_broken）：买点锚定 leave_seg.low，后续 bar_low 跌破它即作废。
原文判据：一买之后**反弹触及中枢 DD** 才算转折确认；连 DD 都触及不了 → 背驰失败。

统计每个 buy1 触发后：
  · 是否跌破锚定价（当前判据=取消）
  · 是否触及中枢 DD（原文判据=有效）
据此量化「当前判据把多少原文有效的一买误杀」。

用法：.venv/bin/python scripts/probe_buy1_dd.py BTCUSDT:15m BTCUSDT:4h
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402


def _zs_dd_of(eng, zs_start_dt) -> float | None:
    segs = list(eng.seg_list)
    for z in (eng.seg_zs_list or []):
        idxs = list(getattr(z, "seg_indices", ()) or ())
        if idxs and segs[idxs[0]].start_dt == zs_start_dt:
            return float(getattr(z, "dd", getattr(z, "zd", 0.0)))
    return None


def scan(symbol, interval, bars, warmup=500) -> dict:
    eng = ChanlunEngine(symbol, interval, list(bars[:warmup]))
    seen: set = set()
    active: list[dict] = []          # 已触发、尚未出结果的 buy1
    broke_anchor = 0                 # 当前判据：跌破锚定价
    touch_dd = 0                     # 原文判据：反弹触及 DD
    both = 0
    neither = 0
    for b in bars[warmup:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
        try:
            res = eng.check_segment_buy_point()
        except Exception:  # noqa: BLE001
            res = None
        # 新触发
        if res is not None and getattr(res, "has_signal", False) \
                and getattr(res, "point_type", None) == "seg_buy1":
            key = getattr(res, "seg_start_dt", None)
            if key is not None and key not in seen:
                seen.add(key)
                dd = _zs_dd_of(eng, getattr(res, "zs_start_dt", None))
                active.append({"anchor": float(res.signal_price),
                               "dd": dd, "broke": False, "touch": dd is None})
        # 跟踪已触发的点
        hi = float(b.high)
        lo = float(b.low)
        for a in active:
            if a["broke"] and a["touch"]:
                continue
            if not a["broke"] and lo < a["anchor"]:
                a["broke"] = True
            if not a["touch"] and a["dd"] is not None and hi >= a["dd"]:
                a["touch"] = True
    for a in active:
        if a["broke"]:
            broke_anchor += 1
        if a["touch"]:
            touch_dd += 1
        if a["broke"] and a["touch"]:
            both += 1
        if not a["broke"] and not a["touch"]:
            neither += 1
    n = len(active)
    return {"n": n, "broke_anchor": broke_anchor, "touch_dd": touch_dd,
            "both": both, "neither": neither,
            "dd_missing": sum(1 for a in active if a["dd"] is None)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    args = ap.parse_args()
    for spec in args.targets:
        symbol, interval = spec.split(":")
        bars = _load_bars(symbol, interval, 5000)
        r = scan(symbol, interval, bars)
        print(f"{symbol} {interval}: 一买 {r['n']} 个")
        print(f"  当前判据「跌破锚定价」取消: {r['broke_anchor']} ({100*r['broke_anchor']/max(1,r['n']):.0f}%)")
        print(f"  原文判据「反弹触及 DD」有效: {r['touch_dd']} ({100*r['touch_dd']/max(1,r['n']):.0f}%)")
        print(f"  两者都发生(先反弹触及DD后回踩破low): {r['both']}")
        print(f"  两者都未发生(数据末尾仍持): {r['neither']}")
        print(f"  DD 缺失: {r['dd_missing']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
