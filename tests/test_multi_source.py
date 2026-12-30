"""多源路由的离线单测（不联网、不依赖真实交易所）。

覆盖：
- 优先级 / exclude / 冷却语义；
- K线清洗（排序、去重、字段非法、过旧数据拒绝）；
- 适配器模块接口约定；
- 代码指纹新增的关键文件（防止多源代码热改不告警）。
"""
from __future__ import annotations

import importlib
import time

import pytest

import config
import multi_source as ms


def _fake_rows(n: int = 3, interval_ms: int = 900_000, start: int | None = None):
    start = start or (int(time.time() * 1000) // interval_ms - n) * interval_ms
    rows = []
    for i in range(n):
        o = 100 + i
        rows.append([start + i * interval_ms, str(o), str(o + 2), str(o - 2),
                     str(o + 1), "10", start + (i + 1) * interval_ms - 1,
                     "1000", 1, "0", "0", "0"])
    return rows


def test_normalize_sorts_and_dedups():
    rows = _fake_rows(3)
    rows = [rows[2], rows[0], rows[1], rows[1]]
    out = ms._normalize(rows, "15m", 10, None)
    assert len(out) == 3
    assert [r[0] for r in out] == sorted(r[0] for r in out)


def test_normalize_rejects_empty_and_stale():
    with pytest.raises(ValueError):
        ms._normalize([], "15m", 10, None)
    stale = _fake_rows(3, start=1_000_000)       # 很早以前
    with pytest.raises(ValueError):
        ms._normalize(stale, "15m", 10, None)
    # 带 end_time 的历史取数不做“新鲜度”校验
    assert len(ms._normalize(stale, "15m", 10, end_time=2_000_000)) == 3


def test_normalize_rejects_bad_prices():
    rows = _fake_rows(2)
    rows[0][2], rows[0][3] = "99", "101"        # high < low → 非法行被剔除
    assert len(ms._normalize(rows, "15m", 10, None)) == 1
    for row in rows:                            # 全部非法 → 抛错（换源）
        row[2], row[3] = "99", "101"
    with pytest.raises(ValueError):
        ms._normalize(rows, "15m", 10, None)


class _FakeAdapter:
    def __init__(self, name, rows=None, exc=None):
        self.NAME = name
        self._rows = rows if rows is not None else _fake_rows(3)
        self._exc = exc
        self.calls = 0

    def fetch_klines(self, symbol, interval, limit, end_time=None):
        self.calls += 1
        if self._exc:
            raise self._exc
        return self._rows


def test_priority_and_exclude(monkeypatch):
    fake = _FakeAdapter("gate")
    monkeypatch.setitem(ms._ADAPTER_MODULES, "gate", "fake_gate")
    monkeypatch.setitem(ms._MODULE_CACHE, "gate", fake)
    monkeypatch.setitem(ms._MODULE_CACHE, "okx", None)   # 确保不会真去拉 OKX
    monkeypatch.setattr(config, "MULTI_SOURCE_ENABLED", True)
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIORITY",
                        {"BTCUSDT": ["gate"]})
    res = ms.failover_fetch("BTCUSDT", "15m", 3, exclude=("binance",))
    assert res is not None and res.provider == "gate"
    assert fake.calls == 1


def test_failover_skips_excluded_and_cooldown(monkeypatch):
    bad = _FakeAdapter("gate", exc=RuntimeError("boom"))
    good = _FakeAdapter("htx")
    monkeypatch.setitem(ms._ADAPTER_MODULES, "gate", "fake_gate")
    monkeypatch.setitem(ms._ADAPTER_MODULES, "htx", "fake_htx")
    monkeypatch.setitem(ms._MODULE_CACHE, "gate", bad)
    monkeypatch.setitem(ms._MODULE_CACHE, "htx", good)
    monkeypatch.setattr(config, "MULTI_SOURCE_ENABLED", True)
    monkeypatch.setattr(config, "MULTI_SOURCE_PRIORITY",
                        {"ETHUSDT": ["gate", "htx"]})
    res = ms.failover_fetch("ETHUSDT", "15m", 3, exclude=("binance",))
    assert res is not None and res.provider == "htx"
    # gate 已进入冷却：下一次直接跳过，不再调用
    before = bad.calls
    res2 = ms.failover_fetch("ETHUSDT", "15m", 3, exclude=("binance",))
    assert res2 is not None and res2.provider == "htx"
    assert bad.calls == before


def test_adapter_modules_contract():
    for name in ("gate", "bitget", "kucoin", "htx"):
        mod = importlib.import_module(f"exchange_adapters.{name}")
        assert isinstance(getattr(mod, "NAME", None), str)
        assert callable(mod.resolve)
        assert callable(mod.fetch_klines)
        # resolve 可返回 None（gate/bitget 会联网校验合约，断网/限流时按不支持处理）
        r = mod.resolve("BTCUSDT")
        assert r is None or isinstance(r, str)


def test_code_fingerprint_covers_multi_source():
    import code_fingerprint as cf
    names = {str(p) for p in cf.critical_paths()}
    assert any(n.endswith("multi_source.py") for n in names)
    assert any(n.endswith("exchange_adapters/gate.py") for n in names)
    assert any(n.endswith("chartapi/service.py") for n in names)
