"""段中枢构建 v1（静态扫描）vs v2（四结构状态机）41 数据集对拍。

对比项（每数据集，两种构建各跑一遍）：
  · n_zs        —— 中枢个数（v2 含未确认候选，带 state 标记）
  · n_conf      —— 已确认中枢数
  · n_cand      —— 等待确认候选数（仅 v2）
  · dir_up/down —— 上涨/下跌中枢数（v2 方向＝进入段方向）
  · avg_n       —— 平均成员段数
用法：./.venv/Scripts/python.exe scripts/seg_zs_sm_compare.py
"""
from __future__ import annotations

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

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402
from logger import setup_logging  # noqa: E402

CACHE_DIR = os.path.join(ROOT, "data", "backtest_cache")
OUT_DIR = os.path.join(ROOT, "OUT", "logs")


def _load(path):
    name = os.path.basename(path)[:-8]
    sym, iv = name.split("_")[0], name.split("_")[1]
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return name, sym, iv, convert_to_raw_bars(raw, sym, iv)


def _snap(engine: ChanlunEngine) -> dict:
    zss = list(engine.seg_zs_list)
    n_conf = sum(1 for z in zss if getattr(z, "state", "confirmed") == "confirmed")
    n_cand = len(zss) - n_conf
    up = sum(1 for z in zss if z.direction == "up")
    down = sum(1 for z in zss if z.direction == "down")
    avg = (sum(z.n_seg for z in zss) / len(zss)) if zss else 0.0
    return {"n": len(zss), "conf": n_conf, "cand": n_cand,
            "up": up, "down": down, "avg": round(avg, 2)}


def main() -> int:
    setup_logging(OUT_DIR, "WARNING", force=True)
    paths = sorted(glob.glob(os.path.join(CACHE_DIR, "*.json.gz")))
    if not paths:
        print("未找到数据集：", CACHE_DIR)
        return 1
    rows = []
    for i, p in enumerate(paths, 1):
        name, sym, iv, bars = _load(p)
        out = {}
        for label, flag in (("v1", False), ("v2", True)):
            config.SEG_ZS_STATE_MACHINE = flag
            out[label] = _snap(ChanlunEngine(sym, iv, bars))
        rows.append((name, out))
        print(f"[{i}/{len(paths)}] {name}  "
              f"v1 n={out['v1']['n']}  v2 n={out['v2']['n']} "
              f"(conf {out['v2']['conf']} cand {out['v2']['cand']})", flush=True)

    n = len(rows)
    print(f"\n=== 汇总（{n} 数据集）===")
    for key, label in (("n", "中枢总数"), ("conf", "已确认中枢"),
                       ("up", "上涨中枢"), ("down", "下跌中枢")):
        v1 = sum(r[1]["v1"][key] for r in rows)
        v2 = sum(r[1]["v2"][key] for r in rows)
        print(f"{label:<10} v1 {v1:>6}   v2 {v2:>6}")
    a1 = sum(r[1]["v1"]["avg"] for r in rows) / n
    a2 = sum(r[1]["v2"]["avg"] for r in rows) / n
    print(f"{'平均成员段数':<10} v1 {a1:>6.2f}   v2 {a2:>6.2f}")
    only2 = sum(r[1]["v2"]["cand"] for r in rows)
    print(f"v2 等待确认候选合计：{only2}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
