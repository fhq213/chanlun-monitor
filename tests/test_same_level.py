"""同级别分解（38/39 课）回归用例。

原文要点：
  · 38 课：「在这种同级别的分解中，是**不需要中枢延伸或扩展的概念**的……只要
            三段……有价格区间的重合就构成中枢」
  · 38 课：「**允许盘整+盘整**」
  · 38 课：「在某级别中，不定义中枢延伸，允许该级别上的盘整+盘整连接」
  · 38 课：「同级别分解具有**唯一性**」
  · 17/18 课：盘整 = 只含一个中枢；趋势 = 两个及以上同向中枢
全部脱网，纯函数。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import same_level as sl

T0 = datetime(2026, 1, 1)


class _Seg:
    def __init__(self, direction, start_px, end_px, low, high, idx):
        self.direction = direction
        self.start_px = start_px
        self.end_px = end_px
        self.low = low
        self.high = high
        self.start_dt = T0 + timedelta(days=idx)
        self.end_dt = self.start_dt + timedelta(days=1)


def _segs(points):
    """价格折线 → 交替段（每段单边）。"""
    out = []
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        out.append(_Seg("up" if b > a else "down", a, b, min(a, b), max(a, b), i))
    return out


# ===========================================================================
# 38 课：三段重叠即构成中枢，一旦成立**不延伸**
# ===========================================================================
def test_three_overlapping_segs_form_one_unit():
    """前三段有公共重叠 → 1 个中枢，成员固定为 3 段。"""
    segs = _segs([100, 110, 104, 112, 106, 120])
    units, _gaps = sl.build_units(segs)
    assert len(units) >= 1
    u = units[0]
    assert (u.i0, u.i1) == (0, 2)
    # seg0 100~110 / seg1 104~110 / seg2 104~112
    assert u.zd == 104.0      # max(100, 104, 104)
    assert u.zg == 110.0      # min(110, 110, 112)
    assert (u.dd, u.gg) == (100.0, 112.0)


def test_unit_never_extends():
    """38 课「不定义中枢延伸」：第 4 段之后不得并入同一个中枢。"""
    segs = _segs([100, 110, 104, 112, 106, 120, 108, 124, 110])
    units, _gaps = sl.build_units(segs)
    for u in units:
        assert u.n_seg == 3, "每个同级别中枢必须恰好 3 段（不延伸）"
    # 成员段不重复使用
    used = [k for u in units for k in range(u.i0, u.i1 + 1)]
    assert len(used) == len(set(used)), "段不得被两个中枢重复使用"


def test_no_overlap_creates_gap_not_unit():
    """三段无公共重叠 → 不构成中枢，记入「连接段」。"""
    segs = _segs([100, 110, 200, 210, 300, 310])   # 每段都在更高位置，无重叠
    units, gaps = sl.build_units(segs)
    assert units == []
    assert gaps, "无重叠时必须记录连接段"


# ===========================================================================
# 17/18 课：走势类型 = 盘整（1 中枢）/ 趋势（≥2 同向中枢）
# 38 课：允许「盘整+盘整」——重叠的相邻中枢不得合并成趋势
# ===========================================================================
def test_overlapping_units_stay_consolidation():
    """相邻中枢波动区间重叠 → 各自是盘整，**允许盘整+盘整**（不得合并）。"""
    u1 = sl.SLUnit(i0=0, i1=2, zd=100, zg=110, dd=95, gg=115, direction="up")
    u2 = sl.SLUnit(i0=3, i1=5, zd=104, zg=112, dd=100, gg=118, direction="down")
    trends = sl.build_trends([u1, u2])
    assert len(trends) == 2
    assert all(t.kind == sl.KIND_CONSOLIDATION for t in trends)
    assert trends[0].unit_indices == (0,)
    assert trends[1].unit_indices == (1,)


def test_two_ascending_units_form_trend():
    """第 20 课：后 DD > 前 GG 等价于上涨 → 两个中枢构成上涨趋势。"""
    u1 = sl.SLUnit(i0=0, i1=2, zd=100, zg=110, dd=95, gg=115, direction="up")
    u2 = sl.SLUnit(i0=3, i1=5, zd=130, zg=140, dd=125, gg=145, direction="up")
    trends = sl.build_trends([u1, u2])
    assert len(trends) == 1
    assert trends[0].kind == sl.KIND_TREND
    assert trends[0].direction == "up"
    assert trends[0].unit_indices == (0, 1)


def test_two_descending_units_form_trend():
    u1 = sl.SLUnit(i0=0, i1=2, zd=100, zg=110, dd=95, gg=115, direction="down")
    u2 = sl.SLUnit(i0=3, i1=5, zd=60, zg=70, dd=55, gg=75, direction="down")
    trends = sl.build_trends([u1, u2])
    assert len(trends) == 1
    assert trends[0].kind == sl.KIND_TREND
    assert trends[0].direction == "down"


def test_last_unit_marked_forming():
    """最后一个走势类型标 forming（尚未被后续结构确认）。"""
    u1 = sl.SLUnit(i0=0, i1=2, zd=100, zg=110, dd=95, gg=115, direction="up")
    trends = sl.build_trends([u1])
    assert trends and trends[-1].state == "forming"


# ===========================================================================
# 38 课：同级别分解具有唯一性（同输入必然同输出，可重复计算）
# ===========================================================================
@pytest.mark.parametrize("points", [
    [100, 110, 104, 112, 106, 120],
    [100, 90, 96, 88, 94, 80, 86],
])
def test_decomposition_is_deterministic(points):
    segs = _segs(points)
    a = sl.decompose(segs)
    b = sl.decompose(segs)
    assert [(u.i0, u.i1, u.zd, u.zg) for u in a["units"]] == \
           [(u.i0, u.i1, u.zd, u.zg) for u in b["units"]]
    assert [(t.kind, t.unit_indices) for t in a["trends"]] == \
           [(t.kind, t.unit_indices) for t in b["trends"]]


# ===========================================================================
# 39 课：Ai 与 Ai+2 比较力度
#   原文：「把 a 定义为 A0，则 Ai 与 Ai+2 之间就可以不断地比较力度，用盘整背驰的
#          方法决定买卖点」「只要盘整背驰，就在 i+2 为偶数时卖出、为奇数时买入」
#   原文语境：「想考虑 a+A 是向上的情况，显然，Ai 当 i 为奇数时是向下的，
#              为偶数时是向上的」
# ===========================================================================
def test_force_compares_i_and_i_plus_2_same_direction():
    """比较对象必须是 Ai 与 Ai+2（隔一段、同向）。"""
    segs = _segs([100, 110, 105, 115, 108, 120, 112])
    fc = sl.build_force_compare(segs, area_fn=lambda s: (abs(s.high - s.low), 3))
    assert fc, "应产生比较记录"
    for f in fc:
        assert f["j"] == f["i"] + 2
        assert f["dir_i"] == f["dir_j"], "Ai 与 Ai+2 必然同向"


def test_force_parity_matches_direction_for_up_case():
    """a+A 向上：偶数段向上、奇数段向下（原文明确）。"""
    segs = _segs([100, 110, 105, 115, 108, 120, 112, 124])
    fc = sl.build_force_compare(segs, area_fn=lambda s: (1.0, 1))
    for f in fc:
        if f["j"] % 2 == 0:
            assert f["dir_j"] == "up", f"A{f['j']} 为偶数应为向上"
        else:
            assert f["dir_j"] == "down", f"A{f['j']} 为奇数应为向下"


def test_force_diverged_when_later_weaker():
    """后段力度（面积）小于前段 → 盘整背驰。"""
    segs = _segs([100, 110, 105, 115, 108, 112, 109])
    # 按段序号给面积：A0 大、A2 小
    amp = {0: 10.0, 1: 8.0, 2: 3.0, 3: 2.0, 4: 1.0, 5: 1.0, 6: 1.0}
    fc = sl.build_force_compare(segs, area_fn=lambda s: (amp[0], 3))  # 占位
    fc = sl.build_force_compare(
        segs, area_fn=lambda s: (amp.get(segs.index(s), 1.0), 3))
    f0 = fc[0]                     # A0 vs A2 → 10 vs 3
    assert f0["i"] == 0 and f0["j"] == 2
    assert f0["area_i"] == 10.0 and f0["area_j"] == 3.0
    assert f0["diverged"] is True
    assert f0["ratio"] == pytest.approx(0.3)


def test_force_not_diverged_when_later_stronger():
    segs = _segs([100, 110, 105, 115, 108, 130, 120])
    amp = {0: 3.0, 1: 2.0, 2: 9.0}
    fc = sl.build_force_compare(
        segs, area_fn=lambda s: (amp.get(segs.index(s), 1.0), 3))
    assert fc[0]["diverged"] is False
    assert fc[0]["point"] is None


def test_force_point_direction_follows_segment():
    """盘整背驰出现在向上段 → 卖；向下段 → 买。"""
    segs = _segs([100, 110, 105, 115, 108, 112, 109])
    # A2 向上、力度衰减 → 卖；A3 向下、力度衰减 → 买
    amp = {0: 10.0, 1: 10.0, 2: 3.0, 3: 3.0, 4: 1.0, 5: 1.0, 6: 1.0}
    fc = sl.build_force_compare(
        segs, area_fn=lambda s: (amp.get(segs.index(s), 1.0), 3))
    f_up = fc[0]      # i=0, j=2 向上
    f_dn = fc[1]      # i=1, j=3 向下
    assert f_up["dir_j"] == "up" and f_up["diverged"] and f_up["point"] == "sell"
    assert f_dn["dir_j"] == "down" and f_dn["diverged"] and f_dn["point"] == "buy"


def test_force_fallback_basis_is_amplitude_not_divergence():
    """未传 area_fn 时 basis=amplitude，下游不得当盘整背驰判据用。"""
    segs = _segs([100, 120, 105, 115, 108])
    fc = sl.build_force_compare(segs)
    assert fc and all(f["basis"] == "amplitude" for f in fc)


# ===========================================================================
# 33 课：9 段升级后的高级别箱体（用户 2026-12-13 拍板「口径 A」）
#   原文：「9段以上的1分钟次级别走势，每3段构成一个5分钟的中枢，这样也就可以
#          解释成这是一个30分钟的中枢」
#   配合 17 课：「至少三个连续次级别走势类型所重叠的部分」
#   ⇒ hl_zd = max(三个子中枢的 ZD)，hl_zg = min(三个子中枢的 ZG)
# ===========================================================================
def _segs_from_ranges(ranges):
    """显式给定每段的 (低, 高) —— 避免折线构造时算错区间。"""
    out = []
    for i, (lo, hi) in enumerate(ranges):
        out.append(_Seg("up" if i % 2 == 0 else "down", lo, hi, lo, hi, i))
    return out


def _zs_of(ranges, member_idx=None):
    """用显式区间造段，并造一个只填 upgrade_box 所需字段的 SegmentZS。"""
    import segment_zs as sz
    segs = _segs_from_ranges(ranges)
    zs = sz.SegmentZS(
        direction="up", zd=0.0, zg=0.0,
        sdt=segs[0].start_dt, edt=segs[-1].end_dt,
        seg_indices=tuple(range(len(ranges)) if member_idx is None else member_idx),
        n_seg=len(ranges),
    )
    return segs, zs


def test_upgrade_box_uses_three_sub_centrals():
    """三个子中枢的公共重叠 = 高级别箱体。"""
    import segment_zs as sz
    # 子1 [104,110] / 子2 [106,111] / 子3 [106,109]
    ranges = [(100, 110), (104, 110), (104, 112),
              (105, 112), (105, 111), (106, 111),
              (106, 109), (105, 109), (105, 111)]
    segs, zs = _zs_of(ranges)
    assert sz.upgrade_box(segs, zs) == (106.0, 109.0)   # max(104,106,106) / min(110,111,109)


def test_upgrade_box_returns_none_without_common_overlap():
    """三个子中枢无公共重叠 → 不认定升级（返回 None）。"""
    import segment_zs as sz
    # 子1 [100,110] / 子2 [120,130] / 子3 [140,150]
    ranges = [(100, 110), (104, 108), (103, 109),
              (120, 130), (124, 128), (123, 129),
              (140, 150), (144, 148), (143, 149)]
    segs, zs = _zs_of(ranges)
    assert sz.upgrade_box(segs, zs) is None


def test_upgrade_box_only_uses_first_three_sub_centrals():
    """延伸很长时只取**前 3 个**子中枢（第 4 个跑出去不影响结论）。"""
    import segment_zs as sz
    ranges = [(100, 110), (104, 110), (104, 112),      # 子1 [104,110]
              (105, 112), (105, 111), (106, 111),      # 子2 [106,111]
              (106, 109), (105, 109), (105, 111),      # 子3 [106,109]
              (200, 210), (204, 208), (203, 209)]      # 子4 [204,209] 远离
    segs, zs = _zs_of(ranges)
    assert sz.upgrade_box(segs, zs) == (106.0, 109.0)


def test_upgrade_box_needs_nine_segments():
    """不足 9 段（3 个子中枢）→ 返回 None。"""
    import segment_zs as sz
    segs, zs = _zs_of([(100, 110), (104, 110), (104, 112),
                       (105, 112), (105, 111), (106, 111)])
    assert sz.upgrade_box(segs, zs) is None


# ===========================================================================
# 29 课：一买之后「反弹必触 DD」（用户 2026-12-13 拍板「只做 ①」）
#   原文：「该背驰段出现第一类买点发生反弹，显然，该反弹一定触及最后一个中枢的
#          DD = min(dn)……否则就等于在下面又至少形成一个新的中枢，这与上中枢是
#          最后一个矛盾。」
#   口径：只读校验，**不否决信号**。
# ===========================================================================
class _Bar:
    def __init__(self, dt, high):
        self.dt = dt
        self.high = high
        self.low = high


def test_buy1_dd_touched():
    import segment_points as sp
    t0 = datetime(2026, 1, 1)
    bars = [_Bar(t0, 90.0), _Bar(t0 + timedelta(hours=1), 95.0),
            _Bar(t0 + timedelta(hours=2), 101.0)]     # DD=100，第三根触及
    r = sp.buy1_dd_validation(signal_dt=t0, dd=100.0, bars=bars)
    assert r["touched"] is True
    assert r["status"] == "touched"
    assert r["bars_after"] == 2


def test_buy1_dd_weak_when_never_touched():
    import segment_points as sp
    t0 = datetime(2026, 1, 1)
    bars = [_Bar(t0 + timedelta(hours=i), 90.0 + i * 0.1) for i in range(1, 5)]
    r = sp.buy1_dd_validation(signal_dt=t0, dd=100.0, bars=bars, max_bars=3)
    assert r["touched"] is False
    assert r["status"] == "weak", "超过窗口仍未触及 → 弱反弹·存疑"


def test_buy1_dd_pending_within_window():
    import segment_points as sp
    t0 = datetime(2026, 1, 1)
    bars = [_Bar(t0 + timedelta(hours=i), 90.0) for i in range(1, 3)]
    r = sp.buy1_dd_validation(signal_dt=t0, dd=100.0, bars=bars, max_bars=10)
    assert r["status"] == "pending"


# ===========================================================================
# 44 课「小背驰-大转折定理」必要条件（用户 2026-12-14 拍板实现）
#   原文：「小级别顶背驰引发大级别向下的**必要条件**是该级别走势的最后一个
#          次级别中枢出现第三类卖点；小级别底背驰引发大级别向上的必要条件
#          是该级别走势的最后一个次级别中枢出现第三类买点。」
#          「只有必要条件，没有充分条件。」
# ===========================================================================
def test_st44_top_divergence_needs_sub_sell3():
    import same_level_44 as s44
    r = s44.evaluate(div_type="seg_top", sub_last_zs_present=True,
                     sub_point_type="sell3", sub_zs_after_point=True)
    assert r["expect"] == "down"
    assert r["need"] == "sell3"
    assert r["satisfied"] is True
    assert r["status"] == "satisfied"
    assert "必要条件≠充分条件" in r["message"]


def test_st44_bottom_divergence_needs_sub_buy3():
    import same_level_44 as s44
    r = s44.evaluate(div_type="seg_bot", sub_last_zs_present=True,
                     sub_point_type="buy3", sub_zs_after_point=True)
    assert r["need"] == "buy3"
    assert r["satisfied"] is True


def test_st44_unsatisfied_when_point_on_earlier_zs():
    """三类点不在最后一个次级别中枢上 → 必要条件不满足。"""
    import same_level_44 as s44
    r = s44.evaluate(div_type="seg_top", sub_last_zs_present=True,
                     sub_point_type="sell3", sub_zs_after_point=False)
    assert r["satisfied"] is False
    assert r["status"] == "unsatisfied"


def test_st44_wrong_point_type_unsatisfied():
    import same_level_44 as s44
    r = s44.evaluate(div_type="seg_top", sub_last_zs_present=True,
                     sub_point_type="buy3", sub_zs_after_point=True)
    assert r["satisfied"] is False


def test_st44_not_applicable_without_divergence():
    import same_level_44 as s44
    r = s44.evaluate(div_type=None, sub_last_zs_present=True,
                     sub_point_type="sell3", sub_zs_after_point=True)
    assert r["status"] == "not_applicable"
