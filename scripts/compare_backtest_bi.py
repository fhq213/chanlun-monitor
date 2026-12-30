"""S5-4 支撑：**回测新旧口径 A/B 对照**（读两次 `backtest_signals.py` 的明细 CSV）。

为什么不在本脚本里重跑回放：`scripts/backtest_signals.py` 是"回测与线上同源"的既有实现，
重写一份必然漂移。本脚本只做**同一套指标的两口径并排**：

    BI_ENGINE=czsc    python scripts/backtest_signals.py <args>   → events_<ts>.csv
    BI_ENGINE=refined python scripts/backtest_signals.py <args>   → events_<ts>.csv
    python scripts/compare_backtest_bi.py --a <czsc.csv> --b <refined.csv>

产出：stdout 对照表 + `docs/回测新旧口径对照_<时间戳>.md`。
"""
from __future__ import annotations

import argparse
import csv
import os
import statistics as st
from collections import defaultdict
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
_OUT = os.path.join(_BASE, "data", "backtest")


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def engine_of(rows: list[dict], path: str) -> str:
    """从行里的 `bi_engine` 列取笔口径。

    ⚠️ **不允许猜**。踩过的坑：靠文件 mtime 判"哪份是 czsc"，
    结果张冠李戴、整份结论反过来（refined 实际是信号**变多**，被读成变少）。
    """
    engs = {r.get("bi_engine") for r in rows}
    if engs == {None} or engs == {""}:
        raise SystemExit(
            f"❌ {os.path.basename(path)} 没有 `bi_engine` 列（旧版工具产出的）。\n"
            "   请用当前版本的 `scripts/backtest_signals.py` 重跑，"
            "它会把 BI_ENGINE 写进行里与文件名。")
    if len(engs) != 1:
        raise SystemExit(f"❌ {os.path.basename(path)} 里混了多个 bi_engine：{engs}")
    return engs.pop()


def _f(row, k) -> float:
    try:
        return float(row[k])
    except (TypeError, ValueError):
        return float("nan")


def summarise(rows: list[dict], horizon: float | None = None) -> dict:
    rs = [r for r in rows if horizon is None or _f(r, "horizon_h") == horizon]
    by_kind: dict[str, list[dict]] = defaultdict(list)
    for r in rs:
        by_kind[r["kind"]].append(r)
    return {
        "events": len(rs),
        "kinds": {k: len(v) for k, v in sorted(by_kind.items(), key=lambda kv: -len(kv[1]))},
        "hit_net": sum(1 for r in rs if r["hit_net"] in ("1", "True", "true")) / len(rs) if rs else 0.0,
        "avg_net": st.mean([_f(r, "net_ret") for r in rs]) if rs else 0.0,
        "avg_mfe": st.mean([_f(r, "mfe") for r in rs]) if rs else 0.0,
        "avg_mae": st.mean([_f(r, "mae") for r in rs]) if rs else 0.0,
        "base": st.mean([_f(r, "baseline_dir_ret") for r in rs]) if rs else 0.0,
        "by_kind": by_kind,
    }


