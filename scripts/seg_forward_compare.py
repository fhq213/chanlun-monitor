#!/usr/bin/env python3
"""段口径对比（二）：信号前向收益 + feature_seq 已确认段消失核验。

1) 前向收益：同一批 BTCUSDT 15m K 线上，分别用 feature_seq / race 跑历史段点，
   统计每个点后 20/40 根的**方向收益**（买点做多、卖点做空）与胜率；
2) confirmed_gone：逐根 replay 记录 feature_seq 的「已确认段后来消失」事件，
   给出段起止/类型/消失时间，以及消失时覆盖该区间的当前段，判断是合并、重构还是缺口。

只读：进程内切 SEG_MODE，不重启服务、不写 .env。
用法：.venv/bin/python scripts/seg_forward_compare.py --symbol BTCUSDT --interval 15m --bars 2000
"""
from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import segpoint_replay  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402

OUT = Path("/root/workspace/acceptance/seg-forward-compare")
POINTS = ("seg_buy1", "seg_sell1", "seg_buy2", "seg_sell2",
          "seg_buy3", "seg_sell3")


def _dir(ptype: str) -> int:
    return 1 if "buy" in ptype else -1


def _forward(bars: list, idx: int | None, direction: int, horizon: int) -> dict | None:
    if idx is None or idx + horizon >= len(bars):
        return None
    base = float(bars[idx].close)
    if base <= 0:
        return None
    end = float(bars[idx + horizon].close)
    ret = (end / base - 1.0) * direction
    highs = [float(b.high) for b in bars[idx + 1:idx + horizon + 1]]
    lows = [float(b.low) for b in bars[idx + 1:idx + horizon + 1]]
    if not highs or not lows:
        return None
    if direction > 0:
        fav = (max(highs) / base - 1.0) * 100
        adv = (min(lows) / base - 1.0) * 100
    else:
        fav = (1.0 - min(lows) / base) * 100
        adv = (1.0 - max(highs) / base) * 100
    return {"ret": round(ret * 100, 3), "fav": round(fav, 3), "adv": round(adv, 3)}


def _stats(vals: list[float]) -> dict:
    if not vals:
        return {"n": 0}
    return {"n": len(vals), "mean": round(statistics.mean(vals), 3),
            "median": round(statistics.median(vals), 3),
            "win": round(sum(1 for v in vals if v > 0) / len(vals), 4),
            "min": round(min(vals), 3), "max": round(max(vals), 3)}


def _signals(bars: list, mode: str, symbol: str, interval: str) -> list[dict]:
    config.SEG_MODE = mode
    pts = segpoint_replay._replay_seg_point_history(
        symbol, interval, bars, keep_broken=True)
    idx_by_dt = {str(b.dt): i for i, b in enumerate(bars)}
    out = []
    for p in pts:
        pt = str(p.get("div_type") or "")
        if pt not in POINTS:
            continue
        dt = str(p.get("bar_dt") or "")
        i = idx_by_dt.get(dt)
        if i is None:
            continue
        direction = _dir(pt)
        row = {"type": pt, "dt": dt, "idx": i, "direction": direction,
               "broken": bool(p.get("ever_broken")), "anchor": str(p.get("anchor") or "")}
        for h in (20, 40):
            f = _forward(bars, i, direction, h)
            if f:
                row[f"r{h}"] = f["ret"]
                row[f"fav{h}"] = f["fav"]
                row[f"adv{h}"] = f["adv"]
        out.append(row)
    return out


