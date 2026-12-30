"""系统归因：从长周期回测的逐笔明细里找出「优质信号」的共同特征。

目的（用户 2026-09-30）：梳理全部已回测信号 → 找优质信号的共同规律 →
输出一份可用于**精简与筛选**的清单（保留哪些 / 剔除哪些 / 依据）。

方法：
  ① 单维扫描：每个特征维度都给 n / 胜率 / 均R / PF / t / 中位持仓
  ② 候选优质特征过**三关**：
     关 1  |t| ≥ 2（不是噪声）
     关 2  训练段 / 测试段**同向**（按时间前 60% / 后 40% 切）
     关 3  同月配对**同号**（在每个自然月内算组间差再平均 ⇒ 剔除月份效应）
  ③ 组合特征：看多个正向特征叠加后是否更强（判断是否冗余）
  ④ 输出保留 / 剔除清单

纪律（前车之鉴，勿删）：
  · 涉及买卖方向的量**必须自带方向自检**（已三次踩符号反）
  · **不得用「持仓期内」窗口做标签**（内生性）—— 本脚本只用固定口径的 R
  · 全部数字来自同一份逐笔 CSV，改口径必须重跑回测
"""
from __future__ import annotations

import csv
import os
import statistics as st
from collections import defaultdict

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRA = os.path.join(_ROOT, "data", "backtest")

F = sorted(f for f in os.listdir(TRA)
           if f.startswith("trade_rules_trades_") and f.endswith("_long.csv"))[-1]
with open(os.path.join(TRA, F), encoding="utf-8-sig") as fh:
    rows = list(csv.DictReader(fh))

for r in rows:
    r["R"] = float(r["R"])
    r["risk_pct"] = float(r["risk_pct"])
    r["atr_pct"] = float(r["atr_pct"])
    r["cost_share"] = float(r["cost_share"])
    r["hold_h"] = float(r["hold_h"])
    r["side"] = int(r["side"])
    r["mon"] = r["dt"][:7]
    r["resonance"] = r["resonance"] == "True"
    r["zone_overlap"] = r["zone_overlap"] == "True"
    r["zone_confirmed"] = r["zone_confirmed"] == "True"
    r["xtf_match"] = r["xtf_match"] == "True"

print(f"文件 {F}\n样本 {len(rows)} 笔  "
      f"跨度 {min(r['dt'] for r in rows)[:7]} ~ {max(r['dt'] for r in rows)[:7]}\n")


# ---------------------------------------------------------------- 统计原语
def block(rs: list[dict]) -> dict:
    n = len(rs)
    if n == 0:
        return {"n": 0}
    vals = [r["R"] for r in rs]
    win = [x for x in vals if x > 0]
    loss = [x for x in vals if x < 0]
    gl = -sum(loss)
    sd = st.stdev(vals) if n > 2 else 0.0
    return {
        "n": n,
        "wr": len(win) / n * 100,
        "avg": st.mean(vals),
        "tot": sum(vals),
        "pf": (sum(win) / gl) if gl else float("inf"),
        "t": (st.mean(vals) / (sd / n ** 0.5)) if sd else 0.0,
        "hold": st.median([r["hold_h"] for r in rs]),
        # ⚠️ 回撤必须按**时间顺序**累计（CSV 里是按品种/周期分组的，直接算会得到无意义的数）
        "dd": _maxdd([r["R"] for r in sorted(rs, key=lambda x: x["dt"])]),
    }


def _maxdd(vals: list[float]) -> float:
    """按逐笔顺序累计的最大回撤（R）。"""
    eq = 0.0
    peak = 0.0
    dd = 0.0
    for v in vals:
        eq += v
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return dd


def grp(key) -> dict:
    g: dict = defaultdict(list)
    for r in rows:
        g[key(r)].append(r)
    return g


CN_KIND = {
    "buy1": "一买", "buy2": "二买", "buy3": "三买",
    "sell1": "一卖", "sell2": "二卖", "sell3": "三卖",
    "seg_buy1": "段一买", "seg_buy2": "段二买", "seg_buy3": "段三买",
    "seg_sell1": "段一卖", "seg_sell2": "段二卖", "seg_sell3": "段三卖",
}


