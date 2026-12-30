"""多源行情自动换源路由（免费公开 REST，无需 API Key）。

设计（2026-11-12）：
- 主源仍由 data_feed 决定（币安 vision 现货 / OKX）。**只有主源失败时**才进入本模块，
  按标的优先级依次尝试 Gate / Bitget / KuCoin / HTX 等免费公开源（OKX 也可作为现货的备用）。
- 健康状态按 (provider, symbol) 记录：失败指数退避（60s→900s 封顶），成功清零；
  冷却中的源会被跳过，避免每个收盘时刻都去撞一个已挂的接口。
- 换源成功会打 WARNING「多源换源」日志（便于审计），返回值同样是币安 12 列格式。
- 可选后台交叉校验：定期用两个源取同一根已收盘K线比对 close，偏差超过阈值（默认 0.5%）
  时告警（防坏数据源/停更源），不阻塞主链路。
- 本模块不主动改监控/DB；开关 MULTI_SOURCE_ENABLED=0 即回到原双源行为。
"""
from __future__ import annotations

import importlib
import threading
import time
from dataclasses import dataclass, field

import config
from intervals import INTERVAL_SECONDS
from logger import get_logger

logger = get_logger("multi_source")

# 默认优先级：命中 exclude 的源会被跳过（主源由调用方排除）
_DEFAULT_PRIORITY = {
    "*": ["okx", "gate", "bitget", "kucoin", "htx"],
    # 代币化股票：OKX 缺 BABA，BABA 从 Gate 开始试
    "BABABUSDT": ["gate", "bitget", "kucoin", "htx"],
    "SOXLUSDT": ["okx", "gate", "bitget", "kucoin", "htx"],
    "KORUUSDT": ["okx", "gate", "bitget", "kucoin", "htx"],
    "ZHONGJIUSDT": ["okx", "gate", "bitget", "kucoin", "htx"],
}

_ADAPTER_MODULES = {
    "gate": "exchange_adapters.gate",
    "bitget": "exchange_adapters.bitget",
    "kucoin": "exchange_adapters.kucoin",
    "htx": "exchange_adapters.htx",
}
_MODULE_CACHE: dict[str, object | None] = {}

_STATE_LOCK = threading.Lock()

# (provider, symbol) -> 健康状态
_STATES: dict[tuple[str, str], dict] = {}
# symbol -> 最近一次成功取数的来源与周期（供交叉校验）
_LAST_SOURCE: dict[str, dict] = {}
_SWITCH_LOG: list[dict] = []

_CROSS_THREAD: threading.Thread | None = None
_CROSS_LOCK = threading.Lock()


@dataclass
class FetchResult:
    rows: list[list]
    provider: str
    switched: bool = False
    errors: list[str] = field(default_factory=list)


def _priority(symbol: str) -> list[str]:
    """按标的取优先级（可在 .env 用 MULTI_SOURCE_PRIORITY JSON 覆盖）。"""
    custom = getattr(config, "MULTI_SOURCE_PRIORITY", {}) or {}
    if not isinstance(custom, dict):
        custom = {}
    chain = custom.get(symbol) or custom.get("*") or _DEFAULT_PRIORITY["*"]
    if symbol in custom:
        chain = custom[symbol]
    elif symbol in _DEFAULT_PRIORITY:
        chain = _DEFAULT_PRIORITY[symbol]
    return [str(p).strip().lower() for p in chain if str(p).strip()]


def _load_adapter(name: str):
    """懒加载适配器模块；缺失/导入失败返回 None（路由跳过该源）。"""
    if name == "okx":
        return "okx"        # 走 data_feed.fetch_klines_okx（避免循环 import）
    if name in _MODULE_CACHE:
        return _MODULE_CACHE[name]
    mod = None
    try:
        mod = importlib.import_module(_ADAPTER_MODULES[name])
    except Exception as exc:  # noqa: BLE001
        logger.warning("多源：适配器 %s 不可用（%s: %s）", name, type(exc).__name__, exc)
    _MODULE_CACHE[name] = mod
    return mod


def _state(provider: str, symbol: str) -> dict:
    key = (provider, symbol.upper())
    with _STATE_LOCK:
        st = _STATES.get(key)
        if st is None:
            st = {"fails": 0, "cooldown_until": 0.0, "last_ok": 0.0,
                  "last_error": "", "attempts": 0, "ok": 0}
            _STATES[key] = st
        return st


def _in_cooldown(provider: str, symbol: str) -> bool:
    st = _state(provider, symbol)
    return time.time() < st["cooldown_until"]


