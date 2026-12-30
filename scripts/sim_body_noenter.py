"""只读模拟：方案 B（进入段终点不参与本体重叠）对 ZD/ZG/GG/DD 的影响。

不修改任何生产代码，仅按候选口径重算并与现值对比。
"""
from __future__ import annotations

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from engine_factory import build_engine  # noqa: E402


def _is_up(s) -> bool:
    return str(getattr(s, "direction", "")).lower().endswith("up")


def _body_rng(s) -> tuple[float, float]:
    """本体首段「参与重叠」的区间：起点侧不收（起点价 = 进入段终点）。"""
    lo, hi = float(s.low), float(s.high)
    return (lo, hi) if _is_up(s) else (lo, hi)


def main() -> None:
    for sym, itv in [("BTCUSDT", "15m"), ("BTCUSDT", "1h"), ("ETHUSDT", "15m")]:
        try:
            eng = build_engine(sym, itv, limit=5000)
        except Exception as exc:  # noqa: BLE001
            print(f"{sym} {itv} 失败: {exc}")
            continue
        segs = list(eng.seg_list)
        print(f"\n{'='*78}\n{sym} {itv}\n{'='*78}")
        for zi, z in enumerate(eng.seg_zs_list, 1):
            m = list(z.seg_indices)
            f = segs[m[0]]
            up = _is_up(f)
            start_px = float(f.start_px)
            # ---- 重算前三段（本体）----
            b3 = m[:3]
            # 原口径
            max(float(segs[i].low) for i in b3)
            min(float(segs[i].high) for i in b3)
            # 新口径：首段不收起点侧
            lows = [float(segs[i].low) for i in b3]
            highs = [float(segs[i].high) for i in b3]
            if up:
                lows = lows[1:]           # 首段低点(起点)不参与 max
            else:
                highs = highs[1:]         # 首段高点(起点)不参与 min
            lo_new = max(lows, default=float("nan"))
            hi_new = min(highs, default=float("nan"))
            # ---- 重算 dd/gg（本体 + 延伸，排除离开段）----
            wave = [i for i in m if i != z.leave_idx]
            wlows = [float(segs[i].low) for i in wave]
            whighs = [float(segs[i].high) for i in wave]
            if up:
                wlows = wlows[1:]
            else:
                whighs = whighs[1:]
            dd_new = min(wlows)
            gg_new = max(whighs)
            flag_zd = "  ⟵ zd 变" if abs(lo_new - z.zd) > 1e-6 else ""
            flag_zg = "  ⟵ zg 变" if abs(hi_new - z.zg) > 1e-6 else ""
            flag_dd = "  ⟵ dd 变" if abs(dd_new - z.dd) > 1e-6 else ""
            flag_gg = "  ⟵ gg 变" if abs(gg_new - z.gg) > 1e-6 else ""
            print(f"\nZS{zi} 本体前三段={b3} 首段{m[0]}({'up' if up else 'down'}) "
                  f"起点={start_px}")
            print(f"   zd: {z.zd:>11.2f} → {lo_new:>11.2f}{flag_zd}")
            print(f"   zg: {z.zg:>11.2f} → {hi_new:>11.2f}{flag_zg}")
            print(f"   dd: {z.dd:>11.2f} → {dd_new:>11.2f}{flag_dd}")
            print(f"   gg: {z.gg:>11.2f} → {gg_new:>11.2f}{flag_gg}")


if __name__ == "__main__":
    main()
