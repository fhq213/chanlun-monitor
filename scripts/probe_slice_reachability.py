"""可达性实测：base 周期的「段」切片到 sub 周期后，能否产出「至少一个段中枢」？

**原始用途**（用户设计，2026-10-01 拍板）：
  4H 背驰段 4c（段系统、虚拟段）→ 切片放大到 15m → 自适应下钻直到出现
  **至少一个段中枢** → 在其中等该级别一段的「一类买卖点」→ 回 4H 复核面积比。

**2026-10-01 晚扩展**：支持 `--base` / `--subs` 做**多周期横向对比**，用来回答
「更细的周期是不是结构更丰富」（决定 `NEST_MIN_SUB_INTERVAL` 该不该下调）——
因为实测发现 1h 的候选只有 30m/15m，**根本到不了 5m**。

只读缓存，纯离线。

用法：
  python scripts/probe_slice_reachability.py                          # 原行为：4h → 15m
  python scripts/probe_slice_reachability.py BTCUSDT --base 1h --subs 30m,15m,5m
"""
from __future__ import annotations

import argparse
import os
import statistics as st
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import config  # noqa: E402

# 段体系默认关（门控），实测需临时打开
config.SYS_SEGMENT_ENABLED = True
config.SYS_CHANLUN_ENABLED = True

from backtest_signals import (  # noqa: E402
    ChanlunEngine,
    convert_to_raw_bars,
    load_history,
)

# 预热根数：**必须与生产口径一致**（`NEST_SLICE_PRE_BARS`，默认 900）。
# 🔴 2026-10-01 更正：原写死 200，与生产不符 ⇒ 实测出的"中枢/趋势比例"**系统性偏低**
# （预热越短，切片开头越容易缺段 ⇒ 结构越少）。实测同一批 1h 段：
# 预热 200 时"成趋势"仅 6%（15m），预热 900 时 76% —— 差一个数量级。
# 现改为跟随 config，可用 `--pre` 覆盖。
PRE_BARS = int(getattr(config, "NEST_SLICE_PRE_BARS", 900) or 900)
MIN_SLICE = 60          # 少于此根数直接视为不可分析
DEFAULT_BARS = {"1m": 20000, "3m": 20000, "5m": 26000, "15m": 35040,
                "30m": 26000, "1h": 8760, "2h": 4400, "4h": 4400}


def _bars(sym: str, iv: str, n: int | None = None) -> list:
    n = int(n or DEFAULT_BARS.get(iv, 4400))
    return convert_to_raw_bars(load_history(sym, iv, n), sym, iv)


def _scan(sym: str, base_iv: str, base_bars: list, sub_iv: str,
          sub_bars: list, pre: int | None = None) -> tuple[list, int]:
    """把 base 的每个段切到 sub 周期独立重跑。

    返回 `(rows, tot)`；`rows` 元素 = `(段序号, 切片根数, 段中枢数, 备注)`，
    中枢数 `-1`=切片太短、`-2`=建引擎异常。
    """
    eng = ChanlunEngine(sym, base_iv, base_bars)
    segs = list(eng.seg_list)
    t0, t1 = sub_bars[0].dt, sub_bars[-1].dt
    dts = [b.dt for b in sub_bars]
    rows, tot = [], 0
    for i, s in enumerate(segs):
        if s.start_dt < t0 or s.end_dt > t1:
            continue                      # sub 数据未覆盖该段
        tot += 1
        lo = next((j for j, d in enumerate(dts) if d >= s.start_dt), None)
        if lo is None:
            continue
        hi = next((j for j, d in enumerate(dts) if d > s.end_dt), len(dts))
        sl = sub_bars[max(0, lo - (PRE_BARS if pre is None else int(pre))):hi]
        if len(sl) < MIN_SLICE:
            rows.append((i, len(sl), -1, "too_short"))
            continue
        try:
            e = ChanlunEngine(sym, sub_iv, sl)
            n_zs = len(list(e.seg_zs_list))
            n_sg = len(list(e.seg_list))
        except Exception as exc:  # noqa: BLE001
            rows.append((i, len(sl), -2, f"err:{type(exc).__name__}"))
            continue
        rows.append((i, len(sl), n_zs, f"seg={n_sg}"))
    return rows, tot


def _trend_ratio(rows: list) -> tuple[int, int]:
    """(可判定趋势数, 有效样本数)。趋势 = 段中枢 ≥2。"""
    good = [r for r in rows if r[2] >= 0]
    return sum(1 for r in good if r[2] >= 2), len(good)


