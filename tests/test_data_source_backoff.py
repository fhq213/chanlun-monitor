"""R84 日志审计：币安现货标的集合失败退避 + 主源负缓存持久化。"""
from __future__ import annotations

import json

import pytest

import config
import data_feed


@pytest.fixture(autouse=True)
def _reset(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SYMBOL_SNAPSHOT", str(tmp_path / "symbols.json"))
    with data_feed._BINANCE_SPOT_LOCK:
        data_feed._BINANCE_SPOT_CACHE.update({"ts": 0.0, "set": None, "fail_ts": 0.0})
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP.clear()
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_LOADED", False, raising=False)
    yield
    with data_feed._BINANCE_SPOT_LOCK:
        data_feed._BINANCE_SPOT_CACHE.update({"ts": 0.0, "set": None, "fail_ts": 0.0})


def test_binance_spot_failure_backoff(monkeypatch):
    calls = []

    class _Sess:
        def get(self, *_a, **_k):
            calls.append(1)
            raise RuntimeError("read timed out")

    monkeypatch.setattr(data_feed, "get_session", lambda: _Sess())
    monkeypatch.setattr(config, "BINANCE_SPOT_FAIL_TTL", 120)
    # 清掉快照兜底路径，确保走网络分支
    monkeypatch.setattr(data_feed, "config", config)
    assert data_feed.binance_spot_symbols() is None
    assert len(calls) == 1
    assert data_feed.binance_spot_symbols() is None
    assert len(calls) == 1, "失败退避期内不得重复等 20s 超时"
    # force=True 必须绕开退避
    assert data_feed.binance_spot_symbols(force=True) is None
    assert len(calls) == 2


def test_binance_spot_backoff_disabled(monkeypatch):
    calls = []

    class _Sess:
        def get(self, *_a, **_k):
            calls.append(1)
            raise RuntimeError("boom")

    monkeypatch.setattr(data_feed, "get_session", lambda: _Sess())
    monkeypatch.setattr(config, "BINANCE_SPOT_FAIL_TTL", 0)
    data_feed.binance_spot_symbols()
    data_feed.binance_spot_symbols()
    assert len(calls) == 2, "关闭退避后保持旧行为"


def test_primary_skip_persisted_across_restart(monkeypatch, tmp_path):
    """负缓存落盘：进程重启后仍然跳过已知不可用的主源（冷启动不再等超时）。"""
    path = tmp_path / "primary_skip.json"
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_PATH", str(path))
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIMARY_SKIP_SECONDS", 900)
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIMARY_SKIP_PERSIST", True)
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_LOADED", False, raising=False)

    data_feed._mark_primary_failed("KORUUSDT")
    data = json.loads(path.read_text())
    assert "KORUUSDT" in data and data["KORUUSDT"] > 0

    # 模拟进程重启：清内存，重新加载
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP.clear()
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_LOADED", False, raising=False)
    assert data_feed._primary_skipped("KORUUSDT") is True


def test_primary_skip_file_survives_concurrent_writes(monkeypatch, tmp_path):
    """R84b：monitor/chartapi 同时写负缓存，不得产出半截 JSON。"""
    import threading

    path = tmp_path / "primary_skip.json"
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_PATH", str(path))
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIMARY_SKIP_PERSIST", True)
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_LOADED", False, raising=False)
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP.clear()

    def worker(i):
        for _ in range(20):
            data_feed._mark_primary_failed("SYM%dUSDT" % i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    data = json.loads(path.read_text())      # 必须仍是合法 JSON
    assert len(data) == 8, data
