"""图表/引擎性能基准（I2/P1/P3 决策依据，2026-09-11）。

离线测量（用 tests/fixtures 合成数据，不访问网络）：
  - 引擎构建（build_engine_from_bars）：C3 每渲染重建的成本
  - valid_zs_list / segments 属性：T3-3 缓存前后对比
  - build_figure 冷绘 / 热绘（图级缓存命中）：P1 的主要卡顿源

用法：python scripts/bench_chart.py
目的：量化 C3（每渲染重建引擎）+ T3-3（属性缓存）+ 图级缓存后的实际性能，
为「是否需要 T3-2 图表分层渲染」提供数据支撑。
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from data_feed import convert_to_raw_bars  # noqa: E402
from engine_factory import build_engine_from_bars  # noqa: E402

_FIXTURE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "tests", "fixtures", "klines_sample.json",
)


def _bench(label: str, fn, n: int = 20) -> float:
    """跑 n 次取中位耗时（ms），打印。"""
    fn()  # 预热
    times = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    med = times[len(times) // 2]
    print(f"  {label:<42} {med:8.3f} ms（中位，n={n}）")
    return med


def main() -> int:
    with open(_FIXTURE, encoding="utf-8") as f:
        klines = json.load(f)
    bars = convert_to_raw_bars(klines, "BTCUSDT", "15m")
    print(f"\n===== 图表/引擎性能基准（{len(bars)} 根合成K线）=====\n")

    # ---- C3：每渲染重建引擎的成本 ----
    print("[C3] 引擎重建（面板每渲染从共享 bars 重建全新引擎）")
    _bench("build_engine_from_bars（含 CZSC 构建）",
           lambda: build_engine_from_bars("BTCUSDT", "15m", bars))

    engine = build_engine_from_bars("BTCUSDT", "15m", bars)

    # ---- T3-3：属性缓存 ----
    print("\n[T3-3] 结构属性（缓存命中 vs 首次计算）")
    engine._valid_zs_cache = None  # 强制失效，测首次
    _bench("valid_zs_list 首次计算（缓存失效后）",
           lambda: (setattr(engine, "_valid_zs_cache", None),
                    engine.valid_zs_list)[1], n=20)
    _bench("valid_zs_list 缓存命中", lambda: engine.valid_zs_list, n=20)

    # ---- P1：build_figure 冷绘 / 热绘 ----
    print("\n[P1] build_figure（图级缓存）")
    from chart import _figure_cache, build_figure  # noqa: E402

    def _cold():
        _figure_cache.clear()  # 清缓存模拟冷绘
        return build_figure(engine, lookback=min(len(bars), 1000),
                            signals=[], title="bench")

    def _warm():
        return build_figure(engine, lookback=min(len(bars), 1000),
                            signals=[], title="bench")

    cold = _bench("build_figure 冷绘（缓存 miss，新K线收盘时）", _cold, n=10)
    warm = _bench("build_figure 热绘（缓存命中，bars 不变时）", _warm, n=20)

    # ---- 信号检测 ----
    print("\n[信号检测] check_divergence / buy / sell（每渲染各一次）")
    _bench("check_divergence", lambda: engine.check_divergence())
    _bench("check_buy_point", lambda: engine.check_buy_point())
    _bench("check_sell_point", lambda: engine.check_sell_point())

    print("\n===== 结论 =====")
    print(f"  冷绘 {cold:.1f}ms / 热绘 {warm:.3f}ms（缓存命中加速 "
          f"{cold / max(warm, 0.001):.0f}×）")
    print("  C3 后：bars 缓存 ttl 内 bars 不变 → 图级缓存命中（热绘，亚毫秒）；")
    print("        仅新K线收盘时冷绘一次。每渲染引擎重建成本见上（C3 段）。")
    print("  T3-2 图表分层渲染的边际收益 = 把「新K线收盘冷绘」再降低，")
    print("        但该事件每 interval 才发生一次，且热绘路径已亚毫秒。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
