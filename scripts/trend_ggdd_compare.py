"""趋势判据三档对拍：box（旧现状）/ moderate（折中）/ ggdd（原文最严）。

用途：把 `config.TREND_CRITERION` 三种档位下，笔级与段级的**结构量**逐集对比，
量化判据松紧的影响面，作为选档依据（2026-09-23 P0-1/P0-4）。

统计项（每数据集）：
  · bi_zs      —— 笔级有效中枢数（valid_zs_list）
  · bi_merged  —— 笔级扩张合并后中枢数（_merge_expanded_zs，三档必须相同 → 解耦是否成功）
  · bi_trend   —— 笔级走势类型 trend/consolidation（_detect_level → 笔背驰趋势前提）
  · seg_zs     —— 段中枢数（seg_zs_list，三档必须相同 → 判据不参与中枢生成）
  · seg_chain  —— 段级末尾同向链长度与方向（决定 div_level「趋势/盘整背驰」）
  · hl_trend   —— 高级别趋势（独立判据，仅作回归对照）

用法：
  ./.venv/Scripts/python.exe scripts/trend_ggdd_compare.py
  ./.venv/Scripts/python.exe scripts/trend_ggdd_compare.py --signals   # 追加逐根回放信号计数（慢）
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SYS_SEGMENT_ENABLED", "1")
os.environ.setdefault("SEG_TENTATIVE_ENABLED", "1")
os.environ.setdefault("SEG_BP_ENABLED", "1")
os.environ.setdefault("SEG_RESONANCE_ENABLED", "1")

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402
from logger import setup_logging  # noqa: E402

CACHE_DIR = os.path.join(ROOT, "data", "backtest_cache")
OUT_DIR = os.path.join(ROOT, "OUT", "logs")
MODES = ("box", "moderate", "ggdd")


def _load_bars(path: str):
    name = os.path.basename(path)[:-8]
    sym, iv = name.split("_")[0], name.split("_")[1]
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return name, sym, iv, convert_to_raw_bars(raw, sym, iv)


def _snapshot(engine: ChanlunEngine) -> dict:
    bi_zs = list(engine.valid_zs_list)
    merged = engine._merge_expanded_zs(bi_zs)
    bi_type, bi_n, bi_mv = engine._detect_level(bi_zs)
    seg_zs = list(engine.seg_zs_list)
    seg_n, seg_mv = engine._count_same_direction_zs(seg_zs)
    try:
        hl = engine.high_level_trend()
    except Exception:  # noqa: BLE001
        hl = (0, None)
    return {
        "bi_zs": len(bi_zs),
        "bi_merged": len(merged),
        "bi_trend": bi_type,
        "bi_n": bi_n,
        "bi_mv": bi_mv or "",
        "seg_zs": len(seg_zs),
        "seg_n": seg_n,
        "seg_mv": (seg_mv.value if hasattr(seg_mv, "value") else seg_mv) if seg_mv else "",
        "hl": f"{hl[0]}:{hl[1] or ''}",
    }


def _replay_signal_count(bars, sym: str, iv: str) -> int:
    """逐根回放统计段级买卖点触发次数（信号面影响，慢）。"""
    from panels.data import _SEG_REPLAY_WARMUP
    init_n = _SEG_REPLAY_WARMUP
    engine = ChanlunEngine(sym, iv, list(bars[:init_n]))
    n = 0
    for bar in bars[init_n:]:
        try:
            if not engine.update(bar):
                continue
        except Exception:  # noqa: BLE001
            continue
        for fn in (engine.check_segment_buy_point, engine.check_segment_sell_point):
            try:
                res = fn()
            except Exception:  # noqa: BLE001
                continue
            if res is not None:
                n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--signals", action="store_true", help="追加逐根回放的段级信号计数（慢）")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 个数据集")
    args = ap.parse_args()

    setup_logging(OUT_DIR, "WARNING", force=True)
    paths = sorted(glob.glob(os.path.join(CACHE_DIR, "*.json.gz")))
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print("未找到数据集：", CACHE_DIR)
        return 1

    rows = []
    for i, p in enumerate(paths, 1):
        name, sym, iv, bars = _load_bars(p)
        snap = {}
        for mode in MODES:
            config.TREND_CRITERION = mode
            snap[mode] = _snapshot(ChanlunEngine(sym, iv, bars))
            if args.signals:
                snap[mode]["sig"] = _replay_signal_count(bars, sym, iv)
        rows.append((name, snap))
        s = snap
        print(f"[{i}/{len(paths)}] {name}  "
              f"seg_n box={s['box']['seg_n']} mod={s['moderate']['seg_n']} ggdd={s['ggdd']['seg_n']}  "
              f"bi_trend {s['box']['bi_trend']}/{s['moderate']['bi_trend']}/{s['ggdd']['bi_trend']}",
              flush=True)

    print(f"\n=== 汇总（数据集 {len(rows)} 个）===")
    for key, label in (("bi_zs", "笔级中枢数"), ("bi_merged", "笔级合并后中枢"),
                       ("seg_zs", "段中枢数")):
        vals = {m: sum(r[1][m][key] for r in rows) for m in MODES}
        same = len(set(vals.values())) == 1
        print(f"{label:<10} box {vals['box']:>6}  moderate {vals['moderate']:>6}  "
              f"ggdd {vals['ggdd']:>6}   {'✔ 三档相同（解耦/生成未受影响）' if same else '✘ 有差异'}")
    for key, label in (("bi_trend", "笔级 trend 命中"),):
        vals = {m: sum(1 for r in rows if r[1][m][key] == "trend") for m in MODES}
        print(f"{label:<10} box {vals['box']:>6}  moderate {vals['moderate']:>6}  "
              f"ggdd {vals['ggdd']:>6}   （共 {len(rows)} 集）")
    seg2 = {m: sum(1 for r in rows if r[1][m]["seg_n"] >= 2) for m in MODES}
    segsum = {m: sum(r[1][m]["seg_n"] for r in rows) for m in MODES}
    print(f"{'段级链≥2':<10} box {seg2['box']:>6}  moderate {seg2['moderate']:>6}  ggdd {seg2['ggdd']:>6}")
    print(f"{'段链长度和':<10} box {segsum['box']:>6}  moderate {segsum['moderate']:>6}  ggdd {segsum['ggdd']:>6}")
    if args.signals:
        sig = {m: sum(r[1][m]["sig"] for r in rows) for m in MODES}
        print(f"{'段级信号数':<10} box {sig['box']:>6}  moderate {sig['moderate']:>6}  ggdd {sig['ggdd']:>6}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