def cn(k: str) -> str:
    """类型标识 → 中文名（未知则原样返回）。"""
    return CN_KIND.get(k, k)


HDR = f'{"分组":<24}{"笔数":>6}{"占比%":>7}{"胜率%":>7}{"均R":>8}{"总R":>8}{"盈利因子":>9}{"t值":>7}{"持仓时":>7}{"回撤R":>7}'


def show(title: str, g: dict, min_n: int = 25) -> list[tuple]:
    print(f"── {title} " + "─" * max(0, 62 - len(title)))
    print(HDR)
    out = []
    for k, sel in sorted(g.items(), key=lambda kv: -block(kv[1])["avg"]):
        b = block(sel)
        if b["n"] < min_n:
            print(f'{str(k):<22}{b["n"]:>6}  (样本不足，跳过)')
            continue
        pf = f'{b["pf"]:.2f}' if b["pf"] != float("inf") else "    ∞"
        print(f'{str(k):<22}{b["n"]:>6}{b["n"]/len(rows)*100:>7.1f}{b["wr"]:>7.1f}'
              f'{b["avg"]:>8.3f}{b["tot"]:>8.1f}{pf:>9}{b["t"]:>7.2f}'
              f'{b["hold"]:>7.1f}{b["dd"]:>7.1f}')
        out.append((k, b))
    print()
    return out


def quintile(field: str, bins: int = 5) -> dict:
    vals = sorted(r[field] for r in rows)
    cuts = [vals[int(len(vals) * i / bins)] for i in range(1, bins)]
    g: dict = defaultdict(list)
    for r in rows:
        idx = sum(1 for c in cuts if r[field] >= c)
        g[f"第{idx + 1}分位"].append(r)
    return g


# ---------------------------------------------------------------- 三关检验
def split_halves() -> tuple[list[dict], list[dict]]:
    s = sorted(rows, key=lambda r: r["dt"])
    k = int(len(s) * 0.6)
    return s[:k], s[k:]


def paired_by_month(flag_fn) -> tuple[int, float, float]:
    """同月配对：每个月内算「命中组 − 未命中组」的均R差，再跨月平均 + t。"""
    diffs = []
    for m in sorted({r["mon"] for r in rows}):
        hit = [r["R"] for r in rows if r["mon"] == m and flag_fn(r)]
        rest = [r["R"] for r in rows if r["mon"] == m and not flag_fn(r)]
        if len(hit) >= 3 and len(rest) >= 3:
            diffs.append(st.mean(hit) - st.mean(rest))
    if len(diffs) < 3:
        return len(diffs), float("nan"), float("nan")
    sd = st.stdev(diffs)
    t = st.mean(diffs) / (sd / len(diffs) ** 0.5) if sd else 0.0
    return len(diffs), st.mean(diffs), t


def three_gate(name: str, flag_fn) -> dict:
    """对二值特征做三关检验（**方向无关**：既认正向特征，也认负向特征）。

    关 1 全样本 |t| ≥ 2
    关 2 训练段与测试段的 (命中−未命中) 差**同号**
    关 3 同月配对差与全样本差**同号**，且 |同月配对 t| ≥ 1.0
    """
    hit = [r for r in rows if flag_fn(r)]
    rest = [r for r in rows if not flag_fn(r)]
    bh, br = block(hit), block(rest)
    tr, te = split_halves()
    a_h = block([r for r in tr if flag_fn(r)])
    a_r = block([r for r in tr if not flag_fn(r)])
    b_h = block([r for r in te if flag_fn(r)])
    b_r = block([r for r in te if not flag_fn(r)])
    nm, pd, pt = paired_by_month(flag_fn)
    d_full = bh["avg"] - br["avg"]
    g1 = abs(bh.get("t", 0)) >= 2
    g2 = False
    if min(a_h["n"], a_r["n"], b_h["n"], b_r["n"]) >= 15:
        da = a_h["avg"] - a_r["avg"]
        db = b_h["avg"] - b_r["avg"]
        g2 = (da > 0) == (db > 0)
    g3 = (nm >= 3 and pd == pd and pt == pt
          and (pd > 0) == (d_full > 0) and abs(pt) >= 1.0)
    return {"name": name, "n": bh["n"], "hit": bh, "rest": br, "d": d_full,
            "train": a_h, "test": b_h, "pm_n": nm, "pm_d": pd, "pm_t": pt,
            "g1": g1, "g2": g2, "g3": g3, "pass": g1 and g2 and g3}