def _record_fail(provider: str, symbol: str, exc: Exception) -> None:
    st = _state(provider, symbol)
    with _STATE_LOCK:
        st["fails"] += 1
        st["attempts"] += 1
        base = int(getattr(config, "MULTI_SOURCE_FAIL_COOLDOWN", 120))
        cap = int(getattr(config, "MULTI_SOURCE_MAX_COOLDOWN", 900))
        cd = min(cap, base * (2 ** min(4, st["fails"] - 1)))
        st["cooldown_until"] = time.time() + cd
        st["last_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    logger.warning("多源：%s 拉取 %s 失败（连续 %d 次，冷却 %ss）: %s",
                   provider, symbol, st["fails"], cd, exc)


def _record_ok(provider: str, symbol: str) -> None:
    st = _state(provider, symbol)
    with _STATE_LOCK:
        st["fails"] = 0
        st["cooldown_until"] = 0.0
        st["last_ok"] = time.time()
        st["ok"] += 1


def _call_provider(provider: str, symbol: str, interval: str,
                   limit: int, end_time: int | None):
    """调用某个源的取数实现，返回币安 12 列（可能包含未收盘K线）。"""
    if provider == "okx":
        from data_feed import fetch_klines_okx  # 懒加载避免循环 import
        return fetch_klines_okx(symbol, interval, limit, end_time)
    mod = _load_adapter(provider)
    if mod is None:
        raise RuntimeError(f"适配器 {provider} 不可用")
    return mod.fetch_klines(symbol, interval, limit, end_time)


# ---------------------------------------------------------------- 校验
def _period_ms(interval: str) -> int:
    return int(INTERVAL_SECONDS.get(interval, 60)) * 1000


def _normalize(rows: list, interval: str, limit: int,
               end_time: int | None) -> list[list]:
    """清洗/校验/排序/去重；不满足返回 ValueError（路由会换源）。"""
    if not rows:
        raise ValueError("空K线")
    per = _period_ms(interval)
    now_ms = int(time.time() * 1000)
    parsed: list[list] = []
    for r in rows:
        if not isinstance(r, (list, tuple)) or len(r) < 6:
            continue
        try:
            open_ms = int(float(r[0]))
            o, h, low, c = (float(r[1]), float(r[2]), float(r[3]), float(r[4]))
            vol = float(r[5])
            close_ms = int(r[6]) if len(r) > 6 and r[6] not in (None, "") else open_ms + per - 1
        except (TypeError, ValueError, IndexError):
            continue
        if open_ms <= 0 or not all(x > 0 for x in (o, h, low, c)):
            continue
        if h < low or h < max(o, c) or low > min(o, c):
            continue
        if vol < 0:
            continue
        parsed.append([open_ms, str(r[1]), str(r[2]), str(r[3]), str(r[4]),
                       str(r[5]), close_ms,
                       str(r[7]) if len(r) > 7 and r[7] is not None else "0",
                       int(r[8]) if len(r) > 8 and str(r[8]).lstrip("-").isdigit() else 0,
                       "0", "0", "0"])
    if not parsed:
        raise ValueError("K线清洗后为空（字段/数值非法）")
    parsed.sort(key=lambda k: k[0])
    dedup: list[list] = []
    seen: set[int] = set()
    for k in parsed:
        if k[0] in seen:
            continue
        seen.add(k[0])
        dedup.append(k)
    # 新鲜度：实时取数（无 end_time）时，最后一根K线不能太旧（防停更/错源）
    if end_time is None:
        last_open = dedup[-1][0]
        if now_ms - last_open > max(4 * per, 15 * 60 * 1000):
            raise ValueError(
                f"数据过旧（最后一根 {time.strftime('%H:%M', time.gmtime(last_open / 1000))} UTC）")
    return dedup[-max(1, int(limit)):]


# ---------------------------------------------------------------- 对外
def enabled() -> bool:
    return bool(getattr(config, "MULTI_SOURCE_ENABLED", True))


