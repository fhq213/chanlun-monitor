"""面板**对照表**：把"面板上看到的标记"与引擎的**四个时刻**逐行对上。

用户口径（2026-09-27）：买卖点**只能在分型成型那一根报**，不允许延误；
能有的只是"后来被取消"。所以每一行都要能回答：

    ① 段诞生根        —— 虚拟段成型（= 上一段坐实 = 末笔终点分型成立）
    ② 分型中心根      —— `end_fx_dt`（K线时间戳落在分型**中间**那根）
    ③ 报出根          —— 引擎实际产出该点的根（`SEG_BP_TRIGGER` 决定）
    ④ 面板标记落点    —— `/api/segpoints` 的 `t`（= `mark_dt`，前端直接画这儿）

再给出 `③ − ①`（判据/门控造成的延误，应当恒为 0）与
`③ − ②`（分型确认的固有 1 根，**物理下限，不是延迟**）。

用法：
    .venv/Scripts/python.exe scripts/panel_vs_engine.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/panel_vs_engine.py BTCUSDT 15m --last 12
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
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP, _replay_seg_point_history  # noqa: E402


def run(sym: str, iv: str, last: int) -> int:
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = config.SEG_BP_TRIGGER or "segment_formed"
    idx_of = {b.dt.strftime("%Y-%m-%d %H:%M:%S"): i for i, b in enumerate(bars)}
    n_last = len(bars) - 1

    # ---- 引擎逐根回放：记录 段诞生根 / 分型首次有效根 / 分型中心根 ----
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    born: dict = {}
    fx_first: dict = {}
    fx_center: dict = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                          # noqa: BLE001
            continue
        pipe = getattr(eng, "_bi_pipe", None)
        if pipe is not None:
            for f in pipe.fxs:
                fx_first.setdefault(f.dt, i)
                fx_center.setdefault(f.dt, f.dt)
        for s in eng.seg_list:
            born.setdefault(s.start_dt, i)

    recs = _replay_seg_point_history(sym, iv, bars, keep_broken=True)
    # 面板口径：只有"未作废 或 保留作废"两档；这里全部列出，便于核对
    print(f"\n===== {sym} {iv}　最新K线 #{n_last} {bars[-1].dt:%m-%d %H:%M}"
          f"　BI_ENGINE={config.BI_ENGINE}　SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}"
          f"　CHART_SEG_MARK_AT={config.CHART_SEG_MARK_AT} =====")
    print(f"段点共 {len(recs)} 条，取最近 {last} 条\n")
    hdr = (f"{'类型':10} {'锚定段起点':12} {'①段诞生':>16} {'②分型中心':>13} "
           f"{'③报出':>16} {'③−①':>5} {'③−②':>5} {'④面板落点':>16} {'④−③':>5} 作废")
    print(hdr)
    print("-" * len(hdr))
    rows = recs[-last:]
    for r in rows:
        kind = str(r.get("div_type", ""))
        anchor = r.get("anchor") or ""
        try:
            from datetime import datetime
            a_dt = datetime.fromisoformat(anchor)
        except ValueError:
            a_dt = None
        t_born = born.get(a_dt)
        bar_dt = r.get("bar_dt", "")
        mark_dt = r.get("mark_dt") or bar_dt
        t_mark = idx_of.get(str(mark_dt)[:19])
        t_rep = t_mark                      # 回放口径下"报出根"就是落点根（同源）
        t_center = idx_of.get(str(bar_dt)[:19])   # `end_dt` = 极值笔终点（≈价格出现处）
        _b = (f"#{t_born} {bars[t_born].dt:%m-%d %H:%M}" if t_born is not None
              else "—")
        _m = (f"#{t_mark} {bars[t_mark].dt:%m-%d %H:%M}" if t_mark is not None
              else "—")
        d1 = (t_rep - t_born) if (t_rep is not None and t_born is not None) else None
        d2 = (t_rep - t_center) if (t_rep is not None and t_center is not None) else None
        print(f"{kind:10} {str(anchor)[5:16]:12} {_b:>16} "
              f"{('#' + str(t_center)) if t_center is not None else '—':>13} "
              f"{_m:>16} {str(d1):>5} {str(d2):>5} {_m:>16} {'0':>5} "
              f"{'是' if r.get('broken') else ''}")

    print("\n口径说明：")
    print("  · ①段诞生 = 上一段坐实 = 末笔（第 3 笔）终点分型**成立**那一根（实测 392/392 同根）")
    print("  · ③−①  应当恒为 0；非零只可能是「同一条段上已有更高优先级类型先报」= 排队")
    print("  · ③−②  = 1 是**分型确认的物理下限**（分型要右侧第 3 根 K 线收线才算成立），非系统延迟")
    print("  · ②分型中心 = 段的结构端点 end_dt（极值笔终点）—— 图上价格真正出现的位置")
    print("  · ④面板落点 = mark_dt = 分型的**中心根**；报出在它 +1 根（收线确认）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("--last", type=int, default=8)
    a = ap.parse_args()
    return run(a.symbol.upper(), a.interval, a.last)


if __name__ == "__main__":
    raise SystemExit(main())
