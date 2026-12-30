"""**「取消又建立」量化探针**（口径 B，2026-09-27 用户拍板）。

用户原话：「做 b，**买卖点允许反复取消又建立**」。
B 档 = 段背驰的离开段允许是活段（虚拟段），代价是撤销变多；本脚本把"变多"量出来：

  · **曾作废**（`ever_broken`）—— 该点在其锚定段存续期间被价格打穿过（回测审计口径）；
  · **当前作废**（`broken`）—— 回放跑完那一刻是否仍处于作废态（口径 B 下可逆）；
  · **复活**（`revived_count`）—— 同一个点「取消 → 价格回到锚定侧 → 重新建立」的次数。

回放口径与面板/图表**同源**（`panels.data._replay_seg_point_history`），所以这里的数字
就是用户在图上会看到的行为，不是另一套模拟。

用法：
    .venv/Scripts/python.exe scripts/probe_point_revive.py
    .venv/Scripts/python.exe scripts/probe_point_revive.py --symbols BTCUSDT,ETHUSDT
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
from chartapi import service  # noqa: E402
from panels.data import _replay_seg_point_history  # noqa: E402

DEF_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT"]
DEF_INTERVALS = ["15m", "1h", "4h"]


def one(sym: str, iv: str) -> dict | None:
    bars = service.get_bars(sym, iv)
    pts = _replay_seg_point_history(sym, iv, bars)
    if not pts:
        return None
    ever = [p for p in pts if p.get("ever_broken")]
    broken = [p for p in pts if p.get("broken")]
    revived = [p for p in pts if int(p.get("revived_count", 0) or 0) > 0]
    by_type: dict[str, list[dict]] = {}
    for p in pts:
        by_type.setdefault(str(p.get("div_type")), []).append(p)
    return dict(sym=sym, iv=iv, n=len(pts), ever=ever, broken=broken,
                revived=revived,
                rev_total=sum(int(p.get("revived_count", 0) or 0) for p in pts),
                rev_max=max((int(p.get("revived_count", 0) or 0) for p in pts),
                            default=0),
                by_type=by_type, pts=pts)


def _pct(a: int, b: int) -> str:
    return f"{(100.0 * a / b if b else 0.0):.1f}%"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEF_SYMBOLS))
    ap.add_argument("--intervals", default=",".join(DEF_INTERVALS))
    ap.add_argument("--top", type=int, default=15, help="明细表条数（按复活次数降序）")
    a = ap.parse_args()

    print(f"回放口径版本 SEG_REPLAY_CACHE_VER={config.SEG_REPLAY_CACHE_VER}　"
          f"SEG_TENTATIVE_ENABLED={config.SEG_TENTATIVE_ENABLED}　"
          f"SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}　SEG_MODE={config.SEG_MODE}")
    rows: list[dict] = []
    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            try:
                r = one(sym, iv)
            except Exception as e:                                     # noqa: BLE001
                print(f"  [skip] {sym} {iv}: {type(e).__name__} {e}")
                continue
            if r is None:
                print(f"  [skip] {sym} {iv}: 无段点")
                continue
            rows.append(r)
            print(f"  {sym:9} {iv:4} 段点 {r['n']:3} 条 | 曾作废 {len(r['ever']):3}"
                  f"（{_pct(len(r['ever']), r['n'])}）| 当前作废 {len(r['broken']):3}"
                  f" | 复活过 {len(r['revived']):3} 条 / 累计 {r['rev_total']:3} 次"
                  f" / 单条最多 {r['rev_max']}")

    if not rows:
        return 1
    n = sum(r["n"] for r in rows)
    ever = sum(len(r["ever"]) for r in rows)
    rev = sum(len(r["revived"]) for r in rows)
    rev_total = sum(r["rev_total"] for r in rows)
    print(f"\n合计：段点 {n} 条 | 曾作废 {ever}（{_pct(ever, n)}）"
          f" | 「取消又建立」{rev} 条（{_pct(rev, n)}）/ 累计复活 {rev_total} 次"
          f" / 单条最多 {max((r['rev_max'] for r in rows), default=0)} 次")
    if rev:
        print("  ⤷ 逐条复活次数 中位 "
              f"{statistics.median([int(p['revived_count']) for r in rows for p in r['revived']]):.0f}")

    flat = [(r["sym"], r["iv"], p) for r in rows for p in r["pts"]
            if int(p.get("revived_count", 0) or 0) > 0]
    flat.sort(key=lambda t: -int(t[2].get("revived_count", 0)))
    if flat:
        print(f"\n{'品种':9} {'周期':4} {'类型':10} {'锚定段':17} {'复活':>4} "
              f"{'当前作废':>8}  {'首报':17} {'末次恢复':17}")
        for sym, iv, p in flat[:a.top]:
            print(f"{sym:9} {iv:4} {str(p.get('div_type')):10} "
                  f"{str(p.get('anchor'))[5:16]:17} {int(p.get('revived_count', 0)):>4} "
                  f"{str(bool(p.get('broken'))):>8}  "
                  f"{str(p.get('rep_dt'))[5:16]:17} {str(p.get('revived_dt'))[5:16]:17}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
