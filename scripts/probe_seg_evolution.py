"""P1-2 核心不变量验证：confirmed 段一旦坐实，其 (start,end,成员) 是否会变/消失。

P1-2「永久漏报」要成立，必须存在：一个已确认段（confirmed，L1 已记账）在后续
演化中被重画（start 不变、end/成员变）或消失，随后同 start 的新确认信号被旧记账
挡下。本探针逐根 update engine、每 `--step` 根采样一次 confirmed 段指纹，检测：
  · confirmed 段**消失**（start 从 confirmed 集合里不见）；
  · confirmed 段**重画**（start 相同但 end/笔数变化）。
两者全 0 ⇒ P1-2 漏报链条在该数据上不成立。

采样而非逐根：seg_list 每次访问全量 re-derive（O(bi)），逐根为 O(n²)；confirmed
段的实质变化会持续多根，step=5 可稳定捕获，速度提升约一个量级。
"""
from __future__ import annotations

import argparse
import os
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

from backtest_signals import CACHE_DIR, convert_to_raw_bars, load_history  # noqa: E402

from chanlun_engine import ChanlunEngine  # noqa: E402


def _cached_n(symbol, interval, want):
    prefix, suffix = f"{symbol}_{interval}_", ".json.gz"
    le, ge = 0, 0
    for fn in os.listdir(CACHE_DIR):
        if fn.startswith(prefix) and fn.endswith(suffix):
            try:
                n = int(fn[len(prefix):-len(suffix)])
            except ValueError:
                continue
            if n <= want:
                le = max(le, n)
            elif ge == 0 or n < ge:
                ge = n
    return le or ge


def _confirmed(eng):
    """{start_dt: (end_dt, 笔数, kind)}，仅 confirmed 段。"""
    out = {}
    for s in eng.seg_list:
        if bool(getattr(s, "confirmed", False)):
            out[str(s.start_dt)] = (str(s.end_dt), len(s.bi_indices), s.kind)
    return out


def analyze(symbol, interval, bars, warmup, step):
    eng = ChanlunEngine(symbol, interval, bars[:warmup])
    vanished = []        # (start, 最后所见end, 消失根)
    redrawn = []         # (start, 旧指纹, 新指纹, 根)
    prev = _confirmed(eng)
    t0 = time.time()
    n = len(bars)
    for i in range(warmup, n):
        eng.update(bars[i])
        if (i - warmup) % step != 0 and i != n - 1:
            continue
        cur = _confirmed(eng)
        for sdt, fp in prev.items():
            if sdt not in cur:
                vanished.append((sdt, fp[0], str(bars[i].dt)))
            elif cur[sdt] != fp:
                redrawn.append((sdt, fp, cur[sdt], str(bars[i].dt)))
        prev = cur
    dt = time.time() - t0
    return {"vanished": vanished, "redrawn": redrawn,
            "sec": dt, "run": n - warmup}


def main_fn() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--bars", type=int, default=35040)
    ap.add_argument("--warmup", type=int, default=300)
    ap.add_argument("--step", type=int, default=5)
    ap.add_argument("--show", type=int, default=10)
    args = ap.parse_args()

    print(f"# confirmed 段稳定性 · 周期 {args.interval}（每 {args.step} 根采样）\n")
    print("| 标的 | 回放根 | 耗时 | confirmed段消失 | confirmed段重画 |")
    print("|---|---|---|---|---|")
    details = []
    for sym in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
        n = _cached_n(sym, args.interval, 10 ** 9)
        if not n:
            print(f"| {sym} | — | — | 缺缓存 | — |")
            continue
        bars = convert_to_raw_bars(load_history(sym, args.interval, n),
                                  sym, args.interval)
        bars = bars[:args.warmup + args.bars]
        r = analyze(sym, args.interval, bars, args.warmup, args.step)
        print(f"| {sym} | {r['run']} | {r['sec']:.0f}s | **{len(r['vanished'])}** "
              f"| **{len(r['redrawn'])}** |")
        details.append((sym, r))
    print()
    for sym, r in details:
        for row in r["vanished"][:args.show]:
            print(f"- [{sym}] 消失 start {row[0][:16]}（末end {row[1][:16]}）@ {row[2][:16]}")
        for row in r["redrawn"][:args.show]:
            print(f"- [{sym}] 重画 start {row[0][:16]} {row[1]} -> {row[2]} @ {row[3][:16]}")
    print("\n---\n```bash")
    print(f"python scripts/probe_seg_evolution.py --symbols {args.symbols} "
          f"--interval {args.interval} --step {args.step}")
    print("```")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_fn())
