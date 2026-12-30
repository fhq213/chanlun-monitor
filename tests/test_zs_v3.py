"""v3 段中枢：初始体 → 向前找进入段 → 向后等离开段 + 段使用账本。"""
from __future__ import annotations

from datetime import datetime, timedelta

from segment import Segment
from segment_zs_v3 import derive_segment_zs_v3

T0 = datetime(2026, 11, 12, 0, 0)


def _seg(i, direction, lo, hi, *, kind="normal", confirmed=True):
    return Segment(
        direction=direction,
        start_dt=T0 + timedelta(hours=i),
        end_dt=T0 + timedelta(hours=i + 1),
        start_px=(lo if direction == "up" else hi),
        end_px=(hi if direction == "up" else lo),
        bi_indices=(i * 2, i * 2 + 2),
        kind=kind,
        confirmed=confirmed,
        high=hi,
        low=lo,
    )


def _central_by_body(zss, body):
    for z in zss:
        if tuple(z.body_indices) == tuple(body):
            return z
    raise AssertionError(f"missing central body {body}: {[(z.body_indices, z.enter_idx, z.leave_idx) for z in zss]}")


def test_entry_can_be_non_adjacent_overlap():
    # 0 与初始体重叠；1 不重叠；2/3/4 是初始体；5 离开
    segs = [
        _seg(0, "up", 6.0, 10.0),
        _seg(1, "down", 8.0, 9.0),
        _seg(2, "up", 6.0, 8.0),
        _seg(3, "down", 5.0, 7.0),
        _seg(4, "up", 6.0, 7.5),
        _seg(5, "down", 3.0, 5.0),
    ]
    zss = derive_segment_zs_v3(segs, allow_tentative=False)
    z = _central_by_body(zss, (2, 3, 4))
    assert z.enter_idx == 0
    assert z.leave_idx == 5
    assert z.formal is True
    assert z.state == "confirmed"
    # 离开段独立于中枢之外：不进成员、不进 n_seg、不进 edt/gg/dd
    assert z.leave_idx not in z.seg_indices
    assert z.n_seg == len(z.body_indices) + len(z.extension_indices)
    assert z.leave_candidates == ()


def test_no_entry_means_no_central():
    segs = [
        _seg(0, "up", 20.0, 30.0),
        _seg(1, "down", 21.0, 29.0),
        _seg(2, "up", 6.0, 8.0),
        _seg(3, "down", 5.0, 7.0),
        _seg(4, "up", 6.0, 7.5),
        _seg(5, "down", 3.0, 5.0),
    ]
    assert derive_segment_zs_v3(segs, allow_tentative=False) == []


def test_virtual_leave_is_formal_tentative():
    segs = [
        _seg(0, "up", 6.0, 10.0),
        _seg(1, "down", 5.0, 9.0),
        _seg(2, "up", 6.0, 8.0),
        _seg(3, "down", 5.0, 7.0),
        _seg(4, "up", 6.0, 7.0),
        _seg(5, "down", 3.0, 5.0, kind="provisional", confirmed=False),
    ]
    zss = derive_segment_zs_v3(segs, allow_tentative=True)
    z = _central_by_body(zss, (1, 2, 3))
    assert z.leave_idx == 5
    assert z.formal is True
    assert z.tentative is True


def test_adjacent_leave_enter_shared_but_not_third_central():
    # A: body 2/3/4, leave 5；B: body 6/7/8, enter 5（允许共享）
    # C: body 10/11/12 只能找 9 当进入；若 9 不重叠则不能成立。
    segs = [
        _seg(0, "up", 6.0, 10.0),
        _seg(1, "down", 5.0, 9.0),
        _seg(2, "up", 6.0, 8.0),
        _seg(3, "down", 5.0, 7.0),
        _seg(4, "up", 6.0, 7.0),
        _seg(5, "down", 4.0, 5.0),   # A.leave = B.enter
        _seg(6, "up", 4.0, 5.0),
        _seg(7, "down", 3.0, 5.0),
        _seg(8, "up", 4.0, 5.0),
        _seg(9, "down", 2.0, 3.0),   # B.leave
        _seg(10, "up", 8.0, 9.0),    # 与 9 不重叠，C 无进入
        _seg(11, "down", 7.0, 9.0),
        _seg(12, "up", 8.0, 9.5),
    ]
    zss = derive_segment_zs_v3(segs, allow_tentative=False)
    a = _central_by_body(zss, (1, 2, 3))
    b = _central_by_body(zss, (6, 7, 8))
    assert a.leave_idx == 5
    assert b.enter_idx == 5
    assert not any(tuple(z.body_indices) == (10, 11, 12) for z in zss)


def test_roles_never_cross_non_adjacent_centrals():
    segs = [
        _seg(0, "up", 6.0, 10.0),
        _seg(1, "down", 5.0, 9.0),
        _seg(2, "up", 6.0, 8.0),
        _seg(3, "down", 5.0, 7.0),
        _seg(4, "up", 6.0, 7.0),
        _seg(5, "down", 4.0, 5.0),
        _seg(6, "up", 4.0, 5.0),
        _seg(7, "down", 3.0, 5.0),
        _seg(8, "up", 4.0, 5.0),
        _seg(9, "down", 2.0, 3.0),
    ]
    zss = derive_segment_zs_v3(segs, allow_tentative=False)
    roles: dict[int, list[tuple[int, str]]] = {}
    for zi, z in enumerate(zss):
        for raw in z.body_indices:
            roles.setdefault(raw, []).append((zi, "body"))
        for raw in z.extension_indices:
            roles.setdefault(raw, []).append((zi, "extension"))
        if z.enter_idx is not None:
            roles.setdefault(int(z.enter_idx), []).append((zi, "enter"))
        if z.leave_idx is not None:
            roles.setdefault(int(z.leave_idx), []).append((zi, "leave"))
    for raw, rs in roles.items():
        if len(rs) <= 1:
            continue
        assert len(rs) == 2, (raw, rs)
        (za, ra), (zb, rb) = rs
        assert {ra, rb} == {"leave", "enter"}, (raw, rs)
        assert abs(za - zb) == 1, (raw, rs)


def test_leave_returns_to_body_becomes_extension():
    """离开段回到中枢后，必须回退为 extension；后面的再次离开才是最终 leave。"""
    segs = [
        _seg(0, "up", 6.0, 10.0),      # entry
        _seg(1, "down", 5.0, 9.0),     # body
        _seg(2, "up", 6.0, 8.0),       # body
        _seg(3, "down", 5.0, 7.0),     # body [6,7]
        _seg(4, "up", 7.5, 10.0),      # 第一次离开（不触及 body）
        _seg(5, "down", 6.5, 8.5),     # 回到 body → 4/5 都应成为 extension
        _seg(6, "up", 7.2, 9.0),       # 真正的第二次离开
    ]
    zss = derive_segment_zs_v3(segs, allow_tentative=False)
    z = _central_by_body(zss, (1, 2, 3))
    assert z.leave_idx == 6
    assert 4 in z.extension_indices
    assert 5 in z.extension_indices
    assert 4 not in z.seg_indices or 4 in z.extension_indices
    assert z.edt == segs[5].end_dt