def failover_fetch(symbol: str, interval: str, limit: int,
                   end_time: int | None = None,
                   exclude: tuple[str, ...] | set[str] = (),
                   quiet: bool = False) -> FetchResult | None:
    """主源失败时按优先级尝试备用源；全部失败返回 None（由调用方抛原异常）。

    quiet=True：**主源负缓存命中**的直接取数（没有"主源刚失败"这回事），
    换源日志降为 debug，避免每根K线刷一条 WARNING。
    """
    if not enabled():
        return None
    exclude_set = {str(x).lower() for x in exclude}
    errors: list[str] = []
    for provider in _priority(symbol):
        if provider in exclude_set:
            continue
        mod = _load_adapter(provider)
        if mod is None:
            continue
        if _in_cooldown(provider, symbol):
            continue
        try:
            rows = _call_provider(provider, symbol, interval, limit, end_time)
            rows = _normalize(rows, interval, limit, end_time)
            _record_ok(provider, symbol)
            switched = bool(_LAST_SOURCE.get(symbol, {}).get("provider") != provider)
            with _STATE_LOCK:
                prev = _LAST_SOURCE.get(symbol, {}).get("provider")
                _LAST_SOURCE[symbol] = {"provider": provider, "interval": interval,
                                        "ts": time.time()}
                if switched and prev:
                    _SWITCH_LOG.append({"symbol": symbol, "from": prev, "to": provider,
                                        "ts": time.time()})
                    _SWITCH_LOG[:] = _SWITCH_LOG[-50:]
            _msg_args = (symbol, interval, provider, len(rows),
                         "主源失败后切换" if switched else "备用源取数")
            if quiet:
                logger.debug("多源直取（主源负缓存命中）：%s %s ← %s（%d 根）",
                             symbol, interval, provider, len(rows))
            else:
                logger.warning("多源换源成功：%s %s 由 %s 提供（%d 根，%s）", *_msg_args)
            _ensure_cross_thread()
            return FetchResult(rows=rows, provider=provider, switched=switched,
                               errors=errors)
        except Exception as exc:  # noqa: BLE001
            _record_fail(provider, symbol, exc)
            errors.append(f"{provider}: {exc}")
    logger.error("多源：%s %s 全部备用源失败：%s", symbol, interval, " | ".join(errors))
    return None


def note_fetch(symbol: str, interval: str, provider: str = "primary") -> None:
    """记录成功取数的来源（供交叉校验；主源也记录）。"""
    with _STATE_LOCK:
        _LAST_SOURCE[symbol] = {"provider": provider, "interval": interval,
                                "ts": time.time()}
    _ensure_cross_thread()


# ---------------------------------------------------------------- 交叉校验
def _ensure_cross_thread() -> None:
    global _CROSS_THREAD
    if not bool(getattr(config, "MULTI_SOURCE_CROSS_CHECK", True)):
        return
    with _CROSS_LOCK:
        if _CROSS_THREAD is not None and _CROSS_THREAD.is_alive():
            return
        _CROSS_THREAD = threading.Thread(target=_cross_loop, name="ms-cross-check",
                                         daemon=True)
        _CROSS_THREAD.start()


def _cross_loop() -> None:
    every = int(getattr(config, "MULTI_SOURCE_CROSS_CHECK_SECONDS", 600))
    while True:
        time.sleep(max(60, every))
        try:
            _cross_check_once()
        except Exception as exc:  # noqa: BLE001
            logger.warning("多源交叉校验异常（忽略）: %s", exc)


def _cross_check_once() -> None:
    threshold = float(getattr(config, "MULTI_SOURCE_CROSS_DEVIATION", 0.005))
    with _STATE_LOCK:
        items = [(s, d.get("interval") or "15m") for s, d in list(_LAST_SOURCE.items())]
    for symbol, interval in items[:8]:
        try:
            rows_a: list | None = None
            rows_b: list | None = None
            chain = _priority(symbol)
            for p in chain:
                if _load_adapter(p) is None or _in_cooldown(p, symbol):
                    continue
                try:
                    r = _normalize(_call_provider(p, symbol, interval, 3, None),
                                   interval, 3, None)
                except Exception:  # noqa: BLE001
                    continue
                if rows_a is None:
                    rows_a = r
                elif r[-1][0] == rows_a[-1][0]:
                    rows_b = r
                    break
            if not rows_a or not rows_b:
                continue
            close_a = float(rows_a[-1][4])
            close_b = float(rows_b[-1][4])
            diff = abs(close_a - close_b) / max(close_a, close_b)
            if diff > threshold:
                logger.error("★ 多源数据偏差告警：%s %s 收盘价 %.6g vs %.6g（偏差 %.2f%%）",
                             symbol, interval, close_a, close_b, diff * 100)
        except Exception:  # noqa: BLE001
            continue


def status() -> dict:
    """诊断用：各源健康状态、最近换源记录。"""
    with _STATE_LOCK:
        states = {f"{p}|{s}": dict(v) for (p, s), v in _STATES.items()}
        switches = list(_SWITCH_LOG[-10:])
        last = {s: dict(v) for s, v in _LAST_SOURCE.items()}
    return {
        "enabled": enabled(),
        "providers": sorted(_ADAPTER_MODULES.keys() | {"okx"}),
        "states": states,
        "recent_switches": switches,
        "last_source": last,
    }
