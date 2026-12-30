"""R31 分型触发候选回归：顶/底分型确认后一根出临时候选，锚点/价格与结构点同源。"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import chanlun_engine as ce
import config
import main
import segment_points


def _seg(direction, start, end, high, low, end_px=None, kind="normal", confirmed=True):
    return SimpleNamespace(
        direction=direction, start_dt=start, end_dt=end,
        high=high, low=low, end_px=(high if end_px is None else end_px),
        kind=kind, confirmed=confirmed,
    )


def _fake_engine(monkeypatch, *, sell=True, out_area=5.0, in_area=10.0):
    t0 = datetime(2026, 9, 15, 16, 0)
    fx_dt = t0 + timedelta(hours=6 * 4)       # 分型根
    bar_dt = fx_dt + timedelta(hours=4)       # 确认后一根
    bars = [
        SimpleNamespace(dt=t0),
        SimpleNamespace(dt=fx_dt),
        SimpleNamespace(dt=bar_dt),
    ]
    enter = _seg("up" if sell else "down", t0, fx_dt - timedelta(hours=4),
                 100.0 if sell else 80.0, 90.0 if sell else 75.0)
    last = _seg("up" if sell else "down", fx_dt - timedelta(hours=4), fx_dt,
                120.0 if sell else 70.0, 95.0 if sell else 60.0,
                kind="provisional", confirmed=False)
    segs = [enter, last]
    zs = SimpleNamespace(enter_idx=0, body_indices=(0,), seg_indices=(0,),
                         zd=85.0, zg=110.0, gg=110.0, dd=85.0)
    eng = object.__new__(ce.ChanlunEngine)
    eng.bars = bars
    # 真实引擎的 seg_list/seg_zs_list/fx_list 是只读属性；测试用类属性替身绕开。
    eng._fake_segs = segs
    eng._fake_zss = [zs]
    eng._fake_fx = [SimpleNamespace(dt=fx_dt, mark="顶分型" if sell else "底分型")]
    monkeypatch.setattr(ce.ChanlunEngine, "seg_list", property(lambda self: self._fake_segs))
    monkeypatch.setattr(ce.ChanlunEngine, "seg_zs_list", property(lambda self: self._fake_zss))
    monkeypatch.setattr(ce.ChanlunEngine, "fx_list", property(lambda self: self._fake_fx))
    eng._struct_guard = contextlib.nullcontext
    areas = {id(enter): in_area, id(last): out_area}
    eng._seg_macd_area = lambda s: (areas[id(s)], 1)
    eng._seg_div_level = lambda zss, s: "trend"
    return eng


def test_sell_fractal_candidate_triggers_one_bar_after_fractal(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    eng = _fake_engine(monkeypatch)
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, False)
    assert r is not None and r.has_signal
    assert r.point_type == segment_points.SEG_SELL1
    assert r.trigger_mode == "fractal" and r.provisional
    assert r.signal_price == 120.0
    assert r.price_dt == eng.fx_list[0].dt
    assert r.seg_start_dt == eng.seg_list[-1].start_dt
    payload = main.seg_point_event_payload(r)
    assert payload["trigger_mode"] == "fractal"
    assert payload["provisional"] is True


def test_buy_fractal_candidate_mirror(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    eng = _fake_engine(monkeypatch, sell=False)
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, True)
    assert r is not None and r.point_type == segment_points.SEG_BUY1
    assert r.signal_price == 60.0


def test_no_candidate_when_strength_not_weakened(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    eng = _fake_engine(monkeypatch, out_area=12.0, in_area=10.0)
    assert ce.ChanlunEngine._seg_fractal_candidate(eng, False) is None


def test_no_candidate_when_not_fractal_mode(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "reversed_bi")
    eng = _fake_engine(monkeypatch)
    assert ce.ChanlunEngine._seg_fractal_candidate(eng, False) is None


# 注（R123 2026-12-17）：旧 `test_third_buy_fractal_candidate_marks_fractal_low`
# 已移除 —— 三买/三卖分型候选按原文 20 课重做为「回试低点候选」，回归测试见
# `tests/test_third_point_candidate.py`（含三买/三卖镜像、低点≥ZG、首次回试、
# 反向笔终点、候选不锁同中枢闸等）。


def test_first_class_sell_requires_new_high_above_gg(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    eng = _fake_engine(monkeypatch)
    # 把中枢 GG 抬到当前段高点之上：未突破 GG，不算一卖触发段
    eng._fake_zss[0].gg = 130.0
    assert ce.ChanlunEngine._seg_fractal_candidate(eng, False) is None


def test_first_class_sell_rejects_lower_high_after_nearest_central(monkeypatch):
    """同一中枢震荡里的次高点，不得当成一卖（最近中枢后行情的新高门）。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    t0 = datetime(2026, 9, 15, 16, 0)
    fx_dt = t0 + timedelta(hours=8)
    bar_dt = fx_dt + timedelta(hours=4)
    bars = [SimpleNamespace(dt=t0), SimpleNamespace(dt=fx_dt), SimpleNamespace(dt=bar_dt)]
    enter = _seg("up", t0, t0 + timedelta(hours=4), 100.0, 80.0)
    prior = _seg("up", t0 + timedelta(hours=4), t0 + timedelta(hours=6), 130.0, 90.0)
    last = _seg("up", t0 + timedelta(hours=6), fx_dt, 120.0, 95.0,
                kind="provisional", confirmed=False)
    zs = SimpleNamespace(enter_idx=0, body_indices=(0,), seg_indices=(0,),
                         zd=85.0, zg=110.0, gg=110.0, dd=85.0)
    eng = object.__new__(ce.ChanlunEngine)
    eng.bars = bars
    eng._fake_segs = [enter, prior, last]
    eng._fake_zss = [zs]
    eng._fake_fx = [SimpleNamespace(dt=fx_dt, mark="顶分型")]
    monkeypatch.setattr(ce.ChanlunEngine, "seg_list", property(lambda self: self._fake_segs))
    monkeypatch.setattr(ce.ChanlunEngine, "seg_zs_list", property(lambda self: self._fake_zss))
    monkeypatch.setattr(ce.ChanlunEngine, "fx_list", property(lambda self: self._fake_fx))
    eng._struct_guard = contextlib.nullcontext
    eng._seg_macd_area = lambda s: (5.0, 1)
    eng._seg_div_level = lambda zss, s: "trend"
    assert ce.ChanlunEngine._seg_fractal_candidate(eng, False) is None


