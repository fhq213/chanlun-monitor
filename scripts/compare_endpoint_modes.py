"""**段端点口径对拍**：`SEG_ENDPOINT_MODE=tail`（新）vs `extreme`（旧）。

验证方案 `docs/03-方案与实施/段端点口径改造方案_2026-09-27.md` §7.1 的硬指标：

  | # | 指标 | 期望 |
  |---|---|---|
  | 1 | 笔数 / **段数** | **完全一致**（只换端点，不换成段规则） |
  | 2 | 段中枢数量 | 允许变（`segment_zs` 有 6 处读端点） |
  | 3 | 段点数 | 允许小幅变 |
  | 4 | 作废率 | 预计上升（价位从"段极值"变"段终点价"，锚定价更低） |
  | 5 | **引导线跨度**（`mark_dt → rep_dt`） | 中位 **10 → 1**（用户验收核心） |

用法：
    .venv/Scripts/python.exe scripts/compare_endpoint_modes.py
    .venv/Scripts/python.exe scripts/compare_endpoint_modes.py --symbols BTCUSDT --intervals 15m
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _replay_seg_point_history  # noqa: E402

DEF_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT"]
DEF_INTERVALS = ["15m", "1h"]


def measure(sym: str, iv: str, mode: str) -> dict:
    """在指定端点口径下量一组指标（每次都重建引擎，避免缓存串档）。"""
    config.SEG_ENDPOINT_MODE = mode
    bars = service.get_bars(sym, iv)
    eng = ChanlunEngine(sym, iv, list(bars))
    n_bi = len(eng.bi_list)
    n_seg = len(eng.seg_list)
    n_zs = len(eng.seg_zs_list)
    pts = _replay_seg_point_history(sym, iv, bars)
    idx = {b.dt: i for i, b in enumerate(bars)}
    gaps: list[int] = []
    for p in pts:
        m, r = p.get("mark_dt"), p.get("rep_dt")
        if not m or not r:
            continue
        try:
            dm, dr = datetime.fromisoformat(m), datetime.fromisoformat(r)
        except ValueError:
            continue
        if dm in idx and dr in idx:
            gaps.append(idx[dr] - idx[dm])
    return dict(n_bi=n_bi, n_seg=n_seg, n_zs=n_zs, n_pt=len(pts),
                n_broken=sum(1 for p in pts if p.get("broken")),
                n_ever=sum(1 for p in pts if p.get("ever_broken")),
                gaps=gaps)


def _med(v: list[int]) -> str:
    return f"{statistics.median(v):.0f}" if v else "—"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default=",".join(DEF_SYMBOLS))
    ap.add_argument("--intervals", default=",".join(DEF_INTERVALS))
    a = ap.parse_args()

    print(f"BI_ENGINE={config.BI_ENGINE}　SEG_MODE={config.SEG_MODE}　"
          f"SEG_TENTATIVE_ENABLED={config.SEG_TENTATIVE_ENABLED}　"
          f"SEG_REPLAY_CACHE_VER={config.SEG_REPLAY_CACHE_VER}")
    print(f"\n{'品种':9} {'周期':4} | {'笔':>4} {'段 t/e':>9} {'段中枢 t/e':>11} "
          f"{'段点 t/e':>9} {'作废 t/e':>9} | {'引导线跨度 中位 t/e':>18} "
          f"{'范围 t':>9} {'范围 e':>9}")
    tot_bad = 0
    for sym in [s.strip().upper() for s in a.symbols.split(",") if s.strip()]:
        for iv in [s.strip() for s in a.intervals.split(",") if s.strip()]:
            try:
                t = measure(sym, iv, "tail")
                e = measure(sym, iv, "extreme")
            except Exception as exc:                                  # noqa: BLE001
                print(f"  [skip] {sym} {iv}: {type(exc).__name__} {exc}")
                continue
            same_seg = "✓" if t["n_seg"] == e["n_seg"] and t["n_bi"] == e["n_bi"] else "✗"
            if same_seg == "✗":
                tot_bad += 1
            def _rg(v):                                               # noqa: E306
                return f"{min(v)}~{max(v)}" if v else "—"
            print(f"{sym:9} {iv:4} | {t['n_bi']:>4} "
                  f"{str(t['n_seg']) + '/' + str(e['n_seg']):>9} {same_seg} "
                  f"{str(t['n_zs']) + '/' + str(e['n_zs']):>11} "
                  f"{str(t['n_pt']) + '/' + str(e['n_pt']):>9} "
                  f"{str(t['n_broken']) + '/' + str(e['n_broken']):>9} | "
                  f"{(_med(t['gaps']) + ' / ' + _med(e['gaps'])):>18} "
                  f"{_rg(t['gaps']):>9} {_rg(e['gaps']):>9}")
    print("\n判读：")
    print("  · 「段 t/e」两列必须**完全相等**（同一 ✗ 都不允许）—— 否则误动了成段规则；")
    print("  · 「引导线跨度 中位」tail 应≈1、extreme 应≈10（用户验收核心）；")
    print("  · 「作废 t/e」tail 预计**上升**（段点价位从段极值改为段终点价）。")
    print(f"\n段数不一致的品种/周期：{tot_bad}（必须为 0）")
    config.SEG_ENDPOINT_MODE = config.SEG_ENDPOINT_MODE_DEFAULT
    return 0 if tot_bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
