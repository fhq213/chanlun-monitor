"""按需嵌套监测：自动激活行不能继续递归下探。"""
from __future__ import annotations

import config
import nest_trigger
import storage


class _Divergence:
    has_divergence = True
    ratio = 0.5


class _Engine:
    def check_segment_divergence(self):
        return _Divergence()


def _nest_config(monkeypatch):
    monkeypatch.setattr(nest_trigger.config, "NEST_ENABLED", True, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_WRITE_ENABLED", True, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_TRIGGER_BARS", 1, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_MAX_DEPTH", 1, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_SUB_STEPS", 0, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_MIN_SUB_INTERVAL", "1m", raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_MAX_ACTIVE", 20, raising=False)
    monkeypatch.setattr(nest_trigger.config, "NEST_ACTIVATE_PER_MIN", 0, raising=False)


def _patch_rows(monkeypatch, rows):
    monkeypatch.setattr(
        nest_trigger.storage, "list_monitor_intervals_with_source",
        lambda symbol: [dict(row) for row in rows])
    monkeypatch.setattr(nest_trigger.storage, "count_auto_nest_intervals", lambda: 0)


def test_monitor_intervals_with_source_keeps_plain_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "monitor.db"))
    storage.init_db()
    storage.upsert_monitor_interval("BTCUSDT", "15m", True)
    storage.upsert_auto_nest_interval("BTCUSDT", "5m")

    rows = storage.list_monitor_intervals_with_source("BTCUSDT")
    assert {row["interval"]: row["source"] for row in rows} == {
        "15m": "manual", "5m": "auto_nest"}
    plain = storage.list_monitor_intervals("BTCUSDT")
    assert all("source" not in row for row in plain)


def test_manual_base_activates_next_interval(monkeypatch):
    _nest_config(monkeypatch)
    _patch_rows(monkeypatch, [
        {"symbol": "BTCUSDT", "interval": "15m", "enabled": 1, "source": "manual"}])
    calls = []
    monkeypatch.setattr(
        nest_trigger.storage, "upsert_auto_nest_interval",
        lambda symbol, interval: calls.append((symbol, interval)) or True)
    nest_trigger.reset_state()

    nest_trigger._evaluate("BTCUSDT", "15m", _Engine())
    assert calls == [("BTCUSDT", "5m")]


def test_auto_nest_base_does_not_drill_further(monkeypatch):
    _nest_config(monkeypatch)
    _patch_rows(monkeypatch, [
        {"symbol": "ZECUSDT", "interval": "5m", "enabled": 1, "source": "auto_nest"}])
    calls = []
    monkeypatch.setattr(
        nest_trigger.storage, "upsert_auto_nest_interval",
        lambda symbol, interval: calls.append((symbol, interval)) or True)
    nest_trigger.reset_state()

    nest_trigger._evaluate("ZECUSDT", "5m", _Engine())
    assert calls == []


def test_auto_nest_base_does_not_record_nested_point(monkeypatch):
    _patch_rows(monkeypatch, [
        {"symbol": "ZECUSDT", "interval": "5m", "enabled": 1, "source": "auto_nest"}])

    class _BoomEngine:
        def check_segment_divergence(self):
            raise AssertionError("auto_nest 基准不应再下探")

    nest_trigger.reset_state()
    nest_trigger._maybe_record_point("ZECUSDT", "5m", _BoomEngine(), lambda iv: [])
