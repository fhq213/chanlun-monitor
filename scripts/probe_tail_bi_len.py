"""诊断：图中「虚线笔的前一笔」为何只有很少的原始K线。

复现用户截图场景：末段（活段）内，倒数第 2 笔（已确认笔）在原始K线上跨度很小。

用法：
    .venv/Scripts/python.exe scripts/probe_tail_bi_len.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/probe_tail_bi_len.py BTCUSDT 15m --n 8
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
from engine_factory import build_engine  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", nargs="?", default="BTCUSDT")
    ap.add_argument("interval", nargs="?", default="15m")
    ap.add_argument("--n", type=int, default=8, help="看末尾多少笔")
    ap.add_argument("--bars", type=int, default=0, help="覆盖K线根数（0=用配置）")
    args = ap.parse_args()

    print(f"BI_ENGINE={config.BI_ENGINE}  SEG_TAIL_MIN_LEN={config.seg_tail_min_len()}")
    lim = args.bars or int(getattr(config, "CHART_COMPUTE_BARS", 5000))
    eng = build_engine(args.symbol, args.interval, limit=lim)
    print(f"引擎就绪 {args.symbol} {args.interval} | K线 {len(getattr(eng, 'bars', []) or [])}")

    bis = list(getattr(eng, "bi_list", []) or [])
    print(f"\n总笔数 {len(bis)}；末 {args.n} 笔：")
    print(f"{'#':>4} {'dir':>5} {'a.dt':>17} {'b.dt':>17} {'a.p':>10} {'b.p':>10} "
          f"{'length':>6} {'raw':>5} {'prov':>5}")
    for i, bi in enumerate(bis[-args.n:], start=len(bis) - args.n + 1):
        up = str(getattr(getattr(bi, "direction", None), "name", "")).lower() == "up"
        ln = getattr(bi, "length", None)
        raw = getattr(bi, "raw_bars", None)
        nraw = len(raw) if raw is not None else "NA"
        print(f"{i:>4} {'up' if up else 'down':>5} "
              f"{str(getattr(bi, 'sdt', '?'))[:19]:>17} "
              f"{str(getattr(bi, 'edt', '?'))[:19]:>17} "
              f"{float(getattr(bi, 'low', 0)):>10.1f} {float(getattr(bi, 'high', 0)):>10.1f} "
              f"{str(ln):>6} {str(nraw):>5} {str(getattr(bi, 'provisional', '?')):>5}")

    # 直接看 NewBar 下标差 —— 成笔判据（P2 min_gap=4 ⇔ length>=5）
    print("\n成笔判据（自研笔）：NewBar 内 `f.i - fxs[i].i >= 4` ⇔ `length >= 5`")
    last = bis[-1] if bis else None
    if last is not None:
        fa, fb = getattr(last, "fx_a", None), getattr(last, "fx_b", None)
        if fa is not None and fb is not None:
            print(f"末笔（虚线笔）: fx_a.i={getattr(fa, 'i', '?')} "
                  f"fx_b.i={getattr(fb, 'i', '?')} "
                  f"gap={getattr(fb, 'i', 0) - getattr(fa, 'i', 0)}")
    if len(bis) >= 2:
        prev = bis[-2]
        fa, fb = getattr(prev, "fx_a", None), getattr(prev, "fx_b", None)
        if fa is not None and fb is not None:
            print(f"前一笔（已确认）: fx_a.i={getattr(fa, 'i', '?')} "
                  f"fx_b.i={getattr(fb, 'i', '?')} "
                  f"gap={getattr(fb, 'i', 0) - getattr(fa, 'i', 0)}")


if __name__ == "__main__":
    main()