def _gone_details(bars: list, mode: str, symbol: str, interval: str,
                  warmup: int = 500, max_examples: int = 8) -> list[dict]:
    """逐根 replay，记录已确认段后来消失的事件（含消失时覆盖区间的当前段）。"""
    config.SEG_MODE = mode
    eng = ChanlunEngine(symbol, interval, list(bars[:warmup]))
    seen: dict[tuple, dict] = {}
    events: list[dict] = []
    for b in bars[warmup:]:
        with contextlib.suppress(Exception):
            if not eng.update(b):
                continue
        segs = list(eng.seg_list)
        cur: dict[tuple, dict] = {}
        for s in segs:
            if not bool(getattr(s, "confirmed", False)):
                continue
            key = (str(getattr(s, "start_dt", "")), str(getattr(s, "direction", "")))
            cur[key] = s
        for key, old in list(seen.items()):
            if key in cur or old.get("gone"):
                continue
            old["gone"] = True
            old_end = old["end_dt"]
            try:
                overl = [s for s in segs
                         if str(getattr(s, "start_dt", "")) <= old_end
                         and str(getattr(s, "end_dt", "")) >= old["start_dt"]]
            except Exception:  # noqa: BLE001
                overl = []
            events.append({
                "start_dt": old["start_dt"], "end_dt": old_end,
                "kind": old["kind"], "direction": old["direction"],
                "confirmed_at": old["confirmed_at"],
                "disappeared_at": str(getattr(b, "dt", "")),
                "covered_by": [
                    {"start_dt": str(getattr(s, "start_dt", "")),
                     "end_dt": str(getattr(s, "end_dt", "")),
                     "kind": str(getattr(s, "kind", "")),
                     "direction": str(getattr(s, "direction", ""))}
                    for s in overl[:4]
                ],
            })
            if len(events) >= max_examples:
                return events
        for key, s in cur.items():
            if key in seen:
                seen[key]["end_dt"] = str(getattr(s, "end_dt", ""))
                seen[key]["kind"] = str(getattr(s, "kind", ""))
            else:
                seen[key] = {
                    "start_dt": str(getattr(s, "start_dt", "")),
                    "end_dt": str(getattr(s, "end_dt", "")),
                    "kind": str(getattr(s, "kind", "")),
                    "direction": str(getattr(s, "direction", "")),
                    "confirmed_at": str(getattr(b, "dt", "")), "gone": False,
                }
    return events


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--bars", type=int, default=2000)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    bars = _load_bars(args.symbol, args.interval, args.bars)
    print(f"[forward] {args.symbol} {args.interval} {len(bars)} bars "
          f"{bars[0].dt}→{bars[-1].dt}")

    result = {"symbol": args.symbol, "interval": args.interval,
              "bars": len(bars), "period": [str(bars[0].dt), str(bars[-1].dt)],
              "modes": {}}
    for mode in ("feature_seq", "race"):
        sig = _signals(bars, mode, args.symbol, args.interval)
        result["modes"][mode] = {"signals": sig,
                                 "counts": dict(Counter(s["type"] for s in sig))}
        print(f"[forward] {mode}: {result['modes'][mode]['counts']}")

    # 消失事件只对 feature_seq 取样例（race 本样本为 0，也记录）
    gone = {m: _gone_details(bars, m, args.symbol, args.interval)
            for m in ("feature_seq", "race")}
    result["confirmed_gone"] = gone

    # 前向汇总
    summary = {}
    for mode, data in result["modes"].items():
        sig = data["signals"]
        groups = {
            "all": sig,
            "first_second": [s for s in sig if s["type"].endswith(("1", "2"))],
            "third": [s for s in sig if s["type"].endswith("3")],
            "buy": [s for s in sig if s["direction"] > 0],
            "sell": [s for s in sig if s["direction"] < 0],
        }
        summary[mode] = {}
        for g, rows in groups.items():
            summary[mode][g] = {
                "r20": _stats([r["r20"] for r in rows if "r20" in r]),
                "r40": _stats([r["r40"] for r in rows if "r40" in r]),
                "fav40": _stats([r["fav40"] for r in rows if "fav40" in r]),
                "adv40": _stats([r["adv40"] for r in rows if "adv40" in r]),
            }
    result["summary"] = summary

    base = Path(args.out) if args.out else OUT
    base.parent.mkdir(parents=True, exist_ok=True)
    base.with_suffix(".json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"# 段信号前向收益对比：{args.symbol} {args.interval}", "",
             f"- 数据：{bars[0].dt} → {bars[-1].dt}，{len(bars)} 根；"
             f"20 根/40 根后方向收益（买点做多、卖点做空）；不含手续费。", "",
             "## 总体", "",
             "| 口径 | 点数 | 20根均值 | 20根胜率 | 40根均值 | 40根胜率 | 40根平均有利/不利 |",
             "|---|---|---|---|---|---|---|"]
    for mode in ("feature_seq", "race"):
        s = summary[mode]["all"]
        r20, r40 = s["r20"], s["r40"]
        fav, adv = s["fav40"], s["adv40"]
        lines.append(
            f"| {mode} | {len(result['modes'][mode]['signals'])} | "
            f"{r20.get('mean')} | {r20.get('win')} | {r40.get('mean')} | "
            f"{r40.get('win')} | {fav.get('mean')}/{adv.get('mean')} |")
    lines += ["", "## 按类型", "",
              "| 口径/组 | 点数 | 20根均值 | 20根胜率 | 40根均值 | 40根胜率 |",
              "|---|---|---|---|---|---|"]
    for mode in ("feature_seq", "race"):
        for g in ("all", "first_second", "third", "buy", "sell"):
            s = summary[mode][g]
            if not s["r20"].get("n"):
                continue
            lines.append(
                f"| {mode}/{g} | {s['r20']['n']} | {s['r20']['mean']} | "
                f"{s['r20']['win']} | {s['r40'].get('mean')} | {s['r40'].get('win')} |")
    lines += ["", "## feature_seq 已确认段消失样例", ""]
    for e in gone["feature_seq"][:6]:
        lines += [f"- **{e['start_dt']} → {e['end_dt']}**（{e['kind']}/{e['direction']}），"
                  f"confirmed {e['confirmed_at']}，消失于 {e['disappeared_at']}",
                  f"  - 消失时覆盖区间: {e['covered_by'] or '无（缺口）'}"]
    if not gone["feature_seq"]:
        lines.append("- 本样本未捕获到")
    lines += ["", "## 备注", "",
              "- 前向收益是**信号之后**的行情，不参与信号生成；买/卖方向已按方向取正。",
              "- 段点数量少（30 个左右），统计只作方向性参考，不能当最终策略结论。",
              "- confirmed_gone 只记录第一次消失；是否为结构重构需结合覆盖段人工核对。", ""]
    base.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({m: summary[m]["all"] for m in summary}, ensure_ascii=False, indent=1))
    print(f"[forward] 写出 {base.with_suffix('.md')} / {base.with_suffix('.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
