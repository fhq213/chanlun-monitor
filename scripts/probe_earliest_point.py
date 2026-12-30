"""段买卖点的**最早可能触发时刻**：把锚定单元从「段」降级到「末笔（虚拟笔）」能早多少？

用户诉求（2026-09-26）：
> 构成虚拟段的**虚拟笔**的那个符合买点的**分型成立马上报**。

现状（已实测，`probe_fx_timing.py`）：
  · 「段的第 3 笔终点分型成立」→「段诞生」→「报点」**三者同根**（37/37，差 0 根）；
  · 但图上的三角画在段的**结构端点**（`end_px/end_dt`，锚在区间内同向笔的**极值笔**上），
    而极值笔常常不是末笔（27/37 个样本）⇒ 三角比报出根更靠左，**看起来像晚报了十几根**。

本脚本做**受控降级实验**：判据、中枢、力度取数**全部不动**，只把**最后 1 笔**包装成一条
`kind="provisional"` 的合成段追加到段序列尾部，再跑同一套判据，看它会不会更早成立。

⚠️ 只覆盖二类/三类（`second_point` / `third_point`）—— 一类的入口要先有**段背驰结果**
   （`sdiv`），本探针不重算背驰（那会把实验变量变成两个）。

用法：
    .venv/Scripts/python.exe scripts/probe_earliest_point.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/probe_earliest_point.py BTCUSDT 15m --kind seg_buy3
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from probe_seg_point import _CN  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402
from segment import Segment, _bi_dir_up, _bi_end_px, _bi_start_px  # noqa: E402
from segment_points import second_point, third_point  # noqa: E402

_EPS = 0.51


def _synth_last_bi_seg(bi, k: int) -> Segment:
    """把**最后 1 笔**包装成一条 `provisional` 合成段（＝用户说的"虚拟笔成段"）。

    kind 用 "provisional" 而不是 "single"：`_usable` 把 `single/break` 当退化段排掉，
    而 `provisional` 在 `allow_tentative=True` 下是被放行的（与末段同待遇）。
    """
    return Segment(
        direction="up" if _bi_dir_up(bi) else "down",
        start_dt=bi.sdt, end_dt=bi.edt,
        start_px=_bi_start_px(bi), end_px=_bi_end_px(bi),
        bi_indices=(k, k), kind="provisional", confirmed=False,
        high=float(bi.high), low=float(bi.low),
    )


def _scan(eng, segs, zss, is_buy: bool, cls: str):
    """用给定的段序列跑**同一套判据**（含力度取数），只换锚定单元。"""
    area_fn = lambda s: eng._seg_macd_area(s)[0]      # noqa: E731
    if cls == "3":
        return third_point(segs, zss, is_buy, allow_tentative=True)
    if cls == "2":
        return second_point(segs, zss, is_buy, area_fn=area_fn,
                            require_div=bool(getattr(config, "SEG_BP2_REQUIRE_DIV", True)),
                            allow_tentative=True)
    return None


def _why(eng, s2, zss, is_buy: bool, cls: str) -> str:
    r = _scan(eng, s2, zss, is_buy, cls)
    return str(getattr(r, "message", "") or "（无）")


def trace_one(sym: str, iv: str, kind: str, price: float, back: int = 22) -> int:
    """逐根对照「现状判据」与「降级判据」的原文，看降级为什么更早 / 为什么不早。"""
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    cls = kind[-1]
    is_buy = "buy" in kind
    rows = []
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        segs = list(eng.seg_list)
        zss = list(eng.seg_zs_list)
        bis = list(eng.bi_list)
        s2 = segs
        if bis:
            sy = _synth_last_bi_seg(bis[-1], len(bis) - 1)
            if not (segs and segs[-1].end_dt == sy.end_dt
                    and segs[-1].bi_indices[1] == sy.bi_indices[1]):
                s2 = segs + [sy]
        cur_r = _scan(eng, segs, zss, is_buy, cls)
        deg_r = _scan(eng, s2, zss, is_buy, cls)
        rows.append((i, cur_r, deg_r, s2 is not segs))
    hit = [r for r in rows
           if r[1] is not None and getattr(r[1], "has_signal", False)
           and abs(float(getattr(r[1], "signal_price", 0)) - price) < _EPS]
    if not hit:
        print(f"❌ 现状报点里没有 {kind} @ {price}")
        return 1
    t_cur = hit[0][0]
    lo = max(_SEG_REPLAY_WARMUP, t_cur - back)
    print(f"{sym} {iv} {_CN.get(kind, kind)} @ {price:.2f}　现状报出 #{t_cur} "
          f"{bars[t_cur].dt:%m-%d %H:%M}　（往前追 {back} 根对照）\n")
    prev = None
    for i, cur_r, deg_r, downgraded in rows:
        if i < lo or i > t_cur:
            continue
        cm = str(getattr(cur_r, "message", "") or "—") if cur_r is not None else "—"
        dm = str(getattr(deg_r, "message", "") or "—") if deg_r is not None else "—"
        sig = "★" if i == t_cur else " "
        key = (cm[:40], dm[:40], downgraded)
        if key == prev and i != t_cur:
            continue
        prev = key
        print(f"{sig}#{i} {bars[i].dt:%m-%d %H:%M}  降级={'是' if downgraded else '否'}")
        print(f"      现状：{cm}")
        print(f"      降级：{dm}")
    return 0


def run(sym: str, iv: str, kind_filter: str) -> int:
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    cur: dict[tuple, int] = {}          # 现状：首次报出
    deg: dict[tuple, int] = {}          # 降级：首次报出（锚定单元 = 末笔）
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        segs = list(eng.seg_list)
        zss = list(eng.seg_zs_list)
        bis = list(eng.bi_list)
        for _is_buy, chk in ((True, eng.check_segment_buy_point),
                             (False, eng.check_segment_sell_point)):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if r is not None and getattr(r, "has_signal", False):
                cur.setdefault((str(r.point_type), round(float(r.signal_price), 2)), i)
        if not bis:
            continue
        sy = _synth_last_bi_seg(bis[-1], len(bis) - 1)
        if segs and segs[-1].end_dt == sy.end_dt and segs[-1].bi_indices[1] == sy.bi_indices[1]:
            continue                                # 末笔已经是末段了 → 无降级可言
        s2 = segs + [sy]
        for is_buy in (True, False):
            for cls in ("3", "2"):
                try:
                    r = _scan(eng, s2, zss, is_buy, cls)
                except Exception:                                     # noqa: BLE001
                    continue
                if r is None or not getattr(r, "has_signal", False):
                    continue
                k = (str(r.point_type), round(float(r.signal_price), 2))
                deg.setdefault(k, i)

    keys = sorted(set(cur) & set(deg), key=lambda k: cur[k])
    if kind_filter:
        keys = [k for k in keys if k[0] == kind_filter]
    print(f"{sym} {iv}　现状报点 {len(cur)} 个 / 降级后报点 {len(deg)} 个 / "
          f"两者都有的 {len(set(cur) & set(deg))} 个")
    print("（降级口径 = 判据/中枢/力度全不动，只把「最后 1 笔」当作一条 provisional 段）\n")
    if not keys:
        print("没有可比样本（降级后点价不同 ⇒ 键不匹配；可放宽 EPS 或换样本）")
        return 0
    print(f"{'类型':8} {'点价':>12} {'现状报出':14} {'降级报出':14} {'可提前':>6}")
    gains = []
    for k in keys:
        cn = _CN.get(k[0], k[0])
        g = cur[k] - deg[k]
        gains.append(g)
        print(f"{cn:8} {k[1]:>12.2f} {bars[cur[k]].dt:%m-%d %H:%M}   "
              f"{bars[deg[k]].dt:%m-%d %H:%M}   {g:>6}")
    gains.sort()
    print(f"\n可提前：中位 {statistics.median(gains):.0f} / 平均 {sum(gains) / len(gains):.1f} / "
          f"范围 {gains[0]}~{gains[-1]} / >0 的 {sum(1 for g in gains if g > 0)}/{len(gains)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("--kind", default="", help="只看某一类：seg_buy2/seg_buy3/seg_sell2/seg_sell3")
    ap.add_argument("--why", nargs=2, metavar=("KIND", "PRICE"),
                    help="逐根对照某一具体点的现状判据 vs 降级判据原文，如 --why seg_buy3 79749.70")
    a = ap.parse_args()
    if a.why:
        return trace_one(a.symbol.upper(), a.interval, a.why[0], float(a.why[1]))
    return run(a.symbol.upper(), a.interval, a.kind)


if __name__ == "__main__":
    raise SystemExit(main())
