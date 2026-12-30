"""Gate.io USDT 永续 K线适配器（免费公开 REST，无需 API Key）。

接口约定见 ``exchange_adapters/__init__.py``：

- ``NAME = "gate"``
- ``resolve(symbol) -> str | None``：币安风格代码 → Gate 合约名（如
  ``SOXLUSDT -> SOXL_USDT``）。查不到/网络异常一律返回 ``None``（不抛错）。
- ``fetch_klines(symbol, interval, limit, end_time=None)``：返回币安 12 列
  （旧→新，可能含未收盘行）；网络/解析失败抛 ``RuntimeError``，不支持的
  周期/标的名抛 ``ValueError``，方便路由判定换源。

实现要点（2026-11-12 手机实测）：

- 端点：``GET /api/v4/futures/usdt/contracts/{contract}``（单合约元数据，
  含 ``quanto_multiplier``）与 ``GET /api/v4/futures/usdt/candlesticks``
  （``contract``/``interval``/``limit``/``to``；``t`` 为**秒**，需 ×1000）。
- Gate 的 ``v`` 是**合约张数**而非基础币数量：基础币成交量 = ``v × quanto_multiplier``
  （如 SOXL 0.01、KORU 0.1、BTC 0.0001）；``sum`` 即计价币成交额，直接填 quote_vol。
- ``to``（秒）为**含**该开盘时刻的截止点，且带 ``to`` 时 Gate 会多返回 1 根
  （limit+1）；这里统一按 ``open_ms <= end_time`` 过滤后取最后 ``limit`` 根，
  与币安 ``endTime`` 语义对齐。
- 逐合约元数据走缓存（正向 10 分钟 / 不存在 2 分钟），既用于 ``resolve`` 判定
  合约是否存在，也用于成交量换算；冷启动约 0.3~2.5s，缓存后单次 K线请求约 0.3~0.5s
  （模块级 ``requests.Session`` 复用连接；``__init__.http_json`` 每次新建连接，
  在本机 proot 上每次多 ~1.5s TLS 握手，故未采用）。
- ``resolve`` 是「按交易所实际合约表判定」，不是纯字符串拼接：Gate 没有的标的
  返回 ``None``（例如 ``1000SHIBUSDT``，Gate 只有 ``SHIB_USDT``），避免路由打出必失败请求。

已知限制：

- 不支持 ``1M``（Gate 只有非标准的 ``30d``，且其月度K线对齐/数据不可靠；
  用 ``interval_ms`` 近似 30 天会造成 close_ms 与月线不一致），因此 ``1M`` 抛
  ``ValueError``。支持 ``1m/3m/5m/15m/30m/1h/2h/4h/6h/1d/1w``。
- ``1w`` 实测按 UTC 周一 00:00 对齐，与币安一致；``1d`` 按 UTC 00:00 对齐。
- 代币化股票现货代码（``<TICKER>B``，如 ``BABABUSDT``）按别名映射到 Gate 合约
  （``BABA_USDT``）；别名表见 ``_SYMBOL_ALIASES``，不做无约束的「去尾 B」猜测，
  以免把真实存在的 B 结尾代币错误映射到别的合约。
- 请求直连，不走代理；``end_time`` 传毫秒（币安语义）。
"""
from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal, InvalidOperation

import requests

try:  # 正常路径：import exchange_adapters.gate
    from . import build_row
except ImportError:  # pragma: no cover - 以顶层模块方式导入时的兜底
    from exchange_adapters import build_row

logger = logging.getLogger(__name__)

NAME = "gate"

REST_BASE = "https://api.gateio.ws/api/v4/futures/usdt"
HTTP_TIMEOUT = 10
MAX_LIMIT = 1000          # Gate 单次上限 1000（实测 limit=1001 也接受，但按文档封顶）
RETRIES = 2               # 仅网络异常/5xx 重试；4xx 立即返回给调用方判定

_META_TTL_OK = 600.0      # 合约元数据缓存 10 分钟
_META_TTL_MISSING = 120.0  # 「合约不存在」缓存 2 分钟

# 币安风格周期 → Gate interval（Gate 不接受 "1M"，月线见模块注释）
_INTERVAL_MAP = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1h", "2h": "2h", "4h": "4h", "6h": "6h",
    "1d": "1d", "1w": "1w",
}

# 代币化股票现货代码（币安 <TICKER>B 形式）→ Gate 合约基础币。
# 只做显式别名，避免「去掉尾 B」的通用猜测误伤 SHIB/ARB/BNB 这类真实 B 结尾代币。
_SYMBOL_ALIASES = {
    "BABAB": "BABA",
    "SOXLB": "SOXL",
    "KORUB": "KORU",
}

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "chanlun-gate-adapter/1.0"})

_META_LOCK = threading.Lock()
# contract -> (expires_at, meta | None)
_META_CACHE: dict[str, tuple[float, dict | None]] = {}


def _http_get(path: str, params: dict | None = None,
              retries: int = RETRIES) -> requests.Response:
    """GET Gate REST；仅网络异常/5xx 重试，最终失败抛 RuntimeError。"""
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
        f"Gate 请求失败（已重试 {retries} 次）path={path} params={params}: {last}")


