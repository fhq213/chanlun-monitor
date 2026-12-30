"""端到端价值验证 v2：**延后确认**（等 Qc 走出一类买卖点）对 P 级段点是否有增量。

用户流程（2026-10-01 拍板）：
  P 级出现背驰段 Pc（= P 的段级信号，段系统含虚拟段）
  → 标记 Pc 时间范围 → 放大到 Q 级（1h→15m）切片
  → Q 上出现「≥1 个段中枢」 → **等 Q 走出一类买卖点** → 回 P 复核（面积比）

v1 结论：**同步确认（T1≈T0）在 62 个样本里命中 0 个** ⇒ 必须延后确认。本版即 v2。

判定（每个 P 信号，T0 = 信号触发根）：
  Q 切片 = `[Pc.start_dt − 900根预热, T0 + W根]`（预热 > `_SEG_REPLAY_WARMUP=500`）
  在切片上逐根回放收集 **15m 全部段级买卖点**（`panels.data._replay_seg_point_history`）
  → 按 (div_type, anchor) 去重取最早落点
  → 筛「落点 > T0」且**同向**（P 为买则 Q 须 seg_buy*，反之 seg_sell*）
  → 存在 ⇒ S5 通过，T1 = 最早落点

⚠️ 两个必须写进结论的局限：
  ① **R 仍是 T0 入场的**（沿用既有回测逐笔 R），不是 T1 入场 ⇒ 本版只回答
     「**能不能筛掉坏单**」，不回答「延后入场收益」。要后者需重模拟入场价。
  ② 严格意义上的「等 **15c** 走出买点」应只认**一类点**；本版主口径如此，
     另给「放宽到任意段点」的敏感性。

用法: python scripts/analyze_xlevel_confirm_v2.py --symbols BTCUSDT,ETHUSDT,BNBUSDT
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import os
import statistics as st
import sys
from collections import defaultdict
from datetime import timedelta

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import config  # noqa: E402

config.SYS_SEGMENT_ENABLED = True
config.SYS_CHANLUN_ENABLED = True

from backtest_signals import (  # noqa: E402
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)

from panels.data import _replay_seg_point_history  # noqa: E402

BLOB = os.path.join(_ROOT, "data", "backtest", "long_signals.json")
TRADES = os.path.join(_ROOT, "data", "backtest",
                      "trade_rules_trades_20260930_1939_long.csv")
PRE_BARS = 900          # > _SEG_REPLAY_WARMUP(500)，保证 T0 远离预热区
BASE_KINDS = ("seg_buy1", "seg_sell1", "seg_buy2", "seg_sell2",
              "seg_buy3", "seg_sell3")
FIRST_KINDS = ("seg_buy1", "seg_sell1")


def load_signals() -> dict[tuple[str, str], list[dict]]:
    with open(BLOB, encoding="utf-8") as f:
        data = json.load(f)
    by: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for run in data.get("runs", []):
        for s in run.get("signals", []):
            by[(s["sym"], s["iv"])].append(s)
    for v in by.values():
        v.sort(key=lambda x: x["i"])
    return by


def load_trades() -> dict[tuple, tuple[float, float]]:
    """返回 (R, bars_held)。bars_held 用于判断 T1 是否落在**持仓期内**。"""
    out = {}
    with open(TRADES, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out[(r["sym"], r["iv"], r["dt"], r["kind"])] = (
                float(r["R"]), float(r.get("bars_held") or 0))
    return out


def welch(a: list[float], b: list[float]) -> tuple[float, float]:
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return 0.0, (st.mean(a) - st.mean(b) if a and b else 0.0)
    ma, mb = st.mean(a), st.mean(b)
    va, vb = st.variance(a), st.variance(b)
    se = math.sqrt(va / na + vb / nb)
    if se == 0:
        return 0.0, ma - mb
    return (ma - mb) / se, ma - mb


def _parse_dt(s):
    """`bar_dt` 是字符串（"%Y-%m-%d %H:%M:%S"），必须转 datetime 才能与 bars 比较。"""
    from datetime import datetime as _d
    if not s:
        return None
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return _d.strptime(str(s), f)
        except ValueError:
            continue
    return None


def is_buy_kind(k: str) -> bool:
    return "buy" in k


def run_one(sym: str, base_iv: str, sub_iv: str, n_base: int, n_sub: int,
            sigs: list[dict], trades: dict, w_bars: int,
            lookback: int = 1000) -> list[dict]:
    b_base = convert_to_raw_bars(load_history(sym, base_iv, n_base), sym, base_iv)
    b_sub = convert_to_raw_bars(load_history(sym, sub_iv, n_sub), sym, sub_iv)
    sub_dts = [b.dt for b in b_sub]

    todo = sorted((int(s["i"]), s) for s in sigs if s["kind"] in BASE_KINDS)
    out = []
    for idx, (i, s) in enumerate(todo):
        if i >= len(b_base):
            continue
        try:
            e_base = ChanlunEngine(sym, base_iv, b_base[max(0, i - lookback):i + 1])
            segs = list(e_base.seg_list)
        except Exception:  # noqa: BLE001
            continue
        if not segs:
            continue
        p_start = segs[-1].start_dt
        t0 = b_base[i].dt
        _tr = trades.get((sym, base_iv, s["dt"], s["kind"]))
        row = {
            "sym": sym, "kind": s["kind"], "dt": s["dt"], "side": int(s["side"]),
            "p_start": p_start.isoformat(),
            "R": _tr[0] if _tr else None,
            "bars_held": _tr[1] if _tr else None,
            "s5_first": False, "s5_any": False, "t1": None, "lag_bars": None,
            "q_kind": None, "in_hold": None,
            "q_zs": -1, "q_slice": 0,
        }
        lo = bisect.bisect_left(sub_dts, p_start)
        hi = bisect.bisect_right(sub_dts, t0 + timedelta(minutes=(w_bars * 15)))
        a = max(0, lo - PRE_BARS)
        sl = b_sub[a:hi]
        row["q_slice"] = len(sl)
        if len(sl) > 600:                      # 必须长于 warmup
            try:
                pts = _replay_seg_point_history(sym, sub_iv, sl)
            except Exception:  # noqa: BLE001
                pts = []
            uniq: dict[tuple, object] = {}
            for p in pts:
                k = (p.get("div_type"), p.get("anchor"))
                bd = _parse_dt(p.get("bar_dt"))
                if bd is None:
                    continue
                if k not in uniq or bd < uniq[k]:
                    uniq[k] = bd
            want_buy = s["side"] > 0
            c_first, c_any = [], []
            for (k, _anchor), bd in uniq.items():
                if bd <= t0:
                    continue
                if is_buy_kind(k) != want_buy:
                    continue
                c_any.append((bd, k))
                if k in FIRST_KINDS:
                    c_first.append(bd)
            row["s5_any"] = bool(c_any)
            row["s5_first"] = bool(c_first)
            if c_any:
                t1, k1 = min(c_any, key=lambda x: x[0])
                row["t1"] = t1.isoformat()
                row["q_kind"] = k1
                j = bisect.bisect_right(sub_dts, t1)
                lag = max(0, j - bisect.bisect_right(sub_dts, t0))
                row["lag_bars"] = lag
                # T1 是否落在**该笔交易的持仓期内** —— 决定该标签对它有无决策价值
                if row.get("bars_held"):
                    row["in_hold"] = lag <= row["bars_held"]
            # Q 段中枢数（在 T0+W 时刻的切片上）
            try:
                qe = ChanlunEngine(sym, sub_iv, sl)
                row["q_zs"] = len(list(qe.seg_zs_list))
            except Exception:  # noqa: BLE001
                pass
        out.append(row)
        print(f"  [{idx + 1}/{len(todo)}] {s['kind']} @ {s['dt'][:16]} · "
              f"切片 {row['q_slice']} · 中枢 {row['q_zs']} · "
              f"S5一类={row['s5_first']} 任意={row['s5_any']} "
              f"lag={row['lag_bars']}", flush=True)
    return out


def block(rows: list[dict]) -> dict:
    rs = [r for r in rows if r["R"] is not None]
    if not rs:
        return {"n": 0}
    v = [r["R"] for r in rs]
    return {"n": len(v), "wr": sum(1 for x in v if x > 0) / len(v) * 100,
            "avg": st.mean(v), "med": st.median(v), "tot": sum(v)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,BNBUSDT,XAUTUSDT")
    ap.add_argument("--base", default="1h")
    ap.add_argument("--sub", default="15m")
    ap.add_argument("--w", type=int, default=500, help="延后确认窗口（15m 根数）")
    ap.add_argument("--n-base", type=int, default=17520)
    ap.add_argument("--n-sub", type=int, default=35040)
    a = ap.parse_args()

    syms = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    by = load_signals()
    trades = load_trades()

    print("# 跨级别**延后确认** · 端到端价值验证 v2\n")
    print(f"基准 **{a.base}** → 次级别 **{a.sub}** · 延后窗口 W=**{a.w}** 根 15m"
          f"（≈{a.w * 15 / 60 / 24:.1f} 天）· 品种 {syms}")
    print(f"config：SEG_MODE={config.SEG_MODE} · 预热 {PRE_BARS} 根（> warmup 500）\n")
    print("> ⚠️ R 仍是 **T0 入场**的既有逐笔 R ⇒ 本版只答「**能否筛掉坏单**」，")
    print("> 不答「延后入场收益」（那需重模拟入场价）。\n")

    rows: list[dict] = []
    for sym in syms:
        sigs = by.get((sym, a.base), [])
        if not any(s["kind"] in BASE_KINDS for s in sigs):
            print(f"- {sym}：无段级信号，跳过")
            continue
        try:
            got = run_one(sym, a.base, a.sub, a.n_base, a.n_sub, sigs, trades, a.w)
        except Exception as exc:  # noqa: BLE001
            print(f"- {sym}：异常 {type(exc).__name__}: {exc}")
            continue
        rows.extend(got)
        print(f"- {sym}：评估 {len(got)} 个")

    if not rows:
        print("\n❌ 无样本")
        return 1

    ok = [r for r in rows if r["R"] is not None]
    print(f"\n可用样本（含 R）：**{len(ok)}**\n")

    for flag, label in (("s5_first", "Q 走出一类买卖点（严格口径）"),
                        ("s5_any", "Q 走出任意段级买卖点（放宽）")):
        A = [r["R"] for r in ok if r[flag]]
        B = [r["R"] for r in ok if not r[flag]]
        ba, bb = block([r for r in ok if r[flag]]), block([r for r in ok if not r[flag]])
        print(f"## {label}\n")
        print("| 组 | n | 胜率% | 均R | 中位R | 总R |")
        print("|---|---|---|---|---|---|")
        print(f"| S5 通过 | {ba.get('n', 0)} | {ba.get('wr', 0):.1f} | "
              f"{ba.get('avg', 0):+.3f} | {ba.get('med', 0):+.3f} | {ba.get('tot', 0):+.1f} |")
        print(f"| S5 未通过 | {bb.get('n', 0)} | {bb.get('wr', 0):.1f} | "
              f"{bb.get('avg', 0):+.3f} | {bb.get('med', 0):+.3f} | {bb.get('tot', 0):+.1f} |")
        if len(A) >= 5 and len(B) >= 5:
            t, d = welch(A, B)
            print(f"\n- **均R差（通过 − 未通过）＝ {d:+.3f}** · Welch t = **{t:+.2f}** "
                  f"{'✅ 方向一致' if d > 0 else '❌ 与预期相反'}"
                  f"{'（|t|≥2 显著）' if abs(t) >= 2 else '（|t|<2 噪声内）'}")
            print(f"- 覆盖率（S5 通过占比）= {len(A) / (len(A) + len(B)) * 100:.1f}%")
        else:
            print(f"\n- ⚠️ 一侧样本不足（通过 {len(A)} / 未通过 {len(B)}），无法比较")
        print()

    print("## 延后确认的时滞（S5 通过者）\n")
    lags = [r["lag_bars"] for r in ok if r["lag_bars"] is not None]
    if lags:
        lags.sort()
        print(f"- n={len(lags)} · 中位 **{st.median(lags):.0f} 根 15m**"
              f"（≈{st.median(lags) * 15 / 60:.1f} 小时）· "
              f"P25 {lags[len(lags) // 4]} · P75 {lags[len(lags) * 3 // 4]} · max {lags[-1]}")
    else:
        print("- 无")

    print("\n## 按信号类型（严格口径）\n")
    print("| 类型 | n | 通过-n | 通过-均R | 未通过-均R | 差 |")
    print("|---|---|---|---|---|---|")
    for kind in BASE_KINDS:
        sel = [r for r in ok if r["kind"] == kind]
        if len(sel) < 4:
            continue
        a1 = [r["R"] for r in sel if r["s5_first"]]
        b1 = [r["R"] for r in sel if not r["s5_first"]]
        print(f"| {kind} | {len(sel)} | {len(a1)} | "
              f"{st.mean(a1):+.3f} | {st.mean(b1):+.3f} | "
              f"{st.mean(a1) - st.mean(b1):+.3f} |"
              if (a1 and b1) else
              f"| {kind} | {len(sel)} | {len(a1)} | - | - | - |")

    print("\n## 方向自检\n")
    bad = [r for r in rows
           if r["q_kind"] and (is_buy_kind(r["q_kind"]) != (r["side"] > 0))]
    print(f"- 匹配到的 Q 点方向与 P 不一致的：**{len(bad)}** 个"
          f" → {'✅ 通过' if not bad else '❌ 有反转，结论不可用'}")
    print("- 说明：筛选条件为 `is_buy_kind(Q点) == (P.side>0)`；"
          "若该表达式写反，`S5 通过` 组会系统性**变差**而非变好。")

    print("\n## ⚠️ T1 是否落在持仓期内（决定该标签对本笔有无决策价值）\n")
    ih = [r for r in ok if r.get("in_hold") is not None]
    if ih:
        inside = [r for r in ih if r["in_hold"]]
        outside = [r for r in ih if not r["in_hold"]]
        print(f"- 有 T1 且可比的样本：{len(ih)}")
        print(f"- **T1 在持仓期内**：{len(inside)} 个（{len(inside) / len(ih) * 100:.1f}%）"
              f"—— 该标签对本笔有决策价值")
        for nm, sel in (("持仓期内", inside), ("持仓期外", outside)):
            if sel:
                v = [r["R"] for r in sel if r["R"] is not None]
                if v:
                    print(f"  - {nm}：n={len(v)} 均R {st.mean(v):+.3f}")
        hold = [r["bars_held"] for r in ih if r["bars_held"]]
        lag = [r["lag_bars"] for r in ih if r["lag_bars"] is not None]
        if hold and lag:
            print(f"\n- 持仓根数中位 **{st.median(hold):.0f}** 根 15m"
                  f" vs T1 时滞中位 **{st.median(lag):.0f}** 根")
            print("  ⇒ 若时滞 ≫ 持仓，则该标签**只对手之后的交易有意义**，"
                  "不能用来解释本笔盈亏。")
    else:
        print("- 无可用样本")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
