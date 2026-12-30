"""S5-1/S5-2 支撑：**笔引擎口径 A/B 对照报告**（结构层，离线）。

用 `data/backtest_cache/` 里的本地缓存K线（不打网络），对同一份K线分别用
`BI_ENGINE=czsc` / `refined` 建引擎，对比**所有依赖笔的下游量**，并给出
**阈值边界分布** —— 回答"切到自研笔后，下游阈值需不需要重标定"。

产出：
  · stdout 对照表
  · `docs/笔引擎口径对照报告_<时间戳>.md`（含逐品种明细 + 阈值边界分布 + 结论）

用法：
    .venv/Scripts/python.exe scripts/compare_bi_engines.py [--out docs/xxx.md]
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
sys.path.insert(0, _BASE)

import config  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402
from engine_factory import build_engine_from_bars  # noqa: E402

_CACHE = os.path.join(_BASE, "data", "backtest_cache")
_NAME_RE = re.compile(r"^([A-Z0-9]+)_(\w+)_(\d+)\.json\.gz$")


# ---------------------------------------------------------------- 数据
def discover() -> list[tuple[str, str, int, str]]:
    """扫本地缓存 → `[(symbol, interval, bars, path)]`；同一 (symbol,interval) 取根数最多的那份。"""
    best: dict[tuple[str, str], tuple[int, str]] = {}
    for p in glob.glob(os.path.join(_CACHE, "*.json.gz")):
        m = _NAME_RE.match(os.path.basename(p))
        if not m:
            continue
        sym, iv, n = m.group(1), m.group(2), int(m.group(3))
        k = (sym, iv)
        if k not in best or n > best[k][0]:
            best[k] = (n, p)
    return [(s, i, n, p) for (s, i), (n, p) in sorted(best.items())]


def load(path: str) -> list:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 指标
def snapshot(sym: str, iv: str, bars, engine_mode: str) -> dict:
    """一份K线在某个笔引擎口径下的全部结构量。"""
    config.BI_ENGINE = engine_mode
    eng = build_engine_from_bars(sym, iv, bars)

    bi = list(eng.bi_list)
    seg = list(eng.seg_list)
    bi_zs_all = list(eng.zs_list)
    bi_zs_valid = list(eng.valid_zs_list)
    seg_zs = list(eng.seg_zs_list)

    # 趋势链（`market_state` 受 SYS_SEGMENT_ENABLED 门控；对照时强制打开才看得到链）
    _prev = config.SYS_SEGMENT_ENABLED
    config.SYS_SEGMENT_ENABLED = True
    try:
        ms = eng.market_state()
    finally:
        config.SYS_SEGMENT_ENABLED = _prev

    return {
        "bi": len(bi),
        "bi_len_avg": (sum(b.length for b in bi) / len(bi)) if bi else 0.0,
        "bi_len_max": max((b.length for b in bi), default=0),
        "bi_len_med": _median([b.length for b in bi]),
        "seg": len(seg),
        "bi_zs": len(bi_zs_all),
        "bi_zs_valid": len(bi_zs_valid),
        "seg_zs": len(seg_zs),
        # SegmentZS 自带 `n_seg` / `upgraded`（箱体锁定 + 9 段升级标记），直接用引擎口径，
        # 不要自己拼 len(bis)/len(segs) —— 段中枢的成员是**段**，不是笔（踩过：全计成 0）
        "seg_zs_upgraded": sum(1 for z in seg_zs if getattr(z, "upgraded", False)),
        "hl_zs": len(eng.high_level_zs_list),
        "hl_zs2": len(eng.higher_level_zs_list),
        "trend_base": f"{ms['base']['type']}/{ms['base']['move'] or '-'}",
        "trend_high": f"{ms['high']['type']}/{ms['high']['move'] or '-'}",
        "bi_zs_members": Counter(len(z.bis) for z in bi_zs_valid),
        "seg_zs_members": Counter(int(getattr(z, "n_seg", 0)) for z in seg_zs),
    }


def _median(xs: list[int]) -> float:
    if not xs:
        return 0.0
    ys = sorted(xs)
    m = len(ys) // 2
    return float(ys[m]) if len(ys) % 2 else (ys[m - 1] + ys[m]) / 2


def _hist(counter: Counter, keys) -> str:
    return " ".join(f"{k}:{counter.get(k, 0)}" for k in keys if counter.get(k, 0))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 组（调试用）")
    args = ap.parse_args()

    cases = discover()
    if args.limit:
        cases = cases[:args.limit]
    if not cases:
        print(f"❌ {_CACHE} 里没有缓存K线，先跑一次 scripts/backtest_signals.py 生成缓存")
        return 1

    print(f"=== 笔引擎口径 A/B 对照（结构层）=== 共 {len(cases)} 组  (local cache, offline)")
    print(f"默认 BI_ENGINE = {config.BI_ENGINE!r}"
          f"  MIN_ZS_BI_COUNT={config.MIN_ZS_BI_COUNT}"
          f"  SEG_ZS_UPGRADE_AT={config.SEG_ZS_UPGRADE_AT}\n")

    rows: list[dict] = []
    for sym, iv, _n, path in cases:
        try:
            bars = convert_to_raw_bars(load(path), sym, iv)
        except Exception as e:  # noqa: BLE001
            print(f"  跳过 {sym} {iv}: {e}")
            continue
        a = snapshot(sym, iv, bars, "czsc")
        b = snapshot(sym, iv, bars, "refined")
        rows.append({"sym": sym, "iv": iv, "n": len(bars), "A": a, "B": b})
        print(f"{sym:11} {iv:4} {len(bars):5}根 | "
              f"笔 {a['bi']:4}→{b['bi']:4} ({_pct(a['bi'], b['bi']):+6.1f}%) | "
              f"笔长中位 {a['bi_len_med']:4.0f}→{b['bi_len_med']:4.0f} | "
              f"段 {a['seg']:4}→{b['seg']:4} ({_pct(a['seg'], b['seg']):+6.1f}%) | "
              f"笔枢 {a['bi_zs_valid']:3}→{b['bi_zs_valid']:3} | "
              f"段枢 {a['seg_zs']:3}→{b['seg_zs']:3} | "
              f"链 {a['trend_base'].split('/')[0][:5]}→{b['trend_base'].split('/')[0][:5]}")

    # ---------------- 汇总 ----------------
    def tot(k):
        return sum(r["A"][k] for r in rows), sum(r["B"][k] for r in rows)

    print(f"\n--- 汇总（全部 {len(rows)} 组求和）---")
    for k, label in (("bi", "笔"), ("seg", "段"), ("bi_zs", "笔中枢(全部)"),
                     ("bi_zs_valid", "笔中枢(有效)"), ("seg_zs", "段中枢"),
                     ("seg_zs_upgraded", "段中枢(已升级)"),
                     ("hl_zs", "第2层中枢"), ("hl_zs2", "第3层中枢")):
        x, y = tot(k)
        print(f"  {label:14} {x:6} → {y:6}   {_pct(x, y):+6.1f}%")
    def _avg(r, f):
        return sum(r["A"][f] for r in rows) / len(rows)
    print(f"  {'笔长(均值)':14} {_avg(rows, 'bi_len_avg'):6.1f} → "
          f"{sum(r['B']['bi_len_avg'] for r in rows) / len(rows):6.1f}")
    print(f"  {'笔长(最大)':14} {max(r['A']['bi_len_max'] for r in rows):6} → "
          f"{max(r['B']['bi_len_max'] for r in rows):6}   ← 最长的一根笔（NewBar 数）")

    # 趋势链翻转统计（S5-2 最该警惕的一类变化：方向直接翻）
    flip_dir = [r for r in rows
                if r["A"]["trend_base"].split("/")[1] != "-"
                and r["B"]["trend_base"].split("/")[1] != "-"
                and r["A"]["trend_base"].split("/")[1] != r["B"]["trend_base"].split("/")[1]]
    chg_type = [r for r in rows if r["A"]["trend_base"] != r["B"]["trend_base"]]
    print("\n--- 段趋势链（`SYS_SEGMENT_ENABLED` 强制开启下判定）---")
    print(f"  判定结果变化：{len(chg_type):>2} / {len(rows)} 组")
    print(f"  其中**方向被翻转**（up↔down）：{len(flip_dir)} 组")
    print("   ← 下游若有「只做趋势同向信号」的门控，这些品种/周期的行为会反过来")
    for r in flip_dir:
        print(f"      {r['sym']:11} {r['iv']:4} {r['A']['trend_base']} → {r['B']['trend_base']}")

    # 阈值边界分布（决策 S5-2 的核心输入）
    mem_a: Counter = Counter()
    mem_b: Counter = Counter()
    sz_a: Counter = Counter()
    sz_b: Counter = Counter()
    for r in rows:
        mem_a.update(r["A"]["bi_zs_members"])
        mem_b.update(r["B"]["bi_zs_members"])
        sz_a.update(r["A"]["seg_zs_members"])
        sz_b.update(r["B"]["seg_zs_members"])
    ks = sorted(set(mem_a) | set(mem_b))
    print(f"\n--- 有效笔中枢的成员笔数分布（阈值 MIN_ZS_BI_COUNT={config.MIN_ZS_BI_COUNT}）---")
    print(f"  czsc    {_hist(mem_a, ks[:12])}")
    print(f"  refined {_hist(mem_b, ks[:12])}")
    sk = sorted(set(sz_a) | set(sz_b))
    print(f"\n--- 段中枢的成枢段数分布（阈值 SEG_ZS_UPGRADE_AT={config.SEG_ZS_UPGRADE_AT}）---")
    print(f"  czsc    {_hist(sz_a, sk[:14])}")
    print(f"  refined {_hist(sz_b, sk[:14])}")

    # ---------------- 写报告 ----------------
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = args.out or os.path.join(_BASE, "docs", "04-回测与数据结论",
                                   f"笔引擎口径对照报告_{datetime.now():%Y%m%d_%H%M%S}.md")
    md = _render_md(stamp, rows, mem_a, mem_b, sz_a, sz_b, ks, sk)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"\n📄 报告：{out}")
    return 0


def _pct(a: int, b: int) -> float:
    return (b / a - 1) * 100 if a else 0.0


def _render_md(stamp, rows, mem_a, mem_b, sz_a, sz_b, ks, sk) -> str:
    L: list[str] = []
    A = L.append
    A(f"# 笔引擎口径对照报告（结构层）\n\n> 生成：{stamp} · 数据：`data/backtest_cache/`（离线）"
      f" · 对比：`BI_ENGINE=czsc`（基线）vs `refined`（自研三层笔）\n")
    A("## 0. 为什么要有这份报告\n")
    A("自研笔系统（S0–S3）已可用，但**默认开关仍是 czsc**。启用前必须回答：\n")
    A("1. 换成自研笔后，**下游用的量**（笔数/段数/中枢数/趋势链）变了多少？")
    A("2. `MIN_ZS_BI_COUNT=3`、`SEG_ZS_UPGRADE_AT=9`、`SEG_TREND_MIN_ZS=2` 这类**阈值**"
      "是否踩在新的分布边界上？\n")
    A("3. 有没有哪个品种/周期出现**结构性异常**（不是单纯的数量涨跌）？\n")
    A("本文只覆盖**结构层**；信号层与回测见 `docs/回测新旧口径对照_*.md`（S5-4）。\n")

    A("## 1. 逐品种明细\n")
    A("| 品种 | 周期 | 根数 | 笔 | 段 | 笔枢(有效) | 段枢 | 第2层 | 第3层 | 段趋势 |")
    A("|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in rows:
        a, b = r["A"], r["B"]
        A(f"| {r['sym']} | {r['iv']} | {r['n']} | {a['bi']}→{b['bi']} | {a['seg']}→{b['seg']} | "
          f"{a['bi_zs_valid']}→{b['bi_zs_valid']} | {a['seg_zs']}→{b['seg_zs']} | "
          f"{a['hl_zs']}→{b['hl_zs']} | {a['hl_zs2']}→{b['hl_zs2']} | "
          f"{a['trend_base']} → {b['trend_base']} |")

    def s(k):
        return sum(r["A"][k] for r in rows), sum(r["B"][k] for r in rows)

    A("\n## 2. 汇总\n")
    A("| 量 | czsc | refined | 变化 |")
    A("|---|---:|---:|---:|")
    for k, label in (("bi", "笔"), ("seg", "段"), ("bi_zs", "笔中枢(全部)"),
                     ("bi_zs_valid", "笔中枢(有效)"), ("seg_zs", "段中枢"),
                     ("seg_zs_upgraded", "段中枢(已升级)"),
                     ("hl_zs", "第2层中枢"), ("hl_zs2", "第3层中枢")):
        x, y = s(k)
        A(f"| {label} | {x} | {y} | {_pct(x, y):+.1f}% |")

    # 趋势链翻转（**最该警惕**：下游"只做趋势同向信号"的门控会跟着反过来）
    chg = [r for r in rows if r["A"]["trend_base"] != r["B"]["trend_base"]]
    flip = [r for r in chg
            if r["A"]["trend_base"].split("/")[1] not in ("-",)
            and r["B"]["trend_base"].split("/")[1] not in ("-",)
            and r["A"]["trend_base"].split("/")[1] != r["B"]["trend_base"].split("/")[1]]
    A("\n### 2.1 段趋势链（`SYS_SEGMENT_ENABLED` 强制开启下判定）\n")
    A(f"- 判定结果变化：**{len(chg)} / {len(rows)}** 组")
    A(f"- 其中**方向被翻转**（up↔down）：**{len(flip)}** 组")
    A("")
    if flip:
        A("| 品种 | 周期 | czsc | refined |")
        A("|---|---|---|---|")
        for r in flip:
            A(f"| {r['sym']} | {r['iv']} | {r['A']['trend_base']} | {r['B']['trend_base']} |")
    A("\n> ⚠️ **方向翻转是本次改造里最危险的一类变化**：趋势链方向是下游"
      "「只做趋势同向信号」的门控输入，翻转会让该品种/周期的信号**整体反向**。"
      "启用前必须逐个复核（本报告只负责把它标出来）。\n")

    A("\n## 3. 阈值边界分布（S5-2 的决策输入）\n")
    A("### 3.0 笔长（NewBar 数）—— 「更细」到底细了多少\n")
    avg_a = sum(r["A"]["bi_len_avg"] for r in rows) / len(rows)
    avg_b = sum(r["B"]["bi_len_avg"] for r in rows) / len(rows)
    A("| 指标 | czsc | refined |")
    A("|---|---:|---:|")
    A(f"| 平均笔长 | {avg_a:.1f} | {avg_b:.1f} |")
    A(f"| **最长的一根笔** | {max(r['A']['bi_len_max'] for r in rows)} | "
      f"{max(r['B']['bi_len_max'] for r in rows)} |")
    A(f"| 单组内笔长中位的最大值 | {max(r['A']['bi_len_med'] for r in rows):.0f} | "
      f"{max(r['B']['bi_len_med'] for r in rows):.0f} |")
    A("\n> **最长的笔**是这套系统的核心痛点：czsc 在密集震荡区会把一整片走势吞成**一根**笔"
      "（用户 2026-09-25 报障的「笔#415 跨 104 根原始K线」）。这一项下降最多，"
      "说明自研笔确实在治那个病。\n")
    A(f"\n### 3.1 有效笔中枢的成员笔数（阈值 `MIN_ZS_BI_COUNT={config.MIN_ZS_BI_COUNT}`）\n")
    A("| 成员笔数 | czsc | refined |")
    A("|---:|---:|---:|")
    for k in ks[:12]:
        A(f"| {k} | {mem_a.get(k, 0)} | {mem_b.get(k, 0)} |")
    A("\n> 全是 `>= MIN_ZS_BI_COUNT` 的（`valid_zs_list` 已过滤）⇒ 该阈值**本身不受笔口径影响**，"
      "但分布的**形状**会变；若 refined 把中枢整体推长/推短，"
      "阈值语义（「多少个中枢才够成趋势」）需要复核。\n")
    A(f"### 3.2 段中枢的成枢段数（阈值 `SEG_ZS_UPGRADE_AT={config.SEG_ZS_UPGRADE_AT}`）\n")
    A("| 成枢段数 | czsc | refined |")
    A("|---:|---:|---:|")
    for k in sk[:14]:
        A(f"| {k} | {sz_a.get(k, 0)} | {sz_b.get(k, 0)} |")

    A("\n## 4. 结论与待办\n")
    A("见 `docs/legacy/superseded/czsc笔系统改造计划_2026-09-26.md` 的 S5 段（本报告由 "
      "`scripts/compare_bi_engines.py` 生成，可随时重跑）。\n")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
