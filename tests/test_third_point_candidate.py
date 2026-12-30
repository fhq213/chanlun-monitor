"""R123（2026-12-17 用户拍板）：三买/三卖「回试低点」早候选。

原文 20 课：「第三类买卖点定理：一个次级别走势类型向上离开缠中说禅走势中枢，然后以
一个次级别走势类型回试，其低点不跌破 ZG，则构成第三类买点；……必须是第一次。」
「第三类买卖点比第一、二类要后知后觉。」

口径（用户 2026-12-17）：
  · 候选 = 回试途中反向笔终点分型；低点 ≥ ZG（三卖：高点 ≤ ZD）；只图上标
    「三买(候选)+N根」、作废打×，**不推送不落库**；
  · 回试继续新低（仍 ≥ ZG）→ 旧候选被打×、按新低再报（候选不写 `_third_state`）；
  · 回试曾跌破 ZG → 本轮失败（"必须是第一次"）；
  · 回试段成立 → 结构侧 `third_point` 确认（不在本文件）。
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import chanlun_engine as ce
import config
import main
import segment_points


def _seg(direction, start, end, high, low, *, confirmed=True, kind="normal",
         bi_indices=(0, 2), end_px=None):
    return SimpleNamespace(
        direction=direction, start_dt=start, end_dt=end,
        high=high, low=low, end_px=(high if end_px is None else end_px),
        kind=kind, confirmed=confirmed, bi_indices=bi_indices,
    )


def _make(monkeypatch, *, is_buy=True, leave_high=120.0, leave_low=80.0,
          zg=100.0, zd=90.0, fx_low=105.0, fx_high=115.0,
          post_lows=None, post_highs=None, bi_dir="down",
          bi_edt="fx", bi_sdt="leave_end", extra_tail=None,
          leave_confirmed=False, leave_kind="provisional"):
    """构造只含「离开段 + 回试分型」的最小替身引擎。"""
    t0 = datetime(2026, 12, 15, 16, 0)
    leave_end = t0 + timedelta(hours=4)
    fx_dt = leave_end + timedelta(hours=4)
    bar_dt = fx_dt + timedelta(hours=4)
    bars = [
        SimpleNamespace(dt=t0, low=leave_low, high=leave_high),
        SimpleNamespace(dt=leave_end, low=leave_low, high=leave_high),
        SimpleNamespace(dt=fx_dt, low=fx_low, high=fx_high),
        SimpleNamespace(dt=bar_dt, low=fx_low, high=fx_high),
    ]
    if post_lows:
        # 在 leave_end 与 fx_dt 之间插入「回试途中」K线
        mid = []
        for j, lo in enumerate(post_lows):
            mid.append(SimpleNamespace(
                dt=leave_end + timedelta(minutes=30 * (j + 1)),
                low=lo, high=(post_highs[j] if post_highs else fx_high)))
        bars = bars[:2] + mid + bars[2:]
    enter = _seg("up" if is_buy else "down", t0, t0 + timedelta(hours=2),
                 leave_high, leave_low, confirmed=True)
    segs = [enter, _seg("up" if is_buy else "down", t0 + timedelta(hours=2),
                        leave_end, leave_high, leave_low,
                        confirmed=leave_confirmed, kind=leave_kind,
                        bi_indices=(0, 2))]
    if extra_tail:
        segs.extend(extra_tail(leave_end, leave_high, leave_low))
    zs = SimpleNamespace(enter_idx=0, body_indices=(0,), seg_indices=(0,),
                         zd=zd, zg=zg, gg=zg, dd=zd,
                         leave_idx=None, trendKind="consolidation")
    edt = fx_dt if bi_edt == "fx" else (leave_end if bi_edt == "leave_end" else bi_edt)
    sdt = leave_end if bi_sdt == "leave_end" else bi_sdt
    # 前一反向笔：三买=向上笔（起点 low 默认 110 > 回试低点 105 → 回试笔破坏了它）；
    # 三卖=向下笔（起点 high 默认 85 < 回抽高点 90 → 反抽笔升破它）。
    _prev_low = leave_low + 30.0 if is_buy else fx_low
    _prev_high = leave_high if is_buy else zd - 5.0
    prev_bi = SimpleNamespace(
        direction="up" if is_buy else "down",
        sdt=leave_end - timedelta(hours=2),
        edt=leave_end - timedelta(hours=1),
        high=_prev_high, low=_prev_low)
    bis = [prev_bi,
           SimpleNamespace(direction=bi_dir, sdt=sdt, edt=edt,
                           high=fx_high, low=fx_low)]
    eng = object.__new__(ce.ChanlunEngine)
    eng.bars = bars
    eng._fake_segs = segs
    eng._fake_zss = [zs]
    eng._fake_fx = [SimpleNamespace(dt=fx_dt, mark="底分型" if is_buy else "顶分型",
                                    low=fx_low, high=fx_high)]
    eng._fake_bis = bis
    monkeypatch.setattr(ce.ChanlunEngine, "seg_list", property(lambda self: self._fake_segs))
    monkeypatch.setattr(ce.ChanlunEngine, "seg_zs_list", property(lambda self: self._fake_zss))
    monkeypatch.setattr(ce.ChanlunEngine, "fx_list", property(lambda self: self._fake_fx))
    monkeypatch.setattr(ce.ChanlunEngine, "bi_list", property(lambda self: self._fake_bis))
    eng._last_dt = bar_dt
    eng._struct_guard = contextlib.nullcontext
    return eng, leave_end, fx_dt


def _on(monkeypatch):
    monkeypatch.setattr(config, "SEG_BP_TRIGGER", "fractal")
    monkeypatch.setattr(config, "SEG_TENTATIVE_ENABLED", True)
    monkeypatch.setattr(config, "SEG_THIRD_FRACTAL_TRIGGER_ENABLED", True)


def test_buy_candidate_at_retest_low(monkeypatch):
    _on(monkeypatch)
    eng, leave_end, fx_dt = _make(monkeypatch, is_buy=True)
    r = ce.ChanlunEngine._seg_fractal_third_candidate(eng, True)
    assert r is not None and r.point_type == segment_points.SEG_BUY3
    assert r.trigger_mode == "fractal" and r.provisional
    assert r.signal_price == 105.0 and r.price_dt == fx_dt
    assert r.seg_start_dt == leave_end          # 与结构三买同锚：回试段起点=离开段终点
    assert "回试低点" in r.message
    # 只图上：不产信号载荷
    assert main._chart_only_seg_point(r) is True
    assert main.seg_point_event_payload(r) is None


def test_low_equal_zg_is_allowed(monkeypatch):
    """用户口径「不跌破」取等号：低点 == ZG 仍算不跌破。"""
    _on(monkeypatch)
    eng, *_ = _make(monkeypatch, is_buy=True, fx_low=100.0, zg=100.0)
    r = ce.ChanlunEngine._seg_fractal_third_candidate(eng, True)
    assert r is not None and r.signal_price == 100.0


def test_low_below_zg_rejected(monkeypatch):
    _on(monkeypatch)
    eng, *_ = _make(monkeypatch, is_buy=True, fx_low=99.9, zg=100.0)
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None


def test_retest_dipped_into_zs_rejected(monkeypatch):
    """回试途中曾跌破 ZG → 本轮形态失败（原文「必须是第一次」）→ 不再出候选。"""
    _on(monkeypatch)
    eng, *_ = _make(monkeypatch, is_buy=True, post_lows=[98.0, 95.0])
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None


def test_requires_reverse_bi_ending_at_fx(monkeypatch):
    """回试必须走出反向笔且分型=该笔终点；否则只是离开段里的回调。"""
    _on(monkeypatch)
    eng, *_ = _make(monkeypatch, bi_dir="up")           # 最后一笔仍向上 → 拒绝
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None
    eng, *_ = _make(monkeypatch, bi_edt="leave_end")    # 笔终点 ≠ 分型 → 拒绝
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None


def test_requires_leave_still_last_usable(monkeypatch):
    """回试段已成独立段 → 候选让位结构侧 third_point。"""
    _on(monkeypatch)

    def _tail(leave_end, high, low):
        return [_seg("down", leave_end, leave_end + timedelta(hours=1),
                     high, low, confirmed=False, kind="provisional")]

    eng, *_ = _make(monkeypatch, extra_tail=_tail)
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None


def test_sell_candidate_mirror(monkeypatch):
    """三卖：向下离开破 ZD → 反抽顶分型高点 ≤ ZD；最后一笔向上。"""
    _on(monkeypatch)
    eng, leave_end, fx_dt = _make(
        monkeypatch, is_buy=False, leave_high=110.0, leave_low=80.0,
        zg=100.0, zd=90.0, fx_low=85.0, fx_high=90.0,
        bi_dir="up")
    r = ce.ChanlunEngine._seg_fractal_third_candidate(eng, False)
    assert r is not None and r.point_type == segment_points.SEG_SELL3
    assert r.signal_price == 90.0 and r.price_dt == fx_dt
    assert r.seg_start_dt == leave_end
    # 高点升破 ZD → 拒绝
    eng2, *_ = _make(monkeypatch, is_buy=False, fx_low=85.0, fx_high=90.1,
                     bi_dir="up")
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng2, False) is None


def test_candidate_does_not_lock_third_state(monkeypatch):
    """候选不写 `_third_state`（该闸门只锁结构三买/三卖）→ 后续新低仍可再报。"""
    _on(monkeypatch)
    eng, *_ = _make(monkeypatch, is_buy=True)
    r = ce.ChanlunEngine._seg_fractal_third_candidate(eng, True)
    assert r is not None
    eng._third_state = {}
    eng._seg1_state = {}
    eng._seg1_by_zs = {}
    eng._seg1_gate_and_register(r, True, eng.seg_list, eng.seg_zs_list, None)
    assert not eng._third_state                     # 候选不锁中枢
    # 结构三买（trigger_mode 为空）照常锁
    r2 = segment_points.SegPointResult(
        has_signal=True, point_type=segment_points.SEG_BUY3, is_buy=True,
        message="结构三买", signal_price=95.0, seg_start_dt=r.seg_start_dt,
        seg_idx=1, zs_zd=90.0, zs_zg=100.0, provisional=False,
    )
    out = ce.ChanlunEngine._seg1_gate_and_register(
        eng, r2, True, eng.seg_list, eng.seg_zs_list, None)
    assert out.has_signal
    assert eng._third_state.get("buy")                # 结构确认才锁
    # 同中枢再来的结构三买 → 被闸门挡
    out2 = ce.ChanlunEngine._seg1_gate_and_register(
        eng, r2, True, eng.seg_list, eng.seg_zs_list, None)
    assert not out2.has_signal


def test_switch_off_returns_none(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setattr(config, "SEG_THIRD_FRACTAL_TRIGGER_ENABLED", False)
    eng, *_ = _make(monkeypatch, is_buy=True)
    assert ce.ChanlunEngine._seg_fractal_third_candidate(eng, True) is None