def test_third_sell_candidate_only_first_retest_after_leave(monkeypatch):
    """同一离开段后的第二个回抽顶，不得再出三卖候选。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    t0 = datetime(2026, 9, 15, 16, 0)
    leave_end = t0 + timedelta(hours=4)
    fx1 = leave_end + timedelta(hours=4)
    bar2 = fx1 + timedelta(hours=4)
    fx2 = bar2
    bar3 = fx2 + timedelta(hours=4)
    bars = [SimpleNamespace(dt=t0), SimpleNamespace(dt=fx2), SimpleNamespace(dt=bar3)]
    enter = _seg("down", t0, t0 + timedelta(hours=4), 100.0, 90.0)
    last = _seg("down", t0 + timedelta(hours=4), leave_end, 95.0, 80.0,
                kind="provisional", confirmed=False)
    zs = SimpleNamespace(enter_idx=0, body_indices=(0,), seg_indices=(0,),
                         zd=70.0, zg=85.0, gg=100.0, dd=60.0)
    eng = object.__new__(ce.ChanlunEngine)
    eng.bars = bars
    eng._fake_segs = [enter, last]
    eng._fake_zss = [zs]
    eng._fake_fx = [
        SimpleNamespace(dt=fx1, mark="顶分型", low=70.0, high=88.0),
        SimpleNamespace(dt=fx2, mark="顶分型", low=70.0, high=84.0),
    ]
    monkeypatch.setattr(ce.ChanlunEngine, "seg_list", property(lambda self: self._fake_segs))
    monkeypatch.setattr(ce.ChanlunEngine, "seg_zs_list", property(lambda self: self._fake_zss))
    monkeypatch.setattr(ce.ChanlunEngine, "fx_list", property(lambda self: self._fake_fx))
    eng._struct_guard = contextlib.nullcontext
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, False) is None


def test_fractal_candidate_not_gated_by_formal_trend(monkeypatch):
    """R67：虚拟段成立当根的分型候选不能被正式一买的趋势门延后。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_BP1_REQUIRE_TREND", True)
    monkeypatch.setattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)
    eng = _fake_engine(monkeypatch, sell=False)
    eng._seg_div_level = lambda zss, s: "consolidation"
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, True)
    assert r is not None and r.has_signal
    assert r.trigger_mode == "fractal" and r.provisional


