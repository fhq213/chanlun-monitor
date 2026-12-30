"""R79 日志审计：OKX 标的列表失败退避（不再每次取数都等 15s 超时）。"""
from __future__ import annotations

import pytest

import config
import data_feed


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    with data_feed._OKX_SWAP_LOCK:
        data_feed._OKX_SWAP_CACHE.update({"ts": 0.0, "infos": [], "map": {},
                                          "fail_ts": 0.0})
    monkeypatch.setattr(config, "OKX_INSTRUMENTS_TTL", 1800)
    monkeypatch.setattr(data_feed, "_load_okx_swap_snapshot", lambda: [])
    yield
    with data_feed._OKX_SWAP_LOCK:
        data_feed._OKX_SWAP_CACHE.update({"ts": 0.0, "infos": [], "map": {},
                                          "fail_ts": 0.0})


def _fail_session(monkeypatch, calls):
    class _Sess:
        def get(self, *_a, **_k):
            calls.append(1)
            raise RuntimeError("okx unreachable")

    monkeypatch.setattr(data_feed, "get_session", lambda: _Sess())


def test_failure_backoff_skips_network(monkeypatch):
    calls = []
    _fail_session(monkeypatch, calls)
    monkeypatch.setattr(config, "OKX_INSTRUMENTS_FAIL_TTL", 120)
    assert data_feed.okx_swap_infos() == []
    assert len(calls) == 1
    # 退避期内：不再发起网络请求
    assert data_feed.okx_swap_infos() == []
    assert len(calls) == 1, "失败退避期内不得重复打 OKX"
    # force=True 必须绕开退避（人工强刷场景）
    assert data_feed.okx_swap_infos(force=True) == []
    assert len(calls) == 2


def test_backoff_disabled_retries_every_time(monkeypatch):
    calls = []
    _fail_session(monkeypatch, calls)
    monkeypatch.setattr(config, "OKX_INSTRUMENTS_FAIL_TTL", 0)
    data_feed.okx_swap_infos()
    data_feed.okx_swap_infos()
    assert len(calls) == 2, "关闭退避后应保持旧行为（每次都试）"