def _pct(a: float, b: float) -> str:
    return f"{(b / a - 1) * 100:+.1f}%" if a else "—"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True, help="czsc 口径的 events_*.csv")
    ap.add_argument("--b", required=True, help="refined 口径的 events_*.csv")
    ap.add_argument("--horizon", type=float, default=24.0,
                    help="主口径 horizon（默认 24 = 项目 --main-horizon 默认值）")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    ra, rb = load(args.a), load(args.b)
    if not ra or not rb:
        print("❌ CSV 为空")
        return 1
    # **归属以行里的 bi_engine 为准**（不看命令行顺序、不看 mtime）
    ea, eb = engine_of(ra, args.a), engine_of(rb, args.b)
    if ea == eb:
        raise SystemExit(f"❌ 两份 CSV 的 bi_engine 都是 {ea!r}，无法做 A/B。")
    if ea != "czsc":                      # 保证 A=czsc(B 基线)、B=refined
        args.a, args.b, ra, rb = args.b, args.a, rb, ra
        ea, eb = eb, ea
    print(f"归属（取自行内 bi_engine 列）：A={ea} ← {os.path.basename(args.a)}"
          f"   B={eb} ← {os.path.basename(args.b)}")

    h = args.horizon
    sa, sb = summarise(ra, h), summarise(rb, h)

    print(f"=== 回测 A/B（主口径 H={h:g}h，由 --horizon 指定）===")
    print(f"  A(czsc)    {os.path.basename(args.a)}   行 {len(ra)}")
    print(f"  B(refined) {os.path.basename(args.b)}   行 {len(rb)}\n")
    print(f"  事件数        {sa['events']:6} → {sb['events']:6}   {_pct(sa['events'], sb['events'])}")
    print(f"  净胜率        {sa['hit_net']:6.1%} → {sb['hit_net']:6.1%}   "
          f"{(sb['hit_net'] - sa['hit_net']) * 100:+.1f}pp")
    print(f"  平均净收益    {sa['avg_net']:6.2%} → {sb['avg_net']:6.2%}   "
          f"{(sb['avg_net'] - sa['avg_net']) * 100:+.2f}pp")
    print(f"  基准(同向持有){sa['base']:6.2%} → {sb['base']:6.2%}")
    print(f"  平均 MFE      {sa['avg_mfe']:6.2%} → {sb['avg_mfe']:6.2%}")
    print(f"  平均 MAE      {sa['avg_mae']:6.2%} → {sb['avg_mae']:6.2%}")

    kinds = sorted(set(sa["kinds"]) | set(sb["kinds"]),
                   key=lambda k: -(sa["kinds"].get(k, 0) + sb["kinds"].get(k, 0)))
    print("\n--- 各信号类型事件数 ---")
    print(f"  {'类型':14} {'czsc':>6} {'refined':>8} {'变化':>9}")
    for k in kinds:
        x, y = sa["kinds"].get(k, 0), sb["kinds"].get(k, 0)
        print(f"  {k:14} {x:6} {y:8} {_pct(x, y):>9}")

    out = args.out or os.path.join(_BASE, "docs", "04-回测与数据结论",
                                  f"回测新旧口径对照_{datetime.now():%Y%m%d_%H%M%S}.md")
    md = _render(ra, rb, sa, sb, h, args, kinds)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"\n📄 报告：{out}")
    return 0


def _render(ra, rb, sa, sb, h, args, kinds) -> str:
    L: list[str] = []
    A = L.append
    A("# 回测：czsc vs 自研笔 口径对照（S5-4）\n")
    A(f"> 生成 {datetime.now():%Y-%m-%d %H:%M} · 主口径 H={h:g}h · "
      f"成本/三重障碍沿用 `scripts/backtest_signals.py` 默认（26bps / ±2%）\n")
    A(f"> A = `{os.path.basename(args.a)}`（czsc，{len(ra)} 行）\n")
    A(f"> B = `{os.path.basename(args.b)}`（refined，{len(rb)} 行）\n")
    A("\n## 1. 总量口径\n")
    A("| 指标 | czsc | refined | 变化 |")
    A("|---|---:|---:|---:|")
    A(f"| 事件数 | {sa['events']} | {sb['events']} | {_pct(sa['events'], sb['events'])} |")
    A(f"| 净胜率 | {sa['hit_net']:.1%} | {sb['hit_net']:.1%} | "
      f"{(sb['hit_net'] - sa['hit_net']) * 100:+.1f}pp |")
    A(f"| 平均净收益 | {sa['avg_net']:.2%} | {sb['avg_net']:.2%} | "
      f"{(sb['avg_net'] - sa['avg_net']) * 100:+.2f}pp |")
    A(f"| 基准（同向持有） | {sa['base']:.2%} | {sb['base']:.2%} | — |")
    A(f"| 平均 MFE | {sa['avg_mfe']:.2%} | {sb['avg_mfe']:.2%} | — |")
    A(f"| 平均 MAE | {sa['avg_mae']:.2%} | {sb['avg_mae']:.2%} | — |")
    A("\n> ⚠️ **读法**：两个口径的信号**不是同一批事件**（笔不同→买卖点不同），"
      "所以这是一次**不同策略的对照**，不是「同一信号换个算法」的消融实验。"
      "胜率差异里既有「笔更细」的贡献，也有「信号换了一批」的贡献，二者不可分离。\n")
    A("\n## 2. 各信号类型事件数\n")
    A("| 类型 | czsc | refined | 变化 |")
    A("|---|---:|---:|---:|")
    for k in kinds:
        x, y = sa["kinds"].get(k, 0), sb["kinds"].get(k, 0)
        A(f"| {k} | {x} | {y} | {_pct(x, y)} |")
    A("\n## 3. 结论\n")
    A("见 `docs/legacy/superseded/czsc笔系统改造计划_2026-09-26.md` S5 段（本报告由 "
      "`scripts/compare_backtest_bi.py` 生成，可随时重跑）。\n")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
