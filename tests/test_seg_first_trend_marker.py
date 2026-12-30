"""段一卖严格趋势门槛 + 价格极值时间（2026-11-14 用户报障回归）。

用户口径：段一类买卖必须是「趋势行情中最后一个中枢的离开段 vs 进入段 MACD 减弱」；
盘整背驰不能冒充一类点。且标记点 = 使虚拟段成立的那个分型的极值，横坐标取该极值时间。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import segment_points as sp
from segment_divergence import EV_SEG_TOP, LEVEL_CONSOLIDATION, LEVEL_TREND


def _leave():
    return SimpleNamespace(
        direction="up", high=87395.67, low=74967.97, end_px=87395.67,
        start_dt=datetime(2026, 9, 15, 16, 0),
        end_dt=datetime(2026, 9, 26, 20, 0),
        ext_dt=datetime(2026, 9, 21, 20, 0), ext_px=87395.67,
        tail_ext_dt=None, tail_ext_px=None,
        confirmed=True, kind="normal", bi_indices=(113, 118),
    )


def _call(*, require_trend: bool, level: str = LEVEL_CONSOLIDATION):
    return sp.first_point(
        is_buy=False,
        has_div=True,
        div_type=EV_SEG_TOP,
        div_level=level,
        leave_seg=_leave(),
        leave_idx=25,
        area_out=17505.2779,
        area_in=27032.0735,
        ratio=0.6476,
        require_trend=require_trend,
        allow_tentative=True,
    )


def test_consolidation_is_not_first_class_in_strict_mode():
    res = _call(require_trend=True)
    assert res.has_signal is False
    assert "趋势" in res.message


def test_trend_first_class_uses_extreme_time_for_marker():
    res = _call(require_trend=True, level=LEVEL_TREND)
    assert res.has_signal is True
    assert res.point_type == "seg_sell1"
    assert res.signal_price == 87395.67
    # 标记横坐标必须是价格极值时间（9/21 顶），而不是段终点 9/26
    assert res.price_dt == datetime(2026, 9, 21, 20, 0)


def test_loose_mode_still_marks_consolidation_at_extreme_time():
    res = _call(require_trend=False)
    assert res.has_signal is True
    assert res.price_dt == datetime(2026, 9, 21, 20, 0)