# ================================================================ 输出
print("=" * 76)
print("① 单维扫描")
print("=" * 76)

show("按信号类型", grp(lambda r: cn(r["kind"])))
show("按级别（笔级/段级）", grp(lambda r: {"bi": "笔级", "seg": "段级"}.get(r["level"], r["level"])))
show("按周期", grp(lambda r: {"15m": "15分钟", "1h": "1小时", "4h": "4小时", "5m": "5分钟"}.get(r["iv"], r["iv"])))
show("按买卖方向", grp(lambda r: "买点" if r["side"] == 1 else "卖点"))
show("按置信度", grp(lambda r: r["confidence"] or "(空)"))
show("按结构类型", grp(lambda r: {"trend": "趋势", "consolidation": "盘整"}.get(r["trend_type"], "(空/段级)")))
show("按本级别趋势", grp(lambda r: {"trend": "趋势", "consolidation": "盘整"}.get(r["base_trend"], r["base_trend"])))
show("按本级别移动方向", grp(lambda r: {"down": "下跌", "up": "上涨"}.get(r["base_move"], "(无)")))
show("按同向中枢数", grp(lambda r: r["same_dir_n"] or "(空)"))
show("按同向中枢数（段级口径）", grp(lambda r: r["same_dir_zs"] or "(空)"))
show("按风险距离（由小到大五分位）", quintile("risk_pct"))
show("按波动率（五分位）", quintile("atr_pct"))
show("按成本占比（五分位）", quintile("cost_share"))

print("=" * 76)
print("② 二值标识 · 有三关检验")
print("=" * 76)
GATES = [
    ("片区共窗", lambda r: r["zone_overlap"]),
    ("片区坐实", lambda r: r["zone_confirmed"]),
    ("多级别共振", lambda r: r["resonance"]),
    ("多级别共振（级别=2）", lambda r: r["resonance_level"] == "2"),
    ("跨周期共振", lambda r: r["xtf_match"]),
    ("置信度＝高", lambda r: r["confidence"] == "高"),
    ("段级", lambda r: r["level"] == "seg"),
    ("笔级", lambda r: r["level"] == "bi"),
    ("做多方向", lambda r: r["side"] == 1),
    ("做空方向", lambda r: r["side"] == -1),
    ("15分钟", lambda r: r["iv"] == "15m"),
    ("1小时", lambda r: r["iv"] == "1h"),
    ("结构类型＝趋势", lambda r: r["trend_type"] == "trend"),
    ("结构类型＝盘整", lambda r: r["trend_type"] == "consolidation"),
    ("同向中枢数 ≥2", lambda r: r["same_dir_n"] in ("2", "3", "4")),
    ("笔级 ＋ 15分钟", lambda r: r["level"] == "bi" and r["iv"] == "15m"),
    ("笔级 ＋ 15分钟 ＋ 无共振", lambda r: r["level"] == "bi" and r["iv"] == "15m"
     and not r["resonance"]),
    ("无共振", lambda r: not r["resonance"]),
    ("无共振 且 无片区共窗", lambda r: not r["resonance"] and not r["zone_overlap"]),
    ("小风险（风险距离≤第一分位）", lambda r: r["risk_pct"] <= 1.184),
    ("大风险（风险距离>第四分位）", lambda r: r["risk_pct"] > 1.650),
    ("买点 ＋ 小风险", lambda r: r["side"] == 1 and r["risk_pct"] <= 1.184),
    ("卖点 ＋ 小风险", lambda r: r["side"] == -1 and r["risk_pct"] <= 1.184),
    ("结构类型＝盘整 ＋ 笔级", lambda r: r["level"] == "bi"
     and r["trend_type"] == "consolidation"),
]
res = [three_gate(n, f) for n, f in GATES]
print(f'{"特征":<30}{"笔数":>6}{"有均R":>9}{"无均R":>9}{"差":>8}{"t值":>7}'
      f'{"训练差":>9}{"测试差":>9}{"同月配":>9}{"三关":>8}')
