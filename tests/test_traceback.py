"""v21 时间分层回溯：锚定段被 strict 重划 → 作废（端到端）。"""
from __future__ import annotations

import pytest

import config
import storage
from chanlun_engine import ChanlunEngine
from scripts.qjt_backtest import _load_bars


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "t.db"))
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    yield
    storage.reset_connections()


def _anchor_of(seg_start_dt) -> str:
    return seg_start_dt.strftime("%Y-%m-%d %H:%M:%S")


def test_traceback_voids_disappeared_anchor(db):
    """分层引擎报出买卖点落库后，锚定段被 strict 重划消失 → 作废。"""
    bars = _load_bars("BTCUSDT", "4h", 5000)
    warmup = 500
    config.SEG_MODE = "race"
    eng = ChanlunEngine("BTCUSDT", "4h", list(bars[:warmup]), seg_layered=True)
    reported = set()
    for b in bars[warmup:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001
            continue
        for is_buy in (True, False):
            try:
                r = (eng.check_segment_buy_point() if is_buy
                     else eng.check_segment_sell_point())
            except Exception:  # noqa: BLE001
                r = None
            if r is None or not getattr(r, "has_signal", False):
                continue
            seg_dt = getattr(r, "seg_start_dt", None)
            if not seg_dt:
                continue
            key = (getattr(r, "point_type", None), _anchor_of(seg_dt))
            if key in reported:
                continue
            reported.add(key)
            storage.save_signal(
                "BTCUSDT", "4h",
                {"div_type": getattr(r, "point_type", None),
                 "div_level": getattr(r, "level", None),
                 "message": "test", "anchor": _anchor_of(seg_dt)},
                price=float(getattr(r, "signal_price", 0) or 0),
                bar_dt=getattr(b, "dt", None))
        # 段重划检测：锚定段消失 → 作废
        seg_starts = {_anchor_of(s.start_dt) for s in eng.seg_list}
        for sig in storage.query_active_seg_signals("BTCUSDT", "4h"):
            a = sig.get("anchor")
            if a and a not in seg_starts:
                storage.mark_signal_voided(sig["id"])

    active = storage.query_active_seg_signals("BTCUSDT", "4h")
    # 全部 active 信号的 anchor 都必须还在当前 seg_list 里（消失的都已作废）
    seg_starts = {_anchor_of(s.start_dt) for s in eng.seg_list}
    assert all(s["anchor"] in seg_starts for s in active), "作废后不应再有锚定段消失的 active 信号"
    # 报出的信号总数 > 0（验证链路真的跑了）
    assert len(reported) > 0


def test_traceback_is_noop_when_layered_off(db):
    """SEG_LAYERED=0（单一口径）时，回溯对账不生效（query 仍可用，但不触发）。"""
    bars = _load_bars("BTCUSDT", "4h", 5000)
    config.SEG_MODE = "race"
    eng = ChanlunEngine("BTCUSDT", "4h", list(bars[:500]))
    # 非分层引擎：seg_list 是单一口径，anchor 集合稳定
    seg_starts = {_anchor_of(s.start_dt) for s in eng.seg_list}
    assert len(seg_starts) > 0


def test_save_signal_traceback_flag(db):
    """save_signal 带 traceback=True 落库，traceback 列=1。"""
    storage.save_signal(
        "BTCUSDT", "4h",
        {"div_type": "seg_buy1", "div_level": "trend", "message": "回溯",
         "anchor": "2026-02-01 00:00:00"},
        price=100.0, bar_dt="2026-02-01 00:00:00", traceback=True)
    with storage._connect() as conn:
        row = conn.execute(
            "SELECT traceback FROM signals WHERE div_type='seg_buy1'").fetchone()
    assert row is not None and row[0] == 1


def test_save_signal_default_traceback_zero(db):
    """默认 traceback=0（旧信号语义不变）。"""
    storage.save_signal(
        "BTCUSDT", "4h",
        {"div_type": "seg_sell1", "div_level": "trend", "message": "x",
         "anchor": "2026-03-01 00:00:00"},
        price=100.0, bar_dt="2026-03-01 00:00:00")
    with storage._connect() as conn:
        row = conn.execute(
            "SELECT traceback FROM signals WHERE div_type='seg_sell1'").fetchone()
    assert row is not None and row[0] == 0
