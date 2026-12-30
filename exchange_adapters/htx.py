"""HTX（火币）USDT 本位线性永续公共 REST K线适配器（免费、无需 API Key）。

接口约定见 ``exchange_adapters/__init__.py``：

- ``NAME`` / ``resolve(symbol)`` /
  ``fetch_klines(symbol, interval, limit, end_time=None)``
- 返回币安风格 12 列，旧→新，可能包含未收盘K线；失败抛 ``RuntimeError`` / ``ValueError``。

2026-11-12 在手机 proot（arm64）上实测要点：

1. ``contract_code`` 形如 ``SOXL-USDT`` / ``BABA-USDT``（基础币 + ``-USDT``）。
2. ``period`` 取 ``1min/5min/15min/30min/60min/4hour/1day/1week/1mon``。
3. ``history/kline`` 返回 ``{"status": "ok", "ch": ..., "data": [...]}``，行字段为
   ``id(秒) / open / close / high / low / amount(基础币量) / vol(张数) /
   trade_turnover(计价币额) / count(笔数)``。
   - **volume 用 amount（基础币量）**，不要用 vol（张数）：实测 BTC-USDT 的
     amount/vol = contract_size = 0.001，SOXL-USDT = 0.01。
   - 实测返回顺序为**升序**（与旧文档“倒序”不符），代码统一按 id 升序排序，
     两种顺序都能正确处理。
4. 两种取数方式（实测）：
   - ``size=min(limit, 2000)``：返回最近 size 根（含未收盘K线）。
   - ``from`` + ``to``（秒，**必须同时给**，且不能再带 size，否则 from/to 被忽略）：
     返回该区间内的K线（升序，最多约 2000 根）。``end_time`` 非空时用它取历史。
5. ``period`` 按任务约定不含 3m/2h/6h（抛 ``ValueError``）。注意：2026-11-12 实测
   接口其实支持 ``3min/2hour/6hour``（响应 ``ch`` 回显与 id 间隔均吻合），如路由
   确认要放开，把它们加进 ``_PERIOD`` 即可（一行一项）。
6. 不存在的合约返回 ``status=error, err-code=invalid-parameter`` → 抛 ``RuntimeError``。
"""
from __future__ import annotations

from typing import Any

from . import build_row, http_json, interval_ms

NAME = "htx"

# 交易所单次 size 上限（根）
MAX_SIZE = 2000

# 币安周期 -> HTX period
_PERIOD: dict[str, str] = {
    "1m": "1min",
    "3m": "3min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "60min",
    "2h": "2hour",
    "4h": "4hour",
    "6h": "6hour",
    "1d": "1day",
    "1w": "1week",
    "1M": "1mon",
}

_KLINE_URL = "https://api.hbdm.com/linear-swap-ex/market/history/kline"

# 项目里币安现货口径的代币化股票代码 → 合约基础币。
# 例：币安现货 BABA 叫 ``BABABUSDT``（带 B 后缀），HTX 合约却是 ``BABA-USDT``。
_BASE_ALIAS: dict[str, str] = {
    "BABAB": "BABA",
}


# ---------------------------------------------------------------- 接口
def resolve(symbol: str) -> str | None:
    """币安风格代码 → HTX 线性永续 contract_code。

    纯字符串映射（不发网络请求）：``<BASE>USDT`` → ``<BASE>-USDT``
    （如 ``BABABUSDT`` → ``BABA-USDT``，``BTCUSDT`` → ``BTC-USDT``）。
    不符合 ``<BASE>USDT`` 形式返回 ``None``（不抛错，便于路由跳过）。
    """
    s = (symbol or "").strip().upper()
    if not s.endswith("USDT"):
        return None
    base = s[: -len("USDT")]
    if not base or not base.isalnum() or base == "USDT":
        return None
    return f"{_BASE_ALIAS.get(base, base)}-USDT"


