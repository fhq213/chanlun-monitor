"""R124（2026-12-18 用户口径）：三买/三卖 = 第三笔成立（回试虚拟段成立）+ 回调不回到中枢，
由**成立分型**触发、标记**成立分型的低点/高点**。

原文 20 课：「一个次级别走势类型向上离开缠论走势中枢，然后以一个次级别走势类型回试，
其低点不跌破 ZG，则构成第三类买点……」
用户 2026-12-18：判据改成「第三笔成立且该虚拟段回调没有任何极值回到中枢，由成立分型
触发且标记成立分型的低点」。KORU 5m 2026-12-17 三买：回试段最低 5.969 在第 1 笔
01:15；成立分型（第三笔终点）低点 5.981 @03:35；报出 03:45 → +2 根。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import chanlun_engine as ce
import config
import segment_points


def _seg(direction, start, end, high, low, *, confirmed=True, kind="normal",
         bi_indices=(0, 2), end_px=None):
    return SimpleNamespace(
        direction=direction, start_dt=start, end_dt=end,
        high=high, low=low, end_px=(high if end_px is None else end_px),
        kind=kind, confirmed=confirmed, bi_indices=bi_indices,
        ext_dt=None, ext_px=None, end_fx_dt=None,
    )


def _zs(zg=100.0, zd=90.0):
    return SimpleNamespace(seg_indices=(0,), body_indices=(0,), enter_idx=0,
                           zg=zg, zd=zd, gg=zg, dd=zd, leave_idx=None,
                           trendKind="consolidation")


def _third_buy_segs(low=100.0):
    """离开段（up 破 ZG 100）+ 回试段（down 低点 low）。"""
    t0 = datetime(2026, 12, 17, 22, 0)
    return [
        _seg("down", t0, t0 + timedelta(hours=1), 100.0, 90.0, bi_indices=(0, 2)),
        _seg("up", t0 + timedelta(hours=1), t0 + timedelta(hours=2),
             120.0, 90.0, bi_indices=(2, 4)),
        _seg("down", t0 + timedelta(hours=2), t0 + timedelta(hours=4),
             115.0, low, confirmed=False, kind="provisional",
             bi_indices=(4, 6), end_px=low),
    ]


def test_third_buy_allows_low_equal_zg():
    """用户口径「不跌破」取等号：回试段低点 == ZG 仍构成三买。"""
    segs = _third_buy_segs(low=100.0)
    r = segment_points.third_point(segs, [_zs(zg=100.0, zd=90.0)], True,
                                   allow_tentative=True)
    assert r.has_signal and r.point_type == segment_points.SEG_BUY3
    # 判据价（函数内）= 回试段低点；标记价由引擎 R124 改成成立分型极值
    assert r.signal_price == 100.0


def test_third_buy_rejects_low_below_zg():
    segs = _third_buy_segs(low=99.9)
    r = segment_points.third_point(segs, [_zs(zg=100.0, zd=90.0)], True,
                                   allow_tentative=True)
    assert not r.has_signal


def test_third_sell_allows_high_equal_zd():
    t0 = datetime(2026, 12, 17, 22, 0)
    segs = [
        _seg("up", t0, t0 + timedelta(hours=1), 110.0, 100.0),
        _seg("down", t0 + timedelta(hours=1), t0 + timedelta(hours=2),
             110.0, 80.0),                                  # 离开段：向下破 ZD 90
        _seg("up", t0 + timedelta(hours=2), t0 + timedelta(hours=4),
             90.0, 80.0, confirmed=False, kind="provisional",
             bi_indices=(4, 6), end_px=90.0),             # 回抽高点 == ZD
    ]
    r = segment_points.third_point(segs, [_zs(zg=100.0, zd=90.0)], False,
                                   allow_tentative=True)
    assert r.has_signal and r.point_type == segment_points.SEG_SELL3
    # 高点 > ZD → 拒绝
    segs2 = list(segs)
    segs2[2] = _seg("up", t0 + timedelta(hours=2), t0 + timedelta(hours=4),
                    90.1, 80.0, confirmed=False, kind="provisional",
                    bi_indices=(4, 6), end_px=90.1)
    r2 = segment_points.third_point(segs2, [_zs(zg=100.0, zd=90.0)], False,
                                    allow_tentative=True)
    assert not r2.has_signal


def _fake_engine(monkeypatch, fx_low=98.1, fx_high=115.0):
    segs = _third_buy_segs(low=96.9)          # 回试段低点 96.9（第1笔）
    fx_dt = datetime(2026, 12, 18, 3, 35)
    rep_dt = datetime(2026, 12, 18, 3, 45)
    eng = object.__new__(ce.ChanlunEngine)
    eng._fake_segs = segs
    eng._fake_zss = [_zs(zg=90.0, zd=80.0)]
    eng._fake_fx = [SimpleNamespace(dt=fx_dt, mark="底分型", low=fx_low,
                                    high=fx_high)]
    eng._last_dt = rep_dt
    eng._seg1_state = {}
    eng._seg1_by_zs = {}
    eng._third_state = {}
    monkeypatch.setattr(ce.ChanlunEngine, "seg_list", property(lambda self: self._fake_segs))
    monkeypatch.setattr(ce.ChanlunEngine, "seg_zs_list", property(lambda self: self._fake_zss))
    monkeypatch.setattr(ce.ChanlunEngine, "fx_list", property(lambda self: self._fake_fx))
    return eng, segs, fx_dt, rep_dt


def test_mark_uses_establishing_fractal_low_not_retest_low(monkeypatch):
    """标记 = 成立分型低点（第三笔终点 98.1），不是回试段最低点 96.9（第1笔）。"""
    eng, segs, fx_dt, rep_dt = _fake_engine(monkeypatch)
    zs = _zs(zg=90.0, zd=80.0)
    segs[2].end_fx_dt = fx_dt       # 回试段终点分型（成立分型）
    r = segment_points.third_point(segs, [zs], True, allow_tentative=True)
    assert r.has_signal and r.signal_price == 96.9      # 函数内仍是回试段低点（第1笔）
    r = eng._third_point_fx_anchor(r, segs, True)
    assert r.signal_price == 98.1                        # 改为成立分型低点（第三笔终点）
    assert r.price_dt == fx_dt                           # 分型时间
    # R70：报出根写 price_dt，分型时间存 anchor_dt → 图上 +N根 = 分型→报出
    r = eng._seg1_gate_and_register(r, True, segs, [zs], None)
    assert r.price_dt == rep_dt and r.anchor_dt == fx_dt
    assert (rep_dt - r.anchor_dt) == timedelta(minutes=10)   # 03:35 → 03:45 = +2 根(5m)


def test_mark_sell_uses_fractal_high(monkeypatch):
    eng, segs, fx_dt, rep_dt = _fake_engine(monkeypatch, fx_low=80.0,
                                            fx_high=88.5)
    eng._fake_fx[0] = SimpleNamespace(dt=fx_dt, mark="顶分型", low=80.0,
                                      high=88.5)
    t0 = datetime(2026, 12, 18, 1, 0)
    segs = [
        _seg("up", t0, t0 + timedelta(hours=1), 110.0, 100.0),
        _seg("down", t0 + timedelta(hours=1), t0 + timedelta(hours=2),
             110.0, 80.0),
        _seg("up", t0 + timedelta(hours=2), t0 + timedelta(hours=4),
             90.0, 80.0, confirmed=False, kind="provisional",
             bi_indices=(4, 6), end_px=90.0),
    ]
    segs[2].end_fx_dt = fx_dt
    eng._fake_segs = segs
    r = segment_points.third_point(segs, [_zs()], False, allow_tentative=True)
    assert r.has_signal and r.signal_price == 90.0
    r = eng._third_point_fx_anchor(r, segs, False)
    assert r.signal_price == 88.5 and r.price_dt == fx_dt


def test_anchor_skipped_when_no_fractal_found(monkeypatch):
    """找不到成立分型 → 不改写（保持 third_point 原值，不影响判定）。"""
    eng, segs, fx_dt, rep_dt = _fake_engine(monkeypatch)
    zs = _zs(zg=90.0, zd=80.0)
    segs[2].end_fx_dt = datetime(2026, 12, 18, 3, 40)   # 无对应分型
    r = segment_points.third_point(segs, [zs], True, allow_tentative=True)
    r2 = eng._third_point_fx_anchor(r, segs, True)
    assert r2.signal_price == 96.9


def test_pen_level_third_candidate_disabled_by_default():
    """R123 笔级候选（不等段成型）默认/生产关闭（用户 2026-12-18 口径）。"""
    assert config.SEG_THIRD_FRACTAL_TRIGGER_ENABLED is False
