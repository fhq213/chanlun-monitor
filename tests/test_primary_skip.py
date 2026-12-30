"""R79 日志审计：主源负缓存（失败后短期内直接走备用源）。

报障证据：KORU/SOXL/ZHONGJI 每次取数都先打 OKX 再超时 8~15s 才换 gate
（626 次换源、293 次标的列表失败），拖慢收盘/刷新。
"""
from __future__ import annotations

import pytest

import config
import data_feed


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch, tmp_path):
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP.clear()
    # 负缓存会落盘：测试必须指到 tmp，否则会污染生产 runtime/primary_skip.json，
    # 并让后续用例按残留状态运行（实测导致顺序相关的偶发失败）。
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_PATH",
                        str(tmp_path / "primary_skip.json"))
    monkeypatch.setattr(data_feed, "_PRIMARY_SKIP_LOADED", False, raising=False)
    monkeypatch.setattr(config, "is_alltick", lambda: False)
    monkeypatch.setattr(data_feed, "is_cross_exchange_symbol", lambda s: False)
    monkeypatch.setattr(data_feed, "_note_multi_source", lambda *a, **k: None)
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIMARY_SKIP_SECONDS", 900)
    yield
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP.clear()


def _spy(monkeypatch, *, primary_fails=True, failover_rows=None, cross=False):
    if failover_rows is None:
        failover_rows = [[1]]
    calls = {"primary": 0, "failover": 0}

    def _primary(*_a, **_k):
        calls["primary"] += 1
        if primary_fails:
            raise RuntimeError("primary timeout 15s")
        return [[0]]

    def _failover(*_a, **_k):
        calls["failover"] += 1
        return failover_rows

    monkeypatch.setattr(data_feed, "is_cross_exchange_symbol", lambda s: cross)
    if cross:
        monkeypatch.setattr(data_feed, "fetch_klines_okx", _primary)
    else:
        monkeypatch.setattr(data_feed, "_fetch_klines_binance", _primary)
    monkeypatch.setattr(data_feed, "_multi_failover", _failover)
    return calls


def test_primary_failure_makes_next_call_skip_primary(monkeypatch):
    calls = _spy(monkeypatch)
    assert data_feed.fetch_klines("KORUUSDT", "15m", 10) == [[1]]
    assert calls == {"primary": 1, "failover": 1}

    # 第二次：负缓存命中 ⇒ 不再打主源
    assert data_feed.fetch_klines("KORUUSDT", "15m", 10) == [[1]]
    assert calls == {"primary": 1, "failover": 2}


def test_failover_also_fails_clears_skip_and_retries_primary(monkeypatch):
    calls = {"primary": 0, "failover": 0}

    def _primary(*_a, **_k):
        calls["primary"] += 1
        raise RuntimeError("primary down")

    def _failover(*_a, **_k):
        calls["failover"] += 1
        return None

    monkeypatch.setattr(data_feed, "_fetch_klines_binance", _primary)
    monkeypatch.setattr(data_feed, "_multi_failover", _failover)
    with pytest.raises(RuntimeError):
        data_feed.fetch_klines("BTCUSDT", "15m", 10)
    assert calls == {"primary": 1, "failover": 1}
    # 缓存被标记 → 第二次先走备用源；备用源也失败 ⇒ 清缓存并**回退尝试主源**
    with pytest.raises(RuntimeError):
        data_feed.fetch_klines("BTCUSDT", "15m", 10)
    # 第二次：缓存命中先走备用源（1 次）→ 备用源失败 ⇒ 清缓存、回退主源（1 次）
    # → 主源仍失败 ⇒ 再次多源兜底（1 次）后抛原异常。关键是**主源被重试了**。
    assert calls["primary"] == 2, "失败后必须回退主源，不能永久绕过"
    assert calls["failover"] >= 2


def test_primary_success_clears_skip(monkeypatch):
    calls = _spy(monkeypatch, primary_fails=True)
    data_feed.fetch_klines("ETHUSDT", "15m", 10)
    assert data_feed._primary_skipped("ETHUSDT") is True
    with data_feed._PRIMARY_SKIP_LOCK:
        data_feed._PRIMARY_SKIP["ETHUSDT"] = 0.0   # 立刻过期
    calls.clear()
    calls.update(primary=0, failover=0)
    monkeypatch.setattr(data_feed, "_fetch_klines_binance", lambda *_a, **_k: [[0]])
    assert data_feed.fetch_klines("ETHUSDT", "15m", 10) == [[0]]
    assert data_feed._primary_skipped("ETHUSDT") is False


def test_disabled_cache_always_tries_primary(monkeypatch):
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIMARY_SKIP_SECONDS", 0)
    calls = _spy(monkeypatch)
    for _ in range(2):
        data_feed.fetch_klines("KORUUSDT", "15m", 10)
    assert calls["primary"] == 2, "关闭负缓存后必须每次先试主源"


def test_cross_exchange_symbol_uses_same_cache(monkeypatch):
    calls = _spy(monkeypatch, cross=True)
    data_feed.fetch_klines("SOXLUSDT", "15m", 10)
    data_feed.fetch_klines("SOXLUSDT", "15m", 10)
    assert calls == {"primary": 1, "failover": 2}, "OKX 主源失败后第二次应直连备用源"


def test_negative_cache_hit_logs_no_warning(monkeypatch, caplog):
    """负缓存命中时的换源必须**降噪**：不能每根K线刷一条 WARNING。"""
    import logging

    import multi_source

    monkeypatch.setattr(multi_source, "enabled", lambda: True)
    monkeypatch.setattr(multi_source, "_priority", lambda sym: ["gate"])
    monkeypatch.setattr(multi_source, "_load_adapter", lambda p: object())
    monkeypatch.setattr(multi_source, "_in_cooldown", lambda p, s: False)
    monkeypatch.setattr(multi_source, "_call_provider", lambda *a, **k: [{"x": 1}])
    monkeypatch.setattr(multi_source, "_normalize", lambda rows, *a, **k: rows)
    monkeypatch.setattr(multi_source, "_record_ok", lambda *a, **k: None)
    monkeypatch.setattr(multi_source, "_ensure_cross_thread", lambda: None)
    caplog.set_level(logging.DEBUG)
    res = multi_source.failover_fetch("KORUUSDT", "15m", 10, quiet=True)
    assert res is not None
    warns = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warns == [], [r.getMessage() for r in warns]


def test_backoff_sequence_grows_and_caps():
    """R84：连续失败必须指数退避（2→4→…→300 上限），不能每 5 秒硬刷。"""
    import importlib

    nb = importlib.import_module("mobile.dshgo.notify_bridge")
    delays = []
    for n in range(1, 11):
        nb._FAIL_STREAK = n
        delays.append(nb._failure_backoff_seconds())
    assert delays[0] < delays[1] < delays[2], delays
    assert max(delays) <= 300.0
    assert delays[-1] == 300.0
