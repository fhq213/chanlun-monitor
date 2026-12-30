#!/usr/bin/env python3
"""三类买卖点（seg_buy3 / seg_sell3）分型触发开关 A/B 对照。

背景（2026-12-15）：
  · 用户最初设计（R32，2026-11-15）：三买/三卖用「回试/反抽分型」触发，分型确认
    下一根就报候选，不等结构段确认；
  · 同一天 R36 因「KORU 5m 段三卖候选几乎每个回调顶分型都出现」把
    `SEG_THIRD_FRACTAL_TRIGGER_ENABLED=False` 关掉；
  · 之后三买/三卖只能等回试段成立（= 等段确认，实测滞后可达 58 根 4h）。
  · 本脚本把开关打开做 A/B：看现在（已补「同中枢只报一次 + 只认第一个回试分型」）
    是否还会刷屏、信号质量如何。

口径：
  · 逐根回放（生产口径 layered）；
  · 只收 seg_buy3/seg_sell3，去重键 (point_type, seg_start_dt)；
  · 记录 trigger_mode / 报出根 / 真实锚定极值时间（anchor_dt）与滞后根数；
  · 前向收益从报出根收盘算（成本已扣 20bps）。

用法：
  .venv/bin/python scripts/probe_third_fractal.py --flag 0 --out /tmp/tf0.csv
  .venv/bin/python scripts/probe_third_fractal.py --flag 1 --out /tmp/tf1.csv
"""
from __future__ import annotations

import argparse
import csv
import glob
import gzip
import json
import os
import statistics
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SYS_SEGMENT_ENABLED", "1")
os.environ.setdefault("SEG_TENTATIVE_ENABLED", "1")
os.environ.setdefault("SEG_BP_ENABLED", "1")

from czsc import RawBar  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import INTERVAL_TO_FREQ  # noqa: E402

HORIZONS = (10, 20, 40)
COST = 2 * 10.0 / 100.0


def load_dataset(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        rows = raw if isinstance(raw, list) else raw.get("bars") or []
        nm = os.path.basename(path)[:-8].split("_")
        sym, iv = nm[0], nm[1]
        freq = INTERVAL_TO_FREQ.get(iv, INTERVAL_TO_FREQ["15m"])
        bars = []
        for r in rows:
            try:
                bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                                   dt=datetime.utcfromtimestamp(int(r[0]) / 1000.0),
                                   open=float(r[1]), close=float(r[4]),
                                   high=float(r[2]), low=float(r[3]),
                                   vol=float(r[5]) if len(r) > 5 else 0.0, amount=0.0))
            except (TypeError, ValueError, IndexError):
                continue
        return sym, iv, bars

    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    nm = os.path.basename(path)[:-5]
    sym = d.get("symbol") or nm.split("_")[0]
    iv = d.get("interval") or (nm.split("_")[1] if "_" in nm else "15m")
    freq = INTERVAL_TO_FREQ.get(iv, INTERVAL_TO_FREQ["15m"])

    def _pick(r, *names, default=0.0):
        for n in names:
            if n in r and r[n] is not None:
                return r[n]
        return default

    bars = []
    for r in d.get("bars") or []:
        c = _pick(r, "c", "close")
        bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                           dt=datetime.fromisoformat(r["dt"]),
                           open=float(_pick(r, "o", "open")), close=float(c),
                           high=float(_pick(r, "h", "high")),
                           low=float(_pick(r, "l", "low")),
                           vol=float(_pick(r, "v", "vol")),
                           amount=float(_pick(r, "v", "vol")) * float(c)))
    return sym, iv, bars


@dataclass
class Point:
    dataset: str
    symbol: str
    interval: str
    ptype: str
    bar_dt: str
    k: int
    price: float
    trigger: str
    anchor_dt: str | None
    lag_bars: int | None
    fwd: dict


def _anchor_dt_of(res, segs):
    """真实锚定极值时间：优先取锚定段极值笔终点 ext_dt（与 signal_price 对齐）。"""
    try:
        si = getattr(res, "seg_idx", -1)
        price = getattr(res, "signal_price", None)
        if isinstance(si, int) and 0 <= si < len(segs):
            s = segs[si]
            ext_px = getattr(s, "ext_px", None)
            if ext_px is not None and price is not None and abs(float(ext_px) - float(price)) <= max(1e-9, abs(float(price)) * 1e-9):
                dt = getattr(s, "ext_dt", None)
                if dt is not None:
                    return dt
            return (getattr(s, "ext_dt", None) or getattr(s, "end_dt", None))
    except Exception:  # noqa: BLE001
        pass
    return getattr(res, "price_dt", None)


