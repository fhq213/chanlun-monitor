"""Bitget USDT 永续 K线适配器（免费公开 REST，无需 API Key）。

接口约定见 ``exchange_adapters/__init__.py``：

- ``NAME = "bitget"``
- ``resolve(symbol) -> str | None``：币安风格代码 → Bitget symbol（多数直接同名，
  如 ``SOXLUSDT``；代币化股票现货代码 ``BABABUSDT`` 别名映射为 ``BABAUSDT``）。
  查不到/网络异常一律返回 ``None``（不抛错）。
- ``fetch_klines(symbol, interval, limit, end_time=None)``：返回币安 12 列
  （旧→新，可能含未收盘行）；网络/解析失败抛 ``RuntimeError``，不支持的
  周期/标的名抛 ``ValueError``，方便路由判定换源。

实现要点（2026-11-12 手机实测）：

- 端点：``GET /api/v2/mix/market/contracts``（``productType=usdt-futures`` +
  ``symbol=`` 单标的查询，用于 ``resolve`` 判定）与
  ``GET /api/v2/mix/market/candles``（``symbol`` / ``productType=usdt-futures`` /
  ``granularity`` / ``limit`` / 可选 ``endTime`` 毫秒）。
- **granularity 的小时/天/周必须大写**：``1m/3m/5m/15m/30m`` 小写，
  ``1H/2H/4H/6H/12H/1D/1W/1M`` 大写（``1h`` 会返回 400）。
- 返回 ``{"code":"00000","data":[[open_ms,o,h,l,c,baseVol,quoteVol?], ...]}``，
  **旧→新**；第 6 列是基础币成交量、第 7 列是计价币成交额（缺列时用
  ``baseVol × close`` 估算 quote_vol）。
- ``endTime`` 毫秒、含边界（实测 ``endTime=1794488400000`` 最后一根 open 即该值）；
  这里仍统一按 ``open_ms <= end_time`` 过滤后取最后 ``limit`` 根，与币安语义对齐。
- ``limit`` 上限 1000（>1000 返回 400 code 40053）；单次请求即可覆盖 500。
- 模块级 ``requests.Session`` 复用连接（实测缓存后单次请求约 0.3~0.5s；
  ``__init__.http_json`` 每次新建连接，在本机 proot 上每次多 ~1.5s TLS 握手）。

已知限制（重要）：

- Bitget 的 **6H/12H/1D/1W/1M K线按 UTC+8 对齐**（实测 1D 开盘 = 16:00 UTC，
  1W 开盘 = 周日 16:00 UTC），而 Gate/币安按 UTC 对齐。1h/2h/4h 因为偏移是整 8h，
  与 UTC 桶重合，无影响；6h 及以上与主源边界不同，换源后同一根K线的 OHLC 会
  与币安不一致（属交易所口径差异，不可在不伪造数据的前提下修正）。路由侧如果
  做逐根跨源比对，应对 6h/1d/1w 放宽或跳过比对。
- 不支持 ``1M``：``interval_ms`` 用 30 天近似月线，会让 close_ms 在 28/31 天的
  月份错位，故抛 ``ValueError``。支持 ``1m/3m/5m/15m/30m/1h/2h/4h/6h/1d/1w``。
- 请求直连，不走代理；``end_time`` 传毫秒（币安语义）。
"""
from __future__ import annotations

import logging
import threading
import time

import requests

try:  # 正常路径：import exchange_adapters.bitget
    from . import build_row
except ImportError:  # pragma: no cover - 以顶层模块方式导入时的兜底
    from exchange_adapters import build_row

logger = logging.getLogger(__name__)

NAME = "bitget"

REST_BASE = "https://api.bitget.com/api/v2/mix/market"
PRODUCT_TYPE = "usdt-futures"
HTTP_TIMEOUT = 10
MAX_LIMIT = 1000          # Bitget 单次上限 1000（实测 1001+ 返回 40053）
RETRIES = 2               # 仅网络异常/5xx 重试；4xx 立即返回给调用方判定

_META_TTL_OK = 600.0
_META_TTL_MISSING = 120.0

# 币安风格周期 → Bitget granularity（小时/天/周必须大写 H/D/W）
_INTERVAL_MAP = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H", "6h": "6H",
    "1d": "1D", "1w": "1W",
}

