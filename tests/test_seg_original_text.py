"""段划分的原文回归用例（67 / 69 / 71 / 78 / 81 课）。

为什么需要这批用例（用户 2026-12-12 要求）：
  真实行情几乎覆盖不到原文的边界形态（尤其是 81 课的 5/7 特例、71 课的中间地带），
  必须用**手工构造的确定性笔序列**把它们钉死，防止以后改代码悄悄改坏。

全部脱网、纯函数（只调 `segment.derive_segments`）。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import segment

T0 = datetime(2026, 1, 1)


class _Bi:
    """最小笔替身（鸭子类型：direction / low / high / sdt / edt / length）。"""

    def __init__(self, direction: str, low: float, high: float, idx: int):
        self.direction = direction
        self.low = low
        self.high = high
        self.sdt = T0 + timedelta(hours=4 * idx)
        self.edt = self.sdt + timedelta(hours=4)
        self.length = 6


def _pens(points: list[float]) -> list[_Bi]:
    """价格折线 → 交替笔（每段都是单边，端点价即折线点）。"""
    out: list[_Bi] = []
    for i in range(len(points) - 1):
        a, b = points[i], points[i + 1]
        out.append(_Bi("up" if b > a else "down", min(a, b), max(a, b), i))
    return out


def _derive(points: list[float]) -> list:
    return segment.derive_segments(_pens(points), mode="feature_seq", strict_fx=True)


def _summary(segs: list) -> list[tuple]:
    return [(s.direction, s.bi_indices, round(float(s.start_px), 2),
             round(float(s.end_px), 2)) for s in segs]


# ===========================================================================
# 81 课：5 / 7 规则
#   原文：「如果5＝7 或者5 低于7，都是一段，如果5 高于7，都是3 段」
#   语境：上涨后回调到 5，反弹，再跌到 7；第三笔是否创出比第一笔更低的极值，
#        决定「新下跌段成立（3 段）」还是「旧上涨段延续（1 段）」。
# ===========================================================================
_UP5 = [100, 110, 105, 120, 115, 130]          # 段1 上涨 100→130（5 笔）
_TAIL = [128, 122, 135]                        # 之后的上涨（补足成为第 3 段）


def test_81_rule_5_above_7_is_three_segments():
    """5=120 > 7=119 → 三段（上涨 / 下跌 / 上涨）。"""
    segs = _derive(_UP5 + [120, 128, 119] + _TAIL)
    assert len(segs) == 3, _summary(segs)
    assert [s.direction for s in segs] == ["up", "down", "up"]
    assert (round(float(segs[1].start_px), 2), round(float(segs[1].end_px), 2)) == (130.0, 119.0)


def test_81_rule_5_below_7_is_one_segment():
    """5=120 < 7=121 → 一段（上涨段延续，中间回调不构成新段）。"""
    segs = _derive(_UP5 + [120, 128, 121] + _TAIL)
    assert len(segs) == 1, _summary(segs)
    assert segs[0].direction == "up"
    assert round(float(segs[0].end_px), 2) == 135.0


def test_81_rule_5_equal_7_is_one_segment():
    """5=120 = 7=120 → 一段。"""
    segs = _derive(_UP5 + [120, 128, 120] + _TAIL)
    assert len(segs) == 1, _summary(segs)
    assert segs[0].direction == "up"


# ===========================================================================
# 71 课：中间地带（破坏笔不属于前后段的特征序列）
#   原文：「一旦该笔延伸出三笔来，其中第三笔一定高于（或低于）第一笔的顶点
#          （或底点），那么新线段一定成立」；否则「旧线段依然延续，新线段没有出现」。
# ===========================================================================
def test_71_middle_zone_third_pen_breaks_extreme_forms_new_segment():
    """第三笔（110）破第一笔低点（118）→ 新下跌段成立（3 段）。"""
    segs = _derive(_UP5 + [118, 125, 110, 118, 113, 125])
    assert len(segs) == 3, _summary(segs)
    assert [s.direction for s in segs] == ["up", "down", "up"]
    assert round(float(segs[1].end_px), 2) == 110.0


def test_71_middle_zone_third_pen_not_breaking_extreme_keeps_old_segment():
    """第三笔（120）未破第一笔低点（118）→ 旧上涨段延续，新段没出现（1 段）。"""
    segs = _derive(_UP5 + [118, 125, 120, 133, 126, 135])
    assert len(segs) == 1, _summary(segs)
    assert segs[0].direction == "up"
    assert round(float(segs[0].end_px), 2) == 135.0


# ===========================================================================
# 78 课：古怪的线段（段内极值可以超越端点）
#   原文：「线段完全不必要一波比一波高或低」；
#        「同一线段中，两端的一顶一底，顶肯定要高于底」——只管端点，不管内部极值。
#   用例取自 BTCUSDT 15m 段38 的真实笔序列（2026-11-27 ~ 11-28）。
# ===========================================================================
_BTC_15M_SEG38 = [58792.37, 60559.62, 59786.73, 60047.24,
                  59580.00, 60266.01, 59892.33, 60200.0, 59700.0]


def test_78_odd_segment_endpoint_not_internal_extreme():
    """段内最高 60559.62 在首笔，段终点 60266.01 —— 合法的古怪线段。"""
    segs = _derive(_BTC_15M_SEG38)
    assert len(segs) >= 1, _summary(segs)
    s = segs[0]
    assert s.direction == "up"
    assert round(float(s.start_px), 2) == 58792.37
    assert round(float(s.end_px), 2) == 60266.01
    # 段内最高点高于终点，说明确实是古怪线段（不是终点钳到极值）
    assert round(float(s.high), 2) == 60559.62
    assert float(s.high) > float(s.end_px)
    # 78 课要求：顶高于底（端点层面）
    assert float(s.end_px) > float(s.start_px)


# ===========================================================================
# 69 课：一旦图形完成，就不可能修改
#   原文：「分型可修改，证明图形还没有完成」；
#        「一旦图形完成，就不可能修改了」。
#   ⇒ 已完成的段不因后续走势而改变（不实现「推翻已确认段」）。
# ===========================================================================
@pytest.mark.parametrize("points", [
    [100, 110, 105, 120, 115, 130, 120, 128, 119, 128, 122, 135, 126, 140],
    _BTC_15M_SEG38,
])
def test_69_completed_segments_never_revised(points):
    """追加后续笔时，已完成的段必须逐字不变（段数只增不减、旧段定义不变）。"""
    full = _derive(points)
    for cut in range(4, len(points)):
        part = _derive(points[:cut])
        # 截断后的段（除最后一段是活段外）必须与完整划分的前缀一致
        stable = len(part) - 1 if part and cut < len(points) else len(part)
        for k in range(max(0, stable)):
            if k >= len(full):
                pytest.fail(f"截断 {cut} 笔后多出段 {k}: {_summary(part)} vs {_summary(full)}")
            assert _summary(part)[k] == _summary(full)[k], (
                f"截断 {cut} 笔后第 {k} 段被改写："
                f"{_summary(part)[k]} != {_summary(full)[k]}")


# ===========================================================================
# 分层交界（derive_layered）：虚拟段与确认段交界处必须仍满足 77/78 课
#   ① 相邻段方向必须交替（78课「任何一段都是破坏前一段的」）
#   ② 段笔数必须为奇数（77课）
#   ③ 段端点方向必须自洽（78课「两端一顶一底，顶肯定要高于底」）
# 回归背景（2026-12-13 用户实盘 XRPUSDT 1m 发现）：
#   旧实现把确认段无脑延长到「虚拟段首笔-1」，落点可能在**反向笔**上 ⇒
#   出现 `down bi[331,340] 0.78340→0.78640`（下跌段越走越高、偶数笔），
#   且紧接的虚拟段也是 down ⇒ 图上两段连续同向。
# ===========================================================================
@pytest.mark.parametrize("points", [
    # 上涨 → 回调 → 再上涨，制造出确认段/虚拟段的交界
    [100, 110, 105, 120, 115, 130, 120, 128, 119, 128, 122, 135, 126, 140, 132, 145, 138, 150],
    # 单边上涨（确认段很长、虚拟段与之同向的场景）
    [100, 110, 105, 120, 115, 130, 125, 140, 135, 150, 145, 160, 155, 170, 165, 180],
])
def test_layered_boundary_invariants(points):
    bis = _pens([float(p) for p in points])
    segs = segment.derive_layered(bis)
    assert segs, "应产出段"
    for a, b in zip(segs, segs[1:], strict=False):
        assert a.direction != b.direction, (
            f"相邻段同向：{a.direction}[{a.bi_indices}] / {b.direction}[{b.bi_indices}]")
    for s in segs:
        i0, i1 = s.bi_indices
        assert (i1 - i0 + 1) % 2 == 1, f"段笔数必须奇数：{i1 - i0 + 1}"
    for s in segs:
        is_up = str(s.direction).lower() in ("up", "向上", "上涨")
        assert (float(s.end_px) > float(s.start_px)) == is_up, (
            f"端点方向矛盾：{s.direction} {s.start_px}→{s.end_px}")


# ===========================================================================
# 62 课：笔的 high/low 必须等于「两端分型的极值」（顶价 / 底价）
#   原文：「顶分型的最高点叫该分型的顶，底分型的最低点叫该分型的底……
#          两个相邻的顶和底之间构成一笔。」
# 回归背景（2026-12-14 R111）：旧实现照抄 czsc 的
#   `high = max(fx_a.high, fx_b.high)` —— 用的是分型所在**合并K线**的高/低，
#   对底分型而言 `fx_a.high` 可能越过后续顶价 ⇒
#   「笔 high > 顶价」+「相邻笔端点不接」（实测各标的 2~9 处）。
# ===========================================================================
def test_bi_high_low_are_endpoint_extremes():
    """笔的 high/low 必须严格等于两端分型极值的 max/min。"""
    import bi_build
    import bi_fx
    import bi_include

    # 构造多段单边行情（每段 ≥6 根，满足 MIN_GAP=4 的成笔门槛）
    legs = [(100, 110, 6), (110, 104, 6), (104, 120, 6), (120, 112, 6), (112, 130, 6)]
    pts = []
    for a, b, n in legs:
        for k in range(n):
            pts.append(a + (b - a) * k / n)
    bars = []
    for i, v in enumerate(pts):
        bars.append(_BarLike(i, v, v + 0.5, v - 0.5))
    nb = bi_include.merge_include(bars)
    fxs = bi_fx.filter_fx(bi_fx.detect_fx(nb))
    bis = bi_build.build_bi(fxs, nb)
    assert bis, "应产出笔"
    for b in bis:
        want_h = max(float(b.fx_a.price), float(b.fx_b.price))
        want_l = min(float(b.fx_a.price), float(b.fx_b.price))
        assert abs(float(b.high) - want_h) < 1e-9, (
            f"笔 high={b.high} 应为端点极值 {want_h}")
        assert abs(float(b.low) - want_l) < 1e-9, (
            f"笔 low={b.low} 应为端点极值 {want_l}")


class _BarLike:
    def __init__(self, i, close, high, low):
        from datetime import datetime, timedelta
        self.dt = datetime(2026, 1, 1) + timedelta(hours=i)
        self.high = high
        self.low = low
        self.open = close
        self.close = close
        self.vol = 1.0
        self.amount = 1.0


# ===========================================================================
# 分层虚拟段必须存在（2026-12-14 BNBUSDT 15m 实战修复）
#   旧实现两个 bug：
#     ① 全局跑 race 再筛 `start > boundary`：race 末段常「起点早于 boundary、
#        终点越过后半段」⇒ 被整段过滤 ⇒ 虚拟段 0 个
#     ② strict 自己产出的未确认段被 `if s.confirmed` 丢弃，也没补进来
#   修复：从 boundary 起在**尾部切片**重跑 race。
# ===========================================================================
# 合成序列：长上涨（strict 已确认）+ 尾部急跌 7 笔（未确认）→ 应产出虚拟段
_LAYERED_TAIL_PTS = [100, 110, 105, 118, 112, 126, 120, 134, 128, 142,
                     136, 150, 144, 158, 152, 170, 148, 162, 140, 154,
                     132, 146, 124, 138]


def test_layered_has_virtual_when_tail_has_pens():
    """确认段之后若还有足够笔，必须产出虚拟段（不能 0 个）。"""
    bis = _pens([float(x) for x in _LAYERED_TAIL_PTS])
    segs = segment.derive_layered(bis)
    assert segs, "应产出段"
    virtual = [s for s in segs if getattr(s, "_layered_virtual", False)]
    assert virtual, (
        f"确认段之后仍有笔，虚拟段不应为空；"
        f"段={[(s.direction, s.bi_indices) for s in segs]}")


def test_virtual_does_not_overlap_confirmed():
    """虚拟段起点必须在确认段终点之后（不重叠、方向交替）。"""
    segs = segment.derive_layered(_pens([float(x) for x in _LAYERED_TAIL_PTS]))
    confirmed = [s for s in segs if not getattr(s, "_layered_virtual", False)]
    virtual = [s for s in segs if getattr(s, "_layered_virtual", False)]
    if confirmed and virtual:
        boundary = confirmed[-1].bi_indices[1]
        for v in virtual:
            assert v.bi_indices[0] > boundary, (
                f"虚拟段起点 {v.bi_indices[0]} 必须在 boundary {boundary} 之后")


# ===========================================================================
# 2026-12-15：分层模式的虚拟段必须能被 `_usable(allow_tentative=True)` 当锚定段。
#   用户口径：「买卖点的触发是虚拟段分型成立，且该虚拟段符合买卖点触发段条件，
#   分型成立、虚拟段成立的那根 K 线，所有买卖点都如此」。
#   分层改造（R95）后虚拟段 kind 是 normal/broadening（不是 provisional），
#   只认 kind=='provisional' 会让 allow_tentative 失效 ⇒ 二/三类只能等确认段，
#   实测滞后中位 40~46 根。修复后 lag(段结束分型→报出) 回到 1 根。
# ===========================================================================
def test_layered_virtual_segment_is_usable_as_tentative_anchor():
    from types import SimpleNamespace

    import segment_points as sp

    def _v(bi=(0, 2), kind="normal"):
        return SimpleNamespace(
            direction="up", low=1.0, high=2.0, end_px=1.5,
            start_dt=None, end_dt=None, confirmed=False, kind=kind,
            _layered_virtual=True, bi_indices=bi)

    seg = _v()
    assert sp._usable(seg) is False, "事后模式仍须是 False（虚拟段不参与确认口径）"
    assert sp._usable(seg, True) is True, "当下模式必须放行分层虚拟段作锚定段"

    # 不足 3 笔的虚拟段没有结构意义 → 仍不放行
    assert sp._usable(_v(bi=(0, 1)), True) is False
    # 已确认的段照旧
    seg2 = _v()
    seg2.confirmed = True
    assert sp._usable(seg2, True) is True
    # break/single 单笔段始终排除
    assert sp._usable(_v(kind="single"), True) is False
