"""引擎增量更新幂等性（离线：合成 K 线，不联网、不依赖运行中服务）。

验收整改（工程二轮）：main/chanlun_engine 此前零测试。本文件只验证
`ChanlunEngine.update()` 的幂等契约，不改任何业务语义：

- 同一根已收盘 K 线喂第二次 → 返回 False，结构计数不漂移；
- 更早的 K 线（dt 回退）→ 拒绝；
- 同 dt 但数值不同的“冲突行” → 拒绝且不覆盖已入库的 K 线；
- 真正的新 K 线 → 第一次 True、第二次 False。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from czsc import Freq, RawBar

from chanlun_engine import ChanlunEngine

SYMBOL = "TESTUSDT"
INTERVAL = "15m"
T0 = datetime(2026, 1, 1)


def _make_bars(n: int = 320) -> list[RawBar]:
    """确定性合成 K 线（正弦波形，无随机、无网络）。"""
    bars: list[RawBar] = []
    for i in range(n):
        base = 100 + 3 * math.sin(i / 7.0) + 0.02 * i
        o = base
        c = base + 0.8 * math.sin(i / 3.0)
        h = max(o, c) + 0.6 + 0.2 * abs(math.sin(i / 5.0))
        low = min(o, c) - 0.6 - 0.2 * abs(math.cos(i / 5.0))
        bars.append(
            RawBar(
                symbol=SYMBOL,
                dt=T0 + timedelta(minutes=15 * i),
                freq=Freq.F15,
                open=o,
                close=c,
                high=h,
                low=low,
                vol=10.0,
                amount=1000.0,
            )
        )
    return bars


def _counts(eng: ChanlunEngine) -> tuple[int, int, int, int, int]:
    """结构计数快照（笔 / 原始中枢 / 有效中枢 / 段 / 段中枢）。"""
    return (
        len(eng.bi_list),
        len(eng.zs_list),
        len(eng.valid_zs_list),
        len(eng.seg_list),
        len(eng.seg_zs_list),
    )


def test_update_same_closed_bar_twice_is_noop() -> None:
    bars = _make_bars()
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars)
    before = _counts(eng)
    last_dt = eng.last_dt

    assert eng.update(bars[-1]) is False
    assert _counts(eng) == before
    assert eng.last_dt == last_dt


def test_update_rejects_older_bar() -> None:
    bars = _make_bars()
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars)
    before = _counts(eng)

    assert eng.update(bars[-5]) is False
    assert eng.update(bars[0]) is False
    assert _counts(eng) == before
    assert eng.last_dt == bars[-1].dt


def test_update_rejects_conflicting_row_with_same_dt() -> None:
    bars = _make_bars()
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars)
    original = bars[-1]
    before = _counts(eng)

    conflicting = RawBar(
        symbol=SYMBOL,
        dt=original.dt,
        freq=Freq.F15,
        open=original.open,
        close=original.close + 5.0,
        high=original.high + 5.0,
        low=original.low - 5.0,
        vol=original.vol,
        amount=original.amount,
    )
    assert eng.update(conflicting) is False
    assert _counts(eng) == before
    # 已入库的那根必须保持原值，不能被冲突行覆盖
    assert eng.bars[-1].close == original.close
    assert eng.bars[-1].high == original.high


def test_update_appends_new_bar_only_once() -> None:
    bars = _make_bars(322)
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars[:-1])
    assert len(eng.bars) == len(bars) - 1

    assert eng.update(bars[-1]) is True
    assert eng.update(bars[-1]) is False
    assert len(eng.bars) == len(bars)
    assert eng.last_dt == bars[-1].dt


def test_status_snapshot_consistent_after_duplicate_update() -> None:
    bars = _make_bars()
    eng = ChanlunEngine(SYMBOL, INTERVAL, bars)
    status_before = eng.status()
    assert eng.update(bars[-1]) is False
    status_after = eng.status()
    for key in ("bars", "last_bar_dt", "bi_count", "zs_count",
                "valid_zs_count", "seg_count"):
        assert status_after[key] == status_before[key], key


