"""手机端「监控品种 / 周期」管理与标的检索（`/api/m/symbols*`）。

为什么单独一个模块
------------------
`chartapi/mobile.py` 的纪律是「只碰 SQLite 与日志、不产生网络请求」，而这里的
标的校验与联想需要拉币安 `exchangeInfo`。分开后 mobile.py 保持零网络，
本模块可以放心用 data_feed / symbol_search。

接口
----
    GET  /api/m/symbols             当前监控组合 + 支持周期 + 上限
    GET  /api/m/symbols/search?q=   标的联想（空 q = 热门）
    POST /api/m/symbols             {action, symbol, interval}
                                    action ∈ add / remove / enable / disable

写路径全部复用 `storage` 既有函数（它们自己带品种数 / 每品种周期数闸门）。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

import config
import data_feed
import storage
import symbol_search
from intervals import SUPPORTED_INTERVALS

router = APIRouter(prefix="/api/m", tags=["mobile-symbols"])

# exchangeInfo 拉一次要 1~2s，手机端联想不能每次都拉 → 进程内缓存 10 分钟。
_CACHE: dict[str, Any] = {"infos": [], "ts": 0.0}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 600.0


def _infos(force: bool = False):
    with _CACHE_LOCK:
        fresh = _CACHE["infos"] and (time.time() - _CACHE["ts"] < _CACHE_TTL)
        if fresh and not force:
            return _CACHE["infos"]
        try:
            infos = data_feed.fetch_symbol_infos()
        except Exception:
            if _CACHE["infos"]:
                return _CACHE["infos"]
            raise
        _CACHE["infos"] = infos
        _CACHE["ts"] = time.time()
        return infos


def _state() -> dict:
    sym_rows = storage.list_monitor_symbols()
    sym_enabled = {r["symbol"]: bool(r["enabled"]) for r in sym_rows}
    items = []
    for r in storage.list_monitor_intervals():
        s = str(r["symbol"]).upper()
        items.append({
            "symbol": s,
            "interval": r["interval"],
            "enabled": bool(r["enabled"]) and sym_enabled.get(s, True),
        })
    return {
        "items": items,
        "symbols": [{"symbol": r["symbol"], "enabled": bool(r["enabled"])}
                    for r in sym_rows],
        "intervals": list(SUPPORTED_INTERVALS),
        "limits": {
            "maxSymbols": int(config.MAX_MONITOR_SYMBOLS),
            "maxIntervalsPerSymbol": int(getattr(
                config, "MAX_INTERVALS_PER_SYMBOL", 3)),
        },
    }


def _need(action: str, symbol: str, interval: str) -> None:
    if action not in ("add", "remove", "enable", "disable"):
        raise HTTPException(status_code=422, detail=f"未知操作 {action!r}")
    if not storage.is_valid_monitor_symbol(symbol):
        raise HTTPException(status_code=422,
                            detail=f"交易对不合法：{symbol!r}（应形如 BTCUSDT）")
    if interval not in SUPPORTED_INTERVALS:
        raise HTTPException(status_code=422,
                            detail=f"周期不支持：{interval!r}（可选 "
                                   f"{'/'.join(SUPPORTED_INTERVALS)}）")


@router.get("/symbols")
def list_symbols() -> dict:
    return _state()


@router.get("/symbols/search")
def search_symbols(q: str = Query("", max_length=32),
                   limit: int = Query(20, ge=1, le=50)) -> dict:
    query = (q or "").strip()
    try:
        infos = _infos()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502,
                            detail=f"拉取交易对列表失败：{exc}") from exc
    if query:
        res = symbol_search.search(query, infos, limit=limit,
                                   preferred_quote="USDT")
        matches = list(res.matches)
    else:
        turnover: dict[str, float] = {}
        try:
            turnover = data_feed.get_24h_turnover(ttl=600)[0] or {}
        except Exception:  # noqa: BLE001
            turnover = {}
        # 热门只看 USDT 现货对；没有成交额表时先给主流币，避免一屏 0G/1000CAT
        usdt = [i.symbol for i in infos if i.symbol.endswith("USDT")]
        majors = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
                  "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "TONUSDT"]
        in_set = set(usdt)
        ordered = [m for m in majors if m in in_set]
        rest = [s for s in usdt if s not in ordered]
        if turnover:
            rest = symbol_search.sort_by_activity(rest, turnover)
        matches = (ordered + rest)[:limit]
    return {"query": query, "matches": matches,
            "total": len(matches)}


@router.post("/symbols")
def mutate(patch: dict[str, Any], request: Request) -> dict:
    from chartapi.write_guard import require_write_client
    require_write_client(request)
    action = str(patch.get("action") or "").strip().lower()
    symbol = str(patch.get("symbol") or "").strip().upper()
    interval = str(patch.get("interval") or "").strip()
    _need(action, symbol, interval)

    if action == "add":
        # 有 universe 时校验交易对真的存在（拉不到就别拦，用户可能只是断网）
        try:
            known = {i.symbol for i in _infos()}
        except Exception:  # noqa: BLE001
            known = None
        if known is not None and symbol not in known:
            raise HTTPException(status_code=422,
                                detail=f"币安没有交易对 {symbol}（现货列表里找不到）")
        ok = storage.upsert_monitor_interval(symbol, interval, True)
        if not ok:
            st = _state()
            raise HTTPException(
                status_code=409,
                detail=(f"添加失败：可能已达上限（品种 ≤ "
                        f"{st['limits']['maxSymbols']} 个，每品种周期 ≤ "
                        f"{st['limits']['maxIntervalsPerSymbol']} 个）"))
    elif action == "remove":
        storage.remove_monitor_interval(symbol, interval)
        if not storage.list_monitor_intervals(symbol):
            storage.remove_monitor_symbol(symbol)
    elif action == "enable":
        storage.set_monitor_interval_enabled(symbol, interval, True)
    elif action == "disable":
        storage.set_monitor_interval_enabled(symbol, interval, False)

    return {"ok": True, **_state()}