# 代币化股票现货代码（币安 <TICKER>B 形式）→ Bitget symbol 基础币。
# 只做显式别名，避免「去掉尾 B」的通用猜测误伤 SHIB/ARB/BNB 这类真实 B 结尾代币。
_SYMBOL_ALIASES = {
    "BABAB": "BABA",
    "SOXLB": "SOXL",
    "KORUB": "KORU",
}

# 「标的不存在」类业务错误码（40034: Parameter XXX does not exist）
_NOT_FOUND_CODES = {"40034"}

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "chanlun-bitget-adapter/1.0"})

_META_LOCK = threading.Lock()
# symbol -> (expires_at, meta | None)
_META_CACHE: dict[str, tuple[float, dict | None]] = {}


def _http_get(path: str, params: dict | None = None,
              retries: int = RETRIES) -> requests.Response:
    """GET Bitget REST；仅网络异常/5xx 重试，最终失败抛 RuntimeError。"""
    url = REST_BASE + path
    last: object = None
    for attempt in range(max(1, retries)):
        try:
            resp = _SESSION.get(url, params=params, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:  # 网络/TLS/超时
            last = exc
        else:
            if resp.status_code < 500:
                return resp
            last = f"HTTP {resp.status_code}"
        if attempt + 1 < max(1, retries):
            time.sleep(0.3 * (attempt + 1))
    raise RuntimeError(
        f"Bitget 请求失败（已重试 {retries} 次）path={path} params={params}: {last}")


def _json_body(resp: requests.Response, what: str) -> dict:
    try:
        body = resp.json()
    except ValueError as exc:
        raise RuntimeError(f"Bitget {what}响应非 JSON: body={resp.text[:200]}") from exc
    if not isinstance(body, dict):
        raise RuntimeError(f"Bitget {what}响应格式异常: body={resp.text[:200]}")
    return body


def _contract_meta(symbol: str) -> dict | None:
    """合约元数据；标的不存在返回 None；网络/服务异常抛 RuntimeError。"""
    now = time.time()
    with _META_LOCK:
        hit = _META_CACHE.get(symbol)
        if hit is not None and hit[0] > now:
            return hit[1]
    resp = _http_get("/contracts",
                     {"productType": PRODUCT_TYPE, "symbol": symbol})
    body = _json_body(resp, "合约元数据")
    code = str(body.get("code"))
    if resp.status_code == 200 and code == "00000":
        data = body.get("data") or []
        if not isinstance(data, list):
            raise RuntimeError(
                f"Bitget 合约元数据格式异常: symbol={symbol} body={resp.text[:200]}")
        if not data:
            meta = None
        else:
            first = data[0] if isinstance(data[0], dict) else {}
            if not first.get("symbol"):
                raise RuntimeError(
                    f"Bitget 合约元数据缺 symbol: {symbol} body={resp.text[:200]}")
            meta = {"symbol": str(first["symbol"]),
                    "base_coin": str(first.get("baseCoin") or "")}
    elif resp.status_code in (400, 404) and code in _NOT_FOUND_CODES:
        meta = None
    else:
        raise RuntimeError(
            f"Bitget 合约元数据接口 HTTP {resp.status_code} code={code} "
            f"symbol={symbol} msg={body.get('msg')!r}")
    with _META_LOCK:
        _META_CACHE[symbol] = (
            now + (_META_TTL_OK if meta is not None else _META_TTL_MISSING), meta)
    return meta


def _candidates(symbol: str) -> list[str]:
    """币安风格代码 → Bitget symbol 候选（含代币化股票别名），按优先级排序。"""
    sym = str(symbol or "").strip().upper()
    if not sym.endswith("USDT") or len(sym) <= len("USDT"):
        return []
    base = sym[:-len("USDT")]
    out = [base + "USDT"]
    alias = _SYMBOL_ALIASES.get(base)
    if alias:
        alt = alias + "USDT"
        if alt not in out:
            out.append(alt)
    return out


def _resolve_symbol(symbol: str) -> str | None:
    """→ Bitget symbol；网络/服务异常抛 RuntimeError（供 fetch_klines 区分失败类型）。"""
    for candidate in _candidates(symbol):
        if _contract_meta(candidate) is not None:
            return candidate
    return None


def resolve(symbol: str) -> str | None:
    """币安风格代码 → Bitget symbol；查不到/网络异常返回 None（不抛错）。"""
    try:
        return _resolve_symbol(symbol)
    except Exception as exc:  # noqa: BLE001 - 接口约定 resolve 不抛
        logger.warning("Bitget resolve 失败，按不支持处理: symbol=%r err=%s", symbol, exc)
        return None


def _parse_rows(data: object, symbol: str, interval: str) -> list[list]:
    if not isinstance(data, list):
        raise RuntimeError(
            f"Bitget K线响应格式异常: symbol={symbol} type={type(data).__name__}")
    rows: list[list] = []
    for item in data:
        if not isinstance(item, (list, tuple)) or len(item) < 6:
            raise RuntimeError(
                f"Bitget K线行格式异常: symbol={symbol} item={item!r}")
        try:
            open_ms = int(item[0])          # Bitget 时间戳是毫秒
            o, h, low, c = item[1], item[2], item[3], item[4]
            volume = item[5]
            if len(item) >= 7 and item[6] not in (None, ""):
                quote_vol = item[6]
            else:  # 老格式没有第 7 列时用 基础币量 × 收盘价 估算成交额
                quote_vol = float(volume) * float(c)
        except (IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(
                f"Bitget K线字段异常: symbol={symbol} item={item!r}") from exc
        rows.append(build_row(open_ms, o, h, low, c, volume, interval, quote_vol))
    return rows


def fetch_klines(symbol: str, interval: str, limit: int = 500,
                 end_time: int | None = None) -> list[list]:
    """拉 Bitget USDT 永续K线 → 币安 12 列（旧→新，可能含未收盘行）。

    ``end_time`` 为毫秒（币安 ``endTime`` 语义：保留 open_ms <= end_time 的K线）。
    网络/解析失败抛 ``RuntimeError``；周期/标的不支持抛 ``ValueError``。
    """
    granularity = _INTERVAL_MAP.get(interval) if isinstance(interval, str) else None
    if granularity is None:
        raise ValueError(
            f"Bitget 不支持K线周期 {interval!r}，支持: {', '.join(_INTERVAL_MAP)}")

    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Bitget limit 非法: {limit!r}") from exc
    if limit <= 0:
        raise ValueError(f"Bitget limit 必须为正整数: {limit}")
    limit = min(limit, MAX_LIMIT)

    end_ms: int | None = None
    if end_time is not None:
        try:
            end_ms = int(end_time)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Bitget end_time 非法（应为毫秒整数）: {end_time!r}") from exc
        if end_ms <= 0:
            raise ValueError(f"Bitget end_time 必须为正整数毫秒: {end_ms}")

    sym = str(symbol or "").strip().upper()
    bg_symbol = _resolve_symbol(sym)
    if bg_symbol is None:
        raise ValueError(f"Bitget 无此标的: {sym!r}")

    params: dict = {"symbol": bg_symbol, "productType": PRODUCT_TYPE,
                    "granularity": granularity, "limit": limit}
    if end_ms is not None:
        params["endTime"] = end_ms

    resp = _http_get("/candles", params)
    body = _json_body(resp, "K线")
    code = str(body.get("code"))
    if resp.status_code != 200 or code != "00000":
        raise RuntimeError(
            f"Bitget K线接口失败: symbol={bg_symbol} interval={granularity} "
            f"HTTP {resp.status_code} code={code} msg={body.get('msg')!r}")

    rows = _parse_rows(body.get("data"), bg_symbol, interval)
    if not rows:
        raise RuntimeError(
            f"Bitget 返回空K线: symbol={sym} bg_symbol={bg_symbol} "
            f"interval={interval} end_time={end_ms}")
    rows.sort(key=lambda r: r[0])
    dedup: list[list] = []
    seen: set[int] = set()
    for row in rows:
        if row[0] in seen:
            continue
        seen.add(row[0])
        dedup.append(row)
    if end_ms is not None:
        dedup = [row for row in dedup if row[0] <= end_ms]
        if not dedup:
            raise RuntimeError(
                f"Bitget 无 {end_ms} 之前的K线: symbol={sym} interval={interval}")
    return dedup[-limit:]
