"""交易所适配器解析纯函数（离线：mock http_json / 直接喂响应体，不联网）。

验收整改（工程二轮）：`exchange_adapters/` 是多源路由的取数底座，
但此前只有 `test_multi_source.py` 覆盖「路由」，没有覆盖「交易所原始字段 →
币安 12 列」的解析层。本文件补齐 gate / bitget / htx / kucoin 的解析分支。

约定（`exchange_adapters/__init__.py`）：12 列为
`[open_ms, O, H, L, C, volume, close_ms, quote_vol, trades, ...]`，旧→新。
"""

from __future__ import annotations

import pytest

from exchange_adapters import bitget, build_row, gate, htx, interval_ms, kucoin

OPEN_MS = 1_700_000_000_000


def test_interval_ms_and_build_row() -> None:
    assert interval_ms("15m") == 900_000
    assert interval_ms("4h") == 14_400_000

    row = build_row(OPEN_MS, 1, 2, 0.5, 1.5, 10, "15m",
                    quote_vol=15, trades=3)
    assert len(row) == 12
    assert row[0] == OPEN_MS
    assert row[6] == OPEN_MS + 900_000 - 1
    assert row[1:6] == [str(1), str(2), "0.5", str(1.5), str(10)]
    assert row[7] == str(15)
    assert row[8] == 3


def test_gate_parse_rows_seconds_to_ms_and_multiplier() -> None:
    data = [{"t": 1_700_000_000, "o": "10", "h": "12", "l": "9", "c": "11",
             "v": "300", "sum": "3300"}]
    rows = gate._parse_rows(data, "BTC_USDT", "15m", multiplier="0.0001")
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == 1_700_000_000_000          # 秒 → 毫秒
    assert row[1:5] == ["10", "12", "9", "11"]
    assert float(row[5]) == pytest.approx(0.03)  # 300 张 × 0.0001
    assert row[7] == "3300"
    assert row[6] == OPEN_MS + 900_000 - 1


def test_gate_parse_rows_rejects_bad_shape() -> None:
    with pytest.raises(RuntimeError, match="Gate K线响应格式异常"):
        gate._parse_rows({}, "BTC_USDT", "15m", "0.0001")
    with pytest.raises(RuntimeError, match="Gate K线行格式异常"):
        gate._parse_rows(["not-a-dict"], "BTC_USDT", "15m", "0.0001")
    with pytest.raises(RuntimeError, match="Gate K线字段异常"):
        gate._parse_rows([{"t": 1, "o": 1}], "BTC_USDT", "15m", "0.0001")
    # 非法 multiplier 退化为基础量原样（不抛错）
    rows = gate._parse_rows(
        [{"t": 1, "o": "10", "h": "12", "l": "9", "c": "11", "v": "3"}],
        "BTC_USDT", "15m", multiplier="bad")
    assert rows[0][5] == "3"


def test_bitget_parse_rows_quote_volume_branches() -> None:
    # 有第 7 列（计价币成交额）→ 直接用
    data = [[OPEN_MS, "10", "12", "9", "11", "100", "1100"]]
    row = bitget._parse_rows(data, "BTCUSDT", "15m")[0]
    assert row[0] == OPEN_MS
    assert row[7] == "1100"

    # 老格式无第 7 列 → 用 基础币量 × 收盘价 估算
    data_old = [[OPEN_MS, "10", "12", "9", "11", "100"]]
    row_old = bitget._parse_rows(data_old, "BTCUSDT", "15m")[0]
    assert float(row_old[7]) == pytest.approx(1100.0)


def test_bitget_parse_rows_rejects_bad() -> None:
    with pytest.raises(RuntimeError, match="Bitget K线响应格式异常"):
        bitget._parse_rows("nope", "BTCUSDT", "15m")
    with pytest.raises(RuntimeError, match="Bitget K线行格式异常"):
        bitget._parse_rows([[OPEN_MS, 1, 2]], "BTCUSDT", "15m")
    with pytest.raises(RuntimeError, match="Bitget K线字段异常"):
        bitget._parse_rows([["bad-ts", 1, 2, 3, 4, 5]], "BTCUSDT", "15m")


def test_htx_to_row_prefers_amount_then_turnover() -> None:
    item = {"id": 1_700_000_000, "open": "10", "high": "12", "low": "9",
            "close": "11", "amount": "5", "vol": "500",
            "trade_turnover": "55", "count": "7"}
    row = htx._to_row(item, "15m")
    assert row[0] == 1_700_000_000_000
    assert row[5] == "5"                    # 优先用基础币 amount
    assert row[7] == "55"
    assert row[8] == 7

    # 无 amount → turnover / close 估算基础币量
    item2 = {"id": 1_700_000_000, "open": "10", "high": "12", "low": "9",
             "close": "11", "trade_turnover": "55"}
    row2 = htx._to_row(item2, "15m")
    assert float(row2[5]) == pytest.approx(5.0)


def test_htx_to_row_rejects_missing_fields() -> None:
    with pytest.raises(RuntimeError, match="HTX K线字段缺失/非法"):
        htx._to_row({"id": 1}, "15m")
    with pytest.raises(RuntimeError, match="HTX K线字段缺失/非法"):
        htx._to_row({"id": "bad", "open": 1, "high": 2, "low": 0.5, "close": 1.5},
                    "15m")


def test_kucoin_fetch_window_mock_http_json(monkeypatch) -> None:
    calls: list[tuple] = []

    def fake_http_json(url, params=None, timeout=10):
        calls.append((url, dict(params or {})))
        return {"code": "200000", "data": [[OPEN_MS, "10", "12", "9", "11",
                                            "100", "1100"]]}

    monkeypatch.setattr(kucoin, "http_json", fake_http_json)
    rows = kucoin._fetch_window("BTCUSDTM", 15, OPEN_MS - 900_000, OPEN_MS)
    assert rows == [[OPEN_MS, "10", "12", "9", "11", "100", "1100"]]
    assert calls and calls[0][1]["symbol"] == "BTCUSDTM"
    assert calls[0][1]["granularity"] == 15


def test_kucoin_fetch_window_errors(monkeypatch) -> None:
    def code_error(url, params=None, timeout=10):
        return {"code": "400100", "msg": "bad"}

    monkeypatch.setattr(kucoin, "http_json", code_error)
    with pytest.raises(RuntimeError, match="KuCoin K线接口错误"):
        kucoin._fetch_window("BTCUSDTM", 15, 1, 2)

    def non_dict(url, params=None, timeout=10):
        return []

    monkeypatch.setattr(kucoin, "http_json", non_dict)
    with pytest.raises(RuntimeError, match="KuCoin K线返回格式异常"):
        kucoin._fetch_window("BTCUSDTM", 15, 1, 2)

    def none_data(url, params=None, timeout=10):
        return {"code": "200000", "data": None}

    monkeypatch.setattr(kucoin, "http_json", none_data)
    assert kucoin._fetch_window("BTCUSDTM", 15, 1, 2) == []


def test_kucoin_dedup_sorted() -> None:
    raw = [[2, "10", "12", "9", "11", "1", "10"],
           [1, "9", "11", "8", "10", "1", "10"],
           [2, "10", "12", "9", "11.5", "2", "20"]]
    out = kucoin._dedup_sorted(raw)
    assert [r[0] for r in out] == [1, 2]
    assert out[1][4] == "11.5"              # 同时间戳后写覆盖前写
    with pytest.raises(RuntimeError, match="KuCoin K线时间戳异常"):
        kucoin._dedup_sorted([["bad-ts"]])
