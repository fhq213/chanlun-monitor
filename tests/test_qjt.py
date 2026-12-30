"""QJT Phase 2 log 状态机测试（离线，mock 子级别切片）。"""
from datetime import datetime
from unittest.mock import patch

import qjt
import sublevel_slice


def _sl(**kw):
    base = dict(ok=True, base_iv="15m", sub_iv="5m", p_start="2026-01-01 00:00:00",
                p_end="2026-01-01 02:00:00", n_bars=120, seg_n=12, seg_zs_n=2,
                trend=True, has_same_dir_point=True, q_kind="seg_buy1",
                reason="", level_proxy=True)
    base.update(kw)
    return sublevel_slice.SliceResult(**base)


ANCHOR = datetime(2026, 1, 1, 0, 0)
P_END = datetime(2026, 1, 1, 2, 0)
BARS = lambda iv: []  # noqa: E731


def test_confirmed_when_child_has_first_class_point():
    with patch.object(qjt.sublevel_slice, "analyze", return_value=_sl()):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1, BARS)
    assert r.state == "confirmed"
    assert r.child_iv == "5m" and r.seg_zs_n == 2
    assert r.q_kind == "seg_buy1" and r.child_point is True
    assert r.payload()["qjtState"] == "confirmed"


def test_pending_without_child_point():
    with patch.object(qjt.sublevel_slice, "analyze",
                      return_value=_sl(has_same_dir_point=False, q_kind=None)):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1, BARS)
    assert r.state == "pending"
    assert "同向一类点" in r.reason


def test_pending_when_child_zs_insufficient():
    with patch.object(qjt.sublevel_slice, "analyze", return_value=_sl(seg_zs_n=0)):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_sell1", ANCHOR, P_END, -1, BARS)
    assert r.state == "pending"
    assert "段中枢" in r.reason


def test_failed_when_slice_raises_or_missing_window():
    with patch.object(qjt.sublevel_slice, "analyze", side_effect=RuntimeError("x")):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1, BARS)
    assert r.state == "failed"
    r2 = qjt.evaluate("BTCUSDT", "15m", "seg_buy1", None, P_END, 1, BARS)
    assert r2.state == "failed"


def test_third_class_is_structural_without_child_scan():
    with patch.object(qjt.sublevel_slice, "analyze", side_effect=AssertionError("不应调用")):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy3", ANCHOR, P_END, 1, BARS)
    assert r.state == "confirmed"
    assert r.kind == "third" and "形态学" in r.reason


def test_second_class_uses_child_first_class_point():
    with patch.object(qjt.sublevel_slice, "analyze", return_value=_sl()):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy2", ANCHOR, P_END, 1, BARS)
    assert r.state == "confirmed"
    assert r.kind == "second" and "二类买卖点定理" in r.reason


def test_unknown_type_is_skipped():
    r = qjt.evaluate("BTCUSDT", "15m", "seg_fill_buy", ANCHOR, P_END, 1, BARS)
    assert r.state == "skipped"
    assert qjt.submit("BTCUSDT", "15m", "seg_fill_buy", ANCHOR, P_END, 1, BARS) is None


def test_status_reset():
    qjt.reset()
    s = qjt.status()
    assert s["enabled"] is True and s["mode"] in ("log", "off")
    assert s["pending"] == 0 and s["results"] == []


class _FakeBar:
    def __init__(self, dt):
        self.dt = dt


def test_historical_child_point_fallback_confirms():
    """子级末段无点，但历史窗口内已有一类点 → confirmed（Phase 3 fallback）。"""
    from datetime import timedelta
    from unittest.mock import patch
    bars = [_FakeBar(ANCHOR - timedelta(minutes=600) + timedelta(minutes=1 * i))
            for i in range(700)]
    child_pt = {"div_type": "seg_buy1",
                "bar_dt": ANCHOR + timedelta(minutes=5)}
    with patch.object(qjt.sublevel_slice, "analyze",
                      return_value=_sl(has_same_dir_point=False, q_kind=None)), \
         patch.object(qjt.segpoint_replay, "_replay_seg_point_history",
                      return_value=[child_pt]):
        r = qjt.evaluate("BTCUSDT", "15m", "seg_buy1", ANCHOR,
                         ANCHOR + timedelta(minutes=60), 1, lambda iv: bars)
    assert r.state == "confirmed"
    assert r.child_iv == "5m" and r.q_kind == "seg_buy1"
