"""v2/v3 段中枢影子对拍（本地数据版）。

用法：.venv/bin/python scripts/compare_zs_v2_v3.py [--data-dir ...] [--out ...]
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from datetime import datetime  # noqa: E402

from czsc import RawBar  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars, interval_to_freq  # noqa: E402
from logger import setup_logging  # noqa: E402


def _roles(zss) -> dict[int, list[tuple[int, str]]]:
    out = defaultdict(list)
    for zi, z in enumerate(zss):
        for raw in getattr(z, "body_indices", ()) or ():
            out[int(raw)].append((zi, "body"))
        for raw in getattr(z, "extension_indices", ()) or ():
            out[int(raw)].append((zi, "extension"))
        if getattr(z, "enter_idx", None) is not None:
            out[int(z.enter_idx)].append((zi, "enter"))
        if getattr(z, "leave_idx", None) is not None:
            out[int(z.leave_idx)].append((zi, "leave"))
    return out


def _role_conflicts(zss) -> list[dict]:
    bad = []
    for raw, rs in _roles(zss).items():
        if len(rs) <= 1:
            continue
        if len(rs) == 2:
            (za, ra), (zb, rb) = rs
            if {ra, rb} == {"leave", "enter"} and abs(za - zb) == 1:
                continue
        bad.append({"segment": raw, "roles": rs})
    return bad


def _snap(eng) -> dict:
    zss = list(eng.seg_zs_list)
    return {
        "n": len(zss),
        "formal": sum(1 for z in zss if getattr(z, "formal", False)),
        "candidate": sum(1 for z in zss if not getattr(z, "formal", False)),
        "body": [list(getattr(z, "body_indices", ())) for z in zss],
        "enter": [getattr(z, "enter_idx", None) for z in zss],
        "leave": [getattr(z, "leave_idx", None) for z in zss],
        "conflicts": _role_conflicts(zss),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="/root/workspace/acceptance/data")
    ap.add_argument("--out", default="/root/workspace/acceptance/ZS-V2-V3-COMPARE.json")
    ap.add_argument("--bars", type=int, default=4000)
    ap.add_argument("--cache", action="store_true", help="读取 data/backtest_cache 的 .json.gz")
    args = ap.parse_args()
    setup_logging(str(ROOT / "OUT" / "logs"), "WARNING", force=True)
    if args.cache:
        files = sorted(Path(args.data_dir).glob("*.json.gz"))
        chosen = {p: p for p in files}
    else:
        files = sorted(Path(args.data_dir).glob("*_*_*.json"))
        # 同品种/周期只取最大的文件，避免同一份数据重复计数
        chosen_map: dict[tuple[str, str], Path] = {}
        for p in files:
            name = p.stem
            parts = name.split("_")
            if len(parts) < 3:
                continue
            sym, iv = parts[0], parts[1]
            if (sym, iv) not in chosen_map or p.stat().st_size > chosen_map[(sym, iv)].stat().st_size:
                chosen_map[(sym, iv)] = p
        chosen = {p: p for p in chosen_map.values()}
    rows = []
    ordered = sorted(chosen, key=lambda x: x.name)
    for idx, p in enumerate(ordered, 1):
        if args.cache:
            sym, iv = p.name.split("_")[0], p.name.split("_")[1]
            with gzip.open(p, "rt", encoding="utf-8") as f:
                ks = json.load(f)
            bars = convert_to_raw_bars(ks, sym, iv)
        else:
            sym, iv = p.name.split("_")[0], p.name.split("_")[1]
            raw = json.loads(p.read_text(encoding="utf-8"))
            freq = interval_to_freq(iv)
            bars = []
            for b in raw.get("bars") or []:
                dt = datetime.fromisoformat(str(b["dt"]).replace(" ", "T"))
                bars.append(RawBar(
                    symbol=sym, dt=dt, freq=freq,
                    id=int(dt.timestamp()), open=float(b["o"]), close=float(b["c"]),
                    high=float(b["h"]), low=float(b["l"]), vol=float(b.get("v") or 0),
                    amount=float(b.get("v") or 0) * float(b["c"]),
                ))
        bars = bars[-args.bars:]
        out = {}
        for mode, flag in (("v2", "v2"), ("v3", "v3")):
            config.SEG_ZS_ENGINE = flag
            eng = ChanlunEngine(sym, iv, bars)
            out[mode] = _snap(eng)
        rows.append({"data": p.name, "symbol": sym, "interval": iv,
                     "bars": len(bars), "v2": out["v2"], "v3": out["v3"]})
        print(f"[{idx}/{len(chosen)}] {sym} {iv} bars={len(bars)} "
              f"v2={out['v2']['n']}(bad {len(out['v2']['conflicts'])}) "
              f"v3={out['v3']['n']}(bad {len(out['v3']['conflicts'])})", flush=True)
    summary = {
        "datasets": len(rows),
        "v2_n": sum(r["v2"]["n"] for r in rows),
        "v3_n": sum(r["v3"]["n"] for r in rows),
        "v2_formal": sum(r["v2"]["formal"] for r in rows),
        "v3_formal": sum(r["v3"]["formal"] for r in rows),
        "v2_candidate": sum(r["v2"]["candidate"] for r in rows),
        "v3_candidate": sum(r["v3"]["candidate"] for r in rows),
        "v2_conflicts": sum(len(r["v2"]["conflicts"]) for r in rows),
        "v3_conflicts": sum(len(r["v3"]["conflicts"]) for r in rows),
    }
    report = {"summary": summary, "rows": rows}
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nSUMMARY", json.dumps(summary, ensure_ascii=False))
    print("OUT", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
