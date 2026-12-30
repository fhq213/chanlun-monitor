"""长周期回测逐笔明细的**后分析**（不重跑回放，只读 CSV）。

为什么单独写一个：主脚本产出 `trade_rules_trades_*_long.csv`，报告要反复重排统计切面，
重跑回放不现实。本脚本把「用户要的三张表 + 统计守护量」一次算清：

  ① 每个买卖点类型分别统计（含 **t 统计量**，防止把噪声当结论）
  ② 片区共窗 / 多级别共振 / 跨周期共振 的**增量**（同类型内「有 vs 无」配对比较）
  ③ 过滤规则的累积效果与样本外一致性

用法: python _scratch/analyze_long_trades.py <trades.csv>
"""
from __future__ import annotations

import csv
import math
import statistics as st
import sys
from collections import defaultdict

BOOL = ("provisional", "zone_overlap", "zone_confirmed", "resonance", "xtf_match")
NUM = ("entry", "ref", "risk_pct", "atr_pct", "cost_share", "R", "bars_held", "hold_h")
KIND_ORDER = ["buy1", "buy2", "buy3", "sell1", "sell2", "sell3",
              "seg_buy1", "seg_buy2", "seg_buy3",
              "seg_sell1", "seg_sell2", "seg_sell3"]


def load(path: str) -> list[dict]:
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in NUM:
            r[k] = float(r[k]) if r.get(k) not in (None, "") else 0.0
        for k in BOOL:
            r[k] = str(r.get(k, "")).lower() in ("true", "1")
        r["kind"] = str(r["kind"])
        r["sym"] = str(r["sym"])
        r["iv"] = str(r["iv"])
        r["level"] = str(r["level"])
        r["mon"] = r["dt"][:7]
        r["side"] = "买" if str(r["side"]) == "1" else "卖"
    return rows


def block(rows: list[dict]) -> dict:
    n = len(rows)
    if n == 0:
        return {"n": 0}
    rs = [r["R"] for r in rows]
    w = [x for x in rs if x > 0]
    lo = [x for x in rs if x < 0]
    gw, gl = sum(w), -sum(lo)
    sd = st.stdev(rs) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    return {
        "n": n,
        "wr": len(w) / n * 100,
        "avg": st.mean(rs),
        "tot": sum(rs),
        "pf": (gw / gl) if gl else float("inf"),
        "pl": (st.mean(w) / abs(st.mean(lo))) if (w and lo) else float("inf"),
        "hold": st.mean([r["hold_h"] for r in rows]),
        "risk": st.median([r["risk_pct"] for r in rows]),
        "cost": st.median([r["cost_share"] for r in rows]),
        "t": (st.mean(rs) / se) if se > 0 else 0.0,
        "sd": sd,
    }


HDR = ("分组", "n", "胜率%", "均R", "总R", "PF", "盈亏比", "t值", "持仓h", "风险%")
WID = (26, 5, 7, 8, 8, 6, 7, 7, 7, 7)


def show(title: str, groups: dict, min_n: int = 1, sort=True) -> None:
    print(f"\n**{title}**\n")
    print("| " + " | ".join(HDR) + " |")
    print("|" + "---|" * len(HDR))
    items = [(k, block(v)) for k, v in groups.items() if len(v) >= min_n]
    if sort:
        items.sort(key=lambda kv: -kv[1]["avg"])
    for k, s in items:
        print(f'| {k} | {s["n"]} | {s["wr"]:.1f} | {s["avg"]:+.3f} | {s["tot"]:+.1f} | '
              f'{s["pf"]:.2f} | {s["pl"]:.2f} | {s["t"]:+.2f} | {s["hold"]:.1f} | '
              f'{s["risk"]:.2f} |')


def grp(rows, keyfn):
    g = defaultdict(list)
    for r in rows:
        g[keyfn(r)].append(r)
    return g


def uplift(rows: list[dict], flag: str, min_n: int = 12) -> None:
    """同类型内「有标识 vs 无标识」的增量 —— 只在两侧样本都够时输出。"""
    print(f"\n### {flag} 的类型内增量（两侧 n≥{min_n}）\n")
    print("| 类型 | 有-n | 有-均R | 有-胜率% | 无-n | 无-均R | 无-胜率% | 均R差 | t(有) |")
    print("|---|---|---|---|---|---|---|---|---|")
    for kind in KIND_ORDER:
        sel = [r for r in rows if r["kind"] == kind]
        a = [r for r in sel if r[flag]]
        b = [r for r in sel if not r[flag]]
        if len(a) < min_n or len(b) < min_n:
            continue
        sa, sb = block(a), block(b)
        print(f'| {kind} | {sa["n"]} | {sa["avg"]:+.3f} | {sa["wr"]:.1f} | '
              f'{sb["n"]} | {sb["avg"]:+.3f} | {sb["wr"]:.1f} | '
              f'{sa["avg"] - sb["avg"]:+.3f} | {sa["t"]:+.2f} |')
    # 汇总
    allmarked = [r for r in rows if r[flag]]
    none = [r for r in rows if not r[flag]]
    if allmarked and none:
        sa, sb = block(allmarked), block(none)
        print(f'\n**合计**：有 {sa["n"]} 笔 均R {sa["avg"]:+.3f}（t={sa["t"]:+.2f}）；'
              f'无 {sb["n"]} 笔 均R {sb["avg"]:+.3f}（t={sb["t"]:+.2f}）；'
              f'**差 {sa["avg"] - sb["avg"]:+.3f}**')