def _contract_meta(contract: str) -> dict | None:
    """合约元数据；合约不存在返回 None；网络/服务异常抛 RuntimeError。"""
    now = time.time()
    with _META_LOCK:
        hit = _META_CACHE.get(contract)
        if hit is not None and hit[0] > now:
            return hit[1]
    resp = _http_get(f"/contracts/{contract}")
    if resp.status_code == 200:
        try:
            raw = resp.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Gate 合约元数据非 JSON: contract={contract} body={resp.text[:200]}") from exc
        if not isinstance(raw, dict) or not raw.get("name"):
            raise RuntimeError(
                f"Gate 合约元数据异常: contract={contract} body={resp.text[:200]}")
        meta = {
            "name": str(raw["name"]),
            "quanto_multiplier": str(raw.get("quanto_multiplier") or "1"),
        }
        with _META_LOCK:
            _META_CACHE[contract] = (now + _META_TTL_OK, meta)
        return meta
    body = resp.text[:200]
    if resp.status_code in (400, 404):
        # 400 CONTRACT_NOT_FOUND（以及非法名）→ 视为不存在，不抛
        logger.debug("Gate 无合约 %s（HTTP %s: %s）", contract, resp.status_code, body)
        with _META_LOCK:
            _META_CACHE[contract] = (now + _META_TTL_MISSING, None)
        return None
    raise RuntimeError(
        f"Gate 合约元数据接口 HTTP {resp.status_code}: contract={contract} body={body}")


def _candidates(symbol: str) -> list[str]:
    """币安风格代码 → Gate 基础币候选（含代币化股票别名），按优先级排序。"""
    sym = str(symbol or "").strip().upper()
    if not sym.endswith("USDT") or len(sym) <= len("USDT"):
        return []
    base = sym[:-len("USDT")]
    out = [base]
    alias = _SYMBOL_ALIASES.get(base)
    if alias and alias not in out:
        out.append(alias)
    return out


def _resolve_contract(symbol: str) -> str | None:
    """→ Gate 合约名；网络/服务异常抛 RuntimeError（供 fetch_klines 区分失败类型）。"""
    for base in _candidates(symbol):
        contract = f"{base}_USDT"
        if _contract_meta(contract) is not None:
            return contract
    return None


def resolve(symbol: str) -> str | None:
    """币安风格代码 → Gate 合约名；查不到/网络异常返回 None（不抛错）。"""
    try:
        return _resolve_contract(symbol)
    except Exception as exc:  # noqa: BLE001 - 接口约定 resolve 不抛
        logger.warning("Gate resolve 失败，按不支持处理: symbol=%r err=%s", symbol, exc)
        return None


def _base_volume(volume: object, multiplier: str) -> str:
    """Gate 合约张数 × quanto_multiplier → 基础币成交量（Decimal 避免浮点噪声）。"""
    try:
        value = Decimal(str(volume)) * Decimal(str(multiplier))
    except (InvalidOperation, ValueError):
        return str(volume)
    if not value.is_finite():
        return str(volume)
    return format(value.normalize(), "f")


def _parse_rows(data: object, contract: str, interval: str,
                multiplier: str) -> list[list]:
    if not isinstance(data, list):
        raise RuntimeError(
            f"Gate K线响应格式异常: contract={contract} type={type(data).__name__}")
    rows: list[list] = []
    for item in data:
        if not isinstance(item, dict):
            raise RuntimeError(f"Gate K线行格式异常: contract={contract} item={item!r}")
        try:
            open_ms = int(item["t"]) * 1000          # Gate 时间戳是秒
            o, h, low, c = item["o"], item["h"], item["l"], item["c"]
            volume = item.get("v", 0)
            quote_vol = item.get("sum", 0)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                f"Gate K线字段异常: contract={contract} item={item!r}") from exc
        rows.append(build_row(open_ms, o, h, low, c,
                              _base_volume(volume, multiplier), interval,
                              quote_vol))
    return rows


def fetch_klines(symbol: str, interval: str, limit: int = 500,
                 end_time: int | None = None) -> list[list]:
    """拉 Gate USDT 永续K线 → 币安 12 列（旧→新，可能含未收盘行）。

    ``end_time`` 为毫秒（币安 ``endTime`` 语义：保留 open_ms <= end_time 的K线）。
    网络/解析失败抛 ``RuntimeError``；周期/标的不支持抛 ``ValueError``。
    """
    gate_interval = _INTERVAL_MAP.get(interval) if isinstance(interval, str) else None
    if gate_interval is None:
        raise ValueError(
            f"Gate 不支持K线周期 {interval!r}，支持: {', '.join(_INTERVAL_MAP)}")

    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Gate limit 非法: {limit!r}") from exc
    if limit <= 0:
        raise ValueError(f"Gate limit 必须为正整数: {limit}")
    limit = min(limit, MAX_LIMIT)

    end_ms: int | None = None
    if end_time is not None:
        try:
            end_ms = int(end_time)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Gate end_time 非法（应为毫秒整数）: {end_time!r}") from exc
        if end_ms <= 0:
            raise ValueError(f"Gate end_time 必须为正整数毫秒: {end_ms}")

    sym = str(symbol or "").strip().upper()
    contract = _resolve_contract(sym)
    if contract is None:
        raise ValueError(f"Gate 无此合约: {sym!r}")
    meta = _contract_meta(contract)
    if meta is None:  # 理论上不会发生（刚判定存在），防止缓存竞态
        raise ValueError(f"Gate 无此合约: {sym!r}")

    params: dict = {"contract": contract, "interval": gate_interval, "limit": limit}
    if end_ms is not None:
        params["to"] = end_ms // 1000      # 秒；Gate 的 to 含该开盘时刻

    resp = _http_get("/candlesticks", params)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Gate K线接口 HTTP {resp.status_code}: contract={contract} "
            f"interval={gate_interval} body={resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise RuntimeError(
            f"Gate K线响应非 JSON: contract={contract} body={resp.text[:200]}") from exc

    rows = _parse_rows(data, contract, interval, meta["quanto_multiplier"])
    if not rows:
        raise RuntimeError(
            f"Gate 返回空K线: symbol={sym} contract={contract} interval={interval} "
            f"end_time={end_ms}")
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
                f"Gate 无 {end_ms} 之前的K线: symbol={sym} interval={interval}")
    return dedup[-limit:]
