"""汇总 probe_divergence_overlap.py 的多周期结果，产出评估文档用的 Markdown 表。

用法（参数是探针 --json 落盘的文件，可给多个）：
    .venv/Scripts/python.exe scripts/aggregate_overlap_probe.py \
        ../_probe_1h.json ../_probe_15m.json ../_probe_4h.json

合并口径：净偏移/有利/不利按样本数加权平均；胜率按样本数加权平均；
共现率＝各标的命中数之和 / 信号数之和（不是"平均百分比"，避免小样本标的权重虚高）。
"""
from __future__ import annotations

import argparse
import json
import sys

GROUPS = ("双确认", "仅片区", "仅背驰", "随机基线")


def _wmean(pairs: list[tuple[float, int]]) -> float | None:
    n = sum(w for _v, w in pairs)
    return (sum(v * w for v, w in pairs) / n) if n else None


def load(paths: list[str]) -> list[dict]:
    out: list[dict] = []
    for p in paths:
        with open(p, encoding="utf-8") as f:
            out.extend(json.load(f))
    return out


def detail_table(rows: list[dict]) -> None:
    print("| 周期 | 标的 | 背驰段进入 | 片区兑现 | 片区存活 | 片区→背驰 共现 |"
          " 平均差值(根) | 前向 | 双确认/仅片区/仅背驰 n |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        z2c_hits, z2c_delta = r["cooccur"]["zone->chan"]
        g = r["groups"]
        print(f"| {r['interval']} | {r['symbol']} | {r['chanlun_entries']} | {r['zone_fires']} | "
              f"{r.get('zone_alive', '-')} | {z2c_hits}/{r['zone_fires']} = "
              f"{100 * z2c_hits / max(1, r['zone_fires']):.0f}% | {z2c_delta} | "
              f"{r['forward_m']} | {g['双确认']['n']}/{g['仅片区']['n']}/{g['仅背驰']['n']} |")


def merged_table(rows: list[dict]) -> None:
    print("\n| 周期 | 组 | 样本 | 加权胜率 | 加权平均有利% | 加权平均不利% | 加权净偏移% |")
    print("|---|---|---|---|---|---|---|")
    by_iv: dict[str, dict[str, list[dict]]] = {}
    for r in rows:
        bucket = by_iv.setdefault(r["interval"], {k: [] for k in GROUPS})
        for k in GROUPS:
            st = r["groups"].get(k, {})
            if st.get("n"):
                bucket[k].append(st)
    for iv, bucket in by_iv.items():
        for k in GROUPS:
            sts = bucket[k]
            n = sum(s["n"] for s in sts)
            if not n:
                print(f"| {iv} | {k} | 0 | - | - | - | - |")
                continue
            print(f"| {iv} | {k} | {n} | {_wmean([(s['胜率'], s['n']) for s in sts]):.1f} | "
                  f"{_wmean([(s['有利%'], s['n']) for s in sts]):.2f} | "
                  f"{_wmean([(s['不利%'], s['n']) for s in sts]):.2f} | "
                  f"{_wmean([(s['净偏移%'], s['n']) for s in sts]):+.2f} |")


def cooccur_summary(rows: list[dict]) -> None:
    print("\n| 周期 | 方向 | 命中/总数 | 共现率 | 平均差值(根，负=对方更早) |")
    print("|---|---|---|---|---|")
    by_iv: dict[str, list[dict]] = {}
    for r in rows:
        by_iv.setdefault(r["interval"], []).append(r)
    for iv, rs in by_iv.items():
        for key, label in (("zone->chan", "片区兑现 → 背驰段"),
                           ("chan->zone", "背驰段 → 片区兑现")):
            hits = sum(r["cooccur"][key][0] for r in rs)
            total = sum((r["zone_fires"] if key == "zone->chan" else r["chanlun_entries"])
                        for r in rs)
            deltas = [(r["cooccur"][key][1], (r["zone_fires"] if key == "zone->chan"
                                              else r["chanlun_entries"]))
                      for r in rs if r["cooccur"][key][1] is not None]
            mean_delta = _wmean(deltas) if deltas else None
            print(f"| {iv} | {label} | {hits}/{total} | {100 * hits / max(1, total):.0f}% | "
                  f"{mean_delta if mean_delta is not None else '-'} |")


def relay_table(rows: list[dict]) -> None:
    """片区兑现的三种处境（结构在先 / 片区领先 / 孤立无结构），按样本数加权合并。

    旧的结果文件没有 relay 字段时直接跳过（不编造数字）。
    """
    labeled = [r for r in rows if r.get("relay")]
    if not labeled:
        return
    print("\n**片区兑现的四种处境**（按背驰段**持续状态**判定：在同时＝兑现当根就在背驰段里；"
          "在先＝此前窗口内有过；随后＝此后窗口内才出现；孤立无结构＝两侧都没有）\n")
    print("| 周期 | 档位 | 占比 | 样本 | 加权净偏移% | 加权胜率 | 之后被取消 |")
    print("|---|---|---|---|---|---|---|")
    order = ("结构在同时", "结构在先", "结构随后", "孤立无结构")
    by_iv: dict[str, list[dict]] = {}
    for r in labeled:
        by_iv.setdefault(r["interval"], []).append(r)
    for iv, rs in by_iv.items():
        # 占比按**计数**合并：各标的分母不同，加权百分比会得到四档合计 >100% 的假数
        total = sum(sum(r["relay"].get(k, {}).get("n", 0) for k in order) for r in rs)
        for label in order:
            sts = [r["relay"].get(label, {}) for r in rs]
            sts = [s for s in sts if s.get("n")]
            n = sum(s["n"] for s in sts)
            if not n:
                print(f"| {iv} | {label} | 0% | 0 | - | - | - |")
                continue
            print(f"| {iv} | {label} | {100 * n / max(1, total):.0f}% | {n} | "
                  f"{_wmean([(s['净偏移%'], s['n']) for s in sts]):+.2f} | "
                  f"{_wmean([(s['胜率'], s['n']) for s in sts]):.1f} | "
                  f"{_wmean([(s['被取消率'], s['n']) for s in sts]):.0f}% |")


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总重叠探针结果")
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args()
    rows = load(a.paths)
    if not rows:
        print("没有可汇总的结果", file=sys.stderr)
        return 1
    detail_table(rows)
    cooccur_summary(rows)
    relay_table(rows)
    merged_table(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
