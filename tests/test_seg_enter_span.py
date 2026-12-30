"""2026-12-17 用户拍板「方案 A」：段背驰进入侧 = 连接段 A→B（与离开侧对称）。

原文 24 课：A、B、C 段都是「同向趋势」（B 的中枢级别比 A、C 里的中枢级别大 ⇒ A/C 可含中枢、
可多段）；27 课「第一、三段看成两个走势类型之间的比较」。用户 2026-10-04 口径：
「进入段应该是中枢A的离开段的起点到中枢A的下一个中枢B的进入段终点的全距离，不管中间有
多少段，全部算成是进入段」。

旧实现：area_in 只取 zss[-1].enter_idx 单段；area_out 取 span 内同向段之和（R30/R71）。
本文件锁 `_seg_enter_side`（进入侧连接段）与回退条件。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import chanlun_engine as ce
import config


def _seg(direction, high, low, i0=0, i1=1, start=None, confirmed=True):
    end = start + timedelta(hours=1) if start else None
    return SimpleNamespace(
        direction=direction, high=high, low=low,
        bi_indices=(i0, i1), confirmed=confirmed,
        start_dt=start, end_dt=end, ext_dt=end, ext_px=high,
    )


def _fake(monkeypatch, areas):
    """进入侧：span=(2,4)=up/down/up；enter_idx=4（span 最后一段）。"""
    t0 = datetime(2026, 12, 1)
    segs = [
        _seg("down", 110.0, 100.0, start=t0),                 # 0
        _seg("up", 120.0, 105.0, start=t0 + timedelta(hours=1)),   # 1
        _seg("up", 130.0, 115.0, start=t0 + timedelta(hours=2)),   # 2  A.leave / 进入 span 首段
        _seg("down", 128.0, 112.0, start=t0 + timedelta(hours=3)),  # 3  反向段（不计）
        _seg("up", 140.0, 118.0, start=t0 + timedelta(hours=4)),   # 4  B.enter（单段旧口径）
        _seg("up", 150.0, 125.0, start=t0 + timedelta(hours=5)),   # 5  leave（不在进入 span）
    ]
    zss = [SimpleNamespace(leave_idx=2, enter_idx=None),
           SimpleNamespace(leave_idx=5, enter_idx=4)]
    eng = object.__new__(ce.ChanlunEngine)
    eng._seg_macd_area = lambda s: (areas[id(s)], 3)
    return eng, segs, zss


def _areas(segs):
    # 同向段：2(up)=10、4(up)=7；反向段 3(down)=3 不计；其余不参与进入 span
    return {id(segs[0]): 999.0, id(segs[1]): 888.0,
            id(segs[2]): 10.0, id(segs[3]): 3.0,
            id(segs[4]): 7.0, id(segs[5]): 500.0}


def test_enter_side_uses_connection_span(monkeypatch):
    monkeypatch.setattr(config, "SEG_ENTER_SPAN", True)
    t0 = datetime(2026, 12, 1)
    segs = [
        _seg("down", 110.0, 100.0, start=t0),
        _seg("up", 120.0, 105.0, start=t0 + timedelta(hours=1)),
        _seg("up", 130.0, 115.0, start=t0 + timedelta(hours=2)),
        _seg("down", 128.0, 112.0, start=t0 + timedelta(hours=3)),
        _seg("up", 140.0, 118.0, start=t0 + timedelta(hours=4)),
        _seg("up", 150.0, 125.0, start=t0 + timedelta(hours=5)),
    ]
    zss = [SimpleNamespace(leave_idx=2, enter_idx=None),
           SimpleNamespace(leave_idx=5, enter_idx=4)]
    eng = object.__new__(ce.ChanlunEngine)
    eng._seg_macd_area = lambda s: (_areas(segs)[id(s)], 3)
    obj, span, area_in, used, hi, lo, mode = eng._seg_enter_side(
        segs, zss, 4, segs[4], "up")
    assert mode == "span" and span == (2, 4)
    assert used == (2, 4)                      # 反向段 3 不计
    assert area_in == 17.0                     # 10 + 7（单段旧口径只有 7）
    assert hi == 140.0 and lo == 112.0         # 连接段全区间极值
    assert getattr(obj, "conn_span", None) == (2, 4)


def test_enter_side_falls_back_to_single_segment(monkeypatch):
    monkeypatch.setattr(config, "SEG_ENTER_SPAN", True)
    t0 = datetime(2026, 12, 1)
    segs = [
        _seg("up", 130.0, 115.0, start=t0),
        _seg("down", 128.0, 112.0, start=t0 + timedelta(hours=1)),
        _seg("up", 140.0, 118.0, start=t0 + timedelta(hours=2)),
    ]
    zss = [SimpleNamespace(leave_idx=0, enter_idx=None),
           SimpleNamespace(leave_idx=2, enter_idx=2)]
    eng = object.__new__(ce.ChanlunEngine)
    eng._seg_macd_area = lambda s: (7.0 if s is segs[2] else 10.0, 3)
    # ① 开关关 → 单段旧口径
    monkeypatch.setattr(config, "SEG_ENTER_SPAN", False)
    _o, span, area_in, used, hi, lo, mode = eng._seg_enter_side(
        segs, zss, 2, segs[2], "up")
    assert (mode, span, area_in, used, hi, lo) == ("single", None, 7.0, (2,), 140.0, 118.0)
    # ② 方向不一致 → 回退单段
    monkeypatch.setattr(config, "SEG_ENTER_SPAN", True)
    _o, span, area_in, used, _hi, _lo, mode = eng._seg_enter_side(
        segs, zss, 2, segs[2], "down")
    assert mode == "single" and used == (2,) and area_in == 7.0
    # ③ 无前中枢（单中枢）→ 回退单段
    _o, span, area_in, used, _hi, _lo, mode = eng._seg_enter_side(
        segs, [zss[1]], 2, segs[2], "up")
    assert mode == "single" and span is None and used == (2,)
    # ④ span 端点对不上 enter_idx → 回退单段
    zss_bad = [SimpleNamespace(leave_idx=0), SimpleNamespace(enter_idx=1, leave_idx=2)]
    _o, span, area_in, used, _hi, _lo, mode = eng._seg_enter_side(
        segs, zss_bad, 2, segs[2], "up")
    assert mode == "single" and used == (2,)


def test_enter_side_ignores_counter_direction_segments_in_span(monkeypatch):
    """连接段 = up/down/up：down 段整段不计入进入力度（与离开侧逐段同向口径一致）。"""
    monkeypatch.setattr(config, "SEG_ENTER_SPAN", True)
    t0 = datetime(2026, 12, 1)
    segs = [
        _seg("up", 130.0, 115.0, start=t0),
        _seg("down", 500.0, 1.0, start=t0 + timedelta(hours=1)),   # 反向段：极值很大也不参与
        _seg("up", 140.0, 118.0, start=t0 + timedelta(hours=2)),
    ]
    zss = [SimpleNamespace(leave_idx=0), SimpleNamespace(enter_idx=2, leave_idx=2)]
    eng = object.__new__(ce.ChanlunEngine)
    eng._seg_macd_area = lambda s: (5.0, 3)
    obj, span, area_in, used, hi, lo, mode = eng._seg_enter_side(
        segs, zss, 2, segs[2], "up")
    assert mode == "span" and used == (0, 2) and area_in == 10.0
    # 形态参照取连接段全区间极值（含反向段极值 → 高点 500 是「前高」）
    assert hi == 500.0 and lo == 1.0