def fetch_klines(symbol: str, interval: str, limit: int,
                 end_time: int | None = None) -> list[list]:
    """拉取 HTX 线性永续K线，返回币安 12 列（旧→新）。

    ``end_time`` 为毫秒时间戳（含），返回截止该时刻的最近 ``limit`` 根；
    ``None`` 表示截至当前（最后一根可能是未收盘K线）。
    """
    period = _PERIOD.get(interval)
    if period is None:
        raise ValueError(f"HTX 不支持的K线周期: {interval!r}"
                         f"（支持 {sorted(_PERIOD)}）")
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit 非法: {limit!r}") from exc
    if limit <= 0:
        raise ValueError(f"limit 必须为正: {limit}")

    contract = resolve(symbol)
    if contract is None:
        raise ValueError(f"HTX 不支持的标的: {symbol!r}")

    want = min(limit, MAX_SIZE)
    if end_time is None:
        params: dict[str, Any] = {
            "contract_code": contract,
            "period": period,
            "size": want,
        }
    else:
        try:
            to_s = int(end_time) // 1000
        except (TypeError, ValueError) as exc:
            raise ValueError(f"end_time 非法: {end_time!r}") from exc
        if to_s <= 0:
            raise ValueError(f"end_time 必须为正的毫秒时间戳: {end_time!r}")
        per_s = max(1, interval_ms(interval) // 1000)
        params = {
            "contract_code": contract,
            "period": period,
            "from": to_s - want * per_s,
            "to": to_s,
            "size": None,   # from/to 与 size 不能同给（同给时 from/to 会被忽略）
        }
        params = {k: v for k, v in params.items() if v is not None}

    doc = _request(params)
    data = doc.get("data")
    if data is None:
        return []
    if not isinstance(data, list):
        raise RuntimeError(f"HTX K线 data 格式异常: {data!r}")

    rows: list[list] = []
    for item in data:
        if not isinstance(item, dict):
            raise RuntimeError(f"HTX K线行格式异常: {item!r}")
        rows.append(_to_row(item, interval))
    rows.sort(key=lambda r: r[0])          # 实测升序，但文档曾为倒序：统一排序兜底
    dedup: list[list] = []
    seen: set[int] = set()
    for row in rows:
        if row[0] in seen:
            continue
        seen.add(row[0])
        dedup.append(row)
    return dedup[-want:]


# ---------------------------------------------------------------- 内部
def _request(params: dict[str, Any]) -> dict:
    try:
        doc = http_json(_KLINE_URL, params)
    except Exception as exc:  # noqa: BLE001 —— 网络/JSON 一律转 RuntimeError 便于路由判定
        raise RuntimeError(f"HTX K线请求失败: {exc}") from exc
    if not isinstance(doc, dict):
        raise RuntimeError(f"HTX K线返回格式异常: {doc!r}")
    if str(doc.get("status") or "") != "ok":
        raise RuntimeError(
            f"HTX K线接口错误: status={doc.get('status')!r} "
            f"err-code={doc.get('err-code')!r} err-msg={doc.get('err-msg')!r}")
    return doc


def _to_row(item: dict, interval: str) -> list:
    """HTX kline dict → 币安 12 列。"""
    try:
        open_ms = int(item["id"]) * 1000
        o, h, low, c = item["open"], item["high"], item["low"], item["close"]
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"HTX K线字段缺失/非法: {item!r}") from exc

    amount = item.get("amount")      # 基础币量
    vol = item.get("vol")            # 合约张数
    turnover = item.get("trade_turnover")  # 计价币成交额
    try:
        if amount is not None:
            volume = float(amount)
        elif turnover is not None and float(c) > 0:
            volume = float(turnover) / float(c)   # 兜底估算
        elif vol is not None:
            volume = float(vol)
        else:
            volume = 0.0
        quote_vol = float(turnover) if turnover is not None else 0.0
        trades = int(item.get("count") or 0)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"HTX K线数值异常: {item!r}") from exc

    return build_row(open_ms, o, h, low, c, _num_str(volume), interval,
                     quote_vol=_num_str(quote_vol), trades=trades)


def _num_str(value: float) -> str:
    """浮点 → 紧凑十进制字符串（避免 12.340000000000002 这类噪声）。"""
    v = float(value)
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return format(v, ".12g")
