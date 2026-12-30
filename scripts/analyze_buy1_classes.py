#!/usr/bin/env python3
"""一买（段级底背驰）三类拆分：误杀 / 真失败 / 持有，及各类后续收益。

主线任务：**修正段划分逻辑**。本脚本在 race（生产）与 strict（严格67课）
两种段口径下分别拆分一买，回答「假信号里有多少是『中枢扩展被取消判据误杀』」，
并量化两类口径下 buy1 质量的差异——服务于「段划分该不该修、怎么修」。

判据：
  一买触发后逐根跟踪：
    touch_dd  首次 bar_high >= 中枢 DD（原文 29 课「反弹必触 DD」）
    broke_low 首次 bar_low < 锚定价（= leave_seg.low）
  三类：
    ① 误杀：先触 DD 后破 low（中枢扩展，当前判据会取消，但原文算有效）
    ② 真失败：先破 low（未触 DD）或破 low 后仍未触 DD（反弹夭折，下跌延续）
    ③ 持有：到数据末尾始终未破 low（当前判据也判"成功"）

收益口径（每类）：
  MFE 中位 = 触发后到末尾的最大有利偏移（max high 相对触发K收盘价）
  终值中位 = 数据末尾收盘价相对触发K收盘价

用法：.venv/bin/python scripts/analyze_buy1_classes.py --mode race
      .venv/bin/python scripts/analyze_buy1_classes.py --mode strict
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402


def _set_mode(m: str) -> None:
    import config
    if m == "strict":
        config.SEG_MODE = "feature_seq"
        config.SEG_FEATURE_SEQ_STRICT = True
    else:
        config.SEG_MODE = "race"
        config.SEG_FEATURE_SEQ_STRICT = False


def _zs_dd_of(eng, zs_start_dt) -> float | None:
    segs = list(eng.seg_list)
    for z in (eng.seg_zs_list or []):
        idxs = list(getattr(z, "seg_indices", ()) or ())
        if idxs and segs[idxs[0]].start_dt == zs_start_dt:
            return float(getattr(z, "dd", getattr(z, "zd", 0.0)))
    return None


def replay(path: str, mode: str) -> list[dict]:
    _set_mode(mode)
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
    active: list[dict] = []
    for b in bars[warmup:]:
        try:
            ok = eng.update(b)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            continue
        try:
            res = eng.check_segment_buy_point()
        except Exception:  # noqa: BLE001
            res = None
        if res is not None and getattr(res, "has_signal", False) \
                and getattr(res, "point_type", None) == "seg_buy1":
            key = getattr(res, "seg_start_dt", None)
            if key is not None and key not in seen:
                seen.add(key)
                dd = _zs_dd_of(eng, getattr(res, "zs_start_dt", None))
                active.append({
                    "anchor": float(res.signal_price),
                    "dd": dd,
                    "entry": float(b.close),
                    "touch": False, "broke": False,
                    "touch_first": False,   # 触 DD 是否先于破 low
                    "mfe_hi": float(b.high),
                })
        hi = float(b.high)
        lo = float(b.low)
        for a in active:
            a["mfe_hi"] = max(a["mfe_hi"], hi)
            if not a["touch"] and a["dd"] is not None and hi >= a["dd"]:
                a["touch"] = True
                a["touch_first"] = not a["broke"]
            if not a["broke"] and lo < a["anchor"]:
                a["broke"] = True
    for a in active:
        entry = a["entry"]
        mfe = (a["mfe_hi"] / entry - 1) * 100 if entry else 0.0
        final = (float(bars[-1].close) / entry - 1) * 100 if entry else 0.0
        if not a["broke"]:
            cls = "hold"                       # 未破 low = 持有
        elif a["touch_first"]:
            cls = "misjudged"                  # 先触 DD 后破 low = 误杀
        else:
            cls = "failed"                     # 先破 low = 真失败
        out.append({"cls": cls, "mfe": mfe, "final": final,
                    "has_dd": a["dd"] is not None})
    return out


def _med(xs):
    return statistics.median(xs) if xs else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="race", choices=("race", "strict"))
    args = ap.parse_args()
    paths = sorted(glob.glob("data/backtest_cache/*.json.gz"))
    all_rows: list[dict] = []
    for i, p in enumerate(paths, 1):
        rows = replay(p, args.mode)
        all_rows.extend(rows)
        if rows:
            print(f"[{i}/{len(paths)}] {os.path.basename(p)}: {len(rows)} 个 buy1",
                  flush=True)
    from collections import Counter
    c = Counter(r["cls"] for r in all_rows)
    n = len(all_rows)
    print(f"\n=== {args.mode} 口径，buy1 共 {n} 个 ===")
    print("三类：", dict(c),
          f"(误杀 {100*c.get('misjudged',0)/max(1,n):.0f}% / "
          f"真失败 {100*c.get('failed',0)/max(1,n):.0f}% / "
          f"持有 {100*c.get('hold',0)/max(1,n):.0f}%)")
    for cls in ("misjudged", "failed", "hold"):
        rs = [r for r in all_rows if r["cls"] == cls]
        if not rs:
            continue
        print(f"\n[{cls}] n={len(rs)}")
        print(f"  MFE 中位 {_med([r['mfe'] for r in rs]):+.2f}%")
        print(f"  终值中位 {_med([r['final'] for r in rs]):+.2f}%")
        print(f"  终值>0 占比 {100*sum(1 for r in rs if r['final']>0)/len(rs):.0f}%")
    with open(f"/tmp/buy1_classes_{args.mode}.json", "w", encoding="utf-8") as _f:
        json.dump({"mode": args.mode, "counter": dict(c),
                   "rows": all_rows}, _f, ensure_ascii=False, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
