"""数据体检：**异常跳空检测**（除权 / 拆分 / 发行方调整）。

## 为什么需要它

长期记忆里挂了一条「🔴 零复权 + 默认标的 SOXLUSDT ⇒ 除权跳空被当真实下跌段。**验收阻断项，未修**」。
2026-10-01 核实（AllTick 官方文档 + 代码 + 实测）**推翻了这个定性**：

| 原判断 | 事实 |
|---|---|
| 零复权是项目配置疏漏 | ❌ `adjust_type` **只对「股票类 code」有效**；本项目只走 `quote-b-api`（**加密货币通道**）⇒ 该参数**无操作** |
| 改参数即可修 | ❌ AllTick 文档：**"目前仅支持 0"** ⇒ **改不了**（API 硬限制） |
| 已造成实际污染 | ❌ 实测 7 标的 4h 缓存范围内**零个** `|ret|>25%` 的根 |

**但风险不是零**：代币化股票（`SOXLBUSDT`/`KORUBUSDT`/`NVDA*`/`BABA*`）的**发行方**可能
在分红/拆分时调整代币价值 —— 这与 `adjust_type` 无关，**API 层无法规避**。

⇒ 正确做法不是"修"，而是**把它变成可观测**：定期跑本脚本，一旦出现台阶式跳空立刻发现，
而不是让它静默污染缠论结构（一个 -80% 的假跳空会被当成"真实下跌段"，进而生成假背驰/假买点）。

## 用法

```bash
python scripts/probe_price_gaps.py                    # 扫全部缓存标的
python scripts/probe_price_gaps.py --threshold 0.20   # 更敏感
python scripts/probe_price_gaps.py --symbols SOXLBUSDT,KORUBUSDT
```

**建议时点**：新拉历史数据之后 / 开新一轮回测之前（可配合 `docs/memory/10-回测约束.md`）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import re
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

CACHE_DIR = os.path.join(_ROOT, "data", "backtest_cache")

# 代币化股票（跟随股市，理论上有发行方调整风险）；其余按加密原生处理
TOKENIZED_EQUITY_HINTS = ("SOXL", "KORU", "NVDA", "BABA", "TSLA", "AAPL", "SPY", "QQQ")


def _kind(sym: str) -> str:
    base = sym.upper().replace("USDT", "")
    return "代币化股票" if any(h in base for h in TOKENIZED_EQUITY_HINTS) else "加密原生"


def _scan_cache() -> dict[tuple[str, str], str]:
    """{(symbol, interval): 该组合下**最大根数**的缓存文件}。"""
    best: dict[tuple[str, str], tuple[int, str]] = {}
    if not os.path.isdir(CACHE_DIR):
        return {}
    pat = re.compile(r"^(.+?)_(.+?)_(\d+)\.json\.gz$")
    for fn in os.listdir(CACHE_DIR):
        m = pat.match(fn)
        if not m:
            continue
        sym, iv, n = m.group(1), m.group(2), int(m.group(3))
        key = (sym, iv)
        if key not in best or n > best[key][0]:
            best[key] = (n, os.path.join(CACHE_DIR, fn))
    return {k: v[1] for k, v in best.items()}


def _returns(path: str):
    """产出 (ts, prev_close, close, ret)。"""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        ks = json.load(f)
    out = []
    for i in range(1, len(ks)):
        try:
            p0, p1 = float(ks[i - 1][4]), float(ks[i][4])
        except (TypeError, ValueError, IndexError):
            continue
        if p0 > 0:
            out.append((ks[i][0], p0, p1, (p1 - p0) / p0))
    return len(ks), out


def _ts(t) -> str:
    """时间戳(ms) → `YYYY-MM-DD HH:MM`（UTC）。

    用 `fromtimestamp(..., timezone.utc)` 而非已弃用的 `utcfromtimestamp`
    （后者在 3.12+ 发 DeprecationWarning）。
    """
    try:
        return dt.datetime.fromtimestamp(
            int(t) / 1000, dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return str(t)


def main() -> int:
    ap = argparse.ArgumentParser()
    # ⚠️ 每个 `help=` 都会被 argparse 拿去 `% params` 展开 ⇒ **裸 `%` 必须写成 `%%`**，
    #    否则 `--help`（以及任何带该参数的调用）会抛
    #    "ValueError: unsupported format character"（2026-10-01 实测踩过）。
    ap.add_argument("--threshold", type=float, default=0.25,
                    help="单根涨跌幅告警阈值（默认 0.25 ＝ 25%%）")
    ap.add_argument("--symbols", default="", help="逗号分隔，限定标的")
    args = ap.parse_args()

    only = {s.strip().upper() for s in args.symbols.split(",") if s.strip()}
    cache = _scan_cache()
    if not cache:
        print(f"❌ 未找到缓存目录或无缓存文件：{CACHE_DIR}")
        return 1

    rows = []
    for (sym, iv), path in sorted(cache.items()):
        if only and sym not in only:
            continue
        try:
            n, rets = _returns(path)
        except Exception as exc:  # noqa: BLE001
            rows.append((sym, iv, n if "n" in dir() else 0, [], f"读取失败 {type(exc).__name__}"))
            continue
        big = [r for r in rets if abs(r[3]) > args.threshold]
        rows.append((sym, iv, n, big, ""))

    print("# 数据体检 · 异常跳空检测\n")
    print(f"- 缓存目录：`{os.path.relpath(CACHE_DIR, _ROOT)}`"
          f"（每个 `(标的, 周期)` 取**根数最多**的那份）")
    print(f"- 告警阈值：单根 **|涨跌幅| > {args.threshold:.0%}**")
    print()

    print("| 标的 | 类型 | 周期 | 根数 | 超阈值根数 | 最大单根跌幅 | 最大单根涨幅 |")
    print("|---|---|---|---|---|---|---|")
    total_big = 0
    for sym, iv, n, big, err in rows:
        if err:
            print(f"| {sym} | {_kind(sym)} | {iv} | {n} | — | — | ⚠️ {err} |")
            continue
        allr = [r[3] for r in big] if big else []
        total_big += len(big)
        print(f"| {sym} | {_kind(sym)} | {iv} | {n} | **{len(big)}** "
              f"| {min(allr) * 100:+.1f}% | {max(allr) * 100:+.1f}% |"
              if big else
              f"| {sym} | {_kind(sym)} | {iv} | {n} | 0 | — | — |")
    print()

    # ⚠️ 明细必须列出**所有**超告警阈值的根 —— 否则"发现 N 个"却看不到是哪些，
    #    脚本就失去了可执行性（2026-10-01 实测踩过：阈值 20% 时报 1 个却无明细）。
    details = [(s, iv, r) for s, iv, _n, big, _e in rows for r in big]
    if details:
        print(f"## 🔴 明细（|涨跌幅| > {args.threshold:.0%}）\n")
        print("| 标的 | 周期 | 时间(UTC) | 前收 | 收盘 | 涨跌幅 |")
        print("|---|---|---|---|---|---|")
        for s, iv, (t, p0, p1, r) in details[:50]:
            print(f"| {s} | {iv} | {_ts(t)} | {p0:.6g} | {p1:.6g} | **{r * 100:+.1f}%** |")
        if len(details) > 50:
            print(f"\n_余 {len(details) - 50} 条略_")
        print()
    else:
        print(f"✅ **未发现** |涨跌幅| > {args.threshold:.0%} 的根。\n")

    # ---- 判定 ----
    print("## 判定\n")
    if total_big == 0:
        print(f"- ✅ 全部标的最大单根涨跌幅均 **≤ {args.threshold:.0%}** ⇒ **未观测到跳空**。")
        print("- ⚠️ 但仍需注意：**代币化股票**存在「发行方调整」的理论风险（与 `adjust_type` 无关，API 层无法规避）"
              "；且缓存样本长度有限（代币化股票通常仅数月）⇒ **结论的时效性受样本限制**。")
    else:
        print(f"- 🔴 发现 **{total_big}** 个超阈值根 ⇒ 逐条核对上表："
              "**台阶式**变化（前后价格整体平移）＝除权/拆分；**V 型**回撤＝真实行情。")
        print("- 若确认为调整事件：该段时间的缠论结构**不可信**（假段/假背驰），需在回测中剔除该区间。")
    print()
    print("---\n")
    print("## 复现\n")
    print("```bash")
    print("python scripts/probe_price_gaps.py")
    print("```")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
