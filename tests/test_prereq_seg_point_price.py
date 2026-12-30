"""task-14 前置修复 ②：段级买卖点「信号价 = 判据极值」回归测试。

修复前：一买/一卖价 = 离开段 `end_px`；二买/二卖价 = 回调段 `end_px`；
三买 = 回试段 `end_px`、三卖 = 反抽段 `end_px` —— 与判据（段 low/high）分离。
修复后：`signal_price` 一律取**判据极值**（买=low、卖=high），`ref_end_px`
保留旧口径供展示/审计；`point_broken` 因此与判据同源（不再"结构有效却判作废"）。

本文件用 SimpleNamespace 直接构造段/中枢（纯函数级，不建引擎）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import segment_points as sp

BASE = datetime(2026, 1, 1)


def _seg(i: int, direction: str, low: float, high: float, *, end_px: float,
         confirmed: bool = True, kind: str = "normal"):
    return SimpleNamespace(
        direction=direction, low=low, high=high, end_px=end_px,
        start_dt=BASE + timedelta(hours=8 * i),
        end_dt=BASE + timedelta(hours=8 * i + 7),
        confirmed=confirmed, kind=kind,
    )


def _zs(seg_indices, zd, zg, *, leave_idx=None):
    return SimpleNamespace(seg_indices=tuple(seg_indices), zd=zd, zg=zg,
                           leave_idx=leave_idx, tentative=False, formal=True)


# ---------------------------------------------------------------- 一类点
def test_first_point_buy_price_is_leave_seg_low() -> None:
    leave = _seg(1, "down", low=90.0, high=100.0, end_px=94.0)
    res = sp.first_point(
        is_buy=True, has_div=True, div_type="seg_bot", div_level="trend",
        leave_seg=leave, leave_idx=1, area_out=5.0, area_in=10.0, ratio=0.5)
    assert res.has_signal
    assert res.signal_price == 90.0      # 判据极值（离开段 low）
    assert res.ref_end_px == 94.0        # 旧口径仅保留展示
    assert res.point_type == sp.SEG_BUY1


def test_first_point_sell_price_is_leave_seg_high() -> None:
    leave = _seg(1, "up", low=100.0, high=110.0, end_px=106.0)
    res = sp.first_point(
        is_buy=False, has_div=True, div_type="seg_top", div_level="trend",
        leave_seg=leave, leave_idx=1, area_out=5.0, area_in=10.0, ratio=0.5)
    assert res.has_signal
    assert res.signal_price == 110.0     # 判据极值（离开段 high）
    assert res.ref_end_px == 106.0


# ---------------------------------------------------------------- 三类点
def _third_segments() -> list:
    """三买：中枢本体 0..2；3=向上离开段（破 ZG）；4=紧邻回试段（低点 > ZG）。"""
    return [
        _seg(0, "up", low=90.0, high=105.0, end_px=105.0),
        _seg(1, "down", low=95.0, high=110.0, end_px=95.0),
        _seg(2, "up", low=95.0, high=112.0, end_px=112.0),
        _seg(3, "up", low=112.0, high=125.0, end_px=125.0),
        _seg(4, "down", low=113.0, high=125.0, end_px=118.0),
    ]


def test_third_point_buy_price_is_pullback_low() -> None:
    segs = _third_segments()
    zs = _zs((0, 1, 2), zd=100.0, zg=110.0)
    res = sp.third_point(segs, [zs], is_buy=True)
    assert res.has_signal, res.message
    assert res.point_type == sp.SEG_BUY3
    assert res.signal_price == 113.0     # 回试段 low（判据）
    assert res.ref_end_px == 118.0
    # 2026-12-15：三买自带 price_dt（判据极值时间）；三卖此前漏设，见下一条
    assert res.price_dt == segs[4].end_dt


def test_third_point_sell_price_is_rebound_high() -> None:
    segs = [
        _seg(0, "down", low=90.0, high=105.0, end_px=90.0),
        _seg(1, "up", low=95.0, high=110.0, end_px=110.0),
        _seg(2, "down", low=88.0, high=105.0, end_px=88.0),
        _seg(3, "down", low=75.0, high=90.0, end_px=75.0),
        _seg(4, "up", low=75.0, high=86.0, end_px=80.0),
    ]
    zs = _zs((0, 1, 2), zd=95.0, zg=105.0)
    res = sp.third_point(segs, [zs], is_buy=False)
    assert res.has_signal, res.message
    assert res.point_type == sp.SEG_SELL3
    assert res.signal_price == 86.0      # 反抽段 high（判据）
    assert res.ref_end_px == 80.0
    # 2026-12-15 修复：三卖分支此前**漏设 price_dt**（三买有/三卖没有）。
    # 少了它，R70 后 price_dt=报出根 ⇒ 回放的 gap_bars 恒 0、真实滞后显示不出来。
    assert res.price_dt == segs[4].end_dt


# ---------------------------------------------------------------- 二类点
def test_second_point_buy_price_is_pullback_low() -> None:
    segs = [
        _seg(0, "down", low=70.0, high=100.0, end_px=80.0),   # 更早同向段（占位）
        _seg(1, "up", low=80.0, high=105.0, end_px=105.0),
        _seg(2, "down", low=90.0, high=105.0, end_px=92.0),  # 一买候选：跌破 zs.zd
        _seg(3, "up", low=92.0, high=112.0, end_px=112.0),   # 反向段
        _seg(4, "down", low=95.0, high=112.0, end_px=100.0),  # 回调：不创新低
    ]
    zs = _zs((0, 1), zd=100.0, zg=115.0)
    res = sp.second_point(segs, [zs], is_buy=True, area_fn=None,
                          require_div=False)
    assert res.has_signal, res.message
    assert res.point_type == sp.SEG_BUY2
    assert res.signal_price == 95.0      # 回调段 low（判据）
    assert res.ref_end_px == 100.0


def test_second_point_sell_price_is_rebound_high() -> None:
    segs = [
        _seg(0, "up", low=100.0, high=130.0, end_px=120.0),
        _seg(1, "down", low=100.0, high=120.0, end_px=100.0),
        _seg(2, "up", low=110.0, high=125.0, end_px=122.0),   # 一卖候选：升破 zs.zg
        _seg(3, "down", low=100.0, high=110.0, end_px=100.0),
        _seg(4, "up", low=100.0, high=118.0, end_px=112.0),   # 反抽：不创新高
    ]
    zs = _zs((0, 1), zd=95.0, zg=110.0)
    res = sp.second_point(segs, [zs], is_buy=False, area_fn=None,
                          require_div=False)
    assert res.has_signal, res.message
    assert res.point_type == sp.SEG_SELL2
    assert res.signal_price == 118.0     # 反抽段 high（判据）
    assert res.ref_end_px == 112.0


# ---------------------------------------------------------------- 破位同源
def test_point_broken_uses_policy_price() -> None:
    """signal_price 即判据极值 ⇒ 破位判据与结构判据同源。"""
    leave = _seg(1, "down", low=90.0, high=100.0, end_px=94.0)
    res = sp.first_point(
        is_buy=True, has_div=True, div_type="seg_bot", div_level="trend",
        leave_seg=leave, leave_idx=1, area_out=5.0, area_in=10.0, ratio=0.5)
    # 价格跌到 94（旧口径信号价）以下但仍在 90 之上：结构（离开段低点）未被跌破
    assert sp.point_broken(res.point_type, res.signal_price, 95.0, 91.0) is False
    # 跌破判据极值 90 才算作废
    assert sp.point_broken(res.point_type, res.signal_price, 95.0, 89.0) is True


def test_second_point_allows_composite_move_between_first_and_retest() -> None:
    """二买不要求一买与回试之间只隔一段；复合走势也允许。"""
    segs = [
        _seg(0, "down", low=70.0, high=100.0, end_px=80.0),
        _seg(1, "up", low=80.0, high=105.0, end_px=105.0),
        _seg(2, "down", low=90.0, high=105.0, end_px=92.0),   # 一买
        _seg(3, "up", low=92.0, high=112.0, end_px=112.0),    # 复合上涨 1
        _seg(4, "down", low=100.0, high=112.0, end_px=104.0), # 复合上涨中的回试
        _seg(5, "up", low=104.0, high=116.0, end_px=116.0),   # 复合上涨 2
        _seg(6, "down", low=95.0, high=116.0, end_px=100.0),  # 二买回试，不破 90
    ]
    zs = _zs((0, 1), zd=100.0, zg=115.0)
    # 引擎会注入一类点实际锚定价（这里模拟：一买低点 90）
    res = sp.second_point(segs, [zs], is_buy=True, area_fn=None,
                          require_div=False,
                          seg1_info_fn=lambda _zs: {"price": 90.0})
    assert res.has_signal, res.message
    assert res.point_type == sp.SEG_BUY2
    assert res.signal_price == 95.0