for r in sorted(res, key=lambda x: -x["d"]):
    nm = f'{r["pm_d"]:+.3f}' if r["pm_d"] == r["pm_d"] else "  -"
    da = f'{r["train"]["avg"]:+.3f}' if r["train"]["n"] >= 15 else "   -"
    db = f'{r["test"]["avg"]:+.3f}' if r["test"]["n"] >= 15 else "   -"
    tag = "✔ 正向" if r["pass"] and r["d"] > 0 else (
        "✔ 负向" if r["pass"] else "✘")
    mark = "".join(("1" if r["g1"] else "0", "1" if r["g2"] else "0",
                    "1" if r["g3"] else "0"))
    print(f'{r["name"]:<26}{r["n"]:>5}{r["hit"]["avg"]:>8.3f}{r["rest"]["avg"]:>8.3f}'
          f'{r["d"]:>8.3f}{r["hit"]["t"]:>7.2f}'
          f'{da:>8}{db:>8}{nm:>8}{tag:>6} {mark}')
print("  说明：「持仓时」＝持仓小时数；「三关」栏 ✔ 表示三关全过，括号内 1=第一关、2=第二关、3=第三关（1 通过 / 0 未过）")
print()

# ---------------------------------------------------------------- 方向自检
print("③ 方向自检（一眼看出是否写反）")
"""
⚠️ 判据说明（别再写错）：**不能用「买点 base_move 应为 down」做自检** ——
实测买点 69% down、卖点仅 48% up，因为卖点也大量出现在下跌趋势的反弹中。
真正的自检必须盯**成交价与方向的符号一致性**：止盈单的出场价必然朝信号方向。
"""


def _px(v: str) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return float("nan")


tp = [r for r in rows if r["exit_kind"] == "tp"]
tp_bad = [r for r in tp
          if (_px(r["exit_px"]) - _px(r["entry"])) * r["side"] <= 0]
pos_bad = [r for r in rows
           if r["R"] > 0 and (_px(r["exit_px"]) - _px(r["entry"])) * r["side"] <= 0]
print(f'  ① 止盈单 {len(tp)} 笔：出场价朝不利方向的 = {len(tp_bad)}（应为 0）')
print(f'  ② 盈利单（收益 > 0）{sum(1 for r in rows if r["R"] > 0)} 笔：'
      f'出场价朝不利方向的 = {len(pos_bad)}（应为 0）')
ok = not tp_bad and not pos_bad
print("  ⇒ 方向自检通过" if ok else "  ⇒ ⚠️ 自检未通过：疑似 side 符号写反，先查再读结论")
bm_buy = [r for r in rows if r["side"] == 1 and r["base_move"]]
bm_sell = [r for r in rows if r["side"] == -1 and r["base_move"]]
print(f'  （参考，非断言）买点中本级别方向＝下跌的 '
      f'{sum(1 for r in bm_buy if r["base_move"] == "down")}/{len(bm_buy)}；'
      f'卖点中本级别方向＝上涨的 '
      f'{sum(1 for r in bm_sell if r["base_move"] == "up")}/{len(bm_sell)}')
print()

