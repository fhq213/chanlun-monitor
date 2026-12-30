"""A 股只读接入（R88）：符号解析、数据清洗、时间换算、收盘判定、时段、失败退避、路由。"""
from __future__ import annotations

from datetime import datetime

import pytest

import ashare_feed as af
import data_feed
from chartapi import app as chart_app


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    af._CACHE.clear()
    af._FAIL.clear()
    af._LAST_GOOD.clear()
    monkeypatch.setattr(af, "_CAL", {"ts": 0.0, "days": set()})
    yield
    af._CACHE.clear()
    af._FAIL.clear()
    af._LAST_GOOD.clear()


# ---------------------------------------------------------------- 符号
def test_symbol_normalize_and_detect():
    assert af.normalize("600519") == "600519.SH"
    assert af.normalize("000001") == "000001.SZ"
    assert af.normalize("430047") == "430047.BJ"
    assert af.normalize("600519.sh") == "600519.SH"
    assert af.is_ashare("600519.SH") and af.is_ashare("000001.sz")
    assert not af.is_ashare("BTCUSDT") and not af.is_ashare("600519")
    with pytest.raises(af.AShareError):
        af.normalize("ABC")


def test_market_routing_and_symbol_whitelist():
    assert data_feed.market_of("600519.SH") == "ashare"
    assert chart_app._validate_symbol("600519.sh") == "600519.SH"
    from fastapi import HTTPException
    for bad in ("../etc/passwd", "600519..SH", "600519SH.", "A.B.C"):
        with pytest.raises(HTTPException):
            chart_app._validate_symbol(bad)
    with pytest.raises(HTTPException):
        chart_app._validate_interval("4h", "600519.SH")
    chart_app._validate_interval("15m", "600519.SH")   # 不抛即通过


# ---------------------------------------------------------------- 清洗与换算
def test_clean_drops_bad_rows():
    t0 = datetime(2026, 12, 4, 9, 45)
    rows = [
        {"t": t0, "o": 10, "h": 11, "l": 9, "c": 10.5, "v": 100},
        {"t": t0, "o": -312.68, "h": -312.03, "l": -313.01, "c": -312.47, "v": 1},  # 负价（东财早期 qfq）
        {"t": t0, "o": 10, "h": 9, "l": 11, "c": 10, "v": 1},                    # high<low
        {"t": t0, "o": 10, "h": 10, "l": 10, "c": 12, "v": 1},                   # 收盘越界
        {"t": t0, "o": 10, "h": 11, "l": 9, "c": 10, "v": -1},                   # 负量
    ]
    out = af._clean(rows)
    assert len(out) == 1 and out[0]["c"] == 10.5


