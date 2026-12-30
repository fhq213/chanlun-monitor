"""task-14 前置修复 ①：段级 MACD 面积/成交量**重复计入**回归测试。

修复前：`_seg_macd_area` / `_seg_volume` 逐笔累加 `bi.raw_bars`，而相邻笔共享
端点无包含K线组 ⇒ 段面积 100% 膨胀（中位 +11%，最大 +46%）。修复后按 `bar.dt`
去重，口径仍是「段内全部K线按段方向过滤红/绿柱」。

本文件用**合成K线**（确定性波形，无网络）构建真实引擎，对全部段做断言：
1. 代码面积 == 「段内唯一 dt」复算面积；
2. 代码成交量 == 「段内唯一 dt」成交量；
3. 测试具备敏感性：至少一段的 raw_bars 行数 > 唯一 dt 数（旧实现必偏差）。
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from czsc import Freq, RawBar

from chanlun_engine import ChanlunEngine

SYMBOL = "TESTUSDT"
INTERVAL = "15m"
T0 = datetime(2026, 1, 1)


def _make_bars(n: int = 1500) -> list[RawBar]:
    """确定性合成K线：多段趋势 + 局部波动（能形成多个笔/段，便于覆盖段内相邻笔）。"""
    bars: list[RawBar] = []
    price = 100.0
    for i in range(n):
        # 每 120 根换一次主方向（±），叠加高频波动，保证笔/段足够多
        trend = 0.18 if (i // 120) % 2 == 0 else -0.18
        wave = 1.6 * math.sin(i / 4.3) + 0.9 * math.sin(i / 11.7)
        price += trend + 0.55 * math.sin(i / 3.1) + 0.02 * math.cos(i / 2.0)
        o = price - 0.15 * math.sin(i / 5.0)
        c = price + 0.15 * math.sin(i / 5.0)
        h = max(o, c) + 0.35 + 0.15 * abs(wave) * 0.1
        low = min(o, c) - 0.35 - 0.15 * abs(wave) * 0.1
        bars.append(RawBar(
            symbol=SYMBOL, dt=T0 + timedelta(minutes=15 * i), freq=Freq.F15,
            open=o, close=c, high=h, low=low, vol=10.0 + (i % 7),
            amount=(10.0 + i % 7) * c,
        ))
    return bars


def _unique_macd_area(eng: ChanlunEngine, seg) -> float:
    eng._ensure_macd()
    macd_map = eng._macd_map or {}
    is_up = str(seg.direction) == "up"
    seen: set = set()
    total = 0.0
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            if bar.dt in seen:
                continue
            seen.add(bar.dt)
            h = macd_map.get(bar.dt)
            if h is not None and ((h > 0) if is_up else (h < 0)):
                total += abs(h)
    return total


def _unique_volume(eng: ChanlunEngine, seg) -> float:
    seen: set = set()
    total = 0.0
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            if bar.dt in seen:
                continue
            seen.add(bar.dt)
            total += float(getattr(bar, "vol", 0.0) or 0.0)
    return total


def _legacy_area(eng: ChanlunEngine, seg) -> float:
    """修复前的重复累加实现（用于证明测试具备敏感性）。"""
    eng._ensure_macd()
    macd_map = eng._macd_map or {}
    is_up = str(seg.direction) == "up"
    total = 0.0
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            h = macd_map.get(bar.dt)
            if h is not None and ((h > 0) if is_up else (h < 0)):
                total += abs(h)
    return total


def _engine() -> ChanlunEngine:
    return ChanlunEngine(SYMBOL, INTERVAL, _make_bars())


def test_seg_macd_area_equals_unique_dt_area() -> None:
    eng = _engine()
    segs = eng.seg_list
    assert len(segs) >= 5, f"合成数据段数不足（{len(segs)}），测试失去意义"
    for seg in segs:
        code, _ = eng._seg_macd_area(seg)
        uniq = _unique_macd_area(eng, seg)
        assert abs(code - uniq) <= max(1e-9, abs(uniq) * 1e-12), (
            f"段 {seg.start_dt} 面积仍有重复计入：code={code} unique={uniq}")


def test_seg_volume_equals_unique_dt_volume() -> None:
    eng = _engine()
    for seg in eng.seg_list:
        assert abs(eng._seg_volume(seg) - _unique_volume(eng, seg)) <= 1e-6


def test_fixture_has_shared_endpoint_bars() -> None:
    """合成数据必须包含「相邻笔共享端点K线」的段，否则本回归测试无敏感性。"""
    eng = _engine()
    dup_segs = 0
    legacy_diff_segs = 0
    for seg in eng.seg_list:
        raw_n = sum(len(bi.raw_bars)
                    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1])
        uniq_n = len({bar.dt
                      for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]
                      for bar in bi.raw_bars})
        if raw_n > uniq_n:
            dup_segs += 1
        if abs(_legacy_area(eng, seg) - _unique_macd_area(eng, seg)) > 1e-9:
            legacy_diff_segs += 1
    assert dup_segs >= 1, "合成数据未覆盖到共享端点K线的段"
    assert legacy_diff_segs >= 1, "合成数据未覆盖到旧实现会偏大的段"