# ---------------------------------------------------------------- 组合
print("=" * 76)
print("④ 组合特征（看是否冗余 / 是否可叠加）")
print("=" * 76)
COMBOS = [
    ("基线：全部", lambda r: True),
    ("只做卖点", lambda r: r["side"] == -1),
    ("只做买点", lambda r: r["side"] == 1),
    ("只做笔级", lambda r: r["level"] == "bi"),
    ("只做段级", lambda r: r["level"] == "seg"),
    ("只做 1 小时", lambda r: r["iv"] == "1h"),
    ("只做 15 分钟", lambda r: r["iv"] == "15m"),
    ("结构类型＝趋势（仅此环境）", lambda r: r["trend_type"] == "trend"),
    ("同向中枢数 ≥2", lambda r: r["same_dir_n"] in ("2", "3", "4")),
    ("卖点 ＋ 同向中枢≥2", lambda r: r["side"] == -1 and r["same_dir_n"] in ("2", "3", "4")),
    ("笔级 ＋ 15分钟", lambda r: r["level"] == "bi" and r["iv"] == "15m"),
    ("笔级 ＋ 1小时", lambda r: r["level"] == "bi" and r["iv"] == "1h"),
    ("段级 ＋ 1小时", lambda r: r["level"] == "seg" and r["iv"] == "1h"),
    ("段级 ＋ 多级别共振", lambda r: r["level"] == "seg" and r["resonance"]),
    ("笔级 ＋ 多级别共振", lambda r: r["level"] == "bi" and r["resonance"]),
    ("无共振 且 无片区共窗", lambda r: not r["resonance"] and not r["zone_overlap"]),
    ("成本占比最低的 40%", lambda r: r["cost_share"] <= 0.0716),
]
print(HDR)
for name, fn in COMBOS:
    sel = [r for r in rows if fn(r)]
    if len(sel) < 25:
        print(f'{name:<22}{len(sel):>6}  (样本不足)')
        continue
    b = block(sel)
    pf = f'{b["pf"]:.2f}' if b["pf"] != float("inf") else "    ∞"
    print(f'{name:<22}{b["n"]:>6}{b["n"]/len(rows)*100:>7.1f}{b["wr"]:>7.1f}'
          f'{b["avg"]:>8.3f}{b["tot"]:>8.1f}{pf:>9}{b["t"]:>7.2f}'
          f'{b["hold"]:>7.1f}{b["dd"]:>7.1f}')
print()

# ---------------------------------------------------------------- 训练段选型
print("=" * 76)
print("⑤ 训练段选型 → 测试段验证（防止选择性偏差）")
print("=" * 76)
tr, te = split_halves()
tr_kind = defaultdict(list)
for r in tr:
    tr_kind[cn(r["kind"])].append(r)
te_kind = defaultdict(list)
for r in te:
    te_kind[cn(r["kind"])].append(r)
print(f'{"类型":<12}{"训练笔数":>10}{"训练均R":>10}{"训练t值":>9}'
      f'{"测试笔数":>10}{"测试均R":>10}{"测试t值":>9}{"一致":>7}')
for k in sorted(tr_kind, key=lambda x: -block(tr_kind[x])["avg"]):
    a, b = block(tr_kind[k]), block(te_kind.get(k, []))
    if a["n"] < 20:
        continue
    if b["n"] < 20:
        print(f'{k:<14}{a["n"]:>7}{a["avg"]:>9.3f}{a["t"]:>8.2f}'
              f'{b["n"]:>7}     (测试样本不足)')
        continue
    ok = "✔" if (a["avg"] > 0) == (b["avg"] > 0) else "✘"
    print(f'{k:<14}{a["n"]:>7}{a["avg"]:>9.3f}{a["t"]:>8.2f}'
          f'{b["n"]:>7}{b["avg"]:>9.3f}{b["t"]:>8.2f}{ok:>6}')
print()


# ---------------------------------------------------------------- 逐类明细
print("=" * 76)
print("⑥ 各类型完整指标（精简用的主表）")
print("=" * 76)
print(f'{"类型":<12}{"笔数":>6}{"占比%":>7}{"胜率%":>7}{"均R":>8}{"总R":>8}'
      f'{"盈利因子":>8}{"t值":>7}{"盈亏比":>7}{"持仓时":>7}{"回撤R":>7}{"止损%":>7}')
kd = grp(lambda r: cn(r["kind"]))
detail = []
for k, sel in sorted(kd.items(), key=lambda kv: -block(kv[1])["avg"]):
    b = block(sel)
    win = [r["R"] for r in sel if r["R"] > 0]
    loss = [r["R"] for r in sel if r["R"] < 0]
    pl = (st.mean(win) / abs(st.mean(loss))) if win and loss else float("inf")
    sl = sum(1 for r in sel if r["exit_kind"] == "sl") / b["n"] * 100
    pf = f'{b["pf"]:.2f}' if b["pf"] != float("inf") else "    ∞"
    print(f'{k:<14}{b["n"]:>5}{b["n"]/len(rows)*100:>7.1f}{b["wr"]:>7.1f}'
          f'{b["avg"]:>8.3f}{b["tot"]:>8.1f}{pf:>9}{b["t"]:>7.2f}'
          f'{(f"{pl:.2f}" if pl != float("inf") else "inf"):>8}'
          f'{b["hold"]:>7.1f}{b["dd"]:>7.1f}{sl:>7.1f}')
    detail.append((k, b))
