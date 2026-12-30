"""跨级别监测的**实时开销实测**（单标的单切片）。

背景：用户问「实时跨级别监测会不会对电脑性能要求很高」。
要点：实时**不是**每根重跑全量（那是离线做法），而是**常驻切片引擎 + 增量 update**。
本脚本量三件事：
  ① 建一份切片引擎（含全量结构）的**一次性**成本（只在 4c 锚点变化时发生）；
  ② 每根收盘 `update()` 的**增量**成本（这是稳态成本）；
  ③ 访问 `seg_list` / `seg_zs_list` / 段点判定的成本，以及内存增量。
"""
from __future__ import annotations

import os
import sys
import time
import tracemalloc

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

SYM = "BTCUSDT"
IV = "15m"
SLICE = 1500        # 切片根数（实测中位 1033，取偏保守的 1500）
INC = 40            # 增量 update 根数
N = 35040


def ms(x: float) -> str:
    return f"{x * 1000:.0f} ms" if x >= 0.01 else f"{x * 1000:.1f} ms"


def main() -> int:
    print("# 跨级别监测 · 实时开销实测\n")
    print(f"标的 {SYM} @ {IV} · 切片 {SLICE} 根 · 增量 {INC} 根"
          f" · 进程 PID {os.getpid()}\n")

    bars = convert_to_raw_bars(load_history(SYM, IV, N), SYM, IV)
    print(f"数据：{len(bars)} 根（{bars[0].dt:%Y-%m-%d} → {bars[-1].dt:%Y-%m-%d}）\n")

    # ---------------- ① 建切片引擎（一次性） ----------------
    tracemalloc.start()
    base_mem = tracemalloc.get_traced_memory()[0]
    t0 = time.perf_counter()
    eng = ChanlunEngine(SYM, IV, bars[:SLICE])
    t1 = time.perf_counter()
    build_s = t1 - t0
    after_mem = tracemalloc.get_traced_memory()[0]
    print("## ① 建切片引擎（**一次性**，仅 4c 锚点变化时发生）\n")
    print(f"- 构造耗时（含 CZSC 全量结构）：**{ms(build_s)}**"
          f"（{SLICE} 根，约 {build_s / SLICE * 1000:.2f} ms/根）")
    print(f"- 内存增量：**{(after_mem - base_mem) / 1024 / 1024:.1f} MB**\n")

    # ---------------- ② 增量 update（稳态成本） ----------------
    ts = []
    for b in bars[SLICE:SLICE + INC]:
        a = time.perf_counter()
        eng.update(b)
        ts.append(time.perf_counter() - a)
    print("## ② 每根收盘的增量 `update()`（**稳态成本**）\n")
    print(f"- 平均：**{ms(sum(ts) / len(ts))}** · 最慢：**{ms(max(ts))}**"
          f" · 总计 {INC} 根 {ms(sum(ts))}")
    if IV == "15m":
        print(f"- 折算：每 15 分钟一次 ⇒ CPU 占用率 ≈ "
              f"**{sum(ts) / len(ts) / (15 * 60) * 100:.3f}%**（单核口径）")
    print()

    # ---------------- ③ 读结构与段点判定 ----------------
    print("## ③ 读结构与判定\n")
    a = time.perf_counter()
    segs = list(eng.seg_list)
    t_seg = time.perf_counter() - a
    a = time.perf_counter()
    zss = list(eng.seg_zs_list)
    t_zs = time.perf_counter() - a
    a = time.perf_counter()
    d = eng.check_segment_divergence()
    t_div = time.perf_counter() - a
    a = time.perf_counter()
    bp = eng.check_segment_buy_point()
    t_bp = time.perf_counter() - a
    print("| 操作 | 耗时 | 说明 |")
    print("|---|---|---|")
    print(f"| `seg_list`（{len(segs)} 段） | {ms(t_seg)} | 首读算一次，之后命中缓存 |")
    print(f"| `seg_zs_list`（{len(zss)} 中枢） | {ms(t_zs)} | 同上 |")
    print(f"| `check_segment_divergence()` | {ms(t_div)} | ratio={getattr(d, 'ratio', None)} |")
    print(f"| `check_segment_buy_point()` | {ms(t_bp)} | has_signal={getattr(bp, 'has_signal', None)} |")

    # ---------------- ④ 峰值内存 ----------------
    cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print("\n## ④ 内存\n")
    print(f"- 追踪峰值：**{peak / 1024 / 1024:.1f} MB**（含上面的全量结构与自己持有的 bars）")
    print(f"- 单份切片引擎量级 ⇒ **约 {(peak - base_mem) / 1024 / 1024:.0f} MB**")

    print("\n## ⑤ 多标的推算\n")
    per = (sum(ts) / len(ts))
    print("| 场景 | 切片引擎数 | 稳态 CPU（每次收盘） | 内存 |")
    print("|---|---|---|---|")
    for nsym, nsub in ((1, 1), (3, 1), (10, 1), (10, 2)):
        total_ms = per * nsym * nsub * 1000
        mem = (peak - base_mem) / 1024 / 1024 * nsym * nsub
        print(f"| {nsym} 标的 × {nsub} 个跨级别对 | {nsym * nsub} | "
              f"{total_ms:.0f} ms / 收盘 | {mem:.0f} MB |")
    print("\n> 注：切片引擎**只在 4c 存在期间存活**；4c 消失即销毁，"
          "故真实并存量通常远小于上表上限。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
