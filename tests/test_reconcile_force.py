"""R81：环境恢复后的强制对账（reconcile(force=True) 跳过数据新鲜闸门）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import config
import main


class _FakeEngine:
    def __init__(self, last_dt):
        self.last_dt = last_dt
        self.symbol = "BTCUSDT"
        self.interval = "15m"

    def status(self):
        return {}


def _ctx(engine):
    return SimpleNamespace(name="BTCUSDT 15m", symbol="BTCUSDT",
                           interval="15m", engine=engine)


def test_force_reconcile_bypasses_freshness_gate(monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    eng = _FakeEngine(now)                     # 数据「很新鲜」
    calls = []
    monkeypatch.setattr(main, "backfill", lambda ctx: calls.append(ctx.name))
    monkeypatch.setattr(main, "interval_seconds", lambda iv: 900)
    monkeypatch.setattr(config, "STALE_BAR_MULTIPLIER", 3)
    monkeypatch.setattr(config, "RESYNC_REBUILD_MULTIPLIER", 100)
    main.reconcile(_ctx(eng), force=True)
    assert calls == ["BTCUSDT 15m"], "强制对账必须真的补数据"


def test_without_force_fresh_data_is_skipped(monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    eng = _FakeEngine(now)
    calls = []
    monkeypatch.setattr(main, "backfill", lambda ctx: calls.append(ctx.name))
    monkeypatch.setattr(main, "interval_seconds", lambda iv: 900)
    monkeypatch.setattr(config, "STALE_BAR_MULTIPLIER", 3)
    monkeypatch.setattr(config, "RESYNC_REBUILD_MULTIPLIER", 100)
    main.reconcile(_ctx(eng))                  # 常规心跳：新鲜就跳过
    assert calls == []


def test_rebuild_path_still_works(monkeypatch):
    """滞后超过重建阈值时仍然直接重建（force 不改变这条路径）。"""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    eng = _FakeEngine(now - timedelta(days=3))
    calls = []
    monkeypatch.setattr(main, "interval_seconds", lambda iv: 900)
    monkeypatch.setattr(config, "STALE_BAR_MULTIPLIER", 3)
    monkeypatch.setattr(config, "RESYNC_REBUILD_MULTIPLIER", 10)
    monkeypatch.setattr(main, "init_engine",
                        lambda s, i: calls.append((s, i)) or _FakeEngine(now))
    monkeypatch.setattr(main.storage, "save_status", lambda *a, **k: None)
    main.reconcile(_ctx(eng), force=True)
    assert calls == [("BTCUSDT", "15m")], "缺口过大应全量重建而不是逐根补"


def test_resume_mark_triggers_immediate_force_reconcile(monkeypatch, tmp_path):
    """R81：resume 标记被消费时，所有组合都应强制对账一次，且标记清除。"""
    import env_clock

    monkeypatch.setattr(env_clock, "RESUME_MARK", tmp_path / "resume.mark")
    monkeypatch.setattr(env_clock, "RUNTIME_DIR", tmp_path)
    env_clock.write_resume_mark(595.0, "watchdog")

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    calls = []
    monkeypatch.setattr(main, "backfill", lambda ctx: calls.append(ctx.name))
    monkeypatch.setattr(main, "interval_seconds", lambda iv: 900)
    monkeypatch.setattr(config, "STALE_BAR_MULTIPLIER", 3)
    monkeypatch.setattr(config, "RESYNC_REBUILD_MULTIPLIER", 100)

    ctx = _ctx(_FakeEngine(now))
    monkeypatch.setattr(main, "contexts", {"BTCUSDT@15m": ctx},
                        raising=False)
    n = main._consume_resume_mark_once()
    assert n == 1 and calls == ["BTCUSDT 15m"]
    assert env_clock.read_resume_mark() is None, "标记必须被消费掉，避免重复对账"
    # 没有标记时不再触发
    assert main._consume_resume_mark_once() == 0
