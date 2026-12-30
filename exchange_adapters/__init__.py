"""多源行情适配器（免费公开 REST，无需 API Key）。

统一约定
--------
每个适配器模块需导出：

- ``NAME: str``：来源标识（gate / bitget / kucoin / htx）。
- ``resolve(symbol: str) -> str | None``：
  币安风格代码（如 ``SOXLUSDT``、``BTCUSDT``）→ 该交易所合约/交易对标识；
  不支持返回 ``None``（不要抛错，方便路由跳过）。
- ``fetch_klines(symbol, interval, limit, end_time=None) -> list[list]``：
  返回**币安风格 12 列**K线（旧→新）：

  ``[open_ms, O, H, L, C, volume, close_ms, quote_volume, trades,
      taker_buy_base, taker_buy_quote, ignore]``

  数值可用 str/int/float；``close_ms = open_ms + 周期 - 1``；
  最后一行可能是未收盘K线（调用方会过滤）；失败抛 ``RuntimeError``/``ValueError``。
  历史不够 ``limit`` 时返回可得部分（调用方用缺口补齐逻辑处理）。

免费公开接口示例（2026-11-12 实测可达）：
- Gate:   GET https://api.gateio.ws/api/v4/futures/usdt/candlesticks
          contract=SOXL_USDT&interval=15m&limit=...（limit 上限 1000，旧→新）
- Bitget: GET https://api.bitget.com/api/v2/mix/market/candles
          symbol=SOXLUSDT&productType=usdt-futures&granularity=15m&limit=...
          （返回旧→新；granularity: 1m/3m/5m/15m/30m/1H/4H/6H/12H/1D ...）
- KuCoin: GET https://api-futures.kucoin.com/api/v1/kline/query
          symbol=SOXLUSDTM&granularity=15&from=<秒>&to=<秒>
          （单次最多 200 根，需翻页；时间戳为**毫秒**，升序）
- HTX:    GET https://api.hbdm.com/linear-swap-ex/market/history/kline
          contract_code=SOXL-USDT&period=15min&size=...
          （period: 1min/5min/15min/30min/60min/4hour/1day/1week/1mon；
           返回**倒序**，需反转；size 上限 2000）

所有请求直连即可；如需代理，在函数内部懒加载
``from data_feed import _proxies`` 并传给 requests。
"""
from __future__ import annotations

from typing import Any

import requests

from intervals import INTERVAL_SECONDS

HTTP_TIMEOUT = 10


def interval_ms(interval: str) -> int:
    """周期字符串 → 毫秒。"""
    return int(INTERVAL_SECONDS[interval]) * 1000


def build_row(open_ms: int, o: Any, h: Any, low: Any, c: Any, volume: Any,
              interval: str, quote_vol: Any = 0, trades: int = 0) -> list:
    """按币安 12 列格式构造一行K线。"""
    per = interval_ms(interval)
    return [
        int(open_ms), str(o), str(h), str(low), str(c), str(volume),
        int(open_ms) + per - 1, str(quote_vol), int(trades), "0", "0", "0",
    ]


def http_json(url: str, params: dict | None = None,
              timeout: int = HTTP_TIMEOUT) -> Any:
    """GET JSON（失败抛 requests/JSON 异常，由路由统一判定）。"""
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()