print()
print(f'总计 {len(rows)} 笔 | 均R {block(rows)["avg"]:+.3f} | '
      f'盈利因子 {block(rows)["pf"]:.2f} | 总R {block(rows)["tot"]:+.1f} | '
      f'最大回撤 {block(rows)["dd"]:.1f}R')
print()

# ---------------------------------------------------------------- 精简方案
print("=" * 76)
print("⑦ 精简方案：保留组 与 剔除组")
print("=" * 76)


def KEEP(r: dict) -> bool:
    """唯一过三关的正向特征：笔级 × 15m × 无多级别共振。"""
    return r["level"] == "bi" and r["iv"] == "15m" and not r["resonance"]


PLANS = [
    ("基线：全部信号", lambda r: True),
    ("保留组：笔级 × 15分钟 × 无共振", KEEP),
    ("保留组再剔「三买」", lambda r: KEEP(r) and r["kind"] != "buy3"),
    ("其中：再叠小风险", lambda r: KEEP(r) and r["risk_pct"] <= 1.184),
    ("剔除组：不满足保留条件", lambda r: not KEEP(r)),
    ("其中：多级别共振", lambda r: r["resonance"]),
    ("其中：段级（全部）", lambda r: r["level"] == "seg"),
]
print(f'{"方案":<30}{"笔数":>6}{"占比%":>7}{"胜率%":>7}{"均R":>8}{"总R":>8}'
      f'{"盈利因子":>9}{"t值":>7}{"盈亏比":>8}{"持仓时":>7}{"回撤R":>7}{"每1R回撤":>9}')
for name, fn in PLANS:
    sel = [r for r in rows if fn(r)]
    if len(sel) < 20:
        print(f'{name:<30}{len(sel):>6}  (样本不足)')
        continue
    b = block(sel)
    win = [r["R"] for r in sel if r["R"] > 0]
    loss = [r["R"] for r in sel if r["R"] < 0]
    pl = (st.mean(win) / abs(st.mean(loss))) if win and loss else float("inf")
    pf = f'{b["pf"]:.2f}' if b["pf"] != float("inf") else "    ∞"
    eff = f'{b["dd"] / b["tot"]:.1f}' if b["tot"] > 0 else "   -"
    print(f'{name:<30}{b["n"]:>6}{b["n"]/len(rows)*100:>7.1f}{b["wr"]:>7.1f}'
          f'{b["avg"]:>8.3f}{b["tot"]:>8.1f}{pf:>9}{b["t"]:>7.2f}'
          f'{(f"{pl:.2f}" if pl != float("inf") else "inf"):>8}'
          f'{b["hold"]:>7.1f}{b["dd"]:>7.1f}{eff:>8}')
print("  （每1R回撤 = 最大回撤 ÷ 总收益，越小越好；基线约 4.2）")
print()

print("=" * 76)
print("⑧ 按「保留组条件」重新看 12 类（哪些类型在保留组里仍然有效）")
print("=" * 76)
keep = [r for r in rows if KEEP(r)]
kd2 = defaultdict(list)
for r in keep:
    kd2[cn(r["kind"])].append(r)
print(f'{"类型":<12}{"保留组笔数":>12}{"保留组均R":>11}{"保留组t值":>11}'
      f'{"全样本笔数":>11}{"全样本均R":>11}')
allk = grp(lambda r: cn(r["kind"]))
for k in sorted(kd2, key=lambda x: -block(kd2[x])["avg"]):
    b, a = block(kd2[k]), block(allk[k])
    if b["n"] < 20:
        print(f'{k:<14}{b["n"]:>9}  (样本不足)')
        continue
    print(f'{k:<14}{b["n"]:>9}{b["avg"]:>10.3f}{b["t"]:>9.2f}'
          f'{a["n"]:>9}{a["avg"]:>10.3f}')