def test_binance_rows_time_conversion():
    # 北京时间 09:45 的 15m K线 → UTC 01:45，收盘时间 = 开盘 + 15min - 1s
    t0 = datetime(2026, 12, 4, 9, 45)
    rows = [{"t": t0, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10, "amt": 0}]
    out = af.to_binance_rows(rows, "15m")
    # 09:45 CST == 01:45 UTC，两者时间戳相同
    expect = int(datetime(2026, 12, 4, 9, 45, tzinfo=af.CST).timestamp() * 1000)
    assert out[0][0] == expect
    assert expect == int(datetime(2026, 12, 4, 1, 45,
                                  tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)
    assert out[0][6] - out[0][0] == 15 * 60 * 1000 - 1000
    assert out[0][1:5] == [1.0, 2.0, 0.5, 1.5]


def test_closed_bar_filter(monkeypatch):
    now = datetime(2026, 12, 4, 10, 0)          # 周五 10:00，盘中
    monkeypatch.setattr(af, "_now_cst", lambda: now)
    # 15m：09:45 那根要到 10:00 才算收盘（<= now 成立）
    assert af._is_closed(datetime(2026, 12, 4, 9, 45), "15m", now) is True
    assert af._is_closed(datetime(2026, 12, 4, 9, 45), "30m", now) is False
    # 日线：当天 15:00 前不算收盘
    assert af._is_closed(datetime(2026, 12, 4), "1d", now) is False
    assert af._is_closed(datetime(2026, 12, 4), "1d",
                         datetime(2026, 12, 4, 15, 1)) is True


def test_session_state(monkeypatch):
    monkeypatch.setattr(af, "is_trading_day", lambda d=None: True)
    assert af.session_state(datetime(2026, 12, 4, 10, 0)) == "open"
    assert af.session_state(datetime(2026, 12, 4, 12, 0)) == "lunch"
    assert af.session_state(datetime(2026, 12, 4, 8, 0)) == "pre"
    assert af.session_state(datetime(2026, 12, 4, 16, 0)) == "post"
    monkeypatch.setattr(af, "is_trading_day", lambda d=None: False)
    assert af.session_state(datetime(2026, 12, 5, 10, 0)) == "closed"


# ---------------------------------------------------------------- 取数与退避
def test_fetch_rows_falls_back_to_tencent(monkeypatch):
    good = [{"t": datetime(2026, 12, 4, 9, 45), "o": 1, "h": 2, "l": 0.5,
             "c": 1.5, "v": 10, "amt": 0}]

    def _boom(*_a, **_k):
        raise RuntimeError("eastmoney down")

    monkeypatch.setattr(af, "_em_rows", _boom)
    monkeypatch.setattr(af, "_tx_rows", lambda *a, **k: list(good))
    monkeypatch.setattr(af, "_now_cst", lambda: datetime(2026, 12, 4, 16, 0))
    rows = af.fetch_rows("600519.SH", "15m", 10)
    assert len(rows) == 1


def test_fetch_rows_failure_backoff(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("both down")

    monkeypatch.setattr(af, "_em_rows", _boom)
    monkeypatch.setattr(af, "_tx_rows", _boom)
    with pytest.raises(af.AShareError):
        af.fetch_rows("600519.SH", "15m", 10)
    # 退避期内直接抛，不再打网络
    calls = {"n": 0}
    monkeypatch.setattr(af, "_em_rows", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))
    with pytest.raises(af.AShareError):
        af.fetch_rows("600519.SH", "15m", 10)
    assert calls["n"] == 0


def test_data_feed_routes_ashare(monkeypatch):
    called = {}

    def _fake(symbol, interval, limit, end_time, retries, timeout):
        called.update({"symbol": symbol, "interval": interval})
        return [[0, 1, 2, 0.5, 1.5, 1, 1, 0, 0, 0, 0, 0]]

    monkeypatch.setattr(af, "fetch_klines", _fake)
    rows = data_feed.fetch_klines("600519.SH", "15m", 1)
    assert called == {"symbol": "600519.SH", "interval": "15m"}
    assert rows[0][1] == 1


def test_tencent_first_then_eastmoney(monkeypatch):
    """腾讯优先；腾讯给了数据就不该再打东财。"""
    calls = []
    good = [{"t": datetime(2026, 12, 4, 9, 45), "o": 1, "h": 2, "l": 0.5,
             "c": 1.5, "v": 10, "amt": 0}]

    def _tx(*_a, **_k):
        calls.append("tx")
        return list(good)

    def _em(*_a, **_k):
        calls.append("em")
        return list(good)

    monkeypatch.setattr(af, "_tx_rows", _tx)
    monkeypatch.setattr(af, "_em_rows", _em)
    monkeypatch.setattr(af, "_now_cst", lambda: datetime(2026, 12, 4, 16, 0))
    rows = af.fetch_rows("600519.SH", "15m", 10)
    assert rows and calls == ["tx"]


def test_stale_fallback_when_sources_down(monkeypatch):
    """数据源全挂时，5 分钟内的成功数据要能兜底（不直接 502）。"""
    import time as _t
    good = [{"t": datetime(2026, 12, 4, 9, 45), "o": 1, "h": 2, "l": 0.5,
             "c": 1.5, "v": 10, "amt": 0}]
    af._LAST_GOOD[("600519.SH", "15m")] = (_t.time(), list(good))
    monkeypatch.setattr(af, "_tx_rows", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(af, "_em_rows", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    monkeypatch.setattr(af, "_now_cst", lambda: datetime(2026, 12, 4, 16, 0))
    rows = af.fetch_rows("600519.SH", "15m", 10)
    assert len(rows) == 1, "应回退到最近成功数据"


def test_meta_adjust_depends_on_interval(monkeypatch):
    monkeypatch.setattr(af, "session_state", lambda now=None: "open")
    monkeypatch.setattr(af, "is_trading_day", lambda d=None: True)
    assert af.meta("600519.SH", "1d")["adjust"] == "qfq"
    assert af.meta("600519.SH", "15m")["adjust"] == "none"


def test_search_code_name_pinyin(monkeypatch):
    monkeypatch.setattr(af, "universe", lambda force=False: [
        {"code": "600519.SH", "name": "贵州茅台"},
        {"code": "601318.SH", "name": "中国平安"},
        {"code": "000001.SZ", "name": "平安银行"},
    ])
    assert af.search("600519")[0]["code"] == "600519.SH"
    assert af.search("600519.SH")[0]["code"] == "600519.SH"
    assert af.search("中国平安")[0]["code"] == "601318.SH"
    assert af.search("平安")[0]["code"] in ("601318.SH", "000001.SZ")
    # pypinyin 若可用：gzmt → 贵州茅台；不可用则该断言跳过
    hits = af.search("gzmt")
    if hits:
        assert hits[0]["code"] == "600519.SH"


def test_resolve_name_and_code(monkeypatch):
    monkeypatch.setattr(af, "universe", lambda force=False: [
        {"code": "601318.SH", "name": "中国平安"},
    ])
    assert af.resolve("601318") == "601318.SH"
    assert af.resolve("601318.SH") == "601318.SH"
    assert af.resolve("中国平安") == "601318.SH"
    assert af.resolve("不存在的股票") is None


def test_universe_disk_fallback(monkeypatch, tmp_path):
    p = tmp_path / "u.json"
    monkeypatch.setattr(af, "_UNIVERSE_PATH", str(p))
    monkeypatch.setattr(af, "_UNIVERSE", {"ts": 0.0, "items": [], "loading": False})
    monkeypatch.setattr(af, "_refresh_universe_bg", lambda: None)
    import json as _j
    p.write_text(_j.dumps({"ts": __import__("time").time(),
                           "items": [{"code": "600519.SH", "name": "贵州茅台"}]}))
    items = af.universe()
    assert items and items[0]["code"] == "600519.SH"