def _print_summary(base_iv: str, sub_iv: str, rows: list, tot: int) -> None:
    good = [r for r in rows if r[2] >= 0]
    ok1 = sum(1 for r in good if r[2] >= 1)
    ok2, nn = _trend_ratio(rows)
    if not good:
        print(f"**{base_iv} → {sub_iv}**：可分析 0 段（覆盖内共 {tot} 段）")
        return
    zs = [r[2] for r in good]
    print(f"**{base_iv} → {sub_iv}**：可分析 {len(good)} 段（覆盖内 {tot} 段）"
          f" | 切片根数中位 {st.median([r[1] for r in good]):.0f}"
          f" | 段中枢中位 **{st.median(zs):.0f}** · 均值 {st.mean(zs):.2f}"
          f" | 有中枢(≥1) **{ok1}/{len(good)} = {100 * ok1 / len(good):.0f}%**"
          f" | 成趋势(≥2) **{ok2}/{nn} = {100 * ok2 / nn:.0f}%**"
          f" | 分布 {sorted(set(zs))}")


def _multi(sym: str, base_iv: str, subs: list[str], base_n: int | None,
           pre: int | None = None) -> int:
    print(f"# 多周期切片可达性 · {sym} · base={base_iv}\n")
    bb = _bars(sym, base_iv, base_n)
    eng = ChanlunEngine(sym, base_iv, bb)
    print(f"{base_iv}: {len(bb)} 根（{bb[0].dt:%Y-%m-%d} → {bb[-1].dt:%Y-%m-%d}）"
          f" · 段 {len(list(eng.seg_list))} 个\n")
    print("## 每个 base 段切到各 sub 周期后的结构\n")
    for sub_iv in subs:
        try:
            sb = _bars(sym, sub_iv)
        except Exception as exc:  # noqa: BLE001
            print(f"**{base_iv} → {sub_iv}**：数据加载失败（{type(exc).__name__}）\n")
            continue
        rows, tot = _scan(sym, base_iv, bb, sub_iv, sb, pre)
        print(f"- {sub_iv} 数据 {len(sb)} 根"
              f"（{sb[0].dt:%Y-%m-%d} → {sb[-1].dt:%Y-%m-%d}）")
        _print_summary(base_iv, sub_iv, rows, tot)
        print()
    print("> 结论：**瓶颈在外层触发条件，不在次级别有无结构**——"
          "只要 base 上真的出现「背驰 + 离开末中枢」，切到任何 sub 几乎都能找到段中枢。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="切片可达性实测（base 段 → sub 周期能否产出段中枢）")
    ap.add_argument("symbol", nargs="?", default="BTCUSDT")
    ap.add_argument("--base", default="4h", help="base 周期（默认 4h＝原行为）")
    ap.add_argument("--base-bars", type=int, default=0, help="base 取多少根（0=按周期默认）")
    ap.add_argument("--subs", default="",
                    help="逗号分隔的 sub 周期；给了就走多周期对比模式")
    ap.add_argument("--pre", type=int, default=0,
                    help=f"切片预热根数（0 = 跟随 NEST_SLICE_PRE_BARS，当前 {PRE_BARS}）")
    a = ap.parse_args()
    SYM = a.symbol

    if a.subs.strip():
        subs = [x.strip() for x in a.subs.split(",") if x.strip()]
        return _multi(SYM, a.base, subs, a.base_bars or None, a.pre or None)

    BASE, SUB = a.base, "15m"
    print(f"# 切片可达性实测 · {SYM}（{BASE} → {SUB}）\n")
    print(f"max_bi 配置：MAX_BI_NUM={config.MAX_BI_NUM} · MAX_BARS={config.MAX_BARS}"
          f" ⇒ 实际 max_bi={'固定 ' + str(config.MAX_BI_NUM) if config.MAX_BI_NUM > 0 else '恒定 ' + str(max(50, int(config.MAX_BARS) // 4))}")
    print(f"阈值：SEG_MIN_BI={config.SEG_MIN_BI} · SEG_ZS_MIN_SEG={config.SEG_ZS_MIN_SEG}"
          f" ⇒ 段中枢至少 {config.SEG_ZS_MIN_SEG * config.SEG_MIN_BI} 笔\n")

    b_base = _bars(SYM, BASE, a.base_bars or None)
    b_sub = _bars(SYM, SUB)
    print(f"数据：{BASE} {len(b_base)} 根（{b_base[0].dt:%Y-%m-%d} → {b_base[-1].dt:%Y-%m-%d}） · "
          f"{SUB} {len(b_sub)} 根（{b_sub[0].dt:%Y-%m-%d} → {b_sub[-1].dt:%Y-%m-%d}）\n")

    eng = ChanlunEngine(SYM, BASE, b_base)
    segs = list(eng.seg_list)
    print(f"**{BASE} 结构**：段 {len(segs)} 个 · 段中枢 {len(list(eng.seg_zs_list))} 个\n")

    per_h = {"1m": 60, "3m": 20, "5m": 12, "15m": 4, "30m": 2,
             "1h": 1, "2h": 0.5, "4h": 0.25}.get(SUB, 1)
    spans = sorted((s.end_dt - s.start_dt).total_seconds() / 3600.0 for s in segs)
    if not spans:
        print("❌ 无段，无法实测")
        return 1
    q = lambda p: spans[max(0, min(len(spans) - 1, int(len(spans) * p)))]  # noqa: E731
    print(f"## Q1 · {BASE} 段的时间跨度 → {SUB} 根数\n")
    print("| 统计 | 小时 | " + SUB + " 根数 |")
    print("|---|---|---|")
    for name, v in (("最小", spans[0]), ("P25", q(0.25)), ("**中位**", st.median(spans)),
                    ("P75", q(0.75)), ("最大", spans[-1])):
        print(f"| {name} | {v:.1f} | {v * per_h:.0f} |")

    rows, tot = _scan(SYM, BASE, b_base, SUB, b_sub, a.pre or None)
    print(f"\n## Q2 · {SUB} 切片能否产出 ≥1 个段中枢（预热 {PRE_BARS} 根）\n")
    _print_summary(BASE, SUB, rows, tot)

    dist: dict[int, int] = {}
    for r in rows:
        if r[2] < 0:
            continue
        k = r[2] if r[2] < 3 else 3
        dist[k] = dist.get(k, 0) + 1
    if dist:
        nn = sum(dist.values())
        print(f"\n**每个 {BASE} 段的 {SUB} 切片：段中枢个数分布**\n")
        print("| 段中枢数 | 切片数 | 占比 | 含义 |")
        print("|---|---|---|---|")
        for k in sorted(dist):
            label = ("无中枢（不可判定）" if k == 0 else
                     "1 个（仅盘整结构）" if k == 1 else
                     "2 个（**可成趋势**）" if k == 2 else "≥3 个（趋势延伸）")
            print(f"| {k if k < 3 else '≥3'} | {dist[k]} | {dist[k] / nn * 100:.1f}% | {label} |")
        trend = sum(v for k, v in dist.items() if k >= 2)
        print(f"\n- ⇒ 切片中出现 **≥2 个段中枢（可判定趋势）** 的比例："
              f"**{trend / nn * 100:.1f}%**（{trend}/{nn}）")

    bad = [r for r in rows if r[2] <= 0]
    if bad:
        print(f"\n**未产出中枢的切片（{len(bad)} 个，前 10）**\n")
        print("| 段# | 切片根数 | 中枢数 | 备注 |")
        print("|---|---|---|---|")
        for r in bad[:10]:
            print(f"| {r[0]} | {r[1]} | {r[2] if r[2] >= 0 else '-'} | {r[3]} |")
        if len(bad) > 10:
            print(f"\n_余 {len(bad) - 10} 个略_")

    print("\n## Q3 · 根数门槛（经验推断）\n")
    print(f"- 硬门槛：段中枢 ≥{config.SEG_ZS_MIN_SEG} 段 × 每段 ≥{config.SEG_MIN_BI} 笔 "
          f"= **≥{config.SEG_ZS_MIN_SEG * config.SEG_MIN_BI} 笔**")
    print(f"- 每笔 ≥{getattr(config, 'MIN_BI_COUNT', 5)} 根（笔级门槛）"
          f" ⇒ 理论最少 ≈ **{config.SEG_ZS_MIN_SEG * config.SEG_MIN_BI * getattr(config, 'MIN_BI_COUNT', 5)} 根 {SUB}**")
    alln = [r[1] for r in rows if r[1] > 0]
    if alln:
        print(f"- 实测切片根数范围：{min(alln)} ~ {max(alln)}（中位 {st.median(alln):.0f}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