def month_paired(rows: list[dict], flag: str, min_each: int = 3) -> None:
    """**同月配对**增量 —— 标识子集天然聚集在某些月份，直接比较有 vs 无会把
    「月份效应」误读成「标识效应」。这里只在**同一月份内**比，再对月份等权平均。"""
    by_mon = grp(rows, lambda r: r["mon"])
    diffs = []
    for mon, sel in sorted(by_mon.items()):
        a = [r for r in sel if r[flag]]
        b = [r for r in sel if not r[flag]]
        if len(a) < min_each or len(b) < min_each:
            continue
        diffs.append((mon, len(a), len(b), block(a)["avg"], block(b)["avg"]))
    print(f"\n**{flag} 同月配对（两侧各≥{min_each} 笔的月份才计入）**\n")
    if not diffs:
        print("_没有任何月份两侧样本都够 → 该标识完全被月份绑定，无法分离标识效应_")
        return
    print("| 月份 | 有-n | 无-n | 有-均R | 无-均R | 差 |")
    print("|---|---|---|---|---|---|")
    for mon, na, nb, aa, bb in diffs:
        print(f"| {mon} | {na} | {nb} | {aa:+.3f} | {bb:+.3f} | {aa - bb:+.3f} |")
    d = [x[3] - x[4] for x in diffs]
    print(f"\n**月份等权平均差 = {st.mean(d):+.3f}**（{len(d)} 个月；"
          f"正值说明「有标识」确实更好，负值说明更差）")


def equity(rows: list[dict], name: str) -> None:
    rs = sorted(rows, key=lambda r: r["dt"])
    cum = peak = mdd = 0.0
    for r in rs:
        cum += r["R"]
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    print(f'| {name} | {len(rs)} | {cum:+.1f} | {-mdd:.1f} | '
          f'{cum / abs(mdd) if mdd else float("inf"):.2f} | {cum / len(rs):+.3f} |')


