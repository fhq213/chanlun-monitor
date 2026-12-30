#!/usr/bin/env python3
"""段级买卖点 + 同级别分解买卖点 · 质量统计 harness。

## 为什么单独写这个
`scripts/seg_backtest.py` 用的是**固定策略**（买点开多、遇卖点或作废平仓），
输出的是「策略收益」。本脚本要回答的是另一个问题：
**每个买卖点本身的质量如何** —— 与出场规则无关的、可比较的原始指标。

## 测什么
对每个点记录：
  · 前向收益（多个 horizon，按触发K线收盘价计，无前视）
  · MAE / MFE（最大不利/有利偏移，%）
  · 是否被作废（`point_broken`，零容差）
  · 作废前存活多少根
  · 信号时刻的 ATR（供跨品种归一化）、走势类型、背驰级别

## 点的来源
  ① 严苛层三类买卖点：`check_segment_buy_point` / `check_segment_sell_point`
     → seg_buy1/2/3、seg_sell1/2/3
  ② 同级别分解买卖点（38/39 课）：Ai 与 Ai+2 盘整背驰
     → sl_buy（向下段背驰）/ sl_sell（向上段背驰）
     ⚠️ 同级别分解**在项目里只做看图、不进预警**，这里按 39 课原文口径
        独立计算，用于评估「如果拿它做交易」的质量。

## 口径
  · 逐根回放，前 init_n 根只喂不发信号（warmup）
  · 成交价 = 触发K线**收盘价**（无前视）
  · 去重键 = (type, 结构起点时间)，一个结构点只算一次
  · 成本：统计里给**净收益**与**毛收益**两栏（fee 单边 bps 可配）

用法：
    .venv/bin/python scripts/seg_point_quality.py --glob '/root/workspace/acceptance/data/*.json' \
        --out /tmp/pq.md --csv /tmp/pq.csv
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SYS_SEGMENT_ENABLED", "1")
os.environ.setdefault("SEG_TENTATIVE_ENABLED", "1")
os.environ.setdefault("SEG_BP_ENABLED", "1")

from czsc import RawBar  # noqa: E402

import config  # noqa: E402
import segment_points  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import INTERVAL_TO_FREQ  # noqa: E402

# 严苛层六类
STRICT_TYPES = ("seg_buy1", "seg_buy2", "seg_buy3",
                "seg_sell1", "seg_sell2", "seg_sell3")
ST_39_BUY, ST_39_SELL = "sl_buy", "sl_sell"


# ───────────────────────────── 数据加载 ─────────────────────────────
def load_dataset(path: str) -> tuple[str, str, list]:
    """两种缓存格式都吃：gz 里的币安原始数组 / json 里的 bars 字典列表。"""
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        name = os.path.basename(path)[:-8]
        parts = name.split("_")
        sym, iv = parts[0], parts[1]
        rows = raw if isinstance(raw, list) else raw.get("bars") or []
        freq = INTERVAL_TO_FREQ[iv]
        bars = []
        for r in rows:
            if isinstance(r, list):      # 币安原始 klines
                # 字段本身是 bad-case：容忍字符串/None，坏行不计
                if len(r) < 5:
                    continue
                try:
                    ts = int(r[0]) / 1000.0
                    o, h, lo_, c = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
                    v = float(r[5]) if len(r) > 5 else 0.0
                except (TypeError, ValueError):
                    continue
                bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                                   dt=datetime.utcfromtimestamp(ts),
                                   open=o, close=c, high=h, low=lo_, vol=v, amount=v * c))
            elif isinstance(r, dict):
                def _g(_r=r, *names, default=0.0):
                    for nm in names:
                        if nm in _r and _r[nm] is not None:
                            return _r[nm]
                    return default
                bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                                   dt=datetime.fromisoformat(r["dt"]),
                                   open=float(_g("o", "open")),
                                   close=float(_g("c", "close")),
                                   high=float(_g("h", "high")),
                                   low=float(_g("l", "low")),
                                   vol=float(_g("v", "vol")),
                                   amount=float(_g("v", "vol")) * float(_g("c", "close"))))
        return sym, iv, bars

    with open(path, encoding="utf-8") as _f:
        data = json.load(_f)
    name = os.path.basename(path)[:-5]
    sym = data.get("symbol") or name.split("_")[0]
    iv = data.get("interval") or (name.split("_")[1] if "_" in name else "15m")
    freq = INTERVAL_TO_FREQ.get(iv, INTERVAL_TO_FREQ["15m"])
    def _pick(_r, *names, default=0.0):
        for nm in names:
            if nm in _r and _r[nm] is not None:
                return _r[nm]
        return default

    bars = [RawBar(symbol=sym, id=i, freq=freq, dt=datetime.fromisoformat(r["dt"]),
                   open=float(_pick(r, "o", "open")),
                   close=float(_pick(r, "c", "close")),
                   high=float(_pick(r, "h", "high")),
                   low=float(_pick(r, "l", "low")),
                   vol=float(_pick(r, "v", "vol")),
                   amount=float(_pick(r, "v", "vol")) * float(_pick(r, "c", "close")))
            for i, r in enumerate(data.get("bars") or [])]
    return sym, iv, bars


# ───────────────────────────── 指标 ─────────────────────────────
@dataclass
class PointRecord:
    symbol: str
    interval: str
    ptype: str
    bar_dt: datetime
    entry: float
    anchor: float | None          # 作废锚定价
    atr: float | None
    regime: str                   # trend / consolidation / none
    div_level: str | None
    provisional: bool
    fwd: dict                     # horizon -> pct
    mae: float | None
    mfe: float | None
    mae_bars: int | None
    mfe_bars: int | None
    invalidated: bool
    inval_bars: int | None
    is_buy: bool


def _atr(bars, upto: int, n: int = 14) -> float | None:
    """信号时刻 ATR（只用已发生的K线，无前视）。"""
    lo = max(1, upto - n + 1)
    if upto < 1 or upto >= len(bars):
        return None
    trs = []
    for i in range(lo, upto + 1):
        h, lo_ = float(bars[i].high), float(bars[i].low)
        pc = float(bars[i - 1].close)
        trs.append(max(h - lo_, abs(h - pc), abs(lo_ - pc)))
    return sum(trs) / len(trs) if trs else None


def _regime(engine) -> str:
    try:
        ms = engine.market_state()
        return str(((ms or {}).get("base") or {}).get("type") or "none")
    except Exception:  # noqa: BLE001
        return "none"


# ─────────────────── 同级别分解（39 课）买卖点 ───────────────────
def _sl_points(segs, area_fn=None) -> list[tuple[int, str, int]]:
    """返回 [(段下标 i, 'sl_buy'/'sl_sell', 段下标 j=i+2)]。

    原文 39 课：「把 a 定义为 A0，则 **Ai 与 Ai+2** 之间就可以不断地比较力度，
    用**盘整背驰**的方法决定买卖点」「只要盘整背驰，就在 i+2 为偶数时卖出、
    为奇数时买入」。

    方向口径（与 R100 一致）：**向上段盘整背驰 → 卖；向下段 → 买**。
    力度口径：**MACD 同向柱面积**（`engine.seg_macd_area`），与项目 R100 实现一致
    （39 课「盘整背驰」的力度判据，见 24/27 课）。`area_fn` 缺省时退回段幅度。
    """
    out = []
    n = len(segs)
    for i in range(0, n - 2):
        a, b = segs[i], segs[i + 2]
        da = str(getattr(a, "direction", "")).lower()
        db = str(getattr(b, "direction", "")).lower()
        if da != db:
            continue                      # Ai 与 Ai+2 必然同向
        if area_fn is not None:
            try:
                amp_a = float(area_fn(a)[0])
                amp_b = float(area_fn(b)[0])
            except Exception:  # noqa: BLE001
                amp_a, amp_b = 0.0, 0.0
        else:
            amp_a = abs(float(a.end_px) - float(a.start_px))
            amp_b = abs(float(b.end_px) - float(b.start_px))
        if amp_a <= 0 or amp_b <= 0 or amp_b >= amp_a:
            continue                      # 未衰竭 → 不背驰
        out.append((i, ST_39_SELL if db == "up" else ST_39_BUY, i + 2))
    return out


# ───────────────────────────── 主回放 ─────────────────────────────
def replay_dataset(sym: str, iv: str, bars: list, *,
                   horizons: list[int], max_h: int,
                   fee_bps: float, warm_ratio: float = 1 / 3) -> list[PointRecord]:
    if len(bars) < 120:
        return []
    init_n = max(120, int(len(bars) * warm_ratio))
    if init_n >= len(bars) - 10:
        return []
    eng = ChanlunEngine(sym, iv, list(bars[:init_n]))
    recs: list[PointRecord] = []
    seen: set = set()
    sl_seen: set = set()
    last_seg_sig = None
    _acache: dict = {}

    def _area_cached(seg, _eng=eng):
        """按段身份缓存 MACD 面积（同一段在多次重算里复用）。"""
        key = (int(seg.bi_indices[0]), int(seg.bi_indices[1]))
        if key not in _acache:
            try:
                _acache[key] = _eng.seg_macd_area(seg)
            except Exception:  # noqa: BLE001
                _acache[key] = (0.0, 0)
        return _acache[key]

    for k in range(init_n, len(bars)):
        try:
            if not eng.update(bars[k]):
                continue
        except Exception:  # noqa: BLE001
            continue
        close = float(bars[k].close)

        # ---- ① 严苛层六类 ----
        for fn, is_buy in ((eng.check_segment_buy_point, True),
                           (eng.check_segment_sell_point, False)):
            try:
                r = fn()
            except Exception:  # noqa: BLE001
                continue
            if not getattr(r, "has_signal", False):
                continue
            ptype = str(getattr(r, "point_type", ""))
            if ptype not in STRICT_TYPES:
                continue
            key = (ptype, str(getattr(r, "seg_start_dt", "")))
            if key in seen:
                continue
            seen.add(key)
            anchor = getattr(r, "signal_price", None)
            recs.append(_measure(bars, k, sym, iv, ptype, is_buy, close,
                                 float(anchor) if anchor is not None else None,
                                 eng, horizons, max_h, fee_bps))

        # ---- ② 同级别分解（39 课）----
        segs = eng.seg_list
        if segs:
            sig = (len(segs), segs[-1].bi_indices[1])
            if sig != last_seg_sig:        # 段没变就不重算
                last_seg_sig = sig
                for _i, ptype, _j in _sl_points(segs, area_fn=_area_cached):
                    sj = segs[_j]
                    key = (ptype, str(getattr(sj, "end_dt", "")))
                    if key in sl_seen:
                        continue
                    sl_seen.add(key)
                    is_buy = (ptype == ST_39_BUY)
                    recs.append(_measure(bars, k, sym, iv, ptype, is_buy, close,
                                         float(sj.end_px), eng, horizons,
                                         max_h, fee_bps))
    return recs


def _measure(bars, k, sym, iv, ptype, is_buy, entry, anchor, eng,
             horizons, max_h, fee_bps) -> PointRecord:
    """算一个点的全部指标。买点看涨、卖点看跌（已按方向取符号）。"""
    sgn = 1.0 if is_buy else -1.0
    n = len(bars)
    hi_end = min(n, k + 1 + max_h)

    fwd: dict = {}
    for h in horizons:
        j = min(n - 1, k + h)
        if j <= k:
            continue
        pct = (float(bars[j].close) - entry) / entry * 100.0 * sgn
        fwd[h] = pct - 2 * fee_bps / 100.0          # 净（往返成本）

    # MAE / MFE（相对入场，按方向取符号；MAE <= 0 <= MFE）
    mae = mfe = None
    mae_b = mfe_b = None
    for i in range(k + 1, hi_end):
        r = (float(bars[i].close) - entry) / entry * 100.0 * sgn
        # 用极值而不是收盘，更贴近真实持仓感受
        if is_buy:
            adverse = (float(bars[i].low) - entry) / entry * 100.0
            favor = (float(bars[i].high) - entry) / entry * 100.0
        else:
            adverse = (entry - float(bars[i].high)) / entry * 100.0
            favor = (entry - float(bars[i].low)) / entry * 100.0
        if mae is None or adverse < mae:
            mae, mae_b = adverse, i - k
        if mfe is None or favor > mfe:
            mfe, mfe_b = favor, i - k
        _ = r

    # 作废（零容差）
    invalidated = False
    inval_bars = None
    if anchor is not None and anchor > 0:
        for i in range(k + 1, hi_end):
            # ⚠️ point_broken 只认 seg_buy*/buy*/sell* 前缀，`sl_buy` 匹配不上
            #    → 2026-12-14 实测导致 sl_* 作废率恒为 0（假数据）。这里显式映射。
            _pk = "buy" if ptype in (ST_39_BUY,) or ptype.startswith("seg_buy") else "sell"
            if segment_points.point_broken(_pk, anchor,
                                           float(bars[i].high),
                                           float(bars[i].low), 0.0):
                invalidated, inval_bars = True, i - k
                break

    return PointRecord(
        symbol=sym, interval=iv, ptype=ptype, bar_dt=bars[k].dt,
        entry=entry, anchor=anchor, atr=_atr(bars, k), regime=_regime(eng),
        div_level=str(getattr(eng.check_segment_divergence(), "div_level", "") or "") or None,
        provisional=bool(getattr(eng.check_segment_buy_point, "provisional", False)),
        fwd=fwd, mae=mae, mfe=mfe, mae_bars=mae_b, mfe_bars=mfe_b,
        invalidated=invalidated, inval_bars=inval_bars, is_buy=is_buy)


# ───────────────────────────── 汇总 ─────────────────────────────
def _q(vals, p=50):
    if not vals:
        return None
    s = sorted(vals)
    i = int(round((len(s) - 1) * p / 100.0))
    return s[max(0, min(len(s) - 1, i))]


def _worker(args_tuple):
    """进程池 worker：加载 + 回放一个数据集，返回 (sym, iv, nbars, recs, err)。"""
    path, horizons, max_h, fee_bps = args_tuple
    try:
        sym, iv, bars = load_dataset(path)
    except Exception as e:  # noqa: BLE001
        return (path, os.path.basename(path), "", 0, [], f"加载失败 {e}")
    if len(bars) < 200:
        return (path, sym, iv, len(bars), [], "K线不足")
    try:
        recs = replay_dataset(sym, iv, bars, horizons=horizons,
                              max_h=max_h, fee_bps=fee_bps)
    except Exception as e:  # noqa: BLE001
        return (path, sym, iv, len(bars), [], f"回放失败 {e}")
    return (path, sym, iv, len(bars), recs, None)


def summarize(recs: list[PointRecord], horizons: list[int]) -> dict:
    g: dict = defaultdict(list)
    for r in recs:
        g[r.ptype].append(r)
    out = {}
    for ptype, rows in g.items():
        n = len(rows)
        d = {"n": n, "horizons": {}}
        for h in horizons:
            vs = [r.fwd[h] for r in rows if h in r.fwd]
            if not vs:
                d["horizons"][h] = None
                continue
            d["horizons"][h] = {
                "n": len(vs),
                "mean": sum(vs) / len(vs),
                "median": _q(vs, 50),
                "win": 100.0 * sum(1 for x in vs if x > 0) / len(vs),
            }
        maes = [r.mae for r in rows if r.mae is not None]
        mfes = [r.mfe for r in rows if r.mfe is not None]
        d["mae_med"] = _q(maes, 50)
        d["mfe_med"] = _q(mfes, 50)
        d["inv_rate"] = 100.0 * sum(1 for r in rows if r.invalidated) / n
        invb = [r.inval_bars for r in rows if r.inval_bars is not None]
        d["inval_bars_med"] = _q(invb, 50)
        d["regime"] = dict(Counter(r.regime for r in rows))
        d["div_level"] = dict(Counter(r.div_level or "-" for r in rows))
        out[ptype] = d
    return out


def _fmt(d) -> str:
    return "-" if d is None else f"{d:.2f}"


def write_report(path: str, summar: dict, horizons: list[int],
                 meta: dict) -> None:
    L = []
    L.append("# 段级买卖点 + 同级别分解买卖点 · 质量统计\n")
    L.append(f"数据集 {meta['datasets']} 个 / 品种 {meta['symbols']} / "
             f"K线 {meta['bars']} 根 / 点数 {meta['points']}\n")
    L.append(f"成本口径：单边 {meta['fee_bps']:g} bps（往返 {2*meta['fee_bps']:g} bps 已扣）\n")
    L.append("\n## 各类型总览\n")
    hdr = "| 类型 | N | " + " | ".join(
        f"H{h} 均值/中位/胜率" for h in horizons) + " | MAE中位 | MFE中位 | 作废率 | 作废前中位根数 |"
    L.append(hdr)
    L.append("|" + "---|" * (6 + len(horizons)))
    for ptype in sorted(summar):
        d = summar[ptype]
        cells = [ptype, str(d["n"])]
        for h in horizons:
            hd = d["horizons"].get(h)
            if hd:
                cells.append(f"{hd['mean']:+.2f}% / {hd['median']:+.2f}% / {hd['win']:.0f}%")
            else:
                cells.append("-")
        cells += [_fmt(d["mae_med"]), _fmt(d["mfe_med"]),
                  f"{d['inv_rate']:.0f}%", str(d["inval_bars_med"] or "-")]
        L.append("| " + " | ".join(cells) + " |")
    L.append("\n## 信号时刻的市场状态分布\n")
    for ptype in sorted(summar):
        d = summar[ptype]
        L.append(f"- **{ptype}**: regime={d['regime']}  divLevel={d['div_level']}")
    with open(path, "w", encoding="utf-8") as _f:
        _f.write("\n".join(L) + "\n")


def write_csv(path: str, recs: list[PointRecord], horizons: list[int]) -> None:
    cols = (["symbol", "interval", "ptype", "bar_dt", "entry", "anchor", "atr",
             "regime", "div_level", "mae", "mfe", "mae_bars", "mfe_bars",
             "invalidated", "inval_bars"]
            + [f"fwd_h{h}" for h in horizons])
    import csv
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in recs:
            w.writerow([r.symbol, r.interval, r.ptype,
                        r.bar_dt.isoformat() if r.bar_dt else "",
                        f"{r.entry:.8g}",
                        f"{r.anchor:.8g}" if r.anchor is not None else "",
                        f"{r.atr:.8g}" if r.atr is not None else "",
                        r.regime, r.div_level or "",
                        f"{r.mae:.4f}" if r.mae is not None else "",
                        f"{r.mfe:.4f}" if r.mfe is not None else "",
                        r.mae_bars or "", r.mfe_bars or "",
                        int(r.invalidated),
                        r.inval_bars if r.inval_bars is not None else ""]
                       + [f"{r.fwd[h]:.4f}" if h in r.fwd else ""
                          for h in horizons])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--glob", default="/root/workspace/acceptance/data/*.json")
    ap.add_argument("--out", default="/tmp/point_quality.md")
    ap.add_argument("--csv", default="/tmp/point_quality.csv")
    ap.add_argument("--horizons", default="1,3,5,10,20,40")
    ap.add_argument("--max-h", type=int, default=40)
    ap.add_argument("--fee-bps", type=float, default=10.0)
    ap.add_argument("--seg-mode", default="race")
    ap.add_argument("--seg-strict", type=int, default=0)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--jobs", type=int, default=1, help="并行进程数")
    ap.add_argument("--cache", default="", help="断点续跑缓存（pickle），可留空")
    args = ap.parse_args()
    horizons = [int(x) for x in args.horizons.split(",") if x.strip()]

    config.SEG_MODE = args.seg_mode
    config.SEG_FEATURE_SEQ_STRICT = bool(args.seg_strict)
    config.SEG_LAYERED = True          # 生产口径（确认段 + 虚拟段）

    # 支持逗号分隔的多个 glob（同时吃 json 与 gz 两种缓存）
    paths: list[str] = []
    for _pat in [x.strip() for x in args.glob.split(",") if x.strip()]:
        paths.extend(glob.glob(_pat))
    paths = sorted(set(paths))
    if args.limit:
        paths = paths[:args.limit]
    all_recs: list[PointRecord] = []
    syms, nbars, ok, fail = set(), 0, 0, 0
    t0 = time.time()

    # ── 断点续跑缓存（2026-12-14：进程被中断会丢掉全部已完成结果，代价太大）──
    cache_path = args.cache
    done: set = set()
    if cache_path and os.path.exists(cache_path):
        import pickle  # noqa: PLC0415
        try:
            with open(cache_path, "rb") as _cf:
                cached = pickle.load(_cf)          # {path: (sym, iv, nbars, recs)}
            for _p, _v in cached.items():
                done.add(_p)
                _sym, _iv, _nb, _recs = _v
                all_recs.extend(_recs)
                syms.add(_sym)
                nbars += _nb
                ok += 1
            print(f"  断点续跑：已完成 {len(done)} 个数据集，接着跑剩下 "
                  f"{len(paths) - len(done)} 个", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"  缓存读取失败（忽略）：{e}", flush=True)
            cached = {}
    else:
        cached = {}
    _tasks_all = [(p, horizons, args.max_h, args.fee_bps) for p in paths]
    tasks = [t for t in _tasks_all if t[0] not in done]

    def _save_cache():
        if not cache_path:
            return
        import pickle  # noqa: PLC0415
        try:
            with open(cache_path + ".tmp", "wb") as _cf:
                pickle.dump(cached, _cf)
            os.replace(cache_path + ".tmp", cache_path)
        except Exception:  # noqa: BLE001
            pass
    def _consume(res):
        """处理一个 worker 结果：累计 + 写断点缓存（每完成一个就落盘）。"""
        nonlocal all_recs, syms, nbars, ok, fail
        _path, sym, iv, nb, recs, err = res
        if err and err != "K线不足":
            print(f"  跳过 {sym} {iv}: {err}", flush=True)
            fail += 1
            return
        if not (recs or nb):
            return
        all_recs.extend(recs)
        syms.add(sym)
        nbars += nb
        ok += 1
        cached[_path] = (sym, iv, nb, recs)
        _save_cache()
        print(f"  [{done_n}/{len(tasks)}] {sym:14s} {iv:4s} "
              f"根{nb:5d} → 点 {len(recs):4d} ({time.time()-t0:.0f}s)",
              flush=True)

    done_n = 0
    if args.jobs > 1:
        import multiprocessing as mp
        with mp.Pool(processes=args.jobs) as pool:
            for _res in pool.imap_unordered(_worker, tasks):
                done_n += 1
                _consume(_res)
    else:
        for t in tasks:
            done_n += 1
            _consume(_worker(t))

    summar = summarize(all_recs, horizons)
    meta = {"datasets": ok, "symbols": len(syms), "bars": nbars,
            "points": len(all_recs), "fee_bps": args.fee_bps}
    write_report(args.out, summar, horizons, meta)
    write_csv(args.csv, all_recs, horizons)
    print(f"\n完成：{ok} 个数据集 / {len(all_recs)} 个点 / "
          f"{nbars} 根 K 线 / 失败 {fail} / 用时 {time.time()-t0:.0f}s")
    print(f"报告 {args.out}\n明细 {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
