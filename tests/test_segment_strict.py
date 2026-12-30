"""R93：严格 67 课段档（SEG_FEATURE_SEQ_STRICT）不变量。"""
from __future__ import annotations

from datetime import datetime, timedelta

import segment


class _Bi:
    """最小笔替身（鸭子类型：direction/sdt/edt/low/high/length）。"""

    def __init__(self, direction, low, high, sdt, edt, length=6):
        self.direction = direction
        self.low = low
        self.high = high
        self.sdt = sdt
        self.edt = edt
        self.length = length


def _mk_bis(prices, start=None):
    """价格折线 → 交替笔（每段都是单边）。"""
    t0 = start or datetime(2026, 1, 1)
    bis = []
    for k in range(len(prices) - 1):
        a, b = prices[k], prices[k + 1]
        dirn = "up" if b > a else "down"
        bis.append(_Bi(dirn, min(a, b), max(a, b), t0, t0 + timedelta(hours=4)))
        t0 += timedelta(hours=4)
    return bis


def _zigzag(n=60, amp=1.0):
    """构造震荡行情：上行 + 回抽交替。"""
    prices = [100.0]
    val = 100.0
    for k in range(n):
        val += amp if k % 2 == 0 else -amp * 0.8
        prices.append(val)
    return prices


def _check_invariants(segs, bis):
    dirs = []
    for i, s in enumerate(segs):
        i0, i1 = s.bi_indices
        n = i1 - i0 + 1
        assert n >= 3, f"第 {i} 段只有 {n} 笔"
        assert n % 2 == 1, f"第 {i} 段笔数 {n} 不是奇数"
        if i:
            assert s.bi_indices[0] == segs[i - 1].bi_indices[1] + 1, "段之间不连续"
            assert s.direction != segs[i - 1].direction, "段方向没有交替"
        mem = bis[i0:i1 + 1]
        lo = min(float(b.low) for b in mem)
        hi = max(float(b.high) for b in mem)
        if s.direction == "down":
            assert abs(float(s.end_px) - lo) < 1e-6, f"第 {i} 段终点不是极值"
        else:
            assert abs(float(s.end_px) - hi) < 1e-6, f"第 {i} 段终点不是极值"
        dirs.append(s.direction)


def test_strict_segments_satisfy_67_rules():
    bis = _mk_bis(_zigzag())
    segs = segment.derive_segments(bis, mode="feature_seq", strict_fx=True)
    assert segs
    _check_invariants(segs, bis)
    assert all(s.kind in ("normal", "provisional") for s in segs), \
        "严格档不应产出 broadening / break / single"


def test_strict_flag_defaults_to_config(monkeypatch):
    bis = _mk_bis(_zigzag())
    monkeypatch.setattr(segment.config, "SEG_FEATURE_SEQ_STRICT", False, raising=False)
    loose = segment.derive_segments(bis, mode="feature_seq")
    monkeypatch.setattr(segment.config, "SEG_FEATURE_SEQ_STRICT", True, raising=False)
    strict = segment.derive_segments(bis, mode="feature_seq")
    assert [s.bi_indices for s in loose] != [s.bi_indices for s in strict] or \
        all(s.kind in ("normal", "provisional") for s in strict)


def test_explicit_strict_overrides_config(monkeypatch):
    bis = _mk_bis(_zigzag())
    monkeypatch.setattr(segment.config, "SEG_FEATURE_SEQ_STRICT", False, raising=False)
    segs = segment.derive_segments(bis, mode="feature_seq", strict_fx=True)
    assert all(s.kind in ("normal", "provisional") for s in segs)


def test_race_mode_ignores_strict_flag():
    """严格档只对 feature_seq 生效；race 行为不变（生产安全）。"""
    bis = _mk_bis(_zigzag())
    a = segment.derive_segments(bis, mode="race", strict_fx=False)
    b = segment.derive_segments(bis, mode="race", strict_fx=True)
    assert [s.bi_indices for s in a] == [s.bi_indices for s in b]
