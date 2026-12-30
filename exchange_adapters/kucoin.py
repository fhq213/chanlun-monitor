"""KuCoin Futures 公共 REST K线适配器（免费、无需 API Key）。

接口约定见 ``exchange_adapters/__init__.py``：

- ``NAME`` / ``resolve(symbol)`` /
  ``fetch_klines(symbol, interval, limit, end_time=None)``
- 返回币安风格 12 列，旧→新，可能包含未收盘K线；失败抛 ``RuntimeError`` / ``ValueError``。

2026-11-12 在手机 proot（arm64）上实测要点（与部分文档描述不同，以实测为准）：

1. ``kline/query`` 的 ``from`` / ``to`` 单位是**毫秒**。传秒会返回
   HTTP 400 ``Parameter 'from' must be milliseconds``。
2. 单次最多返回 **200** 根；当窗口内数据超过 200 根时返回窗口内**最早**的 200 根。
   因此要凑 ``limit`` 根（最多 500）必须按 200 根一段向后（时间更晚方向）翻页：
   上一段最后一根 + 周期 = 下一段的 ``from``。
3. 返回 ``{"code": "200000", "data": [[ts_ms, O, H, L, C, volume, turnover], ...]}``，
   升序，7 列；``volume`` 是**合约张数**，不是基础币量。基础币量 = volume * multiplier，
   multiplier 从 ``GET /api/v1/contracts/{symbol}`` 懒加载并缓存（BTC 为 0.001、
   代币化股票为 0.01，逐合约不同）；取不到合约信息时退化为 ``turnover / close``
   估算并打 warning（不因此让整次取数失败）。
4. ``granularity`` 是分钟数；``360``（6h）实测被拒（400 Unsupported granularity），
   故不支持 6h。``43200``（1M）实测可用，已映射。
5. 不存在的合约返回 ``code=200000, data=[]``（不是报错），此时返回空列表，
   由路由按“空K线”换源。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from . import build_row, http_json, interval_ms

NAME = "kucoin"

# 交易所单次上限（根）/ 本适配器允许的最大 limit
BARS_PER_REQUEST = 200
MAX_LIMIT = 500

# 币安周期 -> KuCoin granularity（分钟）
_GRANULARITY: dict[str, int] = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "30m": 30,
    "1h": 60,
    "2h": 120,
    "4h": 240,
    # 6h(360) 实测 400 Unsupported granularity，不映射
    "1d": 1440,
    "1w": 10080,
    "1M": 43200,  # 实测可用：按自然月对齐（9/1、10/1、11/1）
}

_KLINE_URL = "https://api-futures.kucoin.com/api/v1/kline/query"
_CONTRACT_URL = "https://api-futures.kucoin.com/api/v1/contracts/{}"

# symbol -> multiplier（基础币量 = 张数 * multiplier）
_MULTIPLIER_CACHE: dict[str, float] = {}

# 项目里币安现货口径的代币化股票代码 → 交易所合约基础币。
# 例：币安现货 BABA 叫 ``BABABUSDT``（带 B 后缀），而 KuCoin 合约是 ``BABAUSDTM``、
# HTX 是 ``BABA-USDT``；不特判会拼出不存在的 ``BABABUSDTM`` / ``BABAB-USDT``。
_BASE_ALIAS: dict[str, str] = {
    "BABAB": "BABA",
}

logger = logging.getLogger("exchange_adapters.kucoin")


# ---------------------------------------------------------------- 接口
def resolve(symbol: str) -> str | None:
    """币安风格代码 → KuCoin 永续合约代码。

    纯字符串映射（不发网络请求）：``<BASE>USDT`` → ``<BASE>USDTM``；
    BTC 特例 → ``XBTUSDTM``（KuCoin 用 XBT 表示 BTC）。
    不符合 ``<BASE>USDT`` 形式返回 ``None``（不抛错，便于路由跳过）。
    """
    s = (symbol or "").strip().upper()
    if not s.endswith("USDT"):
        return None
    base = s[: -len("USDT")]
    if not base or not base.isalnum() or base == "USDT":
        return None
    base = _BASE_ALIAS.get(base, base)
    return "XBTUSDTM" if base == "BTC" else f"{base}USDTM"


def fetch_klines(symbol: str, interval: str, limit: int,
                 end_time: int | None = None) -> list[list]:
    """拉取 KuCoin 永续K线，返回币安 12 列（旧→新）。

    ``end_time`` 为毫秒时间戳（含），返回截止该时刻的最近 ``limit`` 根；
    ``None`` 表示截至当前（最后一根可能是未收盘K线）。
    """
    granularity = _GRANULARITY.get(interval)
    if granularity is None:
        raise ValueError(f"KuCoin 不支持的K线周期: {interval!r}"
                         f"（支持 {sorted(_GRANULARITY)}）")
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit 非法: {limit!r}") from exc
    if limit <= 0:
        raise ValueError(f"limit 必须为正: {limit}")

    name = resolve(symbol)
    if name is None:
        raise ValueError(f"KuCoin 不支持的标的: {symbol!r}")

    want = min(limit, MAX_LIMIT)
    per = interval_ms(interval)
    to_ms = _end_time_ms(end_time)
    window_from = to_ms - want * per

    raw: list[list] = []          # [ts_ms, O, H, L, C, 张数, turnover]
    cursor = window_from
    while len(raw) < want and cursor <= to_ms:
        chunk = _fetch_window(name, granularity, cursor, to_ms)
        if not chunk:
            break
        raw.extend(chunk)
        last_ms = int(chunk[-1][0])
        if len(chunk) < BARS_PER_REQUEST:
            # 窗口已扫完（末段不足 200 根，无论是否有缺口都不会再有更晚数据）
            break
        nxt = last_ms + per
        if nxt <= cursor:
            raise RuntimeError(
                f"KuCoin 翻页未前进: cursor={cursor} last={last_ms} per={per}")
        cursor = nxt

    raw = _dedup_sorted(raw)
    if not raw:
        # 合约存在但没有K线（新上架/停牌）：交给路由按空K线处理
        return []
    raw = raw[-want:]

    multiplier = _multiplier(name)
    out: list[list] = []
    for r in raw:
        ts, o, h, low, c = (int(r[0]), r[1], r[2], r[3], r[4])
        contracts = _to_float(r[5])
        turnover = _to_float(r[6]) if len(r) > 6 else 0.0
        if multiplier is not None:
            base_vol = contracts * multiplier
        elif _to_float(c) > 0:
            # 兜底：用成交额/收盘价估算基础币量（误差通常 <1%，仅当合约信息不可用时）
            base_vol = turnover / _to_float(c)
        else:
            base_vol = contracts
        out.append(build_row(ts, o, h, low, c, _num_str(base_vol), interval,
                             quote_vol=_num_str(turnover), trades=0))
    return out


# ---------------------------------------------------------------- 内部
def _end_time_ms(end_time: int | None) -> int:
    if end_time is None:
        return int(time.time() * 1000)
    try:
        ms = int(end_time)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"end_time 非法: {end_time!r}") from exc
    if ms <= 0:
        raise ValueError(f"end_time 必须为正的毫秒时间戳: {end_time!r}")
    return ms


def _fetch_window(symbol: str, granularity: int,
                  from_ms: int, to_ms: int) -> list[list]:
    """取 [from_ms, to_ms] 窗口内、最早的一段（最多 200 根）。"""
    try:
        doc = http_json(_KLINE_URL, {
            "symbol": symbol,
            "granularity": granularity,
            "from": int(from_ms),
            "to": int(to_ms),
        })
    except Exception as exc:  # noqa: BLE001 —— 网络/JSON 一律转 RuntimeError 便于路由判定
        raise RuntimeError(f"KuCoin K线请求失败: {exc}") from exc
    if not isinstance(doc, dict):
        raise RuntimeError(f"KuCoin K线返回格式异常: {doc!r}")
    code = str(doc.get("code") or "")
    if code != "200000":
        raise RuntimeError(
            f"KuCoin K线接口错误: code={code} msg={doc.get('msg')!r}")
    data = doc.get("data")
    if data is None:
        return []
    if not isinstance(data, list):
        raise RuntimeError(f"KuCoin K线 data 格式异常: {data!r}")
    rows: list[list] = []
    for row in data:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            raise RuntimeError(f"KuCoin K线行格式异常: {row!r}")
        rows.append(list(row))
    return rows


def _dedup_sorted(raw: list[list]) -> list[list]:
    """按开盘时间升序去重（翻页边界可能重复）。"""
    by_ts: dict[int, list] = {}
    for row in raw:
        try:
            ts = int(row[0])
        except (TypeError, ValueError, IndexError) as exc:
            raise RuntimeError(f"KuCoin K线时间戳异常: {row!r}") from exc
        by_ts[ts] = row
    return [by_ts[ts] for ts in sorted(by_ts)]


def _multiplier(symbol: str) -> float | None:
    """合约 multiplier（张数→基础币量），按 symbol 懒加载缓存；失败返回 None。"""
    if symbol in _MULTIPLIER_CACHE:
        return _MULTIPLIER_CACHE[symbol]
    value: float | None = None
    try:
        doc = http_json(_CONTRACT_URL.format(symbol))
        if isinstance(doc, dict) and str(doc.get("code") or "") == "200000":
            data = doc.get("data")
            if isinstance(data, dict):
                mult = _to_float(data.get("multiplier"))
                if mult > 0:
                    value = mult
    except Exception as exc:  # noqa: BLE001 —— 拿不到就退化为估算，不拖垮主取数
        logger.warning("KuCoin 合约信息获取失败（%s），volume 退化为 turnover/close: %s",
                       symbol, exc)
    if value is not None:
        _MULTIPLIER_CACHE[symbol] = value
    return value


def _to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"KuCoin K线数值异常: {value!r}") from exc


def _num_str(value: float) -> str:
    """浮点 → 紧凑十进制字符串（避免 2357.3000000000002 这类噪声）。"""
    v = float(value)
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return format(v, ".12g")
