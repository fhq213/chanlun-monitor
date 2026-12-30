"""端到端价值验证 v1：**跨级别同步确认**对段级一类买卖点是否有增量。

对应用户流程（2026-10-01 拍板口径）：
  P 级别出现背驰段 Pc（= P 的 `seg_buy1`/`seg_sell1` 事件，段系统、含虚拟段）
  → 标记 Pc 时间范围 → 放大到 Q 级别（P=1h → Q=15m）切片重跑
  → Q 上要出现「≥1 个段中枢」且给出**同向**的段级一类买卖点
  → 回到 P 复核（MACD 面积比仍 < 阈值）

⚠️ **v1 简化（必须写进结论）**：本版把「等 Qc 走出一类买卖点」近似为
   **在 P 信号触发的同一时刻**评估 Q 的状态（即 T1≈T0 的同步确认情形）。
   真正的 T1>T0（延后确认）需要重模拟入场价，留待 v2。
   因此 v1 只能回答「**Q 级别同步给出同向买点**能不能筛掉坏单」。

⚠️ **未来函数控制**：切片范围严格取 `[Pc.start_dt, 信号 dt]`，
   15m 只用到信号触发根为止，**不使用任何之后的数据**。

用法:
  python scripts/analyze_xlevel_confirm.py --symbols BTCUSDT --base 1h --sub 15m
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

BLOB = os.path.join(_ROOT, "data", "backtest", "long_signals.json")
TRADES = os.path.join(_ROOT, "data", "backtest",
                      "trade_rules_trades_20260930_1939_long.csv")
PRE_BARS = 200
BASE_KINDS = ("seg_buy1", "seg_sell1", "seg_buy2", "seg_sell2",
              "seg_buy3", "seg_sell3")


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


def load_trades() -> dict[tuple, float]:
    out = {}
    with open(TRADES, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            out[(r["sym"], r["iv"], r["dt"], r["kind"])] = float(r["R"])
    return out


def welch(a: list[float], b: list[float]) -> tuple[float, float, float]:
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return 0.0, 0.0, (st.mean(a) - st.mean(b) if a and b else 0.0)
    ma, mb = st.mean(a), st.mean(b)
    va, vb = st.variance(a), st.variance(b)
    se = math.sqrt(va / na + vb / nb)
    if se == 0:
        return 0.0, 0.0, ma - mb
    return (ma - mb) / se, 0.0, ma - mb


def run_one(sym: str, base_iv: str, sub_iv: str, n_base: int, n_sub: int,
            sigs: list[dict], trades: dict, lookback: int = 1000) -> list[dict]:
    """**分段建引擎**（不做全序列回放）：每个信号只回看 `lookback` 根，
    建一次引擎取末段（Pc）。成本 = 信号数 × lookback，远低于全量回放 O(n^1.84)。

    ⚠️ 回看窗口起点同样有边界假笔问题，但 Pc 在窗口**末尾**，受影响很小；
       窗口取 1000 根（1h ≈ 42 天）足够覆盖一段。
    """
    b_base = convert_to_raw_bars(load_history(sym, base_iv, n_base), sym, base_iv)
    b_sub = convert_to_raw_bars(load_history(sym, sub_iv, n_sub), sym, sub_iv)
    sub_dts = [b.dt for b in b_sub]

    out = []
    todo = [(int(s["i"]), s) for s in sigs if s["kind"] in BASE_KINDS]
    todo.sort()
    for idx, (i, s) in enumerate(todo):
        if i >= len(b_base):
            continue
        lo_b = max(0, i - lookback)
        try:
            e_base = ChanlunEngine(sym, base_iv, b_base[lo_b:i + 1])
            segs = list(e_base.seg_list)
        except Exception:  # noqa: BLE001
            continue
        if not segs:
            continue
        leave = segs[-1]                       # 末段 = 离开段（含虚拟段）
        p_start, p_end = leave.start_dt, b_base[i].dt

        row = {
            "sym": sym, "base_iv": base_iv, "sub_iv": sub_iv, "kind": s["kind"],
            "dt": s["dt"], "side": int(s["side"]),
            "p_start": p_start.isoformat(), "p_end": p_end.isoformat(),
            "R": trades.get((sym, base_iv, s["dt"], s["kind"])),
            "q_zs": -1, "q_seg": -1, "q_point": False, "q_slice": 0,
        }
        # ---- Q 级别切片：严格 [Pc.start_dt, 信号 dt]（+预热），不看未来 ----
        lo = bisect.bisect_left(sub_dts, p_start)
        hi = bisect.bisect_right(sub_dts, p_end)
        a = max(0, lo - PRE_BARS)
        sl = b_sub[a:hi]
        row["q_slice"] = len(sl)
        if len(sl) >= 60:
            try:
                e = ChanlunEngine(sym, sub_iv, sl)
                row["q_zs"] = len(list(e.seg_zs_list))
                row["q_seg"] = len(list(e.seg_list))
                if s["side"] > 0:
                    bp = e.check_segment_buy_point()
                else:
                    bp = e.check_segment_sell_point()
                row["q_point"] = bool(getattr(bp, "has_signal", False))
            except Exception:  # noqa: BLE001
                pass
        out.append(row)
        print(f"  [{idx + 1}/{len(todo)}] {s['kind']} @ {s['dt'][:16]} · "
              f"Pc {p_start:%m-%d %H:%M}→{p_end:%m-%d %H:%M} · "
              f"切片 {row['q_slice']} 根 · 中枢 {row['q_zs']} · "
              f"同向点 {row['q_point']}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,BNBUSDT")
    ap.add_argument("--base", default="1h")
    ap.add_argument("--sub", default="15m")
    ap.add_argument("--n-base", type=int, default=17520)
    ap.add_argument("--n-sub", type=int, default=35040)
    a = ap.parse_args()

    syms = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    by = load_signals()
    trades = load_trades()

    print("# 跨级别同步确认 · 端到端价值验证 v1\n")
    print(f"基准级别 **{a.base}** → 次级别 **{a.sub}** · 品种 {syms}")
    print(f"config：SEG_MODE={config.SEG_MODE} · SEG_MIN_BI={config.SEG_MIN_BI}"
          f" · SEG_ZS_MIN_SEG={config.SEG_ZS_MIN_SEG}")
    print("\n> ⚠️ v1 简化：把「等 Qc 走出一类买卖点」近似为**同根同步确认**（T1≈T0）；")
    print("> 切片严格取 `[Pc.start_dt, 信号dt]`，**不使用信号之后的任何数据**。\n")

    rows: list[dict] = []
    for sym in syms:
        sigs = by.get((sym, a.base), [])
        bs = [s for s in sigs if s["kind"] in BASE_KINDS]
        if not bs:
            print(f"- {sym} @ {a.base}：无段级信号，跳过")
            continue
        try:
            got = run_one(sym, a.base, a.sub, a.n_base, a.n_sub, sigs, trades)
        except Exception as exc:  # noqa: BLE001
            print(f"- {sym}：异常 {type(exc).__name__}: {exc}")
            continue
        rows.extend(got)
        print(f"- {sym} @ {a.base}：段级信号 {len(bs)} 个 → 成功评估 {len(got)} 个")

    if not rows:
        print("\n❌ 无可用样本")
        return 1

    r_ok = [r for r in rows if r["R"] is not None]
    print(f"\n可用样本（含 R）：**{len(r_ok)}**\n")
    if len(r_ok) < 20:
        print("⚠️ 样本 <20，只能看方向，不能谈显著。\n")

    print("## 1. Q 级别是否给出同步同向段级买卖点\n")
    print("| 组 | n | 胜率% | 均R | 中位R | 总R |")
    print("|---|---|---|---|---|---|")
    for name, sel in (("Q 同步确认 ✅", [r for r in r_ok if r["q_point"]]),
                      ("Q 未确认", [r for r in r_ok if not r["q_point"]])):
        if not sel:
            print(f"| {name} | 0 | - | - | - | - |")
            continue
        rs = [r["R"] for r in sel]
        wr = sum(1 for x in rs if x > 0) / len(rs) * 100
        print(f"| {name} | {len(rs)} | {wr:.1f} | {st.mean(rs):+.3f} | "
              f"{st.median(rs):+.3f} | {sum(rs):+.1f} |")
    A = [r["R"] for r in r_ok if r["q_point"]]
    B = [r["R"] for r in r_ok if not r["q_point"]]
    if len(A) >= 5 and len(B) >= 5:
        t, _, d = welch(A, B)
        print(f"\n- **均R差（确认 − 未确认）＝ {d:+.3f}** · Welch t = **{t:+.2f}** "
              f"{'✅ 方向一致' if d > 0 else '❌ 与预期相反'}"
              f"{'（|t|≥2 显著）' if abs(t) >= 2 else '（|t|<2 噪声内）'}")

    print("\n## 2. Q 级别是否有段中枢（可达性）\n")
    print("| Q 段中枢数 | n | 均R |")
    print("|---|---|---|")
    g = defaultdict(list)
    for r in r_ok:
        k = r["q_zs"] if r["q_zs"] >= 0 else "无切片"
        g[k].append(r["R"])
    for k in sorted(g, key=lambda x: (isinstance(x, str), x)):
        print(f"| {k} | {len(g[k])} | {st.mean(g[k]):+.3f} |")

    print("\n## 3. 按信号类型\n")
    print("| 类型 | n | 确认-n | 确认-均R | 未确认-均R | 差 |")
    print("|---|---|---|---|---|---|")
    for kind in BASE_KINDS:
        sel = [r for r in r_ok if r["kind"] == kind]
        if len(sel) < 4:
            continue
        a1 = [r["R"] for r in sel if r["q_point"]]
        b1 = [r["R"] for r in sel if not r["q_point"]]
        sa = f"{st.mean(a1):+.3f}" if a1 else "-"
        sb = f"{st.mean(b1):+.3f}" if b1 else "-"
        d = f"{st.mean(a1) - st.mean(b1):+.3f}" if (a1 and b1) else "-"
        print(f"| {kind} | {len(sel)} | {len(a1)} | {sa} | {sb} | {d} |")

    print("\n## 4. 覆盖与耗时口径\n")
    print(f"- 切片根数：min {min(r['q_slice'] for r in rows)} · "
          f"中位 {st.median([r['q_slice'] for r in rows]):.0f} · "
          f"max {max(r['q_slice'] for r in rows)}")
    print(f"- 成功建 Q 引擎：{sum(1 for r in rows if r['q_zs'] >= 0)}/{len(rows)}")
    print("\n**方向自检**：`side>0` 时调 `check_segment_buy_point`，`side<0` 调 "
          "`check_segment_sell_point`（脚本内已按 side 分支；若两分支写反，"
          "『确认』组表现会显著变差而非变好）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