def main() -> int:
    path = sys.argv[1]
    rows = load(path)
    print(f"# 长周期回测后分析\n\n文件 `{path}` · 样本 **{len(rows)}** 笔")
    span = len({r["mon"] for r in rows})
    print(f"覆盖月份数 {span} · 区间 {min(r['dt'] for r in rows)[:10]} → "
          f"{max(r['dt'] for r in rows)[:10]}")

    show("整体", {"全部": rows})
    show("① 每个买卖点类型分别统计", grp(rows, lambda r: r["kind"]))
    show("② 按级别", grp(rows, lambda r: r["level"]))
    show("③ 按周期", grp(rows, lambda r: r["iv"]))
    show("④ 按品种", grp(rows, lambda r: r["sym"]))
    show("⑤ 按方向", grp(rows, lambda r: r["side"]))
    show("⑥ 类型 × 周期", grp(rows, lambda r: f'{r["kind"]}@{r["iv"]}'), min_n=10)
    show("⑦ 按月", grp(rows, lambda r: r["mon"]), sort=False)
    show("⑧ 级别 × 方向", grp(rows, lambda r: f'{r["level"]}-{r["side"]}'))

    print("\n\n## 共振 / 片区标识的增量检验")
    for flag in ("zone_overlap", "zone_confirmed", "resonance", "xtf_match",
                 "provisional"):
        show(f"{flag}：有 vs 无", grp(rows, lambda r, f=flag: "有" if r[f] else "无"))
        uplift(rows, flag)
        month_paired(rows, flag)

    print("\n\n## 资金曲线（按时间顺序累加 R）\n")
    print("| 组合 | n | 总R | 最大回撤R | 总R/回撤 | 每笔均R |")
    print("|---|---|---|---|---|---|")
    equity(rows, "全部信号")
    equity([r for r in rows if r["kind"] not in
            ("buy2", "seg_buy1", "seg_buy2", "seg_sell2")], "剔负期望类型")
    equity([r for r in rows if r["kind"] in
            ("buy3", "sell2", "seg_buy2", "seg_sell3")], "只做 4 个正期望类型")
    equity([r for r in rows if r["level"] == "bi"], "只做笔级")
    equity([r for r in rows if r["level"] == "seg"], "只做段级")
    equity([r for r in rows if r["kind"] == "buy3"], "只做 buy3")
    equity([r for r in rows if r["kind"] == "sell3"], "只做 sell3")

    print("\n\n## 过滤规则（含样本外：时间前 60% / 后 40%）")
    ordered = sorted(rows, key=lambda r: r["dt"])
    cut = ordered[int(len(ordered) * 0.6)]["dt"]
    tr = [r for r in rows if r["dt"] < cut]
    te = [r for r in rows if r["dt"] >= cut]
    print(f"\n切分点 {cut[:10]}")
    RULES = {
        "全部信号": lambda r: True,
        "剔除 buy2/seg_buy1/seg_buy2/seg_sell2": lambda r: r["kind"] not in
        ("buy2", "seg_buy1", "seg_buy2", "seg_sell2"),
        "只留 一/二类 + 段级一三卖": lambda r: r["kind"] in
        ("buy1", "sell1", "sell2", "seg_sell1", "seg_sell3", "seg_buy1",
         "seg_buy2", "seg_buy3"),
        "只做 sell 系列": lambda r: "sell" in r["kind"],
        "只做 buy 系列": lambda r: "buy" in r["kind"],
        "只做笔级": lambda r: r["level"] == "bi",
        "只做段级": lambda r: r["level"] == "seg",
        "只做 15m": lambda r: r["iv"] == "15m",
        "只做 1h": lambda r: r["iv"] == "1h",
        "有片区共窗": lambda r: r["zone_overlap"],
        "有多级别共振": lambda r: r["resonance"],
        "有跨周期共振": lambda r: r["xtf_match"],
        "非暂定(已确认)": lambda r: not r["provisional"],
        "剔负期望类型 + 有片区共窗": lambda r: (
            r["kind"] not in ("buy2", "seg_buy1", "seg_buy2", "seg_sell2")
            and r["zone_overlap"]),
        "剔负期望类型 + 有跨周期共振": lambda r: (
            r["kind"] not in ("buy2", "seg_buy1", "seg_buy2", "seg_sell2")
            and r["xtf_match"]),
        "15m + 剔负期望类型": lambda r: (
            r["iv"] == "15m" and r["kind"] not in
            ("buy2", "seg_buy1", "seg_buy2", "seg_sell2")),
    }
    print("| 规则 | 训练n | 训练均R | 训练t | 测试n | 测试均R | 测试t | 一致 |")
    print("|---|---|---|---|---|---|---|---|")
    for name, fn in RULES.items():
        a, b = block([r for r in tr if fn(r)]), block([r for r in te if fn(r)])
        if a["n"] < 15 or b["n"] < 15:
            continue
        ok = "✔" if (a["avg"] > 0) == (b["avg"] > 0) else "✘"
        print(f'| {name} | {a["n"]} | {a["avg"]:+.3f} | {a["t"]:+.2f} | {b["n"]} | '
              f'{b["avg"]:+.3f} | {b["t"]:+.2f} | {ok} |')

    # ---- 真·样本外选型：**只用训练段**挑「正期望类型」，再看测试段 ----
    print("\n\n## 样本外选型（只用训练段挑类型 → 测测试段）\n")
    print("> 「只做某几个正期望类型」如果是在**全样本**上挑出来的，就是数据窥探。"
          "这里只在训练段挑，再拿去测测试段。\n")
    print("| 训练段入选类型（训练均值>0 且 n≥20） | 训练n | 训练均R | 测试n | 测试均R | 测试t |")
    print("|---|---|---|---|---|---|")
    tr_kind = grp(tr, lambda r: r["kind"])
    picked = [k for k, v in tr_kind.items()
              if len(v) >= 20 and block(v)["avg"] > 0]
    if picked:
        a = block([r for r in tr if r["kind"] in picked])
        b = block([r for r in te if r["kind"] in picked])
        print(f'| {", ".join(sorted(picked))} | {a["n"]} | {a["avg"]:+.3f} | '
              f'{b["n"]} | {b["avg"]:+.3f} | {b["t"]:+.2f} |')
    else:
        print("| _训练段没有任何类型达到 n≥20 且均值为正_ | | | | | |")
    # 反向：训练段负期望类型在测试段是否也负
    bad = [k for k, v in tr_kind.items() if len(v) >= 20 and block(v)["avg"] < 0]
    if bad:
        a = block([r for r in tr if r["kind"] in bad])
        b = block([r for r in te if r["kind"] in bad])
        print(f'\n**训练段负期望类型** {", ".join(sorted(bad))}：'
              f'训练 {a["n"]} 笔 {a["avg"]:+.3f} → 测试 {b["n"]} 笔 **{b["avg"]:+.3f}**'
              f'（t={b["t"]:+.2f}）')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
