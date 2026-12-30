"""LevelGraph Phase 1：bar_map 纯函数测试（离线）。"""
from datetime import datetime, timedelta

import level_bars


class Bar:
    def __init__(self, dt):
        self.dt = dt


def _bars(start, step_min, n):
    return [Bar(start + timedelta(minutes=step_min * i)) for i in range(n)]


def test_map_5m_to_15m_aligned():
    parent = _bars(datetime(2026, 1, 1, 0, 0), 15, 2)
    lower = _bars(datetime(2026, 1, 1, 0, 0), 5, 6)
    mapping = level_bars.map_lower_to_parent(lower, parent, "15m")
    assert mapping == [0, 0, 0, 1, 1, 1]
    stats = level_bars.map_stats(mapping)
    assert stats["mapped"] == 6 and stats["unmapped"] == 0
    assert stats["coverage"] == 1.0
    assert stats["distinct_parents"] == 2


def test_map_boundary_and_gap():
    parent = [Bar(datetime(2026, 1, 1, 0, 0)), Bar(datetime(2026, 1, 1, 0, 30))]
    lower = [Bar(datetime(2026, 1, 1, 0, 15)),
             Bar(datetime(2026, 1, 1, 0, 20)),
             Bar(datetime(2026, 1, 1, 0, 30))]
    mapping = level_bars.map_lower_to_parent(lower, parent, "15m")
    # 00:15 落在 00:00 父窗口的右开边界 → None；00:20 在缺口；00:30 归第二个父窗口
    assert mapping == [None, None, 1]
    stats = level_bars.map_stats(mapping)
    assert stats["unmapped"] == 2 and stats["coverage"] == round(1 / 3, 4)


def test_map_empty_and_missing_dt():
    assert level_bars.map_lower_to_parent([], [Bar(datetime(2026, 1, 1))], "15m") == []
    bad = Bar(None)
    parent = Bar(datetime(2026, 1, 1, 0, 0))
    assert level_bars.map_lower_to_parent([bad], [parent], "15m") == [None]


def test_bars_last_dt():
    assert level_bars.bars_last_dt([]) is None
    assert level_bars.bars_last_dt([Bar(datetime(2026, 1, 1, 0, 15))]) == "2026-01-01 00:15:00"