def replay(sym, iv, bars, dataset):
    if len(bars) < 200:
        return []
    init_n = max(120, int(len(bars) / 3))
    if init_n >= len(bars) - 10:
        return []
    eng = ChanlunEngine(sym, iv, list(bars[:init_n]))
    seen = set()
    out = []
    for k in range(init_n, len(bars)):
        try:
            if not eng.update(bars[k]):
                continue
        except Exception:  # noqa: BLE001
            continue
        for fn in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                res = fn()
            except Exception:  # noqa: BLE001
                continue
            if not getattr(res, "has_signal", False):
                continue
            pt = getattr(res, "point_type", None)
            if pt not in ("seg_buy3", "seg_sell3"):
                continue
            key = (pt, str(getattr(res, "seg_start_dt", "")))
            if key in seen:
                continue
            seen.add(key)
            segs = eng.seg_list
            adt = _anchor_dt_of(res, segs)
            lag = None
            if adt is not None:
                try:
                    lag = int(round((bars[k].dt - adt).total_seconds() / max(1, (bars[1].dt - bars[0].dt).total_seconds())))
                except Exception:  # noqa: BLE001
                    lag = None
            sgn = 1.0 if "buy" in pt else -1.0
            entry = float(bars[k].close)
            fwd = {}
            for h in HORIZONS:
                j = min(len(bars) - 1, k + h)
                if j > k and entry > 0:
                    fwd[h] = ((float(bars[j].close) - entry) / entry * 100.0 * sgn) - COST
            out.append(Point(
                dataset=dataset, symbol=sym, interval=iv, ptype=pt,
                bar_dt=bars[k].dt.isoformat(), k=k, price=float(res.signal_price or 0),
                trigger=str(getattr(res, "trigger_mode", None) or "struct"),
                anchor_dt=adt.isoformat() if adt is not None else None,
                lag_bars=lag, fwd=fwd,
            ))
    return out


def _worker(args):
    path, flag, third = args
    config.SEG_THIRD_FRACTAL_TRIGGER_ENABLED = bool(flag)
    try:
        sym, iv, bars = load_dataset(path)
    except Exception as e:  # noqa: BLE001
        return (path, [], f"load {e}")
    try:
        return (path, replay(sym, iv, bars, os.path.basename(os.path.dirname(path)) + "/" + os.path.basename(path)), None)
    except Exception as e:  # noqa: BLE001
        return (path, [], f"replay {e}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flag", type=int, default=1, help="1=开三类分型触发, 0=关")
    ap.add_argument("--glob", default="/root/workspace/acceptance/data/*.json")
    ap.add_argument("--out", default="/tmp/tf.csv")
    ap.add_argument("--jobs", type=int, default=1)
    args = ap.parse_args()

    paths = []
    for pat in [x.strip() for x in args.glob.split(",") if x.strip()]:
        paths.extend(glob.glob(pat))
    paths = sorted(set(paths))

    t0 = time.time()
    recs = []
    fails = 0
    tasks = [(p, args.flag, False) for p in paths]
    done_n = 0
    if args.jobs > 1:
        import multiprocessing as mp
        with mp.Pool(processes=args.jobs) as pool:
            for _path, rr, err in pool.imap_unordered(_worker, tasks):
                done_n += 1
                if done_n % 5 == 0 or done_n == len(tasks):
                    print(f"  [{done_n}/{len(tasks)}] {time.time()-t0:.0f}s", flush=True)
                if err:
                    fails += 1
                    continue
                recs.extend(rr)
    else:
        for t in tasks:
            path, rr, err = _worker(t)
            if err:
                fails += 1
                continue
            recs.extend(rr)

    print(f"flag={args.flag} datasets={len(paths)} points={len(recs)} fails={fails} "
          f"time={time.time()-t0:.0f}s")
    by_type = Counter(r.ptype for r in recs)
    trig = Counter((r.ptype, r.trigger) for r in recs)
    print("类型:", dict(by_type))
    print("触发:", {f"{k[0]}/{k[1]}": v for k, v in trig.items()})

    print("\n滞后（根）:")
    for pt in ("seg_buy3", "seg_sell3"):
        v = [r.lag_bars for r in recs if r.ptype == pt and r.lag_bars is not None]
        if v:
            v.sort()
            print("  %-10s N=%-4d 中位 %s  p75 %s  p90 %s" % (
                pt, len(v), v[len(v) // 2], v[int(len(v) * .75)], v[int(len(v) * .9)]))

    print("\n前向收益:")
    for pt in ("seg_buy3", "seg_sell3"):
        for h in HORIZONS:
            v = [r.fwd[h] for r in recs if r.ptype == pt and h in r.fwd]
            if len(v) < 5:
                continue
            print("  %-10s H%-2d N=%-4d 均值 %+.2f%% 中位 %+.2f%% 胜率 %.0f%%" % (
                pt, h, len(v), statistics.mean(v), statistics.median(v),
                100 * sum(1 for x in v if x > 0) / len(v)))

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["dataset", "symbol", "interval", "ptype", "bar_dt", "k",
                    "price", "trigger", "anchor_dt", "lag_bars",
                    "fwd10", "fwd20", "fwd40"])
        for r in recs:
            w.writerow([r.dataset, r.symbol, r.interval, r.ptype, r.bar_dt, r.k,
                        r.price, r.trigger, r.anchor_dt or "", r.lag_bars if r.lag_bars is not None else "",
                        f"{r.fwd.get(10):.4f}" if r.fwd.get(10) is not None else "",
                        f"{r.fwd.get(20):.4f}" if r.fwd.get(20) is not None else "",
                        f"{r.fwd.get(40):.4f}" if r.fwd.get(40) is not None else ""])
    print("→", args.out)


if __name__ == "__main__":
    raise SystemExit(main())
