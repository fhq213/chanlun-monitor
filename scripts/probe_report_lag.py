"""**报点延迟的三把尺子**（2026-09-27 用户质疑「怎么可能延迟这么多」）。

用户模型（原话）：

> 怎么可能会有延迟呢？在我的逻辑中只有提前的，延迟也只可能延迟 1 根，怎么可能会延迟这么多？
> 买卖点都是在**虚拟段的虚拟笔**里成立的。

用户是对的：买卖点在**活段（虚拟段）的末笔（虚拟笔）终点分型**上成立 ⇒
段一成型当根就该报，所以"延迟"最多 1 根（分型要右侧第 3 根 K 线收线才成立）。

那"看起来的 10 根"是什么？是本脚本要拆清的三把尺子 —— 三个**不同时刻**：

  · `end_dt`     —— 段内**同向极值笔**终点 = **价位真实出现处**（图上标记落点，`vertex` 档）
  · `end_fx_dt`  —— **末笔终点**分型中心根 = 这一段**什么时候结束**
  · `rep`        —— 引擎真正产出该点、**推送发出**的那一根（= 段的诞生根）

| 差 | 含义 | 期望 |
|---|---|---|
| `rep − end_fx_dt` | **报点延迟**（用户口径） | **1**（分型确认的固有 1 根） |
| `rep − end_dt` | 图上**引导线跨度** | 中位 ~10（= 段从最高/最低点又走了几根才结束） |
| `end_fx_dt − end_dt` | 极值点 → 段结束的距离 | 与"延迟"无关，纯结构走位 |

用法：
    .venv/Scripts/python.exe scripts/probe_report_lag.py
    .venv/Scripts/python.exe scripts/probe_report_lag.py --symbols BTCUSDT --intervals 15m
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

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402

DEF_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT"]
DEF_INTERVALS = ["15m", "1h"]


def one(sym: str, iv: str) -> list[dict]:
    """逐根回放，取**每个段点首次产出**那一根的三个时刻。"""
    bars = service.get_bars(sym, iv)
    idx = {b.dt: i for i, b in enumerate(bars)}
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    first: dict[tuple, dict] = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        segs = eng.seg_list
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if r is None or not getattr(r, "has_signal", False):
                continue
            si = getattr(r, "seg_idx", -1)
            if not (0 <= si < len(segs)):
                continue
            s = segs[si]
            ie = idx.get(getattr(s, "end_dt", None))
            ifx = idx.get(getattr(s, "end_fx_dt", None))
            if ie is None or ifx is None:
                continue
            k = (str(r.point_type), str(getattr(r, "seg_start_dt", None)))
            if k in first:
                continue
            first[k] = dict(
                sym=sym, iv=iv, ptype=str(r.point_type), i=i,
                end=ie, end_fx=ifx,
                lag_rep=i - ifx,          # 报点延迟（用户口径）
                lag_line=i - ie,          # 图上引导线跨度
                mid=ifx - ie,             # 极值点 → 段结束
                kind=str(getattr(s, "kind", "")),
                prov=bool(getattr(r, "provisional", False)),
                price=r.signal_price,
            )
    return list(first.values())


def _stat(vals: list[int]) -> str:
    if not vals:
        return "—"
    return (f"中位 {statistics.median(vals):.0f} / 范围 {min(vals)}~{max(vals)}"
            f" / 均值 {statistics.mean(vals):.1f}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEF_SYMBOLS))
    ap.add_argument("--intervals", default=",".join(DEF_INTERVALS))
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()

    print(f"SEG_TENTATIVE_ENABLED={config.SEG_TENTATIVE_ENABLED}　"
          f"SEG_MODE={config.SEG_MODE}　SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}　"
          f"落点口径 CHART_SEG_MARK_AT={config.CHART_SEG_MARK_AT}（{config.seg_mark_field()}）")
    rows: list[dict] = []
    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            try:
                r = one(sym, iv)
            except Exception as e:                                    # noqa: BLE001
                print(f"  [skip] {sym} {iv}: {type(e).__name__} {e}")
                continue
            if not r:
                print(f"  [skip] {sym} {iv}: 无段点")
                continue
            rows += r
            print(f"  {sym:9} {iv:4} 段点 {len(r):3} | 报点延迟 rep−end_fx_dt "
                  f"{_stat([x['lag_rep'] for x in r])}")

    if not rows:
        return 1
    rep = [x["lag_rep"] for x in rows]
    line = [x["lag_line"] for x in rows]
    mid = [x["mid"] for x in rows]
    n_prov = sum(1 for x in rows if x["prov"])
    print(f"\n合计 {len(rows)} 个段点（锚定段为**活段/虚拟段**的占 {n_prov}/{len(rows)}"
          f" = {100.0 * n_prov / len(rows):.0f}%）")
    print(f"  ① 报点延迟  rep − end_fx_dt ：{_stat(rep)}"
          f"　→ 等于 1 的占 {sum(1 for v in rep if v == 1)}/{len(rep)}")
    print(f"  ② 引导线跨度 rep − end_dt    ：{_stat(line)}")
    print(f"  ③ 极值点→段结束 end_fx − end_dt：{_stat(mid)}")
    print("  读法：② = ① + ③。图上那条横线量的是 ②，它**不是延迟** ——")
    print("        它 = 「段内最高/最低点」到「这段结束」之间又走了多少根，属于结构走位。")

    rows.sort(key=lambda x: -x["lag_line"])
    print(f"\n{'品种':9} {'周期':4} {'类型':10} {'锚定段kind':12} {'延迟①':>5} "
          f"{'线段②':>5} {'走位③':>5}")
    for x in rows[:a.top]:
        print(f"{x['sym']:9} {x['iv']:4} {x['ptype']:10} {x['kind']:12} "
              f"{x['lag_rep']:>5} {x['lag_line']:>5} {x['mid']:>5}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
