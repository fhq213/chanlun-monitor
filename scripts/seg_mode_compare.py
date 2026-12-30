#!/usr/bin/env python3
"""笔/线段口径对比：feature_seq（67 课） vs race（生产自定义）。

对比指标（同一段真实历史 K 线、同一 warmup）：
  · 最终段数 / 平均段长 / broadening 段数
  · 端点抖动：最后一根段 end_dt 的逐根变化次数；已 confirmed 段端点回改/消失次数
  · 下游信号：段一/二/三类点数量（`segpoint_replay`；不推送、不联网）
  · 喇叭口窗口：自动检出「后半段创新高且创新低」的扩张窗口，单独统计以上指标

只读：不修改 .env/config 默认值，不重启服务；进程内临时覆盖 config.SEG_MODE。
用法：
  .venv/bin/python scripts/seg_mode_compare.py --symbol BTCUSDT --interval 15m --bars 2000
  .venv/bin/python scripts/seg_mode_compare.py --symbol BTCUSDT --interval 4h --bars 2000
"""
from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import segpoint_replay  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from intervals import interval_seconds  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402

OUT = Path("/root/workspace/acceptance/seg-mode-compare")


def _bar_key(b) -> str:
    return str(getattr(b, "dt", ""))


def _churn(bars: list, mode: str, symbol: str, interval: str,
           warmup: int = 500) -> dict:
    """逐根 replay，统计线段端点抖动（无未来函数：只记录当根已算出的结构）。"""
    config.SEG_MODE = mode
    eng = ChanlunEngine(symbol, interval, list(bars[:warmup]))
    last_end = None
    last_changes = 0
    confirmed: dict[str, str] = {}
    rev = 0
    removed = 0
    events: list[tuple[str, str]] = []
    for b in bars[warmup:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
        segs = list(eng.seg_list)
        if segs:
            le = str(getattr(segs[-1], "end_dt", ""))
            if last_end is not None and le != last_end:
                last_changes += 1
                events.append((_bar_key(b), "last_end"))
            last_end = le
        current = {}
        for s in segs:
            if bool(getattr(s, "confirmed", False)):
                current[str(getattr(s, "start_dt", ""))] = str(getattr(s, "end_dt", ""))
        for k, v in current.items():
            if k in confirmed and confirmed[k] != v:
                rev += 1
                events.append((_bar_key(b), "confirmed_rev"))
        for k in list(confirmed):
            if k not in current:
                removed += 1
                events.append((_bar_key(b), "confirmed_gone"))
        confirmed = current
    return {"last_end_changes": last_changes, "confirmed_rev": rev,
            "confirmed_gone": removed, "events": events}


def _signal_counts(bars: list, mode: str, symbol: str, interval: str,
                   window_start=None) -> dict:
    config.SEG_MODE = mode
    pts = segpoint_replay._replay_seg_point_history(
        symbol, interval, bars, keep_broken=True)
    if window_start is not None:
        pts = [p for p in pts if str(p.get("bar_dt") or "") >= str(window_start)]
    c = Counter(p.get("div_type") for p in pts)
    return {
        "points": len(pts),
        "buy1": c.get("seg_buy1", 0), "sell1": c.get("seg_sell1", 0),
        "buy2": c.get("seg_buy2", 0), "sell2": c.get("seg_sell2", 0),
        "buy3": c.get("seg_buy3", 0), "sell3": c.get("seg_sell3", 0),
        "fill": c.get("seg_fill_buy", 0) + c.get("seg_fill_sell", 0),
    }


def _seg_stats(bars: list, mode: str, symbol: str, interval: str,
               start=None, end=None) -> dict:
    config.SEG_MODE = mode
    eng = ChanlunEngine(symbol, interval, list(bars))
    segs = list(eng.seg_list)
    if start is not None or end is not None:
        segs = [s for s in segs
                if (start is None or str(getattr(s, "start_dt", "")) >= str(start))
                and (end is None or str(getattr(s, "end_dt", "")) <= str(end))]
    lens = []
    iv = interval_seconds(interval, default=60)
    for s in segs:
        with contextlib.suppress(Exception):
            lens.append((s.end_dt - s.start_dt).total_seconds() / iv)
    kinds = Counter(getattr(s, "kind", "") for s in segs)
    return {"segments": len(segs), "avg_bars": round(statistics.mean(lens), 1) if lens else 0,
            "broadening": kinds.get("broadening", 0),
            "provisional": kinds.get("provisional", 0),
            "break": kinds.get("break", 0)}


def _detect_broadening(bars: list, window: int, top: int = 2) -> list[tuple[int, int]]:
    """后半段 high 更高且 low 更低 → 扩张窗口；返回 (start,end) 下标，互不重叠。"""
    scored = []
    half = max(20, window // 2)
    for end in range(window, len(bars) + 1):
        a = bars[end - window:end - half]
        b = bars[end - half:end]
        if not a or not b:
            continue
        h1, l1 = max(x.high for x in a), min(x.low for x in a)
        h2, l2 = max(x.high for x in b), min(x.low for x in b)
        if h2 > h1 and l2 < l1 and h1 > l1:
            score = ((h2 - h1) + (l1 - l2)) / (h1 - l1)
            scored.append((score, end - window, end))
    scored.sort(reverse=True)
    picked = []
    for _, s, e in scored:
        if all(e <= ps or s >= pe for ps, pe in picked):
            picked.append((s, e))
        if len(picked) >= top:
            break
    return picked


def _fmt(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "events"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--bars", type=int, default=2000)
    ap.add_argument("--window", type=int, default=0)
    ap.add_argument("--top", type=int, default=2)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    bars = _load_bars(args.symbol, args.interval, args.bars)
    print(f"[seg-compare] {args.symbol} {args.interval} bars={len(bars)} {bars[0].dt}→{bars[-1].dt}")
    window = args.window or (240 if args.interval == "15m" else 120)
    broad = _detect_broadening(bars, window, args.top)
    print("[seg-compare] 喇叭口窗口:", [(str(bars[s].dt), str(bars[e - 1].dt)) for s, e in broad])

    result = {"symbol": args.symbol, "interval": args.interval,
              "bars": len(bars), "period": [str(bars[0].dt), str(bars[-1].dt)],
              "modes": {}}
    for mode in ("feature_seq", "race"):
        t0 = time.time()
        churn = _churn(bars, mode, args.symbol, args.interval)
        overall = _seg_stats(bars, mode, args.symbol, args.interval)
        sig = _signal_counts(bars, mode, args.symbol, args.interval)
        windows = []
        for s, e in broad:
            slice_bars = bars[:e + 1]
            st = _seg_stats(slice_bars, mode, args.symbol, args.interval,
                            start=str(bars[s].dt))
            sg = _signal_counts(slice_bars, mode, args.symbol, args.interval,
                                window_start=str(bars[s].dt))
            # 窗口内 churn：按事件时间落在窗口
            ev = [x for x in churn["events"]
                  if str(bars[s].dt) <= x[0] <= str(bars[e - 1].dt)]
            windows.append({"start": str(bars[s].dt), "end": str(bars[e - 1].dt),
                            "segments": st, "signals": sg,
                            "last_end_changes": sum(1 for x in ev if x[1] == "last_end"),
                            "confirmed_rev": sum(1 for x in ev if x[1] == "confirmed_rev")})
        result["modes"][mode] = {
            "overall": {"segments": overall, "signals": sig,
                         "churn": _fmt(churn)},
            "broadening_windows": windows,
            "cost_s": round(time.time() - t0, 1),
        }
        print(f"[seg-compare] {mode}: {overall} signals={sig} "
              f"churn={_fmt(churn)} cost={result['modes'][mode]['cost_s']}s")

    base = Path(args.out) if args.out else OUT
    base.parent.mkdir(parents=True, exist_ok=True)
    (base.with_suffix(".json")).write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    # Markdown 对比表（整体 + 喇叭口窗口）
    lines = [f"# 线段口径对比：{args.symbol} {args.interval}", "",
             f"- 数据：{bars[0].dt} → {bars[-1].dt}，{len(bars)} 根；"
             f"喇叭口窗口 {len(broad)} 个（{window} 根滑动、后半段创新高+新低）", "",
             "## 整体", "",
             "| 指标 | feature_seq（67课） | race（生产） |", "|---|---|---|"]
    fs = result["modes"]["feature_seq"]["overall"]
    rc = result["modes"]["race"]["overall"]
    def row(name, a, b):
        lines.append(f"| {name} | {a} | {b} |")
    row("最终段数", fs["segments"]["segments"], rc["segments"]["segments"])
    row("平均段长(根)", fs["segments"]["avg_bars"], rc["segments"]["avg_bars"])
    row("broadening 段", fs["segments"]["broadening"], rc["segments"]["broadening"])
    row("端点抖动(last_end)", fs["churn"]["last_end_changes"], rc["churn"]["last_end_changes"])
    row("已确认段回改", fs["churn"]["confirmed_rev"], rc["churn"]["confirmed_rev"])
    row("已确认段消失", fs["churn"]["confirmed_gone"], rc["churn"]["confirmed_gone"])
    for label, key in (("一买/一卖", "buy1"), ("二买/二卖", "buy2"),
                       ("三买/三卖", "buy3"), ("补全点", "fill")):
        if key == "buy1":
            a = fs["signals"]["buy1"] + fs["signals"]["sell1"]
            b = rc["signals"]["buy1"] + rc["signals"]["sell1"]
        elif key == "buy2":
            a = fs["signals"]["buy2"] + fs["signals"]["sell2"]
            b = rc["signals"]["buy2"] + rc["signals"]["sell2"]
        elif key == "buy3":
            a = fs["signals"]["buy3"] + fs["signals"]["sell3"]
            b = rc["signals"]["buy3"] + rc["signals"]["sell3"]
        else:
            a, b = fs["signals"]["fill"], rc["signals"]["fill"]
        row(label, a, b)
    lines += ["", "## 喇叭口窗口", ""]
    for i, wf in enumerate(result["modes"]["feature_seq"]["broadening_windows"]):
        wr = result["modes"]["race"]["broadening_windows"][i]
        lines += [f"### 窗口 {i + 1}：{wf['start']} → {wf['end']}", "",
                  "| 指标 | feature_seq | race |", "|---|---|---|",
                  f"| 段数 | {wf['segments']['segments']} | {wr['segments']['segments']} |",
                  f"| broadening | {wf['segments']['broadening']} | {wr['segments']['broadening']} |",
                  f"| last_end 抖动 | {wf['last_end_changes']} | {wr['last_end_changes']} |",
                  f"| 已确认回改 | {wf['confirmed_rev']} | {wr['confirmed_rev']} |",
                  f"| 一/二/三类点 | {wf['signals']['buy1']+wf['signals']['sell1']}/"
                  f"{wf['signals']['buy2']+wf['signals']['sell2']}/"
                  f"{wf['signals']['buy3']+wf['signals']['sell3']} | "
                  f"{wr['signals']['buy1']+wr['signals']['sell1']}/"
                  f"{wr['signals']['buy2']+wr['signals']['sell2']}/"
                  f"{wr['signals']['buy3']+wr['signals']['sell3']} |", ""]
    lines += ["## 备注", "",
              "- `feature_seq` = 67 课特征序列；`race` = m1/m3 自定义（生产）。",
              "- 端点抖动只统计**逐根已算出的结构**，不使用未来数据；数值低不代表更好，"
              "要结合下游信号质量看。", ""]
    (base.with_suffix(".md")).write_text("\n".join(lines), encoding="utf-8")
    print(f"[seg-compare] 写出 {base.with_suffix('.md')} / {base.with_suffix('.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
