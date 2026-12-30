"""高级别中枢「延伸 / 箱体是否长大」三种口径对拍（41 数据集）。

口径（2026-09-23）：
  A no_extend  SEG_HIGH_EXTEND_BY_SEGMENT=0                     —— 上一版：完全不延伸
  B locked     =1 且 SEG_HIGH_EXTEND_GROWS_BOX=0                —— **当前默认**：延伸保留、
       箱体在高级枢形成那一刻锁定（类比普通中枢箱体：形成即确定，延伸不改）
  C grow       =1 且 SEG_HIGH_EXTEND_GROWS_BOX=1                —— 旧雪球：箱体随吸收长大（巨枢化）

背景：`_extend_high_level_by_segment` 边吸收边放大 dd/gg 时，箱体越大越容易吸收下一段 →
把整段行情滚成一个全域巨枢，高级别趋势判定失效。`_merge_high_level_same_level` 合并时
只取先产生者箱体、不取包络，因此**不放大**。

统计项：n_hz 高级枢数 / hl_n 高级别同向链长（≥2 才算趋势）/ span 最大高级枢时间跨度(h)
       / cover 最大高级枢覆盖的本级别中枢数 / seg_zs 本级别段中枢数（对照，不应变化）

用法：./.venv/Scripts/python.exe scripts/high_zs_extend_compare.py
"""
from __future__ import annotations

import contextlib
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
MODES = (
    ("no_extend", False, False),   # A：不延伸（上一版）
    ("locked", True, False),       # B：延伸 + 箱体锁定（用户口径，默认）
    ("grow", True, True),          # C：延伸 + 箱体长大（旧雪球）
)


def _load(path):
    name = os.path.basename(path)[:-8]
    sym, iv = name.split("_")[0], name.split("_")[1]
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    return name, sym, iv, convert_to_raw_bars(raw, sym, iv)


def _snap(engine: ChanlunEngine) -> dict:
    hzs = list(engine.high_level_zs_list)
    hl_n, _mv = engine.high_level_trend()
    span_h, cover = 0.0, 0
    for hz in hzs:
        with contextlib.suppress(Exception):
            span_h = max(span_h, (hz.edt - hz.sdt).total_seconds() / 3600.0)
        cover = max(cover, len(getattr(hz, "source_zss", ()) or ()))
    return {"n_hz": len(hzs), "hl_n": hl_n, "span": round(span_h, 1),
            "cover": cover, "seg_zs": len(engine.seg_zs_list)}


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
        for label, ext, grow in MODES:
            config.SEG_HIGH_EXTEND_BY_SEGMENT = ext
            config.SEG_HIGH_EXTEND_GROWS_BOX = grow
            out[label] = _snap(ChanlunEngine(sym, iv, bars))
        rows.append((name, out))
        print(f"[{i}/{len(paths)}] {name}  高级枢 "
              f"{out['no_extend']['n_hz']}/{out['locked']['n_hz']}/{out['grow']['n_hz']}  "
              f"链长 {out['no_extend']['hl_n']}/{out['locked']['hl_n']}/{out['grow']['hl_n']}  "
              f"最大跨度h {out['no_extend']['span']}/{out['locked']['span']}/{out['grow']['span']}",
              flush=True)

    n = len(rows)
    print(f"\n=== 汇总（{n} 数据集）列序：A 不延伸 / B 延伸+箱体锁定 / C 延伸+箱体长大 ===")
    for key, label, agg in (("n_hz", "高级枢总数", "sum"), ("hl_n", "链长合计", "sum"),
                            ("cover", "单枢最多吞中枢", "max"),
                            ("span", "最大跨度(h)", "max"),
                            ("seg_zs", "本级别段中枢", "sum")):
        vals = []
        for label_m, _e, _g in MODES:
            seq = [r[1][label_m][key] for r in rows]
            vals.append(sum(seq) if agg == "sum" else max(seq))
        print(f"{label:<14} A {vals[0]:>6}   B {vals[1]:>6}   C {vals[2]:>6}")
    hits = [sum(1 for r in rows if r[1][m]["hl_n"] >= 2) for m, _e, _g in MODES]
    print(f"{'高级趋势命中':<14} A {hits[0]:>6}   B {hits[1]:>6}   C {hits[2]:>6}   "
          f"（链长≥2 的数据集数，共 {n}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
