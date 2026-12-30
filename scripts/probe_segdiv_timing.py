"""段背驰（`check_segment_divergence`）的**报出根** vs 该「离开段」的**诞生根**。

用户口径（2026-09-27 原话）：
> 段 A 由笔 1/2/3 构成 → 逆向笔 4、笔 5（未破笔 3 低点）→ 笔 5 制造分型后反向 →
> **笔 6 分型成型那一根**：虚拟笔 6 成型 + 段 A 坐实 + 段 B（笔 4/5/6）成型，
> 若段 B 是背驰段，则**这一刻买卖点立刻标注、立刻通知**。

所以三段背驰的报出根必须**恒等于**离开段的诞生根（= 该段末笔终点分型成立根）。
`wait = 报出根 − 离开段诞生根` 就是用户看到的"延误几根"。

用法：
    .venv/Scripts/python.exe scripts/probe_segdiv_timing.py BTCUSDT:15m ETHUSDT:15m
    .venv/Scripts/python.exe scripts/probe_segdiv_timing.py BTCUSDT:15m --detail
"""
from __future__ import annotations

import argparse
import collections
import os
import statistics
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402


def scan(sym: str, iv: str) -> dict:
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    seg_born: dict = {}          # 段 start_dt → 诞生根
    fx_first: dict = {}          # 分型 dt → 首次有效根
    events: list[dict] = []      # 段背驰事件（按 (div_type, 离开段 start_dt) 首次）
    seen: set = set()
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                       # noqa: BLE001
            continue
        pipe = getattr(eng, "_bi_pipe", None)
        if pipe is not None:
            for f in pipe.fxs:
                fx_first.setdefault(f.dt, i)
        segs = list(eng.seg_list)
        for s in segs:
            seg_born.setdefault(s.start_dt, i)
        try:
            d = eng.check_segment_divergence()
        except Exception:                                       # noqa: BLE001
            continue
        if d is None or not getattr(d, "has_divergence", False):
            continue
        idx = int(getattr(d, "leave_seg_idx", -1))
        if not 0 <= idx < len(segs):
            continue
        lv = segs[idx]
        k = (str(getattr(d, "div_type", "")), str(lv.start_dt))
        if k in seen:
            continue
        seen.add(k)
        i1 = lv.bi_indices[1]
        bis = list(eng.bi_list)
        events.append(dict(
            sym=sym, iv=iv, t=i, kind=str(getattr(d, "div_type", "")),
            level=str(getattr(d, "div_level", "")),
            provisional=bool(getattr(d, "provisional", False)),
            leave_start=lv.start_dt, leave_conf=bool(getattr(lv, "confirmed", False)),
            n_bi=lv.bi_indices[1] - lv.bi_indices[0] + 1,
            last_edt=(bis[i1].edt if 0 <= i1 < len(bis) else None),
            born=seg_born.get(lv.start_dt),
        ))
    return dict(sym=sym, iv=iv, bars=bars, events=events, seg_born=seg_born,
                fx_first=fx_first)


def run_one(sym: str, iv: str, detail: bool) -> list[int]:
    D = scan(sym, iv)
    _bars, ev = D["bars"], D["events"]
    print(f"\n===== {sym} {iv}　段背驰事件 {len(ev)} 个"
          f"（BI_ENGINE={config.BI_ENGINE} / SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}）=====")
    if not ev:
        print("  无样本")
        return []
    print(f"{'类型':10} {'级别':6} {'暂定':4} {'离开段起点':12} {'该段笔数':>4} "
          f"{'段诞生':>6} {'报出':>6} {'延误(根)':>7}")
    waits = []
    for e in ev:
        w = (e["t"] - e["born"]) if e["born"] is not None else None
        if w is not None:
            waits.append(w)
        print(f"{e['kind']:10} {e['level']:6} {str(e['provisional']):4} "
              f"{e['leave_start']:%m-%d %H:%M} {e['n_bi']:>4} "
              f"{('#' + str(e['born'])) if e['born'] is not None else '—':>6} "
              f"#{e['t']:<5} {str(w):>7}")
    ok = sum(1 for w in waits if w == 0)
    print(f"\n报出根 == 离开段诞生根：{ok}/{len(waits)}"
          + (f"　延误分布 {dict(sorted(collections.Counter(waits).items()))}"
             if waits else ""))
    if waits:
        nz = sorted(w for w in waits if w != 0)
        if nz:
            print(f"非零延误：中位 {statistics.median(nz):.0f} / 范围 {nz[0]}~{nz[-1]}")
        else:
            print("非零延误：无（全部当根报出）")
    if detail:
        print("\n--- 逐条明细（含该段末笔终点与分型成立根）---")
        for e in ev:
            tf = D["fx_first"].get(e["last_edt"]) if e["last_edt"] else None
            _ed = (f"{e['last_edt']:%m-%d %H:%M}" if e["last_edt"] else "—")
            print(f"  {e['kind']:10} 离开段 {e['leave_start']:%m-%d %H:%M} "
                  f"末笔终点 {_ed}　分型成立根 {tf}　段诞生根 {e['born']}　报出根 {e['t']}")
    return waits


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    ap.add_argument("--detail", action="store_true")
    a = ap.parse_args()
    allw: list[int] = []
    for t in a.targets:
        sym, _, iv = t.partition(":")
        allw += run_one(sym.upper(), iv or "15m", a.detail)
    if allw:
        ok = sum(1 for w in allw if w == 0)
        print(f"\n{'=' * 60}\n汇总：报出根 == 离开段诞生根 {ok}/{len(allw)}"
              f"　延误 {dict(sorted(collections.Counter(allw).items()))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
