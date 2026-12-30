#!/usr/bin/env python3
"""QJT Phase 3 回测验收：用真实历史 K 线检验「确认比例 + 滞后」。

方法（**无未来函数**）
----------------------
1. 父级周期逐根回放（`segpoint_replay._replay_seg_point_history`）得到历史段一/二/三类点；
2. 每个父级候选，以「信号当根收盘」为 d=0，随后每根父 K 线重新评估一次 QJT
   （子级数据只取 `dt <= 当前父K线` 的部分）；直到 confirmed / failed / 超过 max_wait；
3. 统计每类的候选数、确认数/比例、首根确认、滞后（父级根数/分钟，p50/p90/max）；
4. 三买/三卖按形态学直接 confirmed（lag=0），单独标注，不冒充区间套。

数据：优先复用 `/root/workspace/acceptance/data/*.json`；缺失时联网拉取并缓存。
用法：
  .venv/bin/python scripts/qjt_backtest.py --symbol BTCUSDT --interval 15m --bars 1500
  .venv/bin/python scripts/qjt_backtest.py --symbol BTCUSDT --interval 4h --bars 800
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from czsc import RawBar  # noqa: E402

import config  # noqa: E402
import engine_factory  # noqa: E402
import qjt  # noqa: E402
import segpoint_replay  # noqa: E402
import sublevel_slice  # noqa: E402
from data_feed import INTERVAL_TO_FREQ  # noqa: E402
from intervals import interval_seconds  # noqa: E402

DATA_DIR = Path("/root/workspace/acceptance/data")
OUT_DEFAULT = Path("/root/workspace/acceptance/qjt-backtest.md")
POINT_TYPES = ("seg_buy1", "seg_sell1", "seg_buy2", "seg_sell2",
               "seg_buy3", "seg_sell3")


def _bar_rows(bars: list) -> list[dict]:
    return [{"dt": str(b.dt), "o": b.open, "h": b.high, "l": b.low,
             "c": b.close, "v": b.vol} for b in bars]


# 磁盘缓存的新鲜度上限（小时）：2026-12-13 发现旧实现**永不失效**，
# 导致 A/B 一直在用几周前的陈旧数据（实测末根比实时晚近一个月）。
_CACHE_MAX_AGE_HOURS = float(os.getenv("QJT_CACHE_MAX_AGE_HOURS", "6") or 6)


def _cache_is_fresh(path: Path, interval: str) -> bool:
    """缓存是否新鲜：文件 mtime 与最后一根 K 线的时间都要在阈值内。

    双重判据（任一超期即判陈旧）：
      · mtime 超过 `QJT_CACHE_MAX_AGE_HOURS`（默认 6h）；
      · 最后一根 K 线距现在超过 max(2 个周期, 2 小时)。
    """
    try:
        age_h = (time.time() - path.stat().st_mtime) / 3600.0
    except OSError:
        return False
    if age_h > _CACHE_MAX_AGE_HOURS:
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("bars") or []
        if not rows:
            return False
        last = datetime.fromisoformat(rows[-1]["dt"])
    except Exception:  # noqa: BLE001
        return False
    iv_s = interval_seconds(interval) or 3600
    max_lag = max(2 * iv_s, 2 * 3600)
    return (datetime.utcnow() - last).total_seconds() <= max_lag


def _load_bars(symbol: str, interval: str, n: int) -> list:
    """缓存优先；缓存陈旧或缺失时联网拉取并写缓存。返回 RawBar 列表（升序）。

    ⚠️ 2026-12-13：原实现只要缓存文件存在就直接返回，**永不失效** ——
    导致段划分 A/B 全部跑在陈旧数据上（实测末根比实时晚近一个月），
    结论不可信。现改为「新鲜才用缓存」，并支持 `QJT_CACHE_MAX_AGE_HOURS` 调整。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / f"{symbol}_{interval}_{n}.json"
    if path.exists() and _cache_is_fresh(path, interval):
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("bars") or []
        freq = INTERVAL_TO_FREQ[interval]
        bars = [RawBar(symbol=symbol, dt=datetime.fromisoformat(r["dt"]),
                       freq=freq, open=float(r["o"]), close=float(r["c"]),
                       high=float(r["h"]), low=float(r["l"]),
                       vol=float(r["v"]), amount=float(r["v"]) * float(r["c"]))
                for r in rows]
        if bars:
            return bars[-n:] if len(bars) > n else bars
    print(f"[qjt-backtest] 联网拉取 {symbol} {interval} {n} 根 ...")
    bars = engine_factory.fetch_bars(symbol, interval, n)
    path.write_text(json.dumps({"symbol": symbol, "interval": interval,
                                "bars": _bar_rows(bars)}, ensure_ascii=False))
    return bars


