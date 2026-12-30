"""R35：二买/三买（二卖/三卖）重合时保留双标签。"""
from __future__ import annotations

import segment_points as sp


def test_scan_points_keeps_third_second_overlap(monkeypatch):
    def fake_third(*args, **kwargs):
        return sp.SegPointResult(
            has_signal=True, point_type=sp.SEG_BUY3, is_buy=True,
            message="三买")
    def fake_second(*args, **kwargs):
        return sp.SegPointResult(
            has_signal=True, point_type=sp.SEG_BUY2, is_buy=True,
            message="二买")
    monkeypatch.setattr(sp, "third_point", fake_third)
    monkeypatch.setattr(sp, "second_point", fake_second)
    r = sp.scan_points([], [], True, sdiv=None)
    assert r.has_signal
    # 用户 2026-12-13 拍板：优先级由「一→三→二」改为「一→二→三」
    # ⇒ 二/三类重合时主类型取**二类**，三买作为重合标签保留。
    assert r.point_type == sp.SEG_BUY2
    assert r.overlap_points == (sp.SEG_BUY2, sp.SEG_BUY3)
    assert "重合" in r.message
