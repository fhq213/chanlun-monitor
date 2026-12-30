"""**离开段是否允许活段（方案 A/B）逐根取证**。

背景（2026-09-27）：用户拍板做 **B** ——「买卖点允许反复取消又建立」，
即段背驰的**离开段**允许是末端 provisional（活段/虚拟段），不再要求 `confirmed`。

本脚本用真盘数据逐根回放，打印每一根上：
  · 段列表末段的 kind / confirmed / 笔数 / 方向
  · `usable_indices(segs, True)`（当下口径）与 `usable_indices(segs, False)`（严格口径）的差异
  · 段背驰结果（has_divergence / 方向 / 面积比 / 离开段下标与身份）
  · 段卖点 / 段买点结果（一/二/三类 + provisional）

用法：
    .venv/Scripts/python.exe scripts/probe_leave_tentative.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/probe_leave_tentative.py BTCUSDT 15m --at "09-19 15:00"
    .venv/Scripts/python.exe scripts/probe_leave_tentative.py BTCUSDT 15m --tent-on 0
"""
from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
import segment_points  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402


def _seg_brief(s):
    if s is None:
        return "None"
    i0, i1 = getattr(s, "bi_indices", (0, -1))
    return (f"{s.direction} {s.start_dt:%m-%d %H:%M}→{s.end_dt:%m-%d %H:%M} "
            f"px{float(s.low):.1f}/{float(s.high):.1f} {i1 - i0 + 1}笔 "
            f"kind={getattr(s, 'kind', '?')} conf={bool(getattr(s, 'confirmed', False))}")


def one(sym: str, iv: str, at: str, tent: bool) -> int:
    bars = service.get_bars(sym, iv)
    print(f"{sym} {iv}：共 {len(bars)} 根，{bars[0].dt:%Y-%m-%d %H:%M} → "
          f"{bars[-1].dt:%Y-%m-%d %H:%M}　warmup={_SEG_REPLAY_WARMUP}")
    print(f"SEG_TENTATIVE_ENABLED={config.SEG_TENTATIVE_ENABLED} "
          f"(本次强制 allow_tentative={tent})　SEG_MODE={config.SEG_MODE} "
          f"SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}")

    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    prev_sig = None
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception as e:                                          # noqa: BLE001
            print(f"  [update err] {bars[i].dt:%m-%d %H:%M} {type(e).__name__}: {e}")
            continue
        dt = bars[i].dt
        if at and f"{dt:%m-%d %H:%M}" < at:
            continue

        segs = eng.seg_list
        zss = eng.seg_zs_list
        last = segs[-1] if segs else None
        soft = segment_points.usable_indices(segs, tent)
        hard = segment_points.usable_indices(segs, False)

        sdiv = eng.check_segment_divergence()
        buy = eng.check_segment_sell_point()        # 卖点（镜像）
        bl = eng.check_segment_buy_point()

        def _sig(r):
            if r is None or not getattr(r, "has_signal", False):
                return "-"
            return (f"{r.point_type}{'·暂定' if getattr(r, 'provisional', False) else ''}"
                    f"@{float(r.signal_price or 0):.1f}")

        sig = f"{_sig(buy)} | {_sig(bl)}"
        li = getattr(sdiv, "leave_seg_idx", -1)
        lseg = segs[li] if isinstance(li, int) and 0 <= li < len(segs) else None
        mark = "★活段作离开段" if (lseg is not None
                                   and getattr(lseg, "kind", "") == "provisional") else ""
        line = (f"{dt:%m-%d %H:%M} 段{len(segs):3} 中枢{len(zss):2} "
                f"soft={len(soft):3} hard={len(hard):3} "
                f"| 末段 {_seg_brief(last)} "
                f"| 背驰={bool(getattr(sdiv, 'has_divergence', False))} "
                f"dir={getattr(sdiv, 'div_type', None)} "
                f"ratio={getattr(sdiv, 'ratio', None)} "
                f"leave={li}{mark} "
                f"| 点 {sig}")
        _prov = last is not None and getattr(last, "kind", "") == "provisional"
        if at or _prov or prev_sig != sig:
            print(line)
        prev_sig = sig
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", nargs="?", default="BTCUSDT")
    ap.add_argument("interval", nargs="?", default="15m")
    ap.add_argument("--at", default="", help='只从该时刻起打印 "MM-DD HH:MM"')
    ap.add_argument("--tent-on", type=int, default=1,
                    help="1=当下口径（允许活段作离开段）/ 0=严格口径")
    a = ap.parse_args()
    config.SEG_TENTATIVE_ENABLED = bool(a.tent_on)
    return one(a.symbol.upper(), a.interval, a.at, bool(a.tent_on))


if __name__ == "__main__":
    raise SystemExit(main())
