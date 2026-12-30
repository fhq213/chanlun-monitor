#!/usr/bin/env python3
"""行情分解一致性验收（只读）。

检查四类一致性（不重启、不写 .env、不碰推送）：
  1. 时间一致性：
     · append-one-bar：同一前缀 K 线，分别用 N / N+1 根独立建引擎，已确认段前缀是否一致；
     · confirmed 单调性：逐根 replay，已确认段是否被回改/降级/消失；
     · determinism：同一输入重复构建，结构指纹是否一致。
  2. 层级一致性：父级段中枢内是否有 ≥3 个完整子级段；父子 K 线 bar_map 覆盖率。
  3. 口径一致性：报告 .env 当前 SEG_MODE/BI_ENGINE 与本次测试模式；同一套代码/数据。
  4. 多义性：当前未实现多假设分解（明确标注 N/A）。

用法：
  .venv/bin/python scripts/consistency_audit.py --symbol BTCUSDT --interval 15m --child 5m
  .venv/bin/python scripts/consistency_audit.py --symbol BTCUSDT --interval 4h --child 1h
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import level_bars  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from scripts.qjt_backtest import _load_bars  # noqa: E402

OUT = Path("/root/workspace/acceptance/consistency-audit")
ENV_MODE = config.SEG_MODE


def _seg_sig(s) -> tuple:
    return (str(getattr(s, "start_dt", "")), str(getattr(s, "end_dt", "")),
            str(getattr(s, "direction", "")), str(getattr(s, "kind", "")),
            bool(getattr(s, "confirmed", False)))


def _structure_hash(eng) -> str:
    raw = {
        "segs": [_seg_sig(s) for s in eng.seg_list],
        "zs": [(str(getattr(z, "sdt", "")), str(getattr(z, "edt", "")),
                str(getattr(z, "direction", "")), round(float(getattr(z, "zd", 0.0)), 8),
                round(float(getattr(z, "zg", 0.0)), 8))
               for z in eng.seg_zs_list],
    }
    return hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _append_one(bars: list, mode: str, symbol: str, interval: str,
                n_cut: int = 12) -> dict:
    """同一前缀 N 与 N+1 独立构建，比较已确认段前缀。"""
    checks = 0
    mismatch = 0
    new_total = 0
    examples = []
    lo = 600
    hi = len(bars) - 2
    if hi <= lo:
        return {"checks": 0, "mismatch": 0, "examples": []}
    step = max(1, (hi - lo) // n_cut)
    for cut in range(lo, hi, step):
        config.SEG_MODE = mode
        a = ChanlunEngine(symbol, interval, list(bars[:cut]))
        cut_dt = bars[cut - 1].dt
        config.SEG_MODE = mode
        b = ChanlunEngine(symbol, interval, list(bars[:cut + 1]))
        def _map(eng, _cut=cut_dt):
            out = {}
            for s in eng.seg_list:
                if not bool(getattr(s, "confirmed", False)):
                    continue
                if getattr(s, "end_dt", None) is None or s.end_dt > _cut:
                    continue
                key = (str(getattr(s, "start_dt", "")),
                       str(getattr(s, "direction", "")))
                out[key] = _seg_sig(s)
            return out

        sa = _map(a)
        sb = _map(b)
        # 时间一致性只禁止“已确认的历史被删/改”；N+1 根新确认一根旧段是允许的。
        missing = {k: v for k, v in sa.items() if k not in sb or sb[k] != v}
        new_confirm = len([k for k in sb if k not in sa])
        new_total += new_confirm
        checks += 1
        if missing:
            mismatch += 1
            if len(examples) < 3:
                examples.append({"cut_dt": str(cut_dt),
                                 "missing": [sa[k] for k in list(missing)[:2]],
                                 "new_confirm": new_confirm})
    return {"checks": checks, "mismatch": mismatch,
            "rate": round(mismatch / checks, 4) if checks else 0.0,
            "new_confirm": new_total,
            "examples": examples}


def _immutability(bars: list, mode: str, symbol: str, interval: str,
                  warmup: int = 500) -> dict:
    """逐根 replay：已确认段端点回改/消失次数。"""
    config.SEG_MODE = mode
    eng = ChanlunEngine(symbol, interval, list(bars[:warmup]))
    prev: dict[tuple, tuple] = {}
    rev = 0
    gone = 0
    for b in bars[warmup:]:
        with contextlib.suppress(Exception):
            if not eng.update(b):
                continue
        cur: dict[tuple, tuple] = {}
        for s in eng.seg_list:
            if not bool(getattr(s, "confirmed", False)):
                continue
            key = (str(getattr(s, "start_dt", "")), str(getattr(s, "direction", "")))
            cur[key] = _seg_sig(s)
        for k, old in prev.items():
            if k in cur:
                if cur[k][1] != old[1] or cur[k][2] != old[2] or cur[k][3] != old[3]:
                    rev += 1
            else:
                gone += 1
        prev = cur
    return {"confirmed_rev": rev, "confirmed_gone": gone}


def _determinism(bars: list, mode: str, symbol: str, interval: str) -> dict:
    config.SEG_MODE = mode
    h1 = _structure_hash(ChanlunEngine(symbol, interval, list(bars)))
    config.SEG_MODE = mode
    h2 = _structure_hash(ChanlunEngine(symbol, interval, list(bars)))
    return {"hash1": h1, "hash2": h2, "ok": h1 == h2}


def _level_consistency(bars: list, mode: str, symbol: str, interval: str,
                       child_bars: list, child_iv: str) -> dict:
    """父级段中枢内是否有 ≥3 个完整子级段；bar_map 覆盖率。"""
    config.SEG_MODE = mode
    p = ChanlunEngine(symbol, interval, list(bars))
    config.SEG_MODE = mode
    p0, p1 = bars[0].dt, bars[-1].dt
    cb = [b for b in child_bars if p0 <= b.dt <= p1]
    c = ChanlunEngine(symbol, child_iv, list(cb))
    child_segs = list(c.seg_list)
    total = 0
    enough = 0
    zero = 0
    details = []
    for z in p.seg_zs_list:
        total += 1
        sdt, edt = getattr(z, "sdt", None), getattr(z, "edt", None)
        if sdt is None or edt is None:
            zero += 1
            continue
        inside = [s for s in child_segs
                  if getattr(s, "start_dt", None) is not None
                  and sdt <= s.start_dt and s.end_dt <= edt]
        if len(inside) >= 3:
            enough += 1
        if len(details) < 3:
            details.append({"zs": [str(sdt), str(edt)], "child_segs": len(inside)})
    try:
        mapping = level_bars.map_lower_to_parent(cb, bars, interval)
        bm = level_bars.map_stats(mapping)
    except Exception:  # noqa: BLE001
        bm = {}
    return {"parent_zs": total, "with_3_child_segs": enough,
            "ratio": round(enough / total, 4) if total else 0.0,
            "missing_time": zero, "examples": details,
            "bar_map": bm}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--interval", default="15m")
    ap.add_argument("--child", default="5m")
    ap.add_argument("--bars", type=int, default=2000)
    ap.add_argument("--child-bars", type=int, default=8000)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    bars = _load_bars(args.symbol, args.interval, args.bars)
    try:
        child_bars = _load_bars(args.symbol, args.child, args.child_bars)
    except Exception as exc:  # noqa: BLE001
        print(f"[consistency] child 不可用: {exc}")
        child_bars = []
    print(f"[consistency] {args.symbol} {args.interval} {len(bars)} bars; "
          f"child {args.child}={len(child_bars)}; env_SEG_MODE={ENV_MODE}")

    result = {"symbol": args.symbol, "interval": args.interval,
              "child": args.child, "bars": len(bars),
              "period": [str(bars[0].dt), str(bars[-1].dt)],
              "env": {"SEG_MODE": ENV_MODE, "BI_ENGINE": getattr(config, "BI_ENGINE", ""),
                      "SEG_TENTATIVE_ENABLED": bool(getattr(config, "SEG_TENTATIVE_ENABLED", False))},
              "modes": {}, "ambiguity": "N/A（当前无多假设分解实现）"}
    for mode in ("feature_seq", "race"):
        t = {}
        t["determinism"] = _determinism(bars, mode, args.symbol, args.interval)
        t["append_one_bar"] = _append_one(bars, mode, args.symbol, args.interval)
        t["immutability"] = _immutability(bars, mode, args.symbol, args.interval)
        if child_bars:
            t["level"] = _level_consistency(bars, mode, args.symbol,
                                            args.interval, child_bars, args.child)
        result["modes"][mode] = t
        print(f"[consistency] {mode}: append={t['append_one_bar']['mismatch']}/"
              f"{t['append_one_bar']['checks']} immut={t['immutability']} "
              f"det={t['determinism']['ok']} "
              f"level={t.get('level', {}).get('ratio')}")

    base = Path(args.out) if args.out else OUT
    base.parent.mkdir(parents=True, exist_ok=True)
    base.with_suffix(".json").write_text(
        json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"# 行情分解一致性验收：{args.symbol} {args.interval}", "",
             f"- 数据：{bars[0].dt} → {bars[-1].dt}，父 {len(bars)} 根；"
             f"子 {args.child} {len(child_bars)} 根；当前 .env SEG_MODE={ENV_MODE}", "",
             "## 时间一致性", "",
             "| 口径 | append-one-bar 历史被改 | 新增确认 | 已确认回改 | 已确认消失 | 重复构建一致 |",
             "|---|---|---|---|---|"]
    for mode in ("feature_seq", "race"):
        t = result["modes"][mode]
        a = t["append_one_bar"]
        im = t["immutability"]
        d = t["determinism"]
        lines.append(f"| {mode} | {a['mismatch']}/{a['checks']} ({a['rate']*100:.1f}%) | "
                     f"{a.get('new_confirm', 0)} | {im['confirmed_rev']} | "
                     f"{im['confirmed_gone']} | {d['ok']} |")
    lines += ["", "## 层级一致性（父级段中枢 ≥3 个完整子级段）", "",
              "| 口径 | 父中枢数 | 满足数 | 比例 | 子 K 线映射覆盖 |",
              "|---|---|---|---|---|"]
    for mode in ("feature_seq", "race"):
        lv = result["modes"][mode].get("level") or {}
        bm = lv.get("bar_map") or {}
        lines.append(f"| {mode} | {lv.get('parent_zs', 0)} | {lv.get('with_3_child_segs', 0)} | "
                     f"{lv.get('ratio', 0)*100:.1f}% | {bm.get('coverage', 0):.3f} |")
    lines += ["", "## 说明", "",
              "- append-one-bar：同一前缀分别用 N/N+1 根**独立建引擎**，比较已确认段前缀；"
              "不一致 = 多一根未来 K 线会改写已确认历史。",
              "- 已确认回改/消失：逐根 replay 统计；数值越低越好。",
              "- 层级比例是**近似**：父中枢时间段内完整子级段≥3 个；不是严格的理论级别证明。",
              "- 多义性：当前未实现多假设分解，N/A。", ""]
    base.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
    print(f"[consistency] 写出 {base.with_suffix('.md')} / {base.with_suffix('.json')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
