"""task-14 前置修复 ③（最高优先级）：`_seg_connection_leave` 情形1 误用回归测试。

根因（2026-11-13 Lead 复盘）：情形1 的 `connection_span(zss, len-2)` 是 **A→B 的
连接段**（B 的**进入**段），按定义落在 B 本体之前/体内，不可能是「从 B 离开」的段。
旧实现把它当离开段直接返回，随后 `_check_segment_divergence_impl` 判
`leave_idx(=B.enter_idx) <= body_end(B)` ⇒ 恒为「最后确认段未离开末段中枢」，
段背驰永久 0 次（BTC 15m 5000 根实测：zss=7、body_end=76、enter_idx=73、span=(73,73)）。

修法：拿到 span 后要求 `span[1] > body_end_of(zss[-1])`；不满足则不返回，
继续走情形2 / 旧口径回退（最后一条可用段）。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from chanlun_engine import ChanlunEngine

BASE = datetime(2026, 1, 1)


def _seg(i: int, direction: str = "up"):
    high, low = (110.0 + i % 3, 100.0 + i % 3) if direction == "up" else (
        109.0 + i % 3, 99.0 + i % 3)
    return SimpleNamespace(
        direction=direction, high=high, low=low,
        end_px=high if direction == "up" else low,
        start_dt=BASE + timedelta(hours=8 * i),
        end_dt=BASE + timedelta(hours=8 * i + 7),
        confirmed=True, kind="normal", bi_indices=(i, i),
    )


def _zs(seg_indices, *, leave_idx=None, enter_idx=None):
    return SimpleNamespace(
        seg_indices=tuple(seg_indices), leave_idx=leave_idx,
        enter_idx=enter_idx, tentative=False, formal=True,
    )


def _call(segs, zss):
    eng = ChanlunEngine.__new__(ChanlunEngine)     # 不需要 __init__
    return ChanlunEngine._seg_connection_leave(eng, segs, zss)


def test_span_inside_last_zs_body_falls_back() -> None:
    """Lead 实测形态：span=(73,73) 落在末中枢本体内 ⇒ 必须回退，不得当离开段。"""
    segs = [_seg(i, "up" if i % 2 == 0 else "down") for i in range(85)]
    a = _zs((69, 70, 71), leave_idx=73)
    b = _zs((70, 71, 72, 76), leave_idx=None, enter_idx=73)
    conn, span, enter = _call(segs, [a, b])
    assert conn is None
    assert span is None
    assert enter == -1


def test_span_inside_body_but_leave_idx_present_uses_stage2() -> None:
    """情形1 被否后，若末中枢有确定离开段 ⇒ 走情形2（从离开段持续吸收到最后可用段）。"""
    segs = [_seg(i, "up" if i % 2 == 0 else "down") for i in range(85)]
    a = _zs((69, 70, 71), leave_idx=73)
    b = _zs((70, 71, 72, 76), leave_idx=78, enter_idx=73)
    conn, span, enter = _call(segs, [a, b])
    assert conn is not None
    assert span is not None
    assert span[0] == 78 and span[1] > 76      # 确实离开本体之后
    assert enter == 73                          # 进入段仍是末中枢的 enter_idx
    assert conn.conn_span == span


def test_true_departure_span_still_used() -> None:
    """情形1 正向路径不回归：span 确实越过末中枢本体时仍使用连接段。"""
    segs = [_seg(i, "up" if i % 2 == 0 else "down") for i in range(90)]
    a = _zs((69, 70, 71), leave_idx=60)
    b = _zs((70, 71, 72, 76), enter_idx=80)
    conn, span, enter = _call(segs, [a, b])
    assert conn is not None
    assert span == (60, 80)
    assert enter == 80
    assert conn.high >= 110.0 and conn.low <= 100.0


def test_invalid_span_falls_back() -> None:
    """span 越界 / 末中枢无离开段 ⇒ 回退（返回 None，让调用方用最后可用段）。"""
    segs = [_seg(i) for i in range(20)]
    a = _zs((0, 1, 2), leave_idx=3)
    b = _zs((3, 4, 5, 6), leave_idx=None, enter_idx=200)   # hi 越界
    conn, span, enter = _call(segs, [a, b])
    assert (conn, span, enter) == (None, None, -1)
