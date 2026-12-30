"""对照实测：极值段门控 `SEG_POINT_REQUIRE_EXTREME_SEG` 到底改变了什么。

## 为什么要这个脚本
2026-10-16 用户拍板：买卖点只允许「极值成段」（末笔创本段极值）作锚定段。本脚本用
**同一份 K 线、同一套引擎**跑 on/off 两档，把差异量化，作为「评审后翻开关」的依据：
  1. 点数与逐类型计数（zs 六类 / fill 两类 / 买卖方向分流）；
  2. 逐条差异（时间、类型、锚段 start_dt、锚段极值性）—— 本改造是**纯收窄**，
     校验「on 不应出现 off 之外的新增点」；
  3. 报出根后移（门控把首次产出推迟到锚段变回极值的那根，属预期）。

⚠️ 对拍口径（与计划 §六 P3 一致）：点身份 =（类型, 锚定段 start_dt），**报出根不算身份**
——门控把首次产出推迟到锚段变回极值那根，是预期行为，不是"新增/消失"。

## 用法
    python scripts/compare_extreme_gate.py
    python scripts/compare_extreme_gate.py --combos BTCUSDT:15m:5000 --combos ETHUSDT:1h:5000

⚠️ 完整验收 12 组合 = BTC/ETH/SOXL × 15m/1h/4h/1d（SOXL 走合约端点，需 MARKET_TYPE=futures）。
   默认用现货三剑客（可离线缓存）；拉历史需联网（走 data_feed 缓存与 REST）。
"""
from __future__ import annotations

import argparse
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

from backtest_signals import (  # noqa: E402
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)

import config  # noqa: E402
import segment  # noqa: E402
import segment_points  # noqa: E402  # anchor_extreme_ok（产出时门控判据，模拟 main 生命周期）

DEFAULT_COMBOS = [("BTCUSDT", "15m", 5000), ("BTCUSDT", "1h", 5000),
                  ("ETHUSDT", "15m", 5000)]


def _extreme(segs, si):
    if not isinstance(si, int) or not (0 <= si < len(segs)):
        return None
    return bool(segment.is_extreme_formed(segs[si]))


def replay(sym: str, iv: str, n: int, gate_on: bool) -> dict:
    """回放一档，收集段级买卖点（zs 六类 + fill 两类）的首报记录。

    返回 {身份: 记录 dict}，身份 = (kind, anchor)。同身份只在**首次报出**时记录
    （报出根 = 引擎当根产出的那根）。
    """
    old = config.SEG_POINT_REQUIRE_EXTREME_SEG
    config.SEG_POINT_REQUIRE_EXTREME_SEG = gate_on
    try:
        bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
        init = max(100, len(bars) // 3)
        eng = ChanlunEngine(sym, iv, bars[:init])
        out: dict = {}
        for i in range(init, len(bars)):
            if not eng.update(bars[i]):
                continue
            for res in (eng.check_segment_buy_point(),
                        eng.check_segment_sell_point()):
                if not getattr(res, "has_signal", False):
                    continue
                # 产出时门控（模拟 main._run_seg_point_lifecycle）：ON 档非极值锚段不产出
                if gate_on and not segment_points.anchor_extreme_ok(
                        eng.seg_list, res):
                    continue
                kind = getattr(res, "point_type", None)
                anchor = getattr(res, "seg_start_dt", None)
                key = (str(kind), str(anchor))
                if not kind or key in out:
                    continue
                si = getattr(res, "seg_idx", -1)
                out[key] = {
                    "kind": str(kind), "anchor": str(anchor),
                    "dt": bars[i].dt, "i": i,
                    "extreme": _extreme(eng.seg_list, si),
                    "layer": "fill" if str(kind).startswith("seg_fill") else "zs",
                }
            # 补全层：每侧取全部（FillPointResult.seg_idx 是后段 c 下标）
            for side in ("buy", "sell"):
                try:
                    fills = eng.fill_points(side) or []
                except Exception:  # noqa: BLE001
                    continue
                for fr in fills:
                    if not getattr(fr, "has_signal", False):
                        continue
                    # 产出时门控（补全层 D4 跟随）
                    if gate_on and not segment_points.anchor_extreme_ok(
                            eng.seg_list, fr):
                        continue
                    kind = getattr(fr, "point_type", None)
                    anchor = getattr(fr, "seg_start_dt", None)
                    key = (str(kind), str(anchor))
                    if not kind or key in out:
                        continue
                    si = getattr(fr, "seg_idx", -1)
                    out[key] = {
                        "kind": str(kind), "anchor": str(anchor),
                        "dt": bars[i].dt, "i": i,
                        "extreme": _extreme(eng.seg_list, si),
                        "layer": "fill",
                    }
        return out
    finally:
        config.SEG_POINT_REQUIRE_EXTREME_SEG = old


def _count(pts: dict) -> dict:
    c: dict = {}
    for p in pts.values():
        k = f"{p['layer']}:{p['kind']}"
        c[k] = c.get(k, 0) + 1
    return c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--combos", action="append", default=None,
                    help="sym:interval:n，可多次；缺省用默认三组合")
    args = ap.parse_args()
    combos = args.combos or [f"{s}:{i}:{n}" for s, i, n in DEFAULT_COMBOS]
    combos = [tuple(c.split(":")) for c in combos]
    combos = [(s, i, int(n)) for s, i, n in combos]

    total_off = total_on = 0
    for sym, iv, n in combos:
        off = replay(sym, iv, n, gate_on=False)
        on = replay(sym, iv, n, gate_on=True)
        off_keys, on_keys = set(off), set(on)
        removed = off_keys - on_keys
        added = on_keys - off_keys
        delayed = [k for k in (off_keys & on_keys) if on[k]["i"] > off[k]["i"]]
        print(f"\n===== {sym} {iv} ({n} 根) =====")
        print(f"  点数  OFF {len(off):4d} → ON {len(on):4d}  "
              f"({(len(on) - len(off)) / max(len(off), 1) * 100:+.1f}%)")
        print(f"  类型计数 OFF: {_count(off)}")
        print(f"  类型计数 ON : {_count(on)}")
        print(f"  减少 {len(removed)} 条 / 新增 {len(added)} 条  "
              f"（新增应为 0，纯收窄） / 报出根后移 {len(delayed)} 条")
        if added:
            print("  🔴 出现新增点（不应发生）：")
            for k in sorted(added):
                print(f"    {k} @ {on[k]['dt']}")
        if removed:
            print("  被门控拦下的点（锚段非极值 → 不再产出）：")
            for k in sorted(removed):
                p = off[k]
                print(f"    {p['kind']:16s} anchor={p['anchor']} "
                      f"extreme={p['extreme']} @ {p['dt']}")
        total_off += len(off)
        total_on += len(on)
    print(f"\n===== 合计 ===== OFF {total_off} → ON {total_on} "
          f"({(total_on - total_off) / max(total_off, 1) * 100:+.1f}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
