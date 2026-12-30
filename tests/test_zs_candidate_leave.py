"""R41 回归：候选中枢一旦出现离开段，就必须确认，不能等下一候选把它顶掉。"""
from __future__ import annotations

from datetime import datetime, timedelta

from segment import Segment
from segment_zs import derive_segment_zs_v2

T0 = datetime(2026, 11, 12, 0, 0)


def _seg(i, direction, lo, hi, *, end=None):
    return Segment(
        direction=direction,
        start_dt=T0 + timedelta(hours=i),
        end_dt=T0 + timedelta(hours=i + 1),
        start_px=(lo if direction == "up" else hi),
        end_px=(hi if end is None else end),
        bi_indices=(i * 2, i * 2 + 2),
        kind="normal",
        confirmed=True,
        high=hi,
        low=lo,
    )


def test_candidate_with_leave_is_confirmed():
    segs = [
        _seg(0, "up", 6.0, 10.0),     # 进入段：与本体重叠
        _seg(1, "down", 5.0, 9.0),    # 本体 1
        _seg(2, "up", 6.0, 8.0),      # 本体 2
        _seg(3, "down", 5.0, 7.0),    # 本体 3 -> 本体重叠 [6,7]
        _seg(4, "up", 6.5, 9.0),      # 触及本体的延伸段
        _seg(5, "down", 4.0, 5.0, end=4.0),  # 离开段：不再触及本体
    ]
    zss = derive_segment_zs_v2(
        segs, require_enter=True, allow_tentative=False,
        min_seg=3, upgrade_at=9, mark_expanded=False,
        skip_unoverlapped_enter=True,
    )
    body = next(z for z in zss if tuple(z.body_indices) == (1, 2, 3))
    assert body.zd == 6.0 and body.zg == 7.0
    assert body.state == "confirmed"
    assert body.formal is True
    assert body.leave_idx == 4  # 4 号段落定为离开段；5 号段是离开后行情