def _dt(v):
    if isinstance(v, datetime):
        return v
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def _px(x) -> float | None:
    try:
        return round(float(x), 6)
    except (TypeError, ValueError):
        return None


def _stats(rows: list[dict]) -> dict:
    """rows: 每候选 {type, state, lag_bars, lag_min, d0_confirmed}"""
    if not rows:
        return {"candidates": 0}
    total = len(rows)
    confirmed = [r for r in rows if r["state"] == "confirmed"]
    pending = [r for r in rows if r["state"] == "pending"]
    failed = [r for r in rows if r["state"] == "failed"]
    lags = [int(r["lag_bars"]) for r in confirmed]
    mins = [float(r["lag_min"]) for r in confirmed]
    def _pct(a, b):
        return round(a / b, 4) if b else 0.0
    return {
        "candidates": total,
        "confirmed": len(confirmed),
        "confirm_ratio": _pct(len(confirmed), total),
        "pending_timeout": len(pending),
        "failed": len(failed),
        "d0_confirmed": sum(1 for r in confirmed if int(r["lag_bars"]) == 0),
        "d0_ratio": _pct(sum(1 for r in confirmed if int(r["lag_bars"]) == 0), total),
        "lag_bars": {
            "p50": statistics.median(lags) if lags else None,
            "p90": (statistics.quantiles(lags, n=10)[8] if len(lags) >= 10
                    else (max(lags) if lags else None)),
            "max": max(lags) if lags else None,
        },
        "lag_minutes": {
            "p50": round(statistics.median(mins), 1) if mins else None,
            "p90": (round(statistics.quantiles(mins, n=10)[8], 1) if len(mins) >= 10
                    else (round(max(mins), 1) if mins else None)),
            "max": round(max(mins), 1) if mins else None,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--bars", type=int, default=1500)
    ap.add_argument("--child-bars", type=int, default=6000)
    ap.add_argument("--child-limit", type=int, default=2,
                    help="只预取前 N 个子级候选周期（默认 2）")
    ap.add_argument("--matcher", choices=("historical", "qjt"), default="historical",
                    help="historical=子级历史一类点窗口匹配（验收口径）；qjt=逐根调用 qjt.evaluate")
    ap.add_argument("--max-wait", type=int, default=0,
                    help="最大等待父 K 线根数；0=QJT_MAX_WAIT_BARS")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    max_wait = args.max_wait or int(getattr(config, "QJT_MAX_WAIT_BARS", 6) or 6)
    iv_sec = interval_seconds(args.interval, default=60)

    parent = _load_bars(args.symbol, args.interval, args.bars)
    print(f"[qjt-backtest] {args.symbol} {args.interval} parent={len(parent)} 根")
    points = segpoint_replay._replay_seg_point_history(
        args.symbol, args.interval, parent, keep_broken=True)
    print(f"[qjt-backtest] 历史段点 {len(points)} 个（全部）")

    # 子级候选周期：与 live 的 candidate_intervals 同源；只预取前 child_limit 个
    child_ivs = sublevel_slice.candidate_intervals(args.interval)[:max(1, args.child_limit)]
    child_bars: dict[str, list] = {}
    for iv in child_ivs:
        try:
            child_bars[iv] = _load_bars(args.symbol, iv, args.child_bars)
            print(f"[qjt-backtest] child {iv}: {len(child_bars[iv])} 根")
        except Exception as exc:  # noqa: BLE001
            print(f"[qjt-backtest] child {iv} 不可用: {type(exc).__name__}: {exc}")
    if not child_bars:
        raise SystemExit("没有可用子级数据")

    # 历史点匹配模式：子级全量回放一次，取一类点；按父级窗口匹配（无未来函数）
    child_first: dict[str, list] = {}
    if args.matcher == "historical":
        for iv, bars in child_bars.items():
            try:
                print(f"[qjt-backtest] 子级全量回放 {iv} ...")
                pts = segpoint_replay._replay_seg_point_history(
                    args.symbol, iv, bars, keep_broken=True)
                child_first[iv] = [p for p in pts
                                   if p.get("div_type") in ("seg_buy1", "seg_sell1")]
                print(f"[qjt-backtest] child {iv} 一类点 {len(child_first[iv])} 个")
            except Exception as exc:  # noqa: BLE001
                print(f"[qjt-backtest] child {iv} 回放失败: {type(exc).__name__}: {exc}")
                child_first[iv] = []

    # 父级 bar_dt -> index
    p_dt_index = {str(b.dt): i for i, b in enumerate(parent)}
    rows: list[dict] = []
    by_type: dict[str, list[dict]] = defaultdict(list)
    skipped = 0
    t0 = time.time()
    for p in points:
        ptype = p.get("div_type")
        if ptype not in POINT_TYPES:
            continue
        sig_dt = _dt(p.get("bar_dt") or p.get("mark_dt"))
        anchor = _dt(p.get("anchor"))
        if sig_dt is None or anchor is None:
            skipped += 1
            continue
        idx = p_dt_index.get(str(sig_dt))
        if idx is None:
            # 兼容字符串格式差异：找最近的父 bar
            idx = min(range(len(parent)), key=lambda i: abs((parent[i].dt - sig_dt).total_seconds()))
        direction = 1 if "buy" in str(ptype) else -1
        row = {"type": ptype, "anchor": str(anchor), "signal_dt": str(sig_dt),
               "state": "pending", "lag_bars": None, "lag_min": None,
               "child_iv": None, "reason": ""}
        # 三买/三卖：形态学直接确认（lag=0）
        if ptype in ("seg_buy3", "seg_sell3"):
            row.update(state="confirmed", lag_bars=0, lag_min=0.0,
                       reason="三买/三卖形态学")
            rows.append(row)
            by_type[ptype].append(row)
            continue
        if args.matcher == "historical":
            # 子级历史一类点窗口匹配：只认「同向一类点」，落在 [anchor, T+max_wait*父周期]。
            best = None
            want = "buy" if direction > 0 else "sell"
            lo = anchor
            hi = sig_dt + timedelta(seconds=iv_sec * max_wait)
            for civ, pts in child_first.items():
                for cp in pts:
                    cdt = _dt(cp.get("bar_dt"))
                    ctype = str(cp.get("div_type") or "")
                    if cdt is None or want not in ctype:
                        continue
                    if not (lo <= cdt <= hi):
                        continue
                    lag = max(0, int((cdt - sig_dt).total_seconds() // iv_sec))
                    cand = (lag, civ, cdt, ctype)
                    if best is None or cand[0] < best[0]:
                        best = cand
            if best is not None:
                lag, civ, cdt, ctype = best
                row.update(state="confirmed", lag_bars=lag,
                           lag_min=round(lag * iv_sec / 60.0, 1),
                           child_iv=civ,
                           reason=f"子级历史一类点 {ctype} @ {cdt}")
            else:
                row.update(state="pending", reason="窗口内无子级同向一类点（含等待期）")
            rows.append(row)
            by_type[ptype].append(row)
            continue
        # 一二类：从信号根起，逐根父 K 线重新评估（只用 <= p_end 的子级数据）
        for d in range(max_wait + 1):
            j = idx + d
            if j >= len(parent):
                break
            p_end = parent[j].dt + timedelta(seconds=iv_sec)
            avail = {}
            for iv, bars in child_bars.items():
                # bisect 左侧：严格 <= p_end（p_end 是父K线收盘时间；RawBar.dt 是开盘时间）
                lo, hi = 0, len(bars)
                while lo < hi:
                    mid = (lo + hi) // 2
                    if bars[mid].dt <= p_end:
                        lo = mid + 1
                    else:
                        hi = mid
                avail[iv] = bars[:lo]
            if not any(avail.values()):
                continue
            def _bars_of(iv, _avail=avail):
                return _avail.get(iv) or None
            res = qjt.evaluate(args.symbol, args.interval, ptype, anchor,
                               p_end, direction, _bars_of)
            if res.state == "confirmed":
                row.update(state="confirmed", lag_bars=d,
                           lag_min=round(d * iv_sec / 60.0, 1),
                           child_iv=res.child_iv, reason=res.reason)
                break
            if res.state == "failed":
                row.update(state="failed", child_iv=res.child_iv, reason=res.reason)
                break
            row.update(state="pending", child_iv=res.child_iv, reason=res.reason)
        rows.append(row)
        by_type[ptype].append(row)

    out = {
        "symbol": args.symbol, "interval": args.interval,
        "parent_bars": len(parent), "points_total": len(points),
        "points_used": len(rows), "skipped": skipped,
        "max_wait_bars": max_wait, "child_ivs": list(child_bars),
        "overall": _stats(rows),
        "by_type": {k: _stats(v) for k, v in by_type.items()},
        "elapsed_s": round(time.time() - t0, 1),
        "rows": rows,
    }
    base = Path(args.out) if args.out else OUT_DEFAULT.with_suffix("")
    out_path = base.with_suffix(".json")
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1))

    # markdown 摘要
    lines = [f"# QJT 回测验收：{args.symbol} {args.interval}", "",
             f"- 父级 K 线：{len(parent)} 根；历史段点：{len(points)} 个；"
             f"参与统计：{len(rows)} 个；max_wait={max_wait} 根",
             f"- 子级数据：{', '.join(f'{iv}={len(b)}' for iv, b in child_bars.items())}",
             f"- 匹配口径：{args.matcher}（historical=子级历史一类点窗口匹配；qjt=逐根 evaluate）",
             f"- 耗时：{out['elapsed_s']}s；无未来函数：子级数据只用 `dt <= 当前父K线`。", ""]
    def _fmt(st):
        if not st.get("candidates"):
            return "—"
        lag = st.get("lag_bars") or {}
        return (f"{st['candidates']} / 确认 {st['confirmed']} ({st['confirm_ratio']*100:.1f}%)"
                f" / 首根 {st['d0_confirmed']} ({st['d0_ratio']*100:.1f}%)"
                f" / 滞后 p50={lag.get('p50')} p90={lag.get('p90')} max={lag.get('max')} 根")
    lines += ["## 总体", "", _fmt(out["overall"]), "", "## 分类", "",
              "| 类型 | 候选/确认比例/首根/滞后 |", "|---|---|"]
    for k in POINT_TYPES:
        if k in out["by_type"]:
            lines.append(f"| {k} | {_fmt(out['by_type'][k])} |")
    lines += ["", "## 说明", "",
              "- 一/二类：子级（或次次级别）出现同向**一类点**才 confirmed；窗口内无点记 pending。",
              "- 三买/三卖：形态学结论，lag=0，不计入区间套滞后。", ""]
    md_path = base.with_suffix(".md")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({k: out[k] for k in ("symbol", "interval", "overall",
                                          "by_type", "elapsed_s")},
                     ensure_ascii=False, indent=1))
    print(f"[qjt-backtest] 写出 {out_path} / {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