def test_fractal_candidate_uses_virtual_segment_end_fx(monkeypatch):
    """R68：用虚拟段 end_fx_dt 触发，而不是段内极值 end_dt。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)
    eng = _fake_engine(monkeypatch, sell=False)
    last = eng.seg_list[-1]
    fx_dt = eng.fx_list[0].dt
    last.end_fx_dt = fx_dt
    last.end_dt = fx_dt - timedelta(hours=10)
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, True)
    assert r is not None and r.has_signal
    assert r.trigger_mode == "fractal"
    assert r.price_dt == fx_dt


# ===========================================================================
# 2026-12-17（用户选 B）：盘整背驰候选不冒充一买/一卖
#   原文 27 课：「如果在第一个中枢就出现背驰，那不会是真正意义上的背驰，
#   只能算是盘整背驰」→ 单中枢（div_level=consolidation）的分型候选改报
#   `seg_cons_buy/seg_cons_sell`：不算 seg_buy1/seg_sell1、不进一卖登记、
#   不产信号载荷（不落库不推送），只作图上「盘整背驰(候选)」提示。
# ===========================================================================
def test_consolidation_fractal_candidate_is_not_first_class(monkeypatch):
    """单中枢分型候选 → 盘整背驰类型（seg_cons_sell），不是一卖、不产信号载荷。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_BP1_REQUIRE_TREND", True)
    monkeypatch.setattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)
    eng = _fake_engine(monkeypatch, sell=True)
    eng._seg_div_level = lambda zss, s: "consolidation"
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, False)
    assert r is not None and r.has_signal
    assert r.point_type == segment_points.SEG_CONS_SELL
    assert r.point_type != segment_points.SEG_SELL1
    assert r.trigger_mode == "fractal" and r.provisional
    assert "盘整背驰候选" in r.message
    # 不是买卖点 → 不产信号载荷（main 不落库/不推送/不进一卖登记）
    assert main.seg_point_event_payload(r) is None
    # 也不进「一卖」闸门/登记（_seg1_by_zs 不得被这个候选写入）
    ce.ChanlunEngine._seg1_gate_and_register(eng, r, False, eng.seg_list, eng.seg_zs_list, None)
    assert not getattr(eng, "_seg1_by_zs", {}).get(segment_points.SEG_SELL1)


def test_consolidation_fractal_candidate_buy_mirror(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)
    eng = _fake_engine(monkeypatch, sell=False)
    eng._seg_div_level = lambda zss, s: "consolidation"
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, True)
    assert r is not None and r.point_type == segment_points.SEG_CONS_BUY
    assert main.seg_point_event_payload(r) is None


def test_trend_fractal_candidate_still_first_class(monkeypatch):
    """趋势背驰（同向中枢链≥2）的分型候选仍是一买/一卖。"""
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)
    eng = _fake_engine(monkeypatch, sell=True)   # _fake_engine 默认 level=trend
    r = ce.ChanlunEngine._seg_fractal_candidate(eng, False)
    assert r is not None and r.point_type == segment_points.SEG_SELL1


def test_cons_consolidation_candidate_point_broken():
    """盘整背驰候选同样按「越过锚定价位即否证」标 broken（×）。"""
    assert segment_points.point_broken("seg_cons_sell", 100.0, 100.5, 99.0) is True
    assert segment_points.point_broken("seg_cons_sell", 100.0, 99.9, 99.0) is False
    assert segment_points.point_broken("seg_cons_buy", 100.0, 101.0, 99.5) is True
    assert segment_points.point_broken("seg_cons_buy", 100.0, 101.0, 100.2) is False
