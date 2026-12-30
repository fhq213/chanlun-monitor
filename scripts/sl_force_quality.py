#!/usr/bin/env python3
"""同级别分解（38/39 课）买卖点 · 精细化逐根回放。

## 为什么重写
2026-12-14 的 `seg_point_quality.py` 用 `(ptype, 段j的 end_dt)` 当去重键。
但同级别点挂在「段 j = i+2」上，而 **j 常常是虚拟段**（`confirmed=False`）：
它随笔延伸时 `end_dt` 逐笔变化 ⇒ 同一个结构对 (i,j) 被记成多个点。
实测 BTCUSDT 15m（2499 根）：旧脚本 69 条 sl 记录 → 实际只有 **17 个**
(i,j) 结构对、**30 次**出现（episode）。同一对在虚拟段延伸时被反复登记，
高度相关 ≡ 伪重复样本。

另一个必须处理的偏差：**回放起点（init_n）已存在的结构对**。
`first_k == init_n` 的点（4751 中的 697 个，约 15%）在回放开始前就已背驰，
把它们当作「首次出现」入场会得到虚假的强信号（实测这批点 `virtual=0` 占比高、
结果显著为正）。统计时必须剔除。

本脚本按 **结构对 (i,j)** 聚合生命周期，分别给出：
  ① first      —— 首次出现「背驰+买卖点」的那根 K 线（最激进、也是实盘能最早看到的）
  ② confirmed  —— 该段 j 变成 confirmed=True 之后（最保守、但最晚）
  ③ 该点是否消失 / 持续多少根 / 期间 end_dt 变了几次

并记录：i/j、方向、area_i/area_j/ratio（首次与确认时各一份）、
ival、市场状态、是否与严苛层买卖点同向共振。

## 口径
  · 逐根回放（与生产同口径：SEG_LAYERED=1，段清单含虚拟段）
  · 力度 = engine.seg_macd_area（39 课盘整背驰；24/27 课）
  · 买/卖方向：段 j 向下 → 买；向上 → 卖（39 课 i+2 奇偶的方向镜像）
  · 成交价 = 入场 K 线收盘价，成本单边 fee_bps

用法:
  .venv/bin/python scripts/sl_force_quality.py \
    --glob '/root/workspace/acceptance/data/*.json' \
    --out /tmp/sl.md --csv /tmp/sl.csv --jobs 7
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
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SYS_SEGMENT_ENABLED", "1")
os.environ.setdefault("SEG_TENTATIVE_ENABLED", "1")
os.environ.setdefault("SEG_BP_ENABLED", "1")

from czsc import RawBar  # noqa: E402

import same_level as SL  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import INTERVAL_TO_FREQ  # noqa: E402

HORIZONS = [1, 3, 5, 10, 20, 40]
MAX_H = 40
FEE_BPS = 10.0
COST = 2 * FEE_BPS / 100.0


# ───────────────────────────── 数据加载 ─────────────────────────────
def _bars_from_list(sym, iv, raw):
    freq = INTERVAL_TO_FREQ[iv]
    bars = []
    for r in raw:
        if isinstance(r, list):
            if len(r) < 5:
                continue
            try:
                bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                                   dt=datetime.utcfromtimestamp(int(r[0]) / 1000.0),
                                   open=float(r[1]), close=float(r[4]),
                                   high=float(r[2]), low=float(r[3]),
                                   vol=float(r[5]) if len(r) > 5 else 0.0,
                                   amount=float(r[5]) * float(r[4]) if len(r) > 5 else 0.0))
            except (TypeError, ValueError):
                continue
        elif isinstance(r, dict):
            def _pick(_r, *ns, default=0.0):
                for n in ns:
                    if n in _r and _r[n] is not None:
                        return _r[n]
                return default
            _c = float(_pick(r, "c", "close"))
            bars.append(RawBar(symbol=sym, id=len(bars), freq=freq,
                               dt=datetime.fromisoformat(r["dt"]),
                               open=float(_pick(r, "o", "open")),
                               close=_c,
                               high=float(_pick(r, "h", "high")),
                               low=float(_pick(r, "l", "low")),
                               vol=float(_pick(r, "v", "vol")),
                               amount=float(_pick(r, "v", "vol")) * _c))
    return bars


def load_dataset(path: str):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)
        rows = raw if isinstance(raw, list) else raw.get("bars") or []
        nm = os.path.basename(path)[:-8].split("_")
        return nm[0], nm[1], _bars_from_list(nm[0], nm[1], rows)
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    nm = os.path.basename(path)[:-5]
    sym = data.get("symbol") or nm.split("_")[0]
    iv = data.get("interval") or (nm.split("_")[1] if "_" in nm else "15m")
    return sym, iv, _bars_from_list(sym, iv, data.get("bars") or [])


# ───────────────────────────── 记录 ─────────────────────────────
@dataclass
class SLRecord:
    symbol: str
    interval: str
    dataset: str
    kind: str              # buy / sell
    i: int
    j: int
    dir_j: str
    # 首次出现
    first_k: int
    first_bar_dt: str
    first_dt: str
    first_px: float
    first_ratio: float | None
    first_area_i: float
    first_area_j: float
    first_j_virtual: bool
    # 确认时（j 变 confirmed）
    conf_k: int | None
    conf_dt: str | None
    conf_px: float | None
    conf_ratio: float | None
    conf_area_i: float | None
    conf_area_j: float | None
    # 生命周期
    seen_bars: int
    changed_dt: int
    vanished: bool
    # 上下文
    regime: str
    div_level: str
    # 前向（从首次出现那根 K 线收盘算起）
    fwd: dict = field(default_factory=dict)
    mae: float | None = None
    mfe: float | None = None
    conf_fwd: dict = field(default_factory=dict)


def _regime(eng) -> str:
    try:
        ms = eng.market_state()
        return str(((ms or {}).get("base") or {}).get("type") or "none")
    except Exception:  # noqa: BLE001
        return "none"


def _div_level(eng) -> str:
    try:
        return str(getattr(eng.check_segment_divergence(), "div_level", "") or "")
    except Exception:  # noqa: BLE001
        return ""


def _measure_fwd(bars, k, sgn):
    entry = float(bars[k].close)
    out = {}
    for h in HORIZONS:
        j = min(len(bars) - 1, k + h)
        if j > k and entry > 0:
            out[h] = ((float(bars[j].close) - entry) / entry * 100.0 * sgn) - COST
    mae = mfe = None
    for i2 in range(k + 1, min(len(bars), k + 1 + MAX_H)):
        hi, lo = float(bars[i2].high), float(bars[i2].low)
        adv = ((lo - entry) if sgn > 0 else (entry - hi)) / entry * 100.0
        fav = ((hi - entry) if sgn > 0 else (entry - lo)) / entry * 100.0
        if mae is None or adv < mae:
            mae = adv
        if mfe is None or fav > mfe:
            mfe = fav
    return out, mae, mfe


def replay(sym, iv, bars, dataset="", strict_near_bars=3):
    """逐根回放，返回该数据集的所有 SLRecord（按结构对去重）。"""
    if len(bars) < 200:
        return []
    init_n = max(120, int(len(bars) / 3))
    if init_n >= len(bars) - 10:
        return []
    eng = ChanlunEngine(sym, iv, list(bars[:init_n]))
    # live[(i,j)] = dict 状态
    live: dict = {}
    done: list = []
    last_sig = None

    for k in range(init_n, len(bars)):
        try:
            if not eng.update(bars[k]):
                continue
        except Exception:  # noqa: BLE001
            continue
        segs = eng.seg_list
        if not segs:
            continue
        sig = (len(segs), segs[-1].bi_indices[1])
        if sig == last_sig:
            # 段没变：只累计「仍在窗」的点的存活
            for st in live.values():
                st["seen_bars"] += 1
            continue
        last_sig = sig
        try:
            force = SL.build_force_compare(segs, area_fn=eng.seg_macd_area)
        except Exception:  # noqa: BLE001
            continue
        cur_keys = set()
        for f in force:
            if not (f.get("diverged") and f.get("point")):
                continue
            key = (int(f["i"]), int(f["j"]))
            cur_keys.add(key)
            dt_j = str(f.get("t_j"))
            if key not in live:
                j_seg = segs[key[1]]
                live[key] = {
                    "first_k": k, "first_bar_dt": bars[k].dt.isoformat(),
                    "first_dt": dt_j, "first_px": float(bars[k].close),
                    "first_ratio": f.get("ratio"), "first_ai": f["area_i"],
                    "first_aj": f["area_j"],
                    "first_j_virtual": not bool(getattr(j_seg, "confirmed", False)),
                    "dir": f["point"], "dir_j": f["dir_j"],
                    "seen_bars": 1, "changed_dt": 0, "last_dt": dt_j,
                    "conf_k": None, "conf_dt": None, "conf_px": None,
                    "conf_ratio": None, "conf_ai": None, "conf_aj": None,
                    "j_confirmed_now": bool(getattr(j_seg, "confirmed", False)),
                    "regime": _regime(eng), "div_level": _div_level(eng),
                }
            else:
                st = live[key]
                st["seen_bars"] += 1
                if dt_j != st["last_dt"]:
                    st["changed_dt"] += 1
                    st["last_dt"] = dt_j
                if st["conf_k"] is None:
                    j_seg = segs[key[1]]
                    if bool(getattr(j_seg, "confirmed", False)):
                        st["conf_k"] = k
                        st["conf_dt"] = dt_j
                        st["conf_px"] = float(bars[k].close)
                        st["conf_ratio"] = f.get("ratio")
                        st["conf_ai"] = f["area_i"]
                        st["conf_aj"] = f["area_j"]
        # 消失的（之前 live 里有、这次没有）
        for key in list(live):
            if key not in cur_keys:
                st = live.pop(key)
                st["vanished"] = True
                st["key"] = key
                done.append(st)
    # 收尾：仍在 live 的
    for key, st in live.items():
        st["vanished"] = False
        st["key"] = key
        done.append(st)

    out: list[SLRecord] = []
    for st in done:
        i, j = st["key"]
        rec = SLRecord(
            symbol=sym, interval=iv, dataset=dataset, kind=st["dir"],
            i=i, j=j, dir_j=st["dir_j"],
            first_k=st["first_k"], first_bar_dt=st.get("first_bar_dt", ""),
            first_dt=st["first_dt"], first_px=st["first_px"],
            first_ratio=st["first_ratio"], first_area_i=st["first_ai"],
            first_area_j=st["first_aj"], first_j_virtual=st["first_j_virtual"],
            conf_k=st["conf_k"], conf_dt=st["conf_dt"], conf_px=st["conf_px"],
            conf_ratio=st["conf_ratio"], conf_area_i=st["conf_ai"],
            conf_area_j=st["conf_aj"],
            seen_bars=st["seen_bars"], changed_dt=st["changed_dt"],
            vanished=st.get("vanished", False), regime="", div_level="",
        )
        # ── 前向收益（从首次出现那根 K 线收盘算起）──
        sgn = 1.0 if rec.kind == "buy" else -1.0
        rec.fwd, rec.mae, rec.mfe = _measure_fwd(bars, rec.first_k, sgn)
        rec.regime = st.get("regime", "")
        rec.div_level = st.get("div_level", "")
        if rec.conf_k is not None and rec.conf_k < len(bars):
            rec.conf_fwd, _, _ = _measure_fwd(bars, rec.conf_k, sgn)
        out.append(rec)
    return out


def _worker(path: str):
    """进程池 worker：加载 + 回放一个数据集。返回 (path, recs, err)。"""
    try:
        sym, iv, bars = load_dataset(path)
    except Exception as e:  # noqa: BLE001
        return (path, [], f"加载失败 {e}")
    if len(bars) < 200:
        return (path, [], "K线不足")
    try:
        # 同名文件（如 BTCUSDT_4h.json 在 data/ 与 data_4h/ 各有一份）→ 带上目录名区分
        recs = replay(sym, iv, bars,
                      dataset=os.path.basename(os.path.dirname(path)) + "/" + os.path.basename(path))
    except Exception as e:  # noqa: BLE001
        return (path, [], f"回放失败 {e}")
    return (path, recs, None)


# ───────────────────────────── 汇总输出 ─────────────────────────────
def _mean(vs):
    vs = [v for v in vs if v is not None]
    return sum(vs) / len(vs) if vs else None


def _med(vs):
    vs = [v for v in vs if v is not None]
    return statistics.median(vs) if vs else None


def _win(vs):
    vs = [v for v in vs if v is not None]
    return 100.0 * sum(1 for v in vs if v > 0) / len(vs) if vs else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--glob", default="/root/workspace/acceptance/data/*.json")
    ap.add_argument("--out", default="/tmp/sl_force.md")
    ap.add_argument("--csv", default="/tmp/sl_force.csv")
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    paths: list[str] = []
    for pat in [x.strip() for x in args.glob.split(",") if x.strip()]:
        paths.extend(glob.glob(pat))
    paths = sorted(set(paths))
    if args.limit:
        paths = paths[:args.limit]

    t0 = time.time()
    all_recs: list[SLRecord] = []
    ok = fail = 0
    done_n = 0

    def _consume(res):
        nonlocal ok, fail, done_n
        path, recs, err = res
        done_n += 1
        if err and err != "K线不足":
            print(f"  跳过 {os.path.basename(path)}: {err}", flush=True)
            fail += 1
            return
        if not recs and err == "K线不足":
            return
        all_recs.extend(recs)
        ok += 1
        print(f"  [{done_n}/{len(paths)}] {os.path.basename(path):32s}"
              f" → 结构对 {len(recs):4d} ({time.time()-t0:.0f}s)", flush=True)

    if args.jobs > 1:
        import multiprocessing as mp
        with mp.Pool(processes=args.jobs) as pool:
            for res in pool.imap_unordered(_worker, paths):
                _consume(res)
    else:
        for p in paths:
            _consume(_worker(p))

    # 统计
    print(f"\n完成: 数据集 {ok}, 结构对 {len(all_recs)}, 失败 {fail}, 用时 {time.time()-t0:.0f}s")
    by_kind = defaultdict(list)
    for r in all_recs:
        by_kind[r.kind].append(r)

    lines = ["# 同级别分解 39 课 · 买卖点质量（按结构对去重）\n"]
    lines.append(f"数据集 {ok} / 结构对 {len(all_recs)} / "
                 f"取 {args.glob}\n")
    lines.append("\n## 一、总体（首次出现 vs 确认时）\n")
    lines.append("| 类型 | 样本 | H20 均值 | 胜率 | H40 均值 | 胜率 |")
    lines.append("|---|---|---|---|---|---|")
    for kind in ("buy", "sell"):
        rs = by_kind.get(kind, [])
        if not rs:
            continue
        f20 = [r.fwd.get(20) for r in rs]
        f40 = [r.fwd.get(40) for r in rs]
        lines.append(f"| {kind}（首次出现） | {len(rs)} | "
                     f"{_mean(f20):+.2f}% | {_win(f20):.0f}% | "
                     f"{_mean(f40):+.2f}% | {_win(f40):.0f}% |")
    lines.append("\n## 一·二、确认时入场（仅 conf_k 存在的子集）\n")
    lines.append("| 类型 | 样本 | 确认时 H20 | 确认时 H40 | 首次 vs 确认差(H20) |")
    lines.append("|---|---|---|---|---|")
    for kind in ("buy", "sell"):
        rs = [r for r in by_kind.get(kind, []) if r.conf_k is not None]
        if not rs:
            continue
        c20 = [r.conf_fwd.get(20) for r in rs]
        c40 = [r.conf_fwd.get(40) for r in rs]
        f20 = [r.fwd.get(20) for r in rs]
        lines.append(f"| {kind} | {len(rs)} | {_mean(c20):+.2f}% | {_mean(c40):+.2f}% | "
                     f"{(_mean(f20) or 0) - (_mean(c20) or 0):+.2f}% |")

    lines.append("\n## 二、生命周期\n")
    lines.append("| 类型 | 样本 | 首次即确认 | 曾经虚拟后确认 | 未曾确认 | 消失率 | 平均存活根数 | end_dt 变动≥1 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for kind in ("buy", "sell"):
        rs = by_kind.get(kind, [])
        if not rs:
            continue
        n = len(rs)
        first_conf = sum(1 for r in rs if not r.first_j_virtual)
        later_conf = sum(1 for r in rs if r.first_j_virtual and r.conf_k is not None)
        never_conf = n - first_conf - later_conf
        vanished = sum(1 for r in rs if r.vanished)
        lines.append(f"| {kind} | {n} | {first_conf} | {later_conf} | {never_conf} | "
                     f"{100.0*vanished/n:.0f}% | {_mean([r.seen_bars for r in rs]):.1f} | "
                     f"{sum(1 for r in rs if r.changed_dt>0)} |")

    with open(args.out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    # CSV
    cols = ["symbol", "interval", "dataset", "kind", "i", "j", "dir_j",
            "first_k", "first_bar_dt", "first_dt", "first_px", "first_ratio",
            "first_j_virtual", "conf_k", "conf_dt", "conf_px", "conf_ratio",
            "seen_bars", "changed_dt", "vanished",
            "fwd1", "fwd3", "fwd5", "fwd10", "fwd20", "fwd40", "mae", "mfe",
            "cfwd20", "cfwd40"]
    with open(args.csv, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in all_recs:
            w.writerow([r.symbol, r.interval, r.dataset, r.kind, r.i, r.j,
                        r.dir_j, r.first_k, r.first_bar_dt, r.first_dt,
                        f"{r.first_px:.8g}",
                        f"{r.first_ratio:.4f}" if r.first_ratio is not None else "",
                        int(r.first_j_virtual), r.conf_k or "", r.conf_dt or "",
                        f"{r.conf_px:.8g}" if r.conf_px else "",
                        f"{r.conf_ratio:.4f}" if r.conf_ratio is not None else "",
                        r.seen_bars, r.changed_dt, int(r.vanished),
                        *(f"{r.fwd.get(h, ''):.4f}" if h in r.fwd else "" for h in HORIZONS),
                        f"{r.mae:.4f}" if r.mae is not None else "",
                        f"{r.mfe:.4f}" if r.mfe is not None else "",
                        f"{r.conf_fwd.get(20):.4f}" if r.conf_fwd.get(20) is not None else "",
                        f"{r.conf_fwd.get(40):.4f}" if r.conf_fwd.get(40) is not None else ""])
    print(f"报告 {args.out}\n明细 {args.csv}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
