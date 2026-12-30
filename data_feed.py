"""币安数据接入模块：REST 历史K线 + WebSocket 实时流。

设计要点（相对原提示词的修订）：
1. 不依赖 python-binance（已停更，且 WebSocket 域名硬编码无法在国内使用），
   改用 requests + websocket-client，域名完全可配。
2. 默认域名 data-api / data-stream.binance.vision（国内实测可直连）。
3. 全链路统一使用 naive UTC datetime。
4. WebSocket 自带看门狗：闲置超时重连 + 23 小时主动重连（规避币安 24 小时强断）。
"""
from __future__ import annotations

import contextlib
import json
import os
import ssl
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
import websocket
from czsc import Freq, RawBar
from requests.adapters import HTTPAdapter

import config
from intervals import SUPPORTED_INTERVALS, interval_seconds
from logger import get_logger

logger = get_logger("data_feed")

# ---------------------------------------------------------------- 常量
# 修订：4h 对应 Freq.F240（F120 是 2 小时）；补全 2h/6h/1w/1M
INTERVAL_TO_FREQ = {
    "1m": Freq.F1,
    "3m": Freq.F3,
    "5m": Freq.F5,
    "15m": Freq.F15,
    "30m": Freq.F30,
    "1h": Freq.F60,
    "2h": Freq.F120,
    "4h": Freq.F240,
    "6h": Freq.F360,
    "1d": Freq.D,
    "1w": Freq.W,
    "1M": Freq.M,
}

# 周期秒数改为从 intervals.py 取（单一数据源），此处保留同名再导出，
# 避免既有调用方（含外部脚本）import 失败。
# L3（2026-09-10 Review）：新代码请直接用 `intervals.interval_seconds(...)`，
# 本字典仅为向后兼容保留（它是快照，不会随 intervals.py 的改动自动更新语义）。
INTERVAL_SECONDS = {i: interval_seconds(i) for i in SUPPORTED_INTERVALS}


def _assert_freq_covers() -> None:
    """Freq 映射必须覆盖全部受支持周期——导入即校验，避免上线后才 KeyError。"""
    missing = set(SUPPORTED_INTERVALS) - set(INTERVAL_TO_FREQ)
    if missing:
        raise AssertionError(
            f"data_feed.INTERVAL_TO_FREQ 缺少周期: {sorted(missing)}"
        )


_assert_freq_covers()


class DataFeedError(Exception):
    """数据接入层异常。"""


class PermanentFeedError(DataFeedError):
    """**重试没有意义**的数据接入错误（HTTP 400：符号/参数不合法、市场不匹配等）。

    2026-09-28（全栈审查 P0-1）：调用方据此**停止对该品种的周期性重试**，而不是每个
    心跳都白等 3 次重试 + 1s/2s 退避。触发场景实测：`SOXLUSDT` 是 USDⓈ-M 永续，
    而 `MARKET_TYPE=spot` ⇒ 现货端点稳定返回 `{"code":-1121,"msg":"Invalid symbol."}`。
    """

    def __init__(self, message: str, *, status_code: int = 400, symbol: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.symbol = symbol


def _proxies() -> dict:
    """数据源代理（P1-D：实现已上提到 `config.http_proxies()`，这里仅保留别名）。

    保留了本函数的完整说明，因为它记录了「为什么无代理时要返回显式 None」：
    requests 的 trust_env 会在 proxies=None 时自动从系统环境变量（如 Clash 全局
    代理注入的 HTTPS_PROXY）捡代理，导致「免代理直连」被静默劫持成走代理
    （实测复现）。现在 notifier 与 data_feed 共用同一份实现，避免两边漂移。
    """
    return config.http_proxies()


# I10/P6（2026-09-11）：模块级持久 Session（带连接池），复用 TCP/TLS 连接。
# 原每次 requests.get 都新建连接（无池化），实测同机 curl 0.7s / 复用 Session 0.18s /
# 新建连接 1.5s——改用持久 Session 可直接省一半以上 REST 延迟（审查报告 P6）。
# 线程安全：requests.Session 的 get() 在多线程下安全（urllib3 连接池自带锁）；
# 监控进程（WS 线程 + 心跳线程）与面板（多会话线程）共用一个 Session。
# 代理仍按每次调用传入（config.HTTP_PROXY 可能运行时改），Session 不烘焙默认代理。
_SESSION: requests.Session | None = None
_SESSION_LOCK = threading.Lock()


def get_session() -> requests.Session:
    """取模块级持久 Session（懒初始化 + 双检锁，线程安全）。"""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                s = requests.Session()
                adapter = HTTPAdapter(
                    pool_connections=4,
                    pool_maxsize=16,
                    max_retries=0,  # 重试逻辑保留在 fetch_klines 层（指数退避），此处不叠加
                )
                s.mount("http://", adapter)
                s.mount("https://", adapter)
                _SESSION = s
    return _SESSION


def to_utc_datetime(ms: int) -> datetime:
    """毫秒时间戳 → naive UTC datetime（CZSC 要求不带时区信息）。"""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)


def interval_to_freq(interval: str) -> Freq:
    try:
        return INTERVAL_TO_FREQ[interval]
    except KeyError as exc:
        raise DataFeedError(f"不支持的K线周期: {interval}") from exc


# ---------------------------------------------------------------- REST
def is_ashare_symbol(symbol: str) -> bool:
    """A 股代码：`600519.SH` / `000001.SZ` / `430047.BJ`（大小写不敏感）。"""
    s = (symbol or "").strip().upper()
    if "." not in s:
        return False
    code, _, mk = s.rpartition(".")
    return mk in ("SH", "SZ", "BJ") and code.isdigit() and len(code) == 6


def market_of(symbol: str) -> str:
    """品种所属市场：`ashare` / `futures` / `spot`（供 API 与前端分流）。"""
    if is_ashare_symbol(symbol):
        return "ashare"
    return "futures" if config.is_futures() else "spot"


def fetch_klines(
    symbol: str,
    interval: str,
    limit: int = 500,
    end_time: int | None = None,
    retries: int = 3,
    timeout: int = 15,
) -> list[list]:
    """[主入口] K线拉取：主源 + 多源自动换源。

    主源路径与原来完全一致（币安 vision 现货 / 跨所标的走 OKX）；
    仅当主源失败时，按 MULTI_SOURCE_PRIORITY 尝试 Gate/Bitget/KuCoin/HTX 等
    免费公开源（MULTI_SOURCE_ENABLED=0 可关闭）。
    """
    if config.is_alltick():
        return fetch_klines_alltick(symbol, interval, limit, end_time, retries, timeout)
    # 2026-12-05（A 股只读接入）：`600519.SH` 这类代码走 A 股适配器，
    # 与币安完全隔离（不碰多源/盯盘逻辑），产出仍是币安风格行。
    if is_ashare_symbol(symbol):
        import ashare_feed  # 局部导入：A 股模块只在用到时加载
        return ashare_feed.fetch_klines(symbol, interval, limit, end_time,
                                        retries=retries, timeout=timeout)
    # 第 3 点：映射到 OKX 的标的（币安期货不可达/无此标的）改走 OKX K线
    if is_cross_exchange_symbol(symbol):
        # R79 负缓存：OKX 已知不支持的标的（实测 KORU/SOXL/ZHONGJI 每次都超时 8~15s）
        # 直接走备用源；备用源也失败时立刻清缓存并回退尝试主源（避免永久绕过）。
        if _primary_skipped(symbol):
            rows = _multi_failover(symbol, interval, limit, end_time,
                                   exclude=("okx",), cause=None, quiet=True)
            if rows is not None:
                return rows
            _clear_primary_skip(symbol)
        try:
            rows = fetch_klines_okx(symbol, interval, limit, end_time, retries, timeout)
            _clear_primary_skip(symbol)
            _note_multi_source(symbol, interval, "okx")
            return rows
        except Exception as exc:  # noqa: BLE001
            _mark_primary_failed(symbol)
            rows = _multi_failover(symbol, interval, limit, end_time,
                                   exclude=("okx",), cause=exc)
            if rows is not None:
                return rows
            raise
    if _primary_skipped(symbol):
        rows = _multi_failover(symbol, interval, limit, end_time,
                               exclude=("binance",), cause=None, quiet=True)
        if rows is not None:
            return rows
        _clear_primary_skip(symbol)
    try:
        rows = _fetch_klines_binance(symbol, interval, limit, end_time,
                                     retries, timeout)
        _clear_primary_skip(symbol)
        _note_multi_source(symbol, interval, "binance")
        return rows
    except Exception as exc:  # noqa: BLE001
        _mark_primary_failed(symbol)
        rows = _multi_failover(symbol, interval, limit, end_time,
                               exclude=("binance",), cause=exc)
        if rows is not None:
            return rows
        raise


def _multi_failover(symbol: str, interval: str, limit: int,
                    end_time: int | None, exclude: tuple[str, ...],
                    cause: Exception | None = None,
                    quiet: bool = False) -> list[list] | None:
    """主源失败时调用多源路由；未启用/无备用源成功返回 None（调用方抛原异常）。

    quiet=True：**负缓存命中**时的换源（没有主源异常可报），
    只记 debug，避免每根 K 线都刷一条 "★ 多源换源" 警告。
    """
    try:
        from multi_source import failover_fetch
    except Exception:  # noqa: BLE001
        return None
    try:
        result = failover_fetch(symbol, interval, limit, end_time, exclude=exclude,
                                quiet=quiet)
    except Exception as exc:  # noqa: BLE001
        logger.warning("多源路由异常（忽略）: %s", exc)
        return None
    if result is None:
        logger.warning("主源失败且无可用备用源：%s %s（%s）", symbol, interval, cause)
        return None
    if quiet:
        logger.debug("多源直取（主源负缓存命中）：%s %s ← %s（%d 根）",
                     symbol, interval, result.provider, len(result.rows))
    else:
        logger.warning("★ 多源换源：%s %s 改由 %s 提供（%d 根，主源异常: %s）",
                       symbol, interval, result.provider, len(result.rows), cause)
    return result.rows


def _note_multi_source(symbol: str, interval: str, provider: str) -> None:
    """记录取数来源（供多源交叉校验），失败不影响主链路。"""
    try:
        from multi_source import note_fetch
        note_fetch(symbol, interval, provider)
    except Exception:  # noqa: BLE001
        pass


def _load_primary_skip_once() -> None:
    """R84：把主源负缓存**持久化**到 runtime/primary_skip.json。

    为什么需要：负缓存原本只在进程内存里，进程一重启就清零 ⇒ 每次启动
    （尤其夜间挂起恢复后）都要重新为 KORU/SOXL/ZHONGJI 付一次 8~15s 超时，
    7 个 worker 并发时直接把 40s 启动预算耗光（实测 11 次「0 个组合就绪」）。
    """
    global _PRIMARY_SKIP_LOADED
    if _PRIMARY_SKIP_LOADED:
        return
    _PRIMARY_SKIP_LOADED = True
    if not bool(getattr(config, "MULTI_SOURCE_PRIMARY_SKIP_PERSIST", True)):
        return
    try:
        with open(_PRIMARY_SKIP_PATH, encoding="utf-8") as f:
            data = json.load(f)
        now = time.time()
        with _PRIMARY_SKIP_LOCK:
            for sym, until in (data or {}).items():
                try:
                    until_f = float(until)
                except (TypeError, ValueError):
                    continue
                if until_f > now:
                    _PRIMARY_SKIP[str(sym).upper()] = until_f
    except (OSError, ValueError):
        return


def _save_primary_skip() -> None:
    if not bool(getattr(config, "MULTI_SOURCE_PRIMARY_SKIP_PERSIST", True)):
        return
    try:
        os.makedirs(os.path.dirname(_PRIMARY_SKIP_PATH), exist_ok=True)
        # 2026-11-23 R84b：monitor 与 chartapi 可能**同时**写这份缓存；
        # 旧实现共用同一个 `.tmp` 文件名 ⇒ 交错写入会产出半截 JSON（实测出现过）。
        # 现在持锁 + 进程/线程唯一临时名 + 原子替换。
        with _PRIMARY_SKIP_LOCK:
            now = time.time()
            payload = {k: v for k, v in _PRIMARY_SKIP.items() if v > now}
            tmp = "%s.%d.%d.tmp" % (_PRIMARY_SKIP_PATH, os.getpid(),
                                    threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, _PRIMARY_SKIP_PATH)
    except OSError:
        pass


def _primary_skip_ttl() -> int:
    return int(getattr(config, "MULTI_SOURCE_PRIMARY_SKIP_SECONDS", 900) or 0)


def _primary_skipped(symbol: str) -> bool:
    """主源是否处于负缓存期（失败后短期内直接走备用源）。"""
    if _primary_skip_ttl() <= 0:
        return False
    _load_primary_skip_once()
    with _PRIMARY_SKIP_LOCK:
        until = _PRIMARY_SKIP.get(symbol.upper(), 0.0)
        if until and until > time.time():
            return True
        if until:
            _PRIMARY_SKIP.pop(symbol.upper(), None)
    return False


def _mark_primary_failed(symbol: str) -> None:
    ttl = _primary_skip_ttl()
    if ttl <= 0:
        return
    with _PRIMARY_SKIP_LOCK:
        _PRIMARY_SKIP[symbol.upper()] = time.time() + ttl
    _save_primary_skip()


def _clear_primary_skip(symbol: str) -> None:
    with _PRIMARY_SKIP_LOCK:
        had = _PRIMARY_SKIP.pop(symbol.upper(), None) is not None
    if had:
        _save_primary_skip()


def _fetch_klines_binance(
    symbol: str,
    interval: str,
    limit: int = 500,
    end_time: int | None = None,
    retries: int = 3,
    timeout: int = 15,
) -> list[list]:
    """[内部] 币安 REST K线：单次最多 1000 根，超过自动向前分页；含重试/地区处理。"""
    url = f"{config.rest_base()}{config.klines_path()}"
    headers = {}
    if config.BINANCE_API_KEY:
        headers["X-MBX-APIKEY"] = config.BINANCE_API_KEY

    result: list[list] = []
    chunks: list[list] = []          # P2-24：分页批次，循环外一次展开（避免 O(n²) 拷贝）
    remaining = limit
    cursor = end_time

    while remaining > 0:
        batch = min(remaining, 1000)
        params = {"symbol": symbol, "interval": interval, "limit": batch}
        if cursor:
            params["endTime"] = cursor

        last_err = None
        data: list | None = None          # L5：显式初始化，不再依赖 break 后的隐式绑定
        geo_blocked = False
        permanent = False                 # 2026-09-28（审查 P0-1）：重试无用的错误
        for attempt in range(retries):
            try:
                resp = get_session().get(
                    url, params=params, headers=headers,
                    timeout=timeout, proxies=_proxies(),
                )
                if resp.status_code in (400, 403, 451):
                    # 三类都**不重试**，但语义不同（2026-09-28 审查 P0-1）：
                    #  · 403/451 = 出口 IP 被地区拒绝 → 换代理/镜像即可恢复，**与符号无关**，
                    #    因此绝不能把该符号标成"永久不可用"；
                    #  · 400 = 请求本身不合法，最常见是**符号不属于该市场**。实测：
                    #    SOXLUSDT 是 USDⓈ-M 永续，用现货端点请求会稳定返回
                    #    {"code":-1121,"msg":"Invalid symbol."} ⇒ 该符号在当前
                    #    MARKET_TYPE 下永久不可用，调用方应停止周期性重试。
                    # 旧实现只对 403/451 短路 ⇒ 400 走满 3 次重试 + 1s/2s 退避
                    # （每心跳阻塞 ≥3s、日志刷屏），且"永久失败"与"瞬时抖动"无法区分。
                    geo_blocked = resp.status_code in (403, 451)
                    permanent = resp.status_code == 400
                    if geo_blocked:
                        last_err = DataFeedError(
                            f"HTTP {resp.status_code} 地区限制：币安拒绝当前出口 IP 访问 "
                            f"{url.split('/')[2]}，请更换代理地区或改用可达镜像")
                    else:
                        detail = ""
                        with contextlib.suppress(Exception):   # 某些响应对象没有 .text
                            detail = f" body={resp.text[:200]}"
                        last_err = DataFeedError(
                            f"HTTP {resp.status_code}（不可重试）：symbol={symbol} "
                            f"interval={interval} 端点={url.split('/')[2]}{detail}")
                    break
                resp.raise_for_status()
                payload = resp.json()
                if not isinstance(payload, list):
                    raise DataFeedError(f"K线返回格式异常: {str(payload)[:200]}")
                data = payload
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt >= retries - 1:
                    break               # 最后一次失败不再空等一轮退避
                wait = 2 ** attempt
                logger.warning(
                    "拉取K线失败(%s/%s): %s，%ss 后重试",
                    attempt + 1, retries, exc, wait,
                )
                time.sleep(wait)

        # L5（2026-09-10 Review）：原实现用 for/else 抛错，`data` 的绑定完全依赖
        # break 是否执行，retries=0 时语义隐晦、静态检查也无法判定 data 是否已定义。
        # 改为显式判空：任何一次都没成功（含 retries=0）统一走这里。
        if data is None:
            if geo_blocked:
                hint = "（地区限制，未重试）"
            elif permanent:
                hint = "（请求不合法，未重试）"
            else:
                hint = f"，已重试 {retries} 次"
            msg = (f"拉取K线失败{hint}: {last_err}；"
                   f"请检查网络或 BINANCE_REST_URL={config.rest_base()}")
            if permanent:
                # 用独立的异常类型，让调用方（main._fetch_symbol_price）能把这个品种
                # 记进"别再重试"清单，而不是每个心跳都白等一轮退避。
                code = 0
                if last_err is not None:
                    head = str(last_err).split("（", 1)[0]      # "HTTP 400"
                    code = int(head.split()[-1]) if head.split()[-1].isdigit() else 0
                raise PermanentFeedError(msg, status_code=code, symbol=symbol)
            raise DataFeedError(msg)

        if not data:
            break
        # 2026-09-18（P2-24）：原为 `result = data + result` —— 每次分页都新建
        # 一个更长的 list 并全量拷贝，累计 O(n²)（拉 5000 根 ÷ 每页 1000 = 5 次，
        # 但窗口取 20000 根时就是 20 次全量拷贝）。改为按页收集、循环外一次展开。
        chunks.append(data)
        remaining -= len(data)
        if len(data) < batch:
            break
        cursor = data[0][0] - 1  # 继续向前翻页

    # 页是从新到旧拉回来的，反转后按批展开即得到「从旧到新」的完整序列
    result = [row for chunk in reversed(chunks) for row in chunk]
    logger.info("拉取历史K线成功: %s %s，共 %d 根", symbol, interval, len(result))
    return result


# ---------------------------------------------------------------- 跨交易所：OKX 期货K线（第 3 点）
OKX_BAR = {
    "1m": "1m", "3m": "3m", "5m": "5m", "15m": "15m", "30m": "30m",
    "1h": "1H", "2h": "2H", "4h": "4H", "6h": "6H",
    "1d": "1D", "1w": "1W", "1M": "1M",
}


def is_cross_exchange_symbol(symbol: str) -> bool:
    """该标的K线是否走跨交易所（OKX）数据源。

    优先级：
      1) `CROSS_EXCHANGE_SYMBOLS` 显式映射（永远走 OKX）；
      2) `OKX_FUTURES_MARKET=1`：全市场 OKX 模式，OKX 有的标的都走 OKX；
      3) `OKX_FULL_MARKET=1`（默认）：现货模式下，币安现货没有、但 OKX 有的标的
         动态路由到 OKX（如任意 OKX 专属永续），币安现货有的（BTC/ETH/BABA）仍走币安。
    """
    sym = (symbol or "").upper()
    if not bool(getattr(config, "CROSS_EXCHANGE_ENABLED", True)):
        return False
    if sym in getattr(config, "CROSS_EXCHANGE_SYMBOLS", {}):
        return True
    if okx_market_mode():
        return resolve_okx_inst(sym) is not None
    if not bool(getattr(config, "OKX_FULL_MARKET", True)):
        return False
    # 先查币安现货集合（有则不动），只有币安没有的才动态走 OKX
    spot = binance_spot_symbols()
    if spot is not None and sym in spot:
        return False
    if spot is None:
        return False        # 无法确认币安现货域时保守处理，维持原行为
    return resolve_okx_inst(sym) is not None


def _okx_rows_to_klines(rows: list[list], interval: str) -> list[list]:
    """OKX candle → 币安风格 12 列：[ts,o,h,l,c,vol,closeTime,quoteVol,trades,...]。

    OKX 行：[ts, open, high, low, close, vol(合约张数), volCcy(基础币量),
             volCcyQuote(计价币额), confirm]；这里取 volCcy/volCcyQuote 对齐
            缠论引擎使用的 volume/amount 口径（避免把"张数"当币量）。
    """
    per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
    out: list[list] = []
    for r in rows:
        try:
            ts = int(r[0])
            out.append([
                ts, str(r[1]), str(r[2]), str(r[3]), str(r[4]),
                str(r[6]) if len(r) > 6 else str(r[5]),
                ts + per_ms - 1,
                str(r[7]) if len(r) > 7 else "0",
                0, "0", "0", "0",
            ])
        except (IndexError, TypeError, ValueError):
            continue
    return out


def fetch_klines_okx(symbol: str, interval: str, limit: int = 500,
                     end_time: int | None = None,
                     retries: int = 2, timeout: int = 10) -> list[list]:
    """从 OKX 拉 USDT 永续K线，返回币安风格 12 列（旧→新）。

    limit>300 时用 history-candles 向前分页补齐（每页最多 100 根）。
    """
    inst = resolve_okx_inst(symbol)
    if not inst:
        raise DataFeedError(f"未配置/未找到 OKX 标的映射: {symbol}")
    bar = OKX_BAR.get(interval)
    if not bar:
        raise DataFeedError(f"OKX 不支持的K线周期: {interval}")
    base = getattr(config, "OKX_REST_URL", "https://www.okx.com").rstrip("/")
    collected: list[list] = []
    remaining = max(1, int(limit))
    after = int(end_time) if end_time else None
    while remaining > 0:
        batch = min(remaining, 100 if after is not None else 300)
        path = "/api/v5/market/history-candles" if after is not None else "/api/v5/market/candles"
        params: dict = {"instId": inst, "bar": bar, "limit": batch}
        if after is not None:
            params["after"] = after
        data = None
        last_err = None
        for attempt in range(max(1, retries)):
            try:
                resp = get_session().get(base + path, params=params,
                                         timeout=timeout, proxies=_proxies())
                resp.raise_for_status()
                payload = resp.json()
                if str(payload.get("code")) != "0":
                    raise DataFeedError(f"OKX 返回错误: {str(payload)[:200]}")
                data = payload.get("data") or []
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                if attempt < retries - 1:
                    time.sleep(2 ** attempt)
        if data is None:
            raise DataFeedError(
                f"OKX 拉取K线失败: symbol={symbol} inst={inst} interval={interval}: {last_err}")
        if not data:
            break
        rows = _okx_rows_to_klines(data, interval)
        rows.sort(key=lambda k: k[0])
        collected = rows + collected
        remaining -= len(rows)
        oldest = min(int(r[0]) for r in rows)
        after = oldest - 1
        if len(data) < batch:
            break
    collected.sort(key=lambda k: k[0])
    dedup: list[list] = []
    seen: set[int] = set()
    for k in collected:
        if k[0] in seen:
            continue
        seen.add(k[0])
        dedup.append(k)
    logger.info("拉取 OKX K线成功: %s(%s) %s，共 %d 根", symbol, inst, interval, len(dedup))
    return dedup[-max(1, int(limit)):]


# ---------------------------------------------------------------- OKX 全市场标的（期货全市场通道）
# 2026-11-20 R79：主源负缓存 —— symbol → 到期时间戳（秒）。
# 主源失败后本值秒内直接走备用源，避免每次都先等 binance/okx 超时。
_PRIMARY_SKIP: dict[str, float] = {}
_PRIMARY_SKIP_LOCK = threading.Lock()
_PRIMARY_SKIP_PATH = os.path.join("runtime", "primary_skip.json")
_PRIMARY_SKIP_LOADED = False

_OKX_SWAP_CACHE: dict = {"ts": 0.0, "infos": [], "map": {}}
_OKX_SWAP_LOCK = threading.Lock()
_BINANCE_SPOT_CACHE: dict = {"ts": 0.0, "set": None}
_BINANCE_SPOT_LOCK = threading.Lock()


def okx_market_mode() -> bool:
    """是否启用「OKX 期货全市场」模式（标的/K线/成交额全走 OKX）。"""
    return bool(getattr(config, "OKX_FUTURES_MARKET", False))


def _okx_swap_snapshot_path() -> str:
    base = os.path.dirname(os.path.abspath(config.SYMBOL_SNAPSHOT))
    return os.path.join(base, "okx_swaps_snapshot.json")


def _save_okx_swap_snapshot(infos: list[SymbolInfo]) -> None:
    try:
        path = _okx_swap_snapshot_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "universe": getattr(config, "OKX_UNIVERSE_KEY", "okx_usdt_perp"),
            "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "symbols": [asdict(i) for i in infos],
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
        logger.debug("OKX 标的快照已写入 %s（%d 条）", path, len(infos))
    except OSError as exc:
        logger.warning("写入 OKX 标的快照失败（不影响本次结果）: %s", exc)


def _load_okx_swap_snapshot() -> list[SymbolInfo]:
    try:
        with open(_okx_swap_snapshot_path(), encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError):
        return []
    allowed = set(SymbolInfo.__dataclass_fields__)
    out: list[SymbolInfo] = []
    for d in payload.get("symbols") or []:
        if not isinstance(d, dict) or not d.get("symbol"):
            continue
        try:
            out.append(SymbolInfo(**{k: d[k] for k in d if k in allowed}))
        except TypeError:
            continue
    return sorted(out, key=lambda x: x.symbol)


def _dp(text: str) -> int:
    """价格/数量步长字符串 → 小数位数（tickSz=0.0100 → 2）。"""
    t = str(text or "").strip()
    if "." not in t:
        return 0
    return len(t.split(".", 1)[1].rstrip("0"))


def okx_swap_infos(force: bool = False) -> list[SymbolInfo]:
    """OKX 全部 live USDT 永续标的（结构化，缓存 + 快照兜底）。"""
    now = time.time()
    ttl = int(getattr(config, "OKX_INSTRUMENTS_TTL", 1800))
    # R79（日志审计）：失败退避 —— OKX 不可达时原先**每次**调用都要等 15s 超时
    # （实测 293 次失败日志），把每根K线的取数都拖慢。失败后 fail_ttl 内直接用快照。
    fail_ttl = int(getattr(config, "OKX_INSTRUMENTS_FAIL_TTL", 120) or 0)
    with _OKX_SWAP_LOCK:
        if (not force and _OKX_SWAP_CACHE["infos"]
                and now - _OKX_SWAP_CACHE["ts"] < ttl):
            return list(_OKX_SWAP_CACHE["infos"])
        _fail_ts = float(_OKX_SWAP_CACHE.get("fail_ts") or 0.0)
        if not force and fail_ttl > 0 and _fail_ts and now - _fail_ts < fail_ttl:
            logger.debug("OKX 标的列表处于失败退避期（%.0fs 前失败），直接用快照",
                         now - _fail_ts)
            return _load_okx_swap_snapshot()
    infos: list[SymbolInfo] = []
    inst_map: dict[str, str] = {}
    try:
        base = getattr(config, "OKX_REST_URL", "https://www.okx.com").rstrip("/")
        resp = get_session().get(base + "/api/v5/public/instruments",
                                 params={"instType": "SWAP"}, timeout=15,
                                 proxies=_proxies())
        resp.raise_for_status()
        payload = resp.json()
        if str(payload.get("code")) != "0":
            raise DataFeedError(f"OKX instruments 错误: {str(payload)[:200]}")
        for r in payload.get("data") or []:
            inst = str(r.get("instId") or "")
            parts = inst.split("-")
            if len(parts) != 3 or parts[1] != "USDT" or parts[2] != "SWAP":
                continue
            if r.get("state") != "live":
                continue
            sym = parts[0] + parts[1]          # BTC-USDT-SWAP → BTCUSDT
            infos.append(SymbolInfo(
                symbol=sym, base=parts[0], quote="USDT",
                contract_type="PERPETUAL", status="TRADING",
                price_precision=_dp(r.get("tickSz")),
                qty_precision=_dp(r.get("lotSz")),
                min_notional=0.0,
            ))
            inst_map[sym] = inst
        infos.sort(key=lambda i: i.symbol)
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取 OKX 标的列表失败（回退快照）: %s", exc)
        with _OKX_SWAP_LOCK:
            _OKX_SWAP_CACHE["fail_ts"] = time.time()
        infos = []
        inst_map = {}
    if not infos:
        infos = _load_okx_swap_snapshot()
        inst_map = {i.symbol: f"{i.symbol[:-4]}-USDT-SWAP"
                    for i in infos if i.symbol.endswith("USDT")}
        if infos:
            logger.info("OKX 标的列表使用快照：%d 个", len(infos))
        return infos
    logger.info("拉取 OKX 标的列表成功：%d 个 live USDT 永续", len(infos))
    _save_okx_swap_snapshot(infos)
    with _OKX_SWAP_LOCK:
        _OKX_SWAP_CACHE["ts"] = time.time()
        _OKX_SWAP_CACHE["infos"] = list(infos)
        _OKX_SWAP_CACHE["map"] = dict(inst_map)
        _OKX_SWAP_CACHE["fail_ts"] = 0.0
    return infos


def okx_symbol_map(force: bool = False) -> dict[str, str]:
    """币安风格代码 → OKX instId 全量映射（如 BTCUSDT → BTC-USDT-SWAP）。"""
    infos = okx_swap_infos(force)
    if not infos:
        return {}
    with _OKX_SWAP_LOCK:
        cached = dict(_OKX_SWAP_CACHE["map"])
    if cached:
        return cached
    return {i.symbol: f"{i.symbol[:-4]}-USDT-SWAP"
            for i in infos if i.symbol.endswith("USDT")}


def resolve_okx_inst(symbol: str) -> str | None:
    """解析任意标的对应的 OKX USDT 永续 instId（显式映射优先，其次全量列表）。"""
    sym = (symbol or "").upper()
    explicit = getattr(config, "CROSS_EXCHANGE_SYMBOLS", {}).get(sym)
    if explicit:
        return explicit
    if not bool(getattr(config, "OKX_FULL_MARKET", True)) and not okx_market_mode():
        return None
    return okx_symbol_map().get(sym)


def binance_spot_symbols(force: bool = False) -> set[str] | None:
    """币安现货在交易标的集合（带快照 + 6h 缓存）；无法确认时返回 None。

    R84（2026-11-23 日志审计）：失败后按 `BINANCE_SPOT_FAIL_TTL` 退避。
    实测 2 天内 58 次失败、每次最多 20s 超时；启动时 7 个 worker 并发调它，
    争同一把锁 ⇒ 逐个排队等超时，把 40s 启动预算耗尽，出现「0 个组合就绪」。
    """
    now = time.time()
    fail_ttl = int(getattr(config, "BINANCE_SPOT_FAIL_TTL", 120) or 0)
    with _BINANCE_SPOT_LOCK:
        cached = _BINANCE_SPOT_CACHE["set"]
        if (not force and cached is not None
                and now - _BINANCE_SPOT_CACHE["ts"] < 6 * 3600):
            return set(cached)
        _fail_ts = float(_BINANCE_SPOT_CACHE.get("fail_ts") or 0.0)
        if not force and fail_ttl > 0 and _fail_ts and now - _fail_ts < fail_ttl:
            logger.debug("币安现货标的集合处于失败退避期（%.0fs 前失败），保持保守",
                         now - _fail_ts)
            return cached
    snap_path = os.path.join(
        os.path.dirname(os.path.abspath(config.SYMBOL_SNAPSHOT)),
        "binance_spot_snapshot.json")
    try:
        base = config.BINANCE_REST_URL.rstrip("/")
        # R84b：启动期 7 个 worker 并发会争这把锁，20s 超时会把 40s 预算吃光；
        # 正常响应 <2s，10s 足够，失败还有 BINANCE_SPOT_FAIL_TTL 退避兜底。
        resp = get_session().get(base + "/api/v3/exchangeInfo", timeout=10,
                                 proxies=_proxies())
        if resp.status_code in (403, 451):
            logger.warning("币安现货 exchangeInfo 返回 HTTP %s，动态路由保持保守", resp.status_code)
            return cached
        resp.raise_for_status()
        syms = {str(s.get("symbol")).upper()
                for s in resp.json().get("symbols") or []
                if s.get("status") == "TRADING"}
        if syms:
            with _BINANCE_SPOT_LOCK:
                _BINANCE_SPOT_CACHE["set"] = set(syms)
                _BINANCE_SPOT_CACHE["ts"] = now
                _BINANCE_SPOT_CACHE["fail_ts"] = 0.0
            try:
                os.makedirs(os.path.dirname(snap_path), exist_ok=True)
                with open(snap_path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump({"fetched_at": datetime.now(timezone.utc).isoformat(),
                               "symbols": sorted(syms)}, f)
                os.replace(snap_path + ".tmp", snap_path)
            except OSError:
                pass
            logger.info("币安现货标的集合已更新：%d 个", len(syms))
            return syms
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取币安现货标的集合失败（动态路由保持保守）: %s", exc)
        with _BINANCE_SPOT_LOCK:
            _BINANCE_SPOT_CACHE["fail_ts"] = time.time()
    # 网络失败 → 尝试本地快照
    try:
        with open(snap_path, encoding="utf-8") as f:
            syms = {str(x).upper() for x in (json.load(f).get("symbols") or [])}
        if syms:
            with _BINANCE_SPOT_LOCK:
                _BINANCE_SPOT_CACHE["set"] = set(syms)
                _BINANCE_SPOT_CACHE["ts"] = now
            return syms
    except (OSError, ValueError):
        pass
    return cached


def _fetch_okx_24h_turnover(timeout: int = 15) -> dict[str, float]:
    """OKX 全市场 24h 成交额（按 最新价×基础币成交量 折算成计价币额，仅用于排序）。"""
    try:
        base = getattr(config, "OKX_REST_URL", "https://www.okx.com").rstrip("/")
        resp = get_session().get(base + "/api/v5/market/tickers",
                                 params={"instType": "SWAP"}, timeout=timeout,
                                 proxies=_proxies())
        resp.raise_for_status()
        payload = resp.json()
        if str(payload.get("code")) != "0":
            return {}
        out: dict[str, float] = {}
        for t in payload.get("data") or []:
            inst = str(t.get("instId") or "")
            parts = inst.split("-")
            if len(parts) != 3 or parts[1] != "USDT" or parts[2] != "SWAP":
                continue
            try:
                last = float(t.get("last") or 0)
                vol = float(t.get("volCcy24h") or 0)
            except (TypeError, ValueError):
                continue
            out[parts[0] + parts[1]] = max(0.0, last * vol)
        if out:
            logger.info("拉取 OKX 24h 成交额成功：%d 条", len(out))
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取 OKX 24h 成交额失败（沿用旧表）: %s", exc)
        return {}


@dataclass(frozen=True)
class SymbolInfo:
    """exchangeInfo 单条标的的结构化信息（检索、精度校验、快照兜底共用）。"""
    symbol: str
    base: str = ""
    quote: str = ""
    contract_type: str = ""
    status: str = ""
    price_precision: int = 0
    qty_precision: int = 0
    min_notional: float = 0.0


def _to_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _to_float(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _min_notional(s: dict) -> float:
    for f in (s.get("filters") or []):
        if isinstance(f, dict) and f.get("filterType") == "MIN_NOTIONAL":
            return _to_float(f.get("minNotional"))
    return 0.0


def select_symbols(raw_symbols: list[dict], *, perp: bool,
                   quotes: tuple[str, ...]) -> list[SymbolInfo]:
    """按检索域口径筛标的（纯函数，便于离线单测）。

    永续域：取 `contractType == PERPETUAL`（加密永续）**或 TRADIFI_PERPETUAL**
    （2026-11-08：币安 TradFi 永续，如 SOXLUSDT / KORUUSDT，现货列表里没有）；
    排除 CURRENT_QUARTER / NEXT_QUARTER 交割合约。
    通用：`status == TRADING`；fapi 另有 `contractStatus`（存在时也必须 TRADING）；
          最后按计价币集合过滤（空集合＝不过滤）。
    """
    out: list[SymbolInfo] = []
    for s in raw_symbols:
        if not isinstance(s, dict) or s.get("status") != "TRADING":
            continue
        cs = s.get("contractStatus")
        if cs is not None and cs != "TRADING":
            continue
        ctype = str(s.get("contractType") or "")
        if perp:
            # 2026-11-08：TradFi 永续（SOXL/KORU 等美股合约）contractType=TRADIFI_PERPETUAL，
            # 之前按 ==PERPETUAL 过滤会整批漏掉，导致手机端搜索不到、也加不进监控。
            if ctype not in ("PERPETUAL", "TRADIFI_PERPETUAL"):
                continue          # 排除 CURRENT_QUARTER / NEXT_QUARTER 交割合约
        elif ctype:
            continue              # 现货域出现合约条目＝端点配错，一律丢弃
        quote = str(s.get("quoteAsset") or "")
        if quotes and quote not in quotes:
            continue
        symbol = str(s.get("symbol") or "")
        if not symbol:
            continue
        out.append(SymbolInfo(
            symbol=symbol,
            base=str(s.get("baseAsset") or ""),
            quote=quote,
            contract_type=ctype,
            status=str(s.get("status") or ""),
            price_precision=_to_int(s.get("pricePrecision")),
            qty_precision=_to_int(s.get("quantityPrecision")),
            min_notional=_min_notional(s),
        ))
    return sorted(out, key=lambda x: x.symbol)


def save_symbols_snapshot(infos: list[SymbolInfo], universe: str) -> None:
    """成功拉取后落一份快照（原子替换），供断网/无代理时离线兜底。"""
    path = config.SYMBOL_SNAPSHOT
    payload = {
        "universe": universe,
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "symbols": [asdict(i) for i in infos],
    }
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
        logger.debug("标的快照已写入 %s（%d 条，universe=%s）", path, len(infos), universe)
    except OSError as exc:
        logger.warning("写入标的快照失败（不影响本次结果）: %s", exc)


def load_symbols_snapshot(universe: str | None = None) -> list[SymbolInfo]:
    """读回上次成功拉取的标的快照；universe 不一致时不采用（避免现货/永续串列表）。"""
    u = config.SYMBOL_UNIVERSE if universe is None else universe
    try:
        with open(config.SYMBOL_SNAPSHOT, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError):
        return []
    snap_u = payload.get("universe")
    if snap_u not in (None, u):
        logger.info("标的快照检索域不一致（快照=%s，当前=%s），不采用", snap_u, u)
        return []
    allowed = set(SymbolInfo.__dataclass_fields__)
    out: list[SymbolInfo] = []
    for d in payload.get("symbols") or []:
        if not isinstance(d, dict) or not d.get("symbol"):
            continue
        try:
            out.append(SymbolInfo(**{k: d[k] for k in d if k in allowed}))
        except TypeError:      # 字段类型不符（旧快照格式）→ 跳过该条
            continue
    return sorted(out, key=lambda x: x.symbol)


def fetch_symbol_infos(universe: str | None = None, retries: int = 3,
                       timeout: int = 15) -> list[SymbolInfo]:
    """按检索域拉取标的列表（结构化）。成功则写快照；全部失败时回退上次快照。

    universe 决定端点与过滤口径：永续域走 /fapi/v1/exchangeInfo 且只留 PERPETUAL，
    现货域走 /api/v3/exchangeInfo；`auto` 时行为与旧的 MARKET_TYPE 判定一致。
    """
    u = config.SYMBOL_UNIVERSE if universe is None else universe
    perp, quotes = config.universe_flags(u)

    if config.is_alltick():
        # AllTick 无 exchangeInfo 式列表接口，沿用内置清单（精确全量见 alltick 目录页）
        return [SymbolInfo(symbol=s, quote="") for s in fetch_symbols_alltick()]

    # OKX 期货全市场模式：标的列表直接来自 OKX（~528 个 live USDT 永续）
    if okx_market_mode():
        infos = okx_swap_infos()
        if infos:
            logger.info("标的列表使用 OKX 期货全市场：共 %d 个", len(infos))
            return infos
        logger.warning("OKX 标的列表为空，回退币安标的列表路径")

    path = "/fapi/v1/exchangeInfo" if perp else "/api/v3/exchangeInfo"
    base = config.BINANCE_FUTURES_REST_URL if perp else config.BINANCE_REST_URL
    url = f"{base}{path}"
    headers = {}
    if config.BINANCE_API_KEY:
        headers["X-MBX-APIKEY"] = config.BINANCE_API_KEY

    last_err: Exception | None = None
    attempts = 0
    for attempt in range(retries):
        attempts = attempt + 1
        try:
            resp = get_session().get(url, headers=headers, timeout=timeout,
                                     proxies=_proxies())
            if resp.status_code in (403, 451):
                # 币安按出口 IP 地区拒服务（451 常见于合约端点），重试无意义
                logger.error(
                    "标的列表端点返回 HTTP %s（%s）：多为币安对该出口 IP 的**地区限制**"
                    "（合约 fapi 尤其敏感）。请在 .env 换用可行代理地区，"
                    "或把 BINANCE_FUTURES_REST_URL 指向可达镜像后重试。",
                    resp.status_code, url)
                last_err = DataFeedError(f"HTTP {resp.status_code}: 地区限制")
                break
            resp.raise_for_status()
            data = resp.json()
            infos = select_symbols(data.get("symbols") or [], perp=perp, quotes=quotes)
            if infos:
                logger.info("拉取标的列表成功：universe=%s，共 %d 个（%s）",
                            u, len(infos), "永续" if perp else "现货")
                save_symbols_snapshot(infos, u)
                return infos
            last_err = DataFeedError("exchangeInfo 过滤后为空")
            logger.warning("标的列表过滤后为空(%s/%s)：universe=%s",
                           attempt + 1, retries, u)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            logger.warning("拉取标的列表失败(%s/%s): %s", attempt + 1, retries, exc)
        if attempt < retries - 1:
            time.sleep(2 ** attempt)

    fallback = load_symbols_snapshot(u)
    logger.error("拉取标的列表失败，共尝试 %s 次: %s；%s", attempts, last_err,
                 f"回退上次快照 {len(fallback)} 条" if fallback else "且无可用快照")
    return fallback


def fetch_symbols(
    quote_assets: tuple | None = None,
    retries: int = 3,
    timeout: int = 15,
) -> list[str]:
    """[兼容封装] 返回标的代码升序列表；新代码请用 fetch_symbol_infos()。

    quote_assets 显式传入时按该计价币集合再收窄（等价旧的白名单行为）。
    """
    infos = fetch_symbol_infos(retries=retries, timeout=timeout)
    if quote_assets:
        qs = tuple(str(x).upper() for x in quote_assets)
        infos = [i for i in infos if i.quote in qs]
    return [i.symbol for i in infos]


# ================================================== 24h 成交额（仅供排序，不参与计算）
# 用途只有两个：搜索结果**同分级并列**时按成交额降序破平手、搜索框留空时把最活跃的
# 标的当兜底。**绝不参与**缠论/片区背离判定与推送口径。
# 全市场 ticker 一次请求权重高、耗时数秒（实测全现货 ~3000 行 / ~7s），且与监控进程
# 共享同一出口 IP 的权重池，故四条硬规则：
#   只请求一次不重试 ｜ 命中缓存不发请求 ｜ 刷新失败沿用上一张表 ｜ **绝不在渲染线程里等**
_TURNOVER_LOCK = threading.Lock()
# {"key": 检索域+市场, "data": {代码: 成交额}, "ts": 成功时刻(monotonic)}
_TURNOVER_CACHE: dict = {"key": "", "data": {}, "ts": 0.0}
_TURNOVER_THREAD: threading.Thread | None = None

# 币安实际在用的计价币后缀。按长度降序，保证 "TUSD"/"USDC" 不被 "USD" 抢走。
_QUOTE_SUFFIXES = tuple(sorted(
    ("USDT", "USDC", "TUSD", "FDUSD", "USDE", "BTC", "ETH", "BNB", "SOL",
     "EUR", "TRY", "RUB", "UAH", "IDR", "BIDR", "ARS", "COP", "NGN", "PEN",
     "PLN", "BRL", "ZAR", "IDRT", "AUD"),
    key=len, reverse=True))


def _quote_of(symbol: str) -> str:
    """从代码尾部猜计价币（只用于成交额折算；猜不出返回空串＝该条不参与活跃度）。"""
    for q in _QUOTE_SUFFIXES:
        if symbol.endswith(q) and symbol != q:
            return q
    return ""


def _usdt_price(rows: dict[str, dict], quote: str) -> float | None:
    """计价币 → USDT 的折算价（同一份 ticker 里自查：`QUSDT` 或反向 `USDTQ`）。"""
    if quote == "USDT":
        return 1.0
    direct = rows.get(f"{quote}USDT")
    if direct:
        try:
            p = float(direct.get("lastPrice"))
            if p > 0:
                return p
        except (TypeError, ValueError):
            pass
    inverse = rows.get(f"USDT{quote}")
    if inverse:
        try:
            p = float(inverse.get("lastPrice"))
            if p > 0:
                return 1.0 / p
        except (TypeError, ValueError):
            pass
    return None


def parse_24h_turnover(payload) -> dict[str, float]:
    """ticker/24hr 响应 → {代码: 24h成交额（USDT 口径）}；脏行/非正数跳过。

    为什么必须折算：`quoteVolume` 是**以计价币计价**的量，跨计价币根本不可比——
    实测全现货 3000+ 行里 `USDTIDRT` 的 quoteVolume 有 41.9e9（印尼盾计），
    直接排序会把一堆法币对顶到「最活跃」上，比按代码长度排更误导。
    故用同一份响应里的 lastPrice 把每条折算成 USDT 口径；折算价查不到
    （少见计价币）时该条不收录，宁可少它一个，也不给错的活跃度。
    """
    if not isinstance(payload, list):        # 带 symbol 参数时返回对象，这里只要全量列表
        return {}
    rows: dict[str, dict] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").upper()
        if sym and sym not in rows:
            rows[sym] = row

    out: dict[str, float] = {}
    for sym, row in rows.items():
        try:
            vol = float(row.get("quoteVolume"))
        except (TypeError, ValueError):
            continue
        if vol <= 0:
            continue
        quote = _quote_of(sym)
        factor = _usdt_price(rows, quote) if quote else None
        if factor:
            out[sym] = vol * factor
    return out


def turnover_endpoint() -> str:
    """当前检索域对应的 24h ticker 地址（永续走 fapi，其余走现货端点）。"""
    path = "/fapi/v1/ticker/24hr" if config.is_futures() else "/api/v3/ticker/24hr"
    return f"{config.rest_base()}{path}"


def fetch_24h_turnover(timeout: int = 15) -> dict[str, float]:
    """拉一次全市场 24h 成交额。任何失败都返回 {}（由 get_24h_turnover 决定沿用旧表）。

    实测全现货一次约 3000 行、耗时数秒，所以**绝不能在面板渲染线程里等它**
    （见 get_24h_turnover 的后台刷新）。
    """
    if config.is_alltick():
        return {}                            # AllTick 无全市场 ticker 接口
    if okx_market_mode():
        # OKX 期货全市场：24h 成交额也走 OKX（仅用于排序）
        return _fetch_okx_24h_turnover(timeout=timeout)
    url = turnover_endpoint()
    try:
        resp = get_session().get(url, timeout=timeout, proxies=_proxies())
        if resp.status_code in (403, 451):
            logger.warning(
                "成交额端点返回 HTTP %s（%s）：多为币安对该出口 IP 的地区限制，"
                "成交额排序将沿用旧表或退回代码序", resp.status_code, url)
            return {}
        resp.raise_for_status()
        data = parse_24h_turnover(resp.json())
        if data:
            logger.info("拉取 24h 成交额成功：%d 条（%s）",
                        len(data), "永续" if config.is_futures() else "现货")
        return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取 24h 成交额失败（不重试，沿用旧表）: %s", exc)
        return {}


def _store_turnover(key: str, data: dict[str, float]) -> None:
    if data:
        with _TURNOVER_LOCK:
            _TURNOVER_CACHE.update({"key": key, "data": data,
                                    "ts": time.monotonic()})


def _start_turnover_refresh(key: str) -> None:
    """后台单飞刷新：同一时刻最多一个请求，渲染线程一次都不等。"""
    global _TURNOVER_THREAD
    with _TURNOVER_LOCK:
        if _TURNOVER_THREAD is not None and _TURNOVER_THREAD.is_alive():
            return
        _TURNOVER_THREAD = threading.Thread(
            target=_refresh_turnover_worker, args=(key,),
            name="turnover-refresh", daemon=True)
        _TURNOVER_THREAD.start()


def _refresh_turnover_worker(key: str) -> None:
    try:
        _store_turnover(key, fetch_24h_turnover())
    except Exception:  # noqa: BLE001  # 后台线程兜底：任何异常都不该冒泡到进程
        logger.exception("后台刷新 24h 成交额异常（沿用旧表）")


def wait_turnover_refresh(timeout: float = 5.0) -> bool:
    """等后台刷新线程结束（测试/CLI 用）。返回是否在超时前完成。"""
    th = _TURNOVER_THREAD
    if th is None:
        return True
    th.join(timeout)
    return not th.is_alive()


def is_turnover_refreshing() -> bool:
    th = _TURNOVER_THREAD
    return th is not None and th.is_alive()


def get_24h_turnover(ttl: int | None = None, force: bool = False,
                     block: bool = False,
                     ) -> tuple[dict[str, float], float, str]:
    """取 24h 成交额表 → (表, 数据年龄秒, 状态说明)。

    默认**不阻塞**：缺表或过期时丢给后台线程去拉，本次渲染先用手上有的东西
    （旧表 + 「N 分钟前」说明；什么都没有就返回空表，排序自动退回代码序）。
    全市场 ticker 实测要几秒，绝不该让面板卡在渲染上。

    - `TURNOVER_TTL_SECONDS <= 0` → 整层关闭（空表 + 说明），检索退回代码序；
    - 未过期 → 零网络请求；
    - `block=True` → 同步拉取（CLI / 单测用，行为可预期）；
    - 刷新失败但有旧表 → 沿用旧表并写明多久没更新；
    - 检索域变了（现货↔永续）→ 缓存作废，旧域的成交额对新域无意义。
    返回的表按只读使用，调用方别改。
    """
    limit = config.TURNOVER_TTL_SECONDS if ttl is None else int(ttl)
    if limit <= 0:
        return {}, -1.0, "成交额排序已关闭（TURNOVER_TTL_SECONDS<=0）"
    key = f"{config.SYMBOL_UNIVERSE}|{'perp' if config.is_futures() else 'spot'}"
    now = time.monotonic()
    with _TURNOVER_LOCK:
        has_cache = _TURNOVER_CACHE["key"] == key and bool(_TURNOVER_CACHE["data"])
        stale = _TURNOVER_CACHE["data"] if has_cache else {}
        age = now - _TURNOVER_CACHE["ts"] if has_cache else -1.0
    if not force and 0 <= age < limit:
        return stale, age, ""
    if block:
        fresh = fetch_24h_turnover()
        if fresh:
            _store_turnover(key, fresh)
            return fresh, 0.0, ""
        if stale:
            return (stale, age,
                    f"成交额刷新失败，沿用 {int(age // 60)} 分钟前的旧表")
        return {}, -1.0, "成交额不可用（网络/地区限制），搜索按代码序兜底"
    _start_turnover_refresh(key)
    if stale:
        return (stale, age,
                f"成交额后台刷新中，暂用 {int(age // 60)} 分钟前的表")
    return {}, -1.0, "成交额首次加载中（后台拉取，本轮按代码序）"


def reset_turnover_cache() -> None:
    """清空成交额缓存（测试/切换检索域用）。"""
    with _TURNOVER_LOCK:
        _TURNOVER_CACHE.update({"key": "", "data": {}, "ts": 0.0})


# ---------------------------------------------------------------- AllTick（备用/补充数据源）
# 覆盖 外汇/加密货币/商品/指数（quote-b-api），统一转成币安K线数组格式，
# 这样 convert_to_raw_bars / drop_unclosed 等下游逻辑无需感知数据源差异。
# 内置常用币对清单：AllTick 未提供公开的「全部代码列表」REST 接口，
# 面板自动联想用此兜底；精确全量见 https://alltick.co/zh-CN/catalog
_ALLTICK_DEFAULT_SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT",
    "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "LTCUSDT", "BCHUSDT",
    "UNIUSDT", "ATOMUSDT", "ETCUSDT", "FILUSDT", "APTUSDT", "ARBUSDT",
    "OPUSDT", "NEARUSDT", "AAVEUSDT", "TRXUSDT", "SHIBUSDT", "TONUSDT",
    "INJUSDT", "SUIUSDT", "SEIUSDT",
]


def fetch_symbols_alltick() -> list[str]:
    """AllTick 交易对列表（内置常用币对清单，升序）。"""
    return sorted(_ALLTICK_DEFAULT_SYMBOLS)


def fetch_klines_alltick(
    symbol: str,
    interval: str,
    limit: int = 500,
    end_time: int | None = None,
    retries: int = 3,
    timeout: int = 15,
) -> list[list]:
    """从 AllTick 拉取历史K线，返回**币安K线数组格式**。

    与币安格式对齐：[openTime(ms), open, high, low, close, volume, closeTime(ms), 成交额]。
    AllTick 的 open_price/.../turnover 均为字符串，时间戳单位为秒，这里统一换算。
    """
    if interval not in config.ALLTICK_INTERVAL_TO_TYPE:
        raise DataFeedError(
            f"AllTick 不支持K线周期 {interval}，可选: "
            f"{', '.join(sorted(config.ALLTICK_INTERVAL_TO_TYPE))}"
        )
    if not config.ALLTICK_API_TOKEN:
        raise DataFeedError("ALLTICK_API_TOKEN 未配置，无法使用 AllTick 数据源")

    kline_type = config.ALLTICK_INTERVAL_TO_TYPE[interval]
    base = f"{config.ALLTICK_REST_URL}/quote-b-api/kline"
    interval_sec = INTERVAL_SECONDS.get(interval, 60)

    result: list[list] = []
    chunks: list[list] = []          # P2-24：分页批次，循环外一次展开（避免 O(n²) 拷贝）
    remaining = limit
    # 单次最多取 200 根（AllTick 免费/基础套餐单次有限），超出分页
    batch_max = 200
    cursor_sec = (end_time // 1000) if end_time else 0  # end_time 为毫秒，转秒

    while remaining > 0:
        batch = min(remaining, batch_max)
        query = json.dumps({
            "trace": f"cl-{int(time.time() * 1000)}",
            "data": {
                "code": symbol.upper(), "kline_type": kline_type,
                "kline_timestamp_end": cursor_sec,
                "query_kline_num": batch, "adjust_type": 0,
            },
        })

        last_err = None
        for attempt in range(retries):
            try:
                resp = get_session().get(
                    base, params={"token": config.ALLTICK_API_TOKEN, "query": query},
                    timeout=timeout, proxies=_proxies(),
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("ret") != 200:
                    raise DataFeedError(
                        f"AllTick 返回错误 ret={payload.get('ret')} "
                        f"msg={payload.get('msg')}"
                    )
                kline_list = (payload.get("data") or {}).get("kline_list") or []
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                wait = 2 ** attempt
                logger.warning(
                    "AllTick 拉取K线失败(%s/%s): %s，%ss 后重试",
                    attempt + 1, retries, exc, wait,
                )
                time.sleep(wait)
        else:
            raise DataFeedError(
                f"AllTick 拉取K线失败，已重试 {retries} 次: {last_err}"
            )

        if not kline_list:
            break

        conv: list[list] = []
        bad: list[tuple[int, object, object]] = []
        for idx, k in enumerate(kline_list):
            try:
                ts = int(k["timestamp"])
                conv.append([
                    ts * 1000,                       # openTime(ms)
                    k["open_price"],                 # open
                    k["high_price"],                 # high
                    k["low_price"],                  # low
                    k["close_price"],                # close
                    k["volume"],                     # volume
                    (ts + interval_sec) * 1000,      # closeTime(ms)
                    k.get("turnover", "0"),          # 成交额（币安 k[7]）
                ])
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                # R2：畸形行跳过并留诊断（此前该转换在重试保护之外，坏行会直接炸调用链）
                bad.append((idx, exc, k))
        if bad:
            i0, exc0, row0 = bad[0]
            logger.warning(
                "AllTick K线跳过畸形行 %d/%d（首例 #%d: %s: %s，行=%r）",
                len(bad), len(kline_list), i0, type(exc0).__name__, exc0, row0,
            )
        # 2026-09-18（P2-24）：同 Binance 分支，改 O(n²) 前插为循环外一次展开
        chunks.append(conv)
        remaining -= len(conv)
        if len(conv) < batch:
            break
        # 继续向前翻页：以当前最老一根的开盘时间(秒) - 1 作为截止
        cursor_sec = conv[0][0] // 1000 - 1

    result = [row for chunk in reversed(chunks) for row in chunk]
    logger.info("AllTick 拉取历史K线成功: %s %s，共 %d 根", symbol, interval, len(result))
    return result


def convert_to_raw_bars(klines: list[list], symbol: str, interval: str) -> list[RawBar]:
    """币安K线数组 → CZSC RawBar 列表。

    字段映射：k[0]开盘时间 / k[1]开 / k[2]高 / k[3]低 / k[4]收 / k[5]成交量 / k[7]成交额
    """
    freq = interval_to_freq(interval)
    bars: list[RawBar] = []
    bad: list[tuple[int, object]] = []
    invalid: list[tuple[int, str, object]] = []
    log_only = bool(getattr(config, "DATA_BAR_VALIDATE_LOG_ONLY", False))
    for i, k in enumerate(klines):
        try:
            bar = RawBar(
                symbol=symbol,
                dt=to_utc_datetime(int(k[0])),
                freq=freq,
                # P2-14：与 kline_msg_to_raw_bar 统一为「开盘时间(秒)」，
                # 此前历史用递增序号、WS 用秒级时间戳，两种语义混在同一个 analyzer 里。
                id=int(k[0]) // 1000,
                open=float(k[1]),
                close=float(k[4]),
                high=float(k[2]),
                low=float(k[3]),
                vol=float(k[5]),
                amount=float(k[7]),
            )
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            # R2：交易所返回畸形行（截断响应/字段缺失/非数值）时跳过该行，
            # 不让一根坏行炸掉整批K线；记诊断日志便于定位是哪一行。
            bad.append((i, exc))
            continue
        # ---- 数值合法性校验（验收 F3，2026-09-29）----
        # 只拦「在任何市场都不可能合法」的取值：NaN/Inf、非正价格、high<low、
        # OHLC 自相矛盾、负成交量。宁可丢一根也不让脏值静默污染结构判定。
        reason = _bar_invalid_reason(bar)
        if reason is not None:
            invalid.append((i, reason, k))
            if not log_only:
                continue
        bars.append(bar)
    if bad:
        i0, exc0 = bad[0]
        logger.warning(
            "K线转换跳过畸形行 %d/%d（首例 #%d: %s: %s，行内容=%r）",
            len(bad), len(klines), i0, type(exc0).__name__, exc0,
            klines[i0] if i0 < len(klines) else None,
        )
    if invalid:
        i0, r0, row0 = invalid[0]
        logger.warning(
            "K线转换%s非法值行 %d/%d（首例 #%d: %s，行内容=%r）",
            "仅告警" if log_only else "跳过", len(invalid), len(klines), i0, r0, row0,
        )
    return bars


def _bar_invalid_reason(bar) -> str | None:
    """判断一根K线是否**数值非法**；合法返回 None，非法返回原因串（验收 F3）。

    判据（全部是"不可能合法"级，不误杀正常行情）：
      · NaN / Inf —— float("nan") 能通过转换但让后续所有比较恒 False，属无声失败；
      · open/high/low/close <= 0 —— 任何市场价格恒为正；
      · high < low —— 自相矛盾；
      · high < max(open, close) 或 low > min(open, close) —— 开收价溢出高低区间；
      · vol < 0 / amount < 0 —— 成交量额非负。
    """
    vals = (bar.open, bar.high, bar.low, bar.close, bar.vol, bar.amount)
    for v in vals:
        v = float(v)
        if v != v:                      # NaN
            return "含 NaN"
        if v in (float("inf"), float("-inf")):
            return "含 Inf"
    _o, _h, _lo, _c = (float(bar.open), float(bar.high),
                       float(bar.low), float(bar.close))
    for name, v in (("open", _o), ("high", _h), ("low", _lo), ("close", _c)):
        if v <= 0:
            return f"{name} 非正（{v:g}）"
    if _h < _lo:
        return f"high < low（{_h:g} < {_lo:g}）"
    if _h < max(_o, _c):
        return f"high 未覆盖开收价（high={_h:g} < max(open,close)={max(_o, _c):g}）"
    if _lo > min(_o, _c):
        return f"low 未覆盖开收价（low={_lo:g} > min(open,close)={min(_o, _c):g}）"
    if float(bar.vol) < 0:
        return f"成交量为负（{float(bar.vol):g}）"
    if float(bar.amount) < 0:
        return f"成交额为负（{float(bar.amount):g}）"
    return None


def kline_msg_to_raw_bar(msg: dict, symbol: str, interval: str) -> RawBar | None:
    """WebSocket 收盘消息 → RawBar；**数值非法时返回 None**（验收 F3，2026-09-29）。

    ⚠️ 返回类型已从 `RawBar` 放宽为 `RawBar | None`：WS 是实时链路入口，此前
    「价格 0 / NaN / high<low」这类脏值会**毫无阻碍**地进入引擎。NaN 尤其危险 ——
    它能通过 `float()`，此后所有比较恒为 False，笔/中枢/背驰判定会静默失真且不报错。
    调用方**必须**判 None（`main.py:965` 已判；`chartapi/live.py` 亦已补）。
    灰度排查可设 `DATA_BAR_VALIDATE_LOG_ONLY=1` → 只告警不丢弃。
    """
    k = msg["k"]
    bar = RawBar(
        symbol=symbol,
        dt=to_utc_datetime(int(k["t"])),
        freq=interval_to_freq(interval),
        id=int(k["t"]) // 1000,
        open=float(k["o"]),
        close=float(k["c"]),
        high=float(k["h"]),
        low=float(k["l"]),
        vol=float(k["v"]),
        amount=float(k["q"]),
    )
    if not bool(getattr(config, "DATA_BAR_VALIDATE", True)):
        return bar
    reason = _bar_invalid_reason(bar)
    if reason is None:
        return bar
    logger.warning("WS K线数值非法，丢弃该根：%s %s @%s —— %s（原始=%r）",
                   symbol, interval, bar.dt, reason, k)
    if bool(getattr(config, "DATA_BAR_VALIDATE_LOG_ONLY", False)):
        return bar
    return None


def is_kline_closed(k: list, now_ms: int | None = None) -> bool:
    """判断 REST 返回的K线是否已经收盘（用收盘时间 k[6] 判断）。

    R2：行畸形（缺 k[6] 或非数值）时**保守判为未收盘**，该行会被丢弃而不是抛异常炸掉整批。
    """
    now_ms = now_ms or int(time.time() * 1000)
    try:
        return int(k[6]) <= now_ms
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        logger.debug("K线行收盘时间不可解析，按未收盘丢弃（%s: %s，行=%r）",
                     type(exc).__name__, exc, k)
        return False


# 本机时钟可能偏快，若只按 k[6] <= now 判定，会把一根尚未收盘的K线当成已收盘吃进引擎；
# 之后 WebSocket 送来同 dt 的正式收盘价会被 engine.update() 判为「重复」丢弃，
# 这根K线就永远停在错误的价格上了。故额外留出安全边界。
#
# L7（2026-09-10 Review）：原为写死的 5000 常量，无法按部署环境调整。
# 现改为可从 config / .env 覆盖（CLOSE_SAFETY_MARGIN_MS），并对**短周期**按比例
# 收紧 —— 边界的本意是防本机时钟偏快（NTP 同步后通常 < 1~2s），但 1m 周期下
# 固定 5s 会让刚收盘的K线有最多 5s 被判为"未收盘"而丢弃，叠加 5 分钟的心跳
# 对账周期会短时显示旧价。
CLOSE_SAFETY_MARGIN_MS = 5_000


def close_safety_margin_ms(interval: str | None = None) -> int:
    """返回给定周期适用的收盘安全边界（毫秒）。

    interval 为空或不支持时返回 config.CLOSE_SAFETY_MARGIN_MS（默认 5000）。
    短周期按「不超过该周期的 1/20」收紧：1m → 3s，3m 及以上仍取默认值。
    """
    base = getattr(config, "CLOSE_SAFETY_MARGIN_MS", CLOSE_SAFETY_MARGIN_MS)
    if not interval:
        return base
    period_ms = INTERVAL_SECONDS.get(interval, 0) * 1000
    if not period_ms:
        return base
    return int(min(base, period_ms / 20))


def drop_unclosed(klines: list[list], now_ms: int | None = None,
                  interval: str | None = None) -> list[list]:
    """剔除未收盘的K线（含时钟安全边界），返回已收盘部分。

    interval: 传入K线周期可按比例收紧安全边界（见 close_safety_margin_ms）。
    """
    if not klines:
        return []
    now_ms = now_ms or int(time.time() * 1000)
    closed = [k for k in klines if is_kline_closed(k, now_ms)]
    margin = close_safety_margin_ms(interval)
    if closed:
        try:
            last_close_ms = int(closed[-1][6])
        except (IndexError, KeyError, TypeError, ValueError):
            # R2：末行收盘时间不可解析 → 保守丢弃（末行最可能是仍在走的K线）
            logger.warning("末行收盘时间不可解析，保守丢弃最后一根K线：%r", closed[-1])
            return closed[:-1]
        if last_close_ms > now_ms - margin:
            # 最后一根刚好在边界内 → 保守丢弃，等下一轮或 WS 收盘事件再补
            closed = closed[:-1]
    return closed


def fetch_server_time(retries: int = 2) -> int | None:
    """拉取币安服务器时间（毫秒）。用于校正本机时钟偏移，失败返回 None。"""
    path = "/fapi/v1/time" if config.is_futures() else "/api/v3/time"
    url = f"{config.rest_base()}{path}"
    for attempt in range(retries):
        try:
            resp = get_session().get(url, timeout=10, proxies=_proxies())
            resp.raise_for_status()
            return int(resp.json()["serverTime"])
        except Exception as exc:  # noqa: BLE001
            logger.debug("获取币安服务器时间失败(%s/%s): %s", attempt + 1, retries, exc)
    return None


def clock_offset_ms() -> int:
    """服务器时间 - 本机时间（毫秒）。取不到服务器时间时返回 0（退化为信任本机）。"""
    server = fetch_server_time()
    if server is None:
        return 0
    return server - int(time.time() * 1000)


# ---------------------------------------------------------------- WebSocket
class BinanceDataFeed:
    """币安K线 WebSocket 订阅（带看门狗自动重连）。

    on_kline_close_callback: 签名为 callback(kline_msg: dict)，仅在K线收盘时触发
    on_status_callback: 签名为 callback(status: str, detail: str)
    """

    def __init__(
        self,
        on_kline_close_callback: Callable[[dict], None],
        on_status_callback: Callable[[str, str], None] | None = None,
        *,
        enable_watchdog: bool = True,
        enable_rest_fallback: bool = True,
        ws_base: str | None = None,
    ):
        self._on_kline_close = on_kline_close_callback
        self._on_status = on_status_callback
        self._enable_watchdog = bool(enable_watchdog)
        self._enable_rest_fallback = bool(enable_rest_fallback)
        self._ws_base = ws_base.rstrip("/") if ws_base else None
        self._ws: websocket.WebSocketApp | None = None
        self._thread: threading.Thread | None = None
        self._watchdog: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._symbols: list[str] = []        # 订阅的交易对列表（支持多标的组合流）
        self._interval: str | None = None
        self._last_msg_at = 0.0
        self._conn_started_at = 0.0
        # 连接成功标志：_run_loop 用它在重连成功后清零失败计数
        self._ever_connected = False

    # -------------------------------------------------- 对外接口
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="ws-main", daemon=True
        )
        self._thread.start()
        if self._enable_watchdog:
            self._watchdog = threading.Thread(
                target=self._watchdog_loop, name="ws-watchdog", daemon=True
            )
            self._watchdog.start()
        logger.info("WebSocket 管理器已启动")

    @property
    def symbols(self) -> list[str]:
        """当前订阅的交易对列表（副本）。"""
        with self._lock:
            return list(self._symbols)

    @property
    def symbol(self) -> str | None:
        """单标的场景下返回唯一交易对（兼容旧调用）；多标的返回第一个。"""
        syms = self.symbols
        return syms[0] if syms else None

    @property
    def interval(self) -> str | None:
        return self._interval

    def subscribe_kline(self, symbols: str | list[str], interval: str) -> None:
        """登记K线订阅。支持单交易对或交易对列表（组合流复用一条连接）。"""
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        syms = [s.upper() for s in syms if s]
        with self._lock:
            self._symbols = syms
            self._interval = interval
        names = ",".join(syms)
        logger.info("已登记订阅: %s@kline_%s", names, interval)
        self._emit_status("subscribed", f"{names}@{interval}")

    def stop(self) -> None:
        self._stop_event.set()
        if self._ws:
            # 关闭时的异常无意义（可能已断开），明确抑制而不是裸 except 吞掉
            with contextlib.suppress(Exception):
                self._ws.close()
        logger.info("WebSocket 管理器已停止")

    def is_alive(self) -> bool:
        return bool(self._ws and self._ws.sock and self._ws.sock.connected)

    # -------------------------------------------------- 内部实现
    def _stream_url(self) -> str:
        base = (self._ws_base or config.ws_base()).rstrip("/")
        # 单标的：/ws/{symbol}@kline_{interval}
        # 多标的：/stream?streams={s1}@kline_{i}/{s2}@kline_{i}/...
        # 组合流把每条消息包成 {stream, data}，由 _on_message 拆包后按 symbol 分发。
        if len(self._symbols) <= 1:
            sym = (self._symbols[0] if self._symbols else "").lower()
            if base.endswith("/ws"):
                return f"{base}/{sym}@kline_{self._interval}"
            return f"{base}/ws/{sym}@kline_{self._interval}"
        # 组合流挂在 host 根的 /stream，不含 /ws（fstream 基地址末尾可能带 /ws，需剥掉）
        host = base[:-3] if base.endswith("/ws") else base
        streams = "/".join(
            f"{s.lower()}@kline_{self._interval}" for s in self._symbols
        )
        return f"{host}/stream?streams={streams}"

    def _emit_status(self, status: str, detail: str = "") -> None:
        if self._on_status:
            try:
                self._on_status(status, detail)
            except Exception as exc:  # noqa: BLE001
                logger.warning("状态回调异常: %s", exc)

    def _run_loop(self) -> None:
        consecutive_failures = 0
        while not self._stop_event.is_set():
            while not self._stop_event.is_set() and not self._symbols:
                time.sleep(0.5)

            if self._stop_event.is_set():
                break

            url = self._stream_url()
            logger.info("连接 WebSocket: %s", url)
            ws = websocket.WebSocketApp(
                url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            with self._lock:
                self._ws = ws
                self._conn_started_at = time.time()
                self._last_msg_at = time.time()

            # 默认严格校验证书。仅当 WS_SKIP_TLS_VERIFY=1 才降级，
            # 并在启动时由 config.validate_config() 打出醒目告警。
            # 无条件 CERT_NONE 意味着任何链路中间人都能伪造行情、注入假K线。
            kwargs = {
                "ping_interval": config.WS_PING_INTERVAL,
                "ping_timeout": config.WS_PING_TIMEOUT,
                "sslopt": {
                    "cert_reqs": (
                        ssl.CERT_NONE if config.WS_SKIP_TLS_VERIFY
                        else ssl.CERT_REQUIRED
                    )
                },
            }
            proxy = config.HTTP_PROXY
            if proxy:
                p = urlparse(proxy if "://" in proxy else f"http://{proxy}")
                # 2026-09-21 修复（代码审查报告 P2）：原实现取
                # `p.scheme.replace("s", "")`，对 https→http 恰好正确，但对
                # socks5/socks5h 会得到 "ock5"/"ock5h" → websocket-client 无法识别
                # → SOCKS 代理用户连接**静默失败**（http 用户不受影响，故极易漏测）。
                # 改显式映射：http/https 都映射为 http（websocket-client 的取值），
                # socks 系列原样透传；未知协议显式告警而非静默回退。
                _px_type = {
                    "http": "http",
                    "https": "http",
                    "socks4": "socks4",
                    "socks5": "socks5",
                    "socks5h": "socks5h",
                }.get(p.scheme)
                if _px_type is None:
                    logger.warning(
                        "WebSocket 代理协议 %r 不受支持，已回退 http（连接可能失败）",
                        p.scheme,
                    )
                    _px_type = "http"
                kwargs.update(
                    {
                        "http_proxy_host": p.hostname,
                        "http_proxy_port": p.port or (443 if p.scheme == "https" else 80),
                        "proxy_type": _px_type,
                    }
                )
                logger.info("WebSocket 使用代理: %s:%s", p.hostname, p.port)

            try:
                ws.run_forever(**kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.error("WebSocket 运行异常: %s", exc)

            if self._stop_event.is_set():
                break

            # 本次连接若成功过（on_open 触发），视为网络已恢复，失败计数清零；
            # 否则累加，用于指数退避与降级判定。
            if self._ever_connected:
                consecutive_failures = 0
                self._ever_connected = False
            else:
                consecutive_failures += 1

            # 最大重试次数（0=无限）：达到上限后停重连并通知，避免无限空转
            if (config.WS_RECONNECT_MAX_ATTEMPTS > 0
                    and consecutive_failures >= config.WS_RECONNECT_MAX_ATTEMPTS):
                logger.error(
                    "★ WebSocket 重连已达上限（%d 次），转入**慢速重试**"
                    "（每 %ss 一次，不再指数退避）。请检查网络或 BINANCE_WS_URL=%s",
                    consecutive_failures, config.WS_RECONNECT_MAX_DELAY,
                    config.ws_base(),
                )
                self._emit_status(
                    "reconnect_exhausted",
                    f"连续失败 {consecutive_failures} 次，转入慢速重试",
                )
                # M7（2026-09-10 Review）：旧实现此处直接 `return`，_run_loop 线程
                # **彻底结束**，此后只能靠 heartbeat_loop 每 5 分钟的 REST 兜底补数
                # —— 实时性从秒级退化到分钟级，且网络恢复后**永远**无法自动回到实时
                # 订阅，必须人工重启进程。改为转入固定间隔慢速重试：
                # 既保留自愈能力，也避免无限空转刷日志（失败计数清零，
                # 每 WS_RECONNECT_MAX_ATTEMPTS 次失败才再打一次 ERROR）。
                consecutive_failures = 0
                self._stop_event.wait(config.WS_RECONNECT_MAX_DELAY)
                continue

            # 指数退避：基础间隔 * 2^失败次数，封顶 WS_RECONNECT_MAX_DELAY
            backoff = min(
                config.WS_RECONNECT_DELAY * (2 ** min(consecutive_failures, config.WS_BACKOFF_EXP_CAP)),
                config.WS_RECONNECT_MAX_DELAY,
            )
            # 连续失败超过阈值 → REST 轮询兜底（拉最新已收盘K线喂给引擎），
            # 保证「信号不漏」的同时降低对 WebSocket 的依赖。
            # 混合模式（hybrid）会关闭此兜底，由 JIT 准时抓取负责补漏。
            if self._enable_rest_fallback and consecutive_failures >= config.WS_REST_FALLBACK_AFTER:
                logger.warning(
                    "WebSocket 连续失败 %d 次，启用 REST 轮询兜底（每 %ss 拉一次）",
                    consecutive_failures, backoff,
                )
                self._rest_fallback_once()

            logger.warning(
                "WebSocket 连接断开，第 %d 次重连，%ss 后重试",
                consecutive_failures, backoff,
            )
            self._emit_status(
                "reconnecting", f"第 {consecutive_failures} 次重连，{backoff}s 后"
            )
            time.sleep(backoff)

    def _gap_limit(self, symbol: str, interval: str, default: int = 2,
                   cap: int = 1000) -> int:
        """按「距上次已喂的收盘K线」反算这次该补多少根（P1-3′，2026-09-17）。

        断流 N 根后只补 2 根 → 中间 N-2 根**永久丢失**：引擎对回退的 K 线是
        直接丢弃的（chanlun_engine 的 `_last_dt` 守卫），事后也不会回填，
        图上表现为一段空白、期间的收盘信号静默跳过。
        """
        prev = getattr(self, "_fallback_last_closed", None)
        prev = (prev or {}).get(symbol)
        if not prev:
            return default
        per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
        gap = int((time.time() * 1000 - prev) // per_ms) + 2
        return max(default, min(cap, max(default, gap)))

    def _rest_fallback_once(self) -> None:
        """REST 轮询兜底：拉最新已收盘K线喂给引擎，避免断流期间信号完全丢失。

        仅在 WebSocket 长期不可用时由 _run_loop 调用；正常 WebSocket 恢复后
        自动回到实时订阅（_run_loop 继续重连）。
        """
        interval = self._interval
        if not interval or not self._symbols:
            return
        for symbol in self._symbols:
            try:
                # P1-3′（2026-09-17）：旧实现恒定 limit=2，只补最新两根。
                # 现在按缺口反算根数一次补齐，并跳过已喂过的（避免重复触发）。
                klines = fetch_klines(symbol, interval,
                                      self._gap_limit(symbol, interval))
                closed = drop_unclosed(klines, interval=interval)
                book = getattr(self, "_fallback_last_closed", None)
                if book is None:
                    book = {}
                    self._fallback_last_closed = book
                prev = book.get(symbol)
                for k in closed:
                    open_ms = int(k[0])
                    if prev is not None and open_ms <= prev:
                        continue          # 这一根之前已经喂过
                    book[symbol] = open_ms
                    # "i" 必带（Phase 0）：回调按 (symbol, interval) 二元组路由，
                    # 合成报文缺周期字段会被判为"周期不匹配"而整条丢弃。
                    msg = {
                        "k": {
                            "s": symbol,
                            "i": interval,
                            "t": k[0],
                            "o": k[1], "h": k[2], "l": k[3], "c": k[4],
                            "v": k[5], "q": k[7], "x": True,
                        }
                    }
                    try:
                        self._on_kline_close(msg)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("REST 兜底喂K线异常: %s", exc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("REST 兜底拉取失败: %s", exc)

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(config.WS_WATCHDOG_INTERVAL)
            if self._stop_event.is_set():
                break
            if not self._ws or not self._symbols:
                continue

            now = time.time()
            idle = now - self._last_msg_at
            lifetime = now - self._conn_started_at

            # 闲置阈值固定为 WS_IDLE_TIMEOUT（默认 180s），不再按 interval×3 放大。
            # 币安 @kline_* 流对当前K线每 ~2s 推一次 partial update，长期无消息必是
            # 半开/订阅失效的死连接；原实现按周期放大到 45min(15m)~12h(4h)，
            # 导致静默断连长期不被发现、期间数据全丢（2026-09-09 日志实测复现）。
            idle_limit = config.WS_IDLE_TIMEOUT

            if idle > idle_limit:
                logger.warning(
                    "%.0fs 未收到消息（阈值 %ss），判定掉线：先做一次 REST 补K线，再重连",
                    idle, idle_limit,
                )
                # 半开连接期间 WS 不报文；只重连会让这段长度/缺口等到下一次重连成功
                # 才补。先 REST 拉一次已收盘K线喂给引擎，保证信号不因网络抖动整段丢失。
                try:
                    self._rest_fallback_once()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("WS 空闲 REST 兜底异常（继续重连）：%s", exc)
                self._force_reconnect()
            elif lifetime > config.WS_MAX_LIFETIME:
                logger.info(
                    "连接已存活 %.0f 小时，主动重连以规避 24 小时强断", lifetime / 3600
                )
                self._force_reconnect()

    def _force_reconnect(self) -> None:
        try:
            if self._ws:
                self._ws.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("关闭连接失败: %s", exc)

    # -------------------------------------------------- 回调
    def _on_open(self, ws):  # noqa: ANN001
        logger.info(
            "WebSocket 连接成功: %s@%s（%s）",
            ",".join(self._symbols), self._interval,
            self._ws_base or config.ws_base(),
        )
        self._last_msg_at = time.time()
        self._ever_connected = True
        self._emit_status("connected", self._stream_url())

    def _on_message(self, ws, message):  # noqa: ANN001
        self._last_msg_at = time.time()
        try:
            msg = json.loads(message)
        except json.JSONDecodeError:
            return

        # 组合流（多标的）消息格式：{stream: "btcusdt@kline_1h", data: {...}}
        # 单标的订阅消息则直接是 {e: "kline", k: {...}}。
        if "data" in msg and isinstance(msg.get("data"), dict):
            msg = msg["data"]

        if msg.get("e") != "kline":
            return
        k = msg.get("k", {})
        if not k.get("x"):  # 仅处理已收盘的K线
            return
        try:
            self._on_kline_close(msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("K线收盘回调执行异常: %s", exc)

    def _on_error(self, ws, error):  # noqa: ANN001
        logger.error("WebSocket 错误: %s", error)
        self._emit_status("error", str(error))

    def _on_close(self, ws, close_status_code=None, close_msg=None):  # noqa: ANN001
        logger.warning(
            "WebSocket 连接关闭: code=%s msg=%s", close_status_code, close_msg
        )
        self._emit_status("disconnected", str(close_status_code or ""))


# ---------------------------------------------------------------- AllTick 实时数据源（REST 轮询）
class AllTickDataFeed:
    """AllTick 实时K线数据源（REST 轮询版）。

    AllTick 的 WebSocket 推送的是 tick 级报价（非 K 线），要得到K线需客户端自行聚合，
    且免费/基础套餐 REST 限频较紧。这里改用「REST 轮询」检测K线收盘：
    每个轮询周期拉取最近几根已收盘K线，发现新的收盘K线即回调 on_kline_close。
    语义与 BinanceDataFeed 的 REST 兜底一致，适合分钟/小时级监控，不适合秒级高频。

    接口与 BinanceDataFeed 对齐：subscribe_kline / start / stop / is_alive，
    供 main.py 通过 build_data_feed() 统一按数据源创建。
    """

    def __init__(
        self,
        on_kline_close_callback: Callable[[dict], None],
        on_status_callback: Callable[[str, str], None] | None = None,
    ):
        self._on_kline_close = on_kline_close_callback
        self._on_status = on_status_callback
        self._symbols: list[str] = []
        self._interval: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # 每个 symbol 已喂过的最后一根收盘K线开盘时间(ms)，避免重复/回放
        self._last_closed_at: dict[str, int] = {}
        self._ever_connected = False

    # -------------------------------------------------- 对外接口
    def subscribe_kline(self, symbols: str | list[str], interval: str) -> None:
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        syms = [s.upper() for s in syms if s]
        with self._lock:
            self._symbols = syms
            self._interval = interval
        logger.info("AllTick 已登记轮询订阅: %s@%s", ",".join(syms), interval)
        self._emit_status("subscribed", f"{','.join(syms)}@{interval}")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="alltick-poll", daemon=True
        )
        self._thread.start()
        logger.info("AllTick 轮询数据源已启动")

    def stop(self) -> None:
        self._stop_event.set()
        logger.info("AllTick 轮询数据源已停止")

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    @property
    def symbols(self) -> list[str]:
        with self._lock:
            return list(self._symbols)

    # -------------------------------------------------- 内部实现
    def _emit_status(self, status: str, detail: str = "") -> None:
        if self._on_status:
            try:
                self._on_status(status, detail)
            except Exception as exc:  # noqa: BLE001
                logger.warning("状态回调异常: %s", exc)

    def _poll_loop(self) -> None:
        self._ever_connected = True
        self._emit_status("connected", "AllTick REST 轮询")
        while not self._stop_event.is_set():
            for symbol in list(self._symbols):
                try:
                    self._poll_symbol(symbol)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("AllTick 轮询 %s 失败: %s", symbol, exc)
            # 轮询间隔 = 周期/3，夹在 [5s, 20s]，避免限频且能及时发现收盘
            interval_sec = INTERVAL_SECONDS.get(self._interval or "1m", 60)
            sleep_sec = max(5.0, min(interval_sec / 3.0, 20.0))
            self._stop_event.wait(sleep_sec)

    def _poll_symbol(self, symbol: str) -> None:
        interval = self._interval
        if not interval:
            return
        last = self._last_closed_at.get(symbol)
        # P1-3′（2026-09-17）：旧实现恒定 limit=3 → 断流超过 3 根时中间的 K 线
        # 永久丢失（引擎丢弃回退的 K 线、事后也不回填）。按缺口根数一次补齐。
        need = 3
        if last:
            per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
            need = max(3, min(1000,
                              int((time.time() * 1000 - last) // per_ms) + 3))
        klines = fetch_klines_alltick(symbol, interval, need)
        closed = drop_unclosed(klines, interval=interval)
        if not closed:
            return
        if last is None:
            # 首次快照：以最新一根已收盘K线为边界，不回放历史（避免把历史整段重放）
            self._last_closed_at[symbol] = int(closed[-1][0])
            return
        for k in closed:
            open_ms = int(k[0])
            if open_ms <= last:
                continue
            self._last_closed_at[symbol] = open_ms
            msg = {
                "k": {
                    "s": symbol, "i": interval, "t": k[0],
                    "o": k[1], "h": k[2], "l": k[3], "c": k[4],
                    "v": k[5], "q": k[7], "x": True,
                }
            }
            try:
                self._on_kline_close(msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AllTick K线收盘回调异常: %s", exc)


# ---------------------------------------------------------------- 收盘时刻定时拉取（方案 D）
def _is_closed_row(k: list, now_ms: int, tolerance_ms: int | None = None) -> bool:
    """REST K线行是否已收盘（按 closeTime 与容差判断，供 JIT 准时抓取用）。"""
    try:
        close_ms = int(k[6])
    except (IndexError, TypeError, ValueError):
        return False
    tol = config.JIT_CLOSE_TOLERANCE_MS if tolerance_ms is None else tolerance_ms
    return close_ms <= now_ms - tol


def _fetch_clock_offset_ms() -> int:
    """服务器时钟 - 本机时钟（毫秒）；币安不可达时尝试 OKX（跨所标的）。"""
    try:
        server = fetch_server_time()
        if server is not None:
            return server - int(time.time() * 1000)
    except Exception:  # noqa: BLE001
        pass
    try:
        base = getattr(config, "OKX_REST_URL", "https://www.okx.com").rstrip("/")
        resp = get_session().get(base + "/api/v5/public/time", timeout=8,
                                 proxies=_proxies())
        resp.raise_for_status()
        data = resp.json().get("data") or []
        if data:
            return int(data[0]["ts"]) - int(time.time() * 1000)
    except Exception:  # noqa: BLE001
        pass
    return 0


def _okx_keepalive_once() -> None:
    """给 OKX 的 JIT REST 连接保温（15m 空闲会让 keep-alive 断开，冷连接多 1–2s）。"""
    try:
        base = getattr(config, "OKX_REST_URL", "https://www.okx.com").rstrip("/")
        get_session().get(base + "/api/v5/public/time", timeout=6, proxies=_proxies())
    except Exception:  # noqa: BLE001
        pass


def _schedule_wait_seconds(interval: str, now: float | None = None) -> float:
    """距下一次 JIT 取数的秒数：对齐 UTC 周期边界 + JIT_FETCH_DELAY_MS。

    JIT 不再等 close_safety_margin(5s)+SCHED_FETCH_DELAY_MS(2s)，而是收盘后
    ~250ms 就拉，用「服务器时间 + closeTime」判断是否已收盘，没收盘就短重试。
    """
    per_sec = INTERVAL_SECONDS.get(interval)
    if not per_sec:
        return 60.0
    now_ms = int((now if now is not None else time.time()) * 1000)
    per_ms = per_sec * 1000
    boundary = (now_ms // per_ms + 1) * per_ms
    target = boundary + int(getattr(config, "JIT_FETCH_DELAY_MS", 250))
    return max(0.3, (target - now_ms) / 1000.0)


class ScheduledKlineFeed:
    """按K线收盘时刻用 REST 定时拉取的实时数据源（方案 D）。

    适用：WebSocket @kline 推送被网络静默（本机 fstream 实测长期无消息）时，
    不再空转「判定掉线→补K线→重连」，而是睡到每根K线收盘之后（UTC 对齐的收盘
    时刻 + close_safety_margin + SCHED_FETCH_DELAY_MS）拉一次最近K线，只把新收盘
    的K线喂给引擎。

    请求量 ≈ 每小时 标的数 × (60/周期分钟)（15m 标的 4 次/小时），远低于 WS 兜底
    路径的「每 180s 一轮」；K线仍只喂一次，引擎复算次数不变。

    接口与 BinanceDataFeed / AllTickDataFeed 对齐，由 build_data_feed() 按
    config.DATA_FEED_MODE 选择。
    """

    def __init__(
        self,
        on_kline_close_callback: Callable[[dict], None],
        on_status_callback: Callable[[str, str], None] | None = None,
    ):
        self._on_kline_close = on_kline_close_callback
        self._on_status = on_status_callback
        self._symbols: list[str] = []
        self._interval: str | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # 每个 symbol 已喂过的最后一根收盘K线开盘时间(ms)，避免重复/回放
        self._last_closed_at: dict[str, int] = {}
        # 已被市场判定为永久不可用的标的（如已下架合约），不再每个收盘时刻重试
        self._permanent_fail: set[str] = set()
        # JIT：服务器时钟偏移（ms）与最近刷新时间；所有读写用 _state_lock 保护
        self._state_lock = threading.Lock()
        self._clock_offset_ms = 0
        self._clock_refreshed_at = 0.0
        self._keepalive_thread: threading.Thread | None = None

    # -------------------------------------------------- 对外接口（与其它数据源对齐）
    @property
    def symbols(self) -> list[str]:
        with self._lock:
            return list(self._symbols)

    @property
    def symbol(self) -> str | None:
        syms = self.symbols
        return syms[0] if syms else None

    @property
    def interval(self) -> str | None:
        return self._interval

    def subscribe_kline(self, symbols: str | list[str], interval: str) -> None:
        syms = [symbols] if isinstance(symbols, str) else list(symbols)
        syms = [s.upper() for s in syms if s]
        with self._lock:
            self._symbols = syms
            self._interval = interval
        logger.info("已登记定时拉取订阅: %s@%s", ",".join(syms), interval)
        self._emit_status("subscribed", f"{','.join(syms)}@{interval}")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._refresh_clock(force=True)
        self._thread = threading.Thread(
            target=self._run_loop, name="sched-main", daemon=True
        )
        self._thread.start()
        # 跨所标的（OKX）常态走 JIT，给 REST 连接保温以降低冷连接延迟
        if any(is_cross_exchange_symbol(s) for s in self.symbols):
            self._keepalive_thread = threading.Thread(
                target=self._keepalive_loop, name="jit-keepalive", daemon=True
            )
            self._keepalive_thread.start()
        logger.info("JIT 定时拉取数据源已启动")

    def stop(self) -> None:
        self._stop_event.set()
        logger.info("Binance REST 定时拉取数据源已停止")

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # -------------------------------------------------- 内部实现
    def _emit_status(self, status: str, detail: str = "") -> None:
        if self._on_status:
            try:
                self._on_status(status, detail)
            except Exception as exc:  # noqa: BLE001
                logger.warning("状态回调异常: %s", exc)

    def _status_detail(self) -> str:
        return f"JIT 定时抓取 | {'/'.join(self.symbols)}@{self._interval}"

    # -------------------------------------------------- JIT 时钟/保温
    def _refresh_clock(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._clock_refreshed_at < config.CLOCK_REFRESH_SECONDS:
            return
        with self._state_lock:
            if not force and now - self._clock_refreshed_at < config.CLOCK_REFRESH_SECONDS:
                return
            off = _fetch_clock_offset_ms()
            self._clock_offset_ms = off
            self._clock_refreshed_at = time.time()
        logger.debug("JIT 时钟校准: 本机+%s ms = 服务器时间", self._clock_offset_ms)

    def _now_ms(self) -> int:
        with self._state_lock:
            off = self._clock_offset_ms
        return int(time.time() * 1000) + off

    def _keepalive_loop(self) -> None:
        every = max(10, int(getattr(config, "OKX_KEEPALIVE_SECONDS", 30)))
        while not self._stop_event.is_set():
            self._stop_event.wait(every)
            if self._stop_event.is_set():
                break
            _okx_keepalive_once()

    def _expected_closed_open(self, interval: str, now_ms: int) -> int:
        """按当前时间推算「此刻应当已收盘」的最新一根K线的开盘时间(ms)。"""
        per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
        return (now_ms // per_ms) * per_ms - per_ms

    def _run_loop(self) -> None:
        self._emit_status("connected", self._status_detail())
        # 首次对齐：只登记基线，不回放历史（启动时 main 已 init_engine + backfill）
        try:
            self._tick(initial=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("定时拉取基线登记失败（不影响后续）: %s", exc)
        while not self._stop_event.is_set():
            wait = _schedule_wait_seconds(self._interval or "")
            # 分段睡，保证 stop() 能及时退出
            deadline = time.time() + wait
            while not self._stop_event.is_set():
                left = deadline - time.time()
                if left <= 0:
                    break
                self._stop_event.wait(min(left, 5.0))
            if self._stop_event.is_set():
                break
            try:
                self._tick(initial=False)
            except Exception as exc:  # noqa: BLE001
                logger.exception("定时拉取本轮异常（下个收盘时刻重试）: %s", exc)

    def _tick_symbols(self, symbols: list[str], interval: str,
                      initial: bool) -> None:
        """对指定标的做一轮 JIT：已由 WS 喂过最新收盘 K 线的标的自动跳过。"""
        self._refresh_clock()
        pending: list[str] = []
        for symbol in symbols:
            if symbol in self._permanent_fail:
                continue
            if not initial:
                # 若 WS 通道已把「此刻应已收盘」的最新一根喂过，就跳过这次 REST
                expected = self._expected_closed_open(interval, self._now_ms())
                with self._state_lock:
                    last = self._last_closed_at.get(symbol)
                if last is not None and last >= expected:
                    continue
            pending.append(symbol)

        def _run(symbol: str) -> None:
            try:
                self._fetch_symbol(symbol, interval, initial=initial)
            except PermanentFeedError as exc:
                # 如已下架/不属于该市场的标的：记住并停止重试（避免每个周期刷错）
                self._permanent_fail.add(symbol)
                logger.error("定时拉取 %s 永久失败（停止重试）: %s", symbol, exc)
            except Exception as exc:  # noqa: BLE001
                logger.warning("定时拉取 %s 失败（下个收盘时刻按缺口补齐）: %s", symbol, exc)

        # 多个 JIT 标的并行抓取（每个 REST 往返 ~0.3–1s，串行会叠加成 2–3s）
        if len(pending) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(pending))) as ex:
                list(ex.map(_run, pending))
        else:
            for s in pending:
                _run(s)

    def _tick(self, initial: bool) -> None:
        interval = self._interval
        if not interval:
            return
        self._tick_symbols(self.symbols, interval, initial)
        self._emit_status("connected", self._status_detail())

    def _gap_limit(self, symbol: str, interval: str, default: int = 2,
                   cap: int = 1000) -> int:
        """按「距上次已喂的收盘K线」反算这次该拉多少根（断流/休眠后一次补齐）。"""
        prev = self._last_closed_at.get(symbol)
        if not prev:
            return default
        per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
        gap = int((time.time() * 1000 - prev) // per_ms) + 2
        return max(default, min(cap, gap))

    def _feed_rows(self, symbol: str, interval: str, rows: list[list]) -> None:
        """把新收盘K线行按 WS 收盘帧同构喂给回调（去重 + 异常隔离）。"""
        fed = 0
        last_open = None
        for k in rows:
            open_ms = int(k[0])
            with self._state_lock:
                prev = self._last_closed_at.get(symbol)
                if prev is not None and open_ms <= prev:
                    continue
                self._last_closed_at[symbol] = open_ms
            last_open = open_ms
            msg = {
                "k": {
                    "s": symbol, "i": interval, "t": k[0],
                    "o": k[1], "h": k[2], "l": k[3], "c": k[4],
                    "v": k[5], "q": k[7], "x": True,
                }
            }
            try:
                self._on_kline_close(msg)
            except Exception as exc:  # noqa: BLE001
                logger.warning("定时拉取K线回调异常 %s: %s", symbol, exc)
            fed += 1
        if fed:
            logger.info(
                "定时拉取收盘K线: %s@%s 新增 %d 根（最后 %s）",
                symbol, interval, fed, _fmt_ms(last_open or 0),
            )

    def _fetch_symbol(self, symbol: str, interval: str, initial: bool = False) -> None:
        """JIT 抓取：收盘后 ~250ms 开始拉，用服务器时钟判断是否已收盘，未收盘短重试。"""
        with self._state_lock:
            last = self._last_closed_at.get(symbol)
        need = 2 if (initial or last is None) else self._gap_limit(symbol, interval)
        deadline = time.time() + max(0.5, config.JIT_MAX_WAIT_MS / 1000.0)
        while True:
            klines = fetch_klines(symbol, interval, max(2, need), retries=2)
            now_ms = self._now_ms()
            closed = [k for k in klines if _is_closed_row(k, now_ms)]
            if initial or last is None:
                # 首次启动：引擎已有历史，不回放；只登记最新已收盘K线为基线
                if closed:
                    open_ms = int(closed[-1][0])
                    with self._state_lock:
                        self._last_closed_at[symbol] = open_ms
                    logger.info(
                        "定时拉取基线: %s@%s 最新收盘K线 %s",
                        symbol, interval, _fmt_ms(open_ms),
                    )
                return
            new = [k for k in closed if int(k[0]) > last]
            if new:
                self._feed_rows(symbol, interval, new)
                return
            if time.time() >= deadline or self._stop_event.is_set():
                logger.debug(
                    "JIT 未在 %.1fs 内拿到已收盘K线: %s@%s（下个收盘时刻按缺口补齐）",
                    config.JIT_MAX_WAIT_MS / 1000.0, symbol, interval,
                )
                return
            self._stop_event.wait(max(0.05, config.JIT_RETRY_INTERVAL_MS / 1000.0))


class HybridKlineFeed(ScheduledKlineFeed):
    """WS 实时 + JIT 准时兜底（第 2 点：混合模式）。

    - WS：只订阅「非跨所标的」（币安 vision 推送可用），负责低延迟（实测收盘后 ~0.2s）。
    - JIT：每个收盘时刻用 REST 校验/补齐；WS 已喂过的标的直接跳过请求。
    - 去重：按 (symbol, 开盘时间) 记录已喂K线，两条通道不会重复触发。
    """

    def __init__(
        self,
        on_kline_close_callback: Callable[[dict], None],
        on_status_callback: Callable[[str, str], None] | None = None,
    ):
        super().__init__(on_kline_close_callback, on_status_callback)
        self._ws_feeds: list[BinanceDataFeed] = []

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        ws_symbols = [s for s in self.symbols if not is_cross_exchange_symbol(s)]
        if ws_symbols:
            primary = config.ws_base()
            bases = [primary]
            redundant = {
                s.strip()
                for s in str(getattr(config, "WS_REDUNDANT_INTERVALS", "")).split(",")
                if s.strip()
            }
            alt = config.ws_base_alt()
            if self._interval in redundant and alt and alt != primary:
                bases.append(alt)
            self._ws_feeds = []
            for base in bases:
                feed = BinanceDataFeed(
                    self._on_ws_closed, self._on_ws_status,
                    enable_watchdog=False, enable_rest_fallback=False,
                    ws_base=base,
                )
                feed.subscribe_kline(ws_symbols, self._interval or "")
                feed.start()
                self._ws_feeds.append(feed)
            if len(bases) > 1:
                logger.info("混合模式 WS 双通道: %s + %s", bases[0], bases[1])
        super().start()

    def stop(self) -> None:
        for feed in self._ws_feeds:
            feed.stop()
        self._ws_feeds = []
        super().stop()

    def _status_detail(self) -> str:
        ws_syms = [s for s in self.symbols if not is_cross_exchange_symbol(s)]
        rest_syms = [s for s in self.symbols if is_cross_exchange_symbol(s)]
        return (f"WS+JIT 混合 | WS: {'/'.join(ws_syms) or '无'} | "
                f"JIT: {'/'.join(rest_syms) or '全部'}@{self._interval}")

    def _on_ws_status(self, status: str, detail: str = "") -> None:
        # WS 只是加速通道：连接抖动不影响主状态（JIT 照常兜底），这里仅记录异常
        if status in ("error", "reconnect_exhausted"):
            logger.warning("混合模式 WS 通道异常: %s %s", status, detail)

    def _tick(self, initial: bool) -> None:
        """混合模式的 JIT：跨所标的立即拉；币安 WS 标的先给 WS 宽限期。

        旧实现统一在收盘 +250ms 就 REST 拉取。WS 收盘帧稍晚于 250ms 时，
        每个收盘边界都会对全部标的并发 REST（本机实测单次 2~8s），既产生
        重复 K 线，又挤占带宽、拖慢 WS 收盘帧和信号。这里跨所标的（没有
        WS）用后台线程立即拉；币安标的等到收盘后 JIT_WS_GRACE_MS 再检查，
        WS 已喂过就完全跳过 REST，仍未喂到才兜底。
        """
        interval = self._interval
        if not interval:
            return
        symbols = self.symbols
        cross = [s for s in symbols if is_cross_exchange_symbol(s)]
        ws_syms = [s for s in symbols if not is_cross_exchange_symbol(s)]
        # 跨所（OKX）REST 可能耗时数秒；与币安 WS 宽限期并行，避免慢的
        # 跨所请求吃掉宽限期、把币安标的的 JIT 兜底也一起拖后。
        cross_thread = None
        if initial or not ws_syms:
            self._tick_symbols(cross, interval, initial)
        elif cross:
            cross_thread = threading.Thread(
                target=self._tick_symbols,
                args=(cross, interval, initial),
                name=f"jit-cross-{interval}",
                daemon=True,
            )
            cross_thread.start()
        if not initial and ws_syms:
            grace_ms = max(0, int(getattr(config, "JIT_WS_GRACE_MS", 1500)))
            if grace_ms > 0:
                now_ms = int(time.time() * 1000)
                per_ms = INTERVAL_SECONDS.get(interval, 60) * 1000
                boundary = (now_ms // per_ms) * per_ms
                wait = (boundary + grace_ms - now_ms) / 1000.0
                if wait > 0:
                    self._stop_event.wait(wait)
        if ws_syms:
            self._tick_symbols(ws_syms, interval, initial)
        if cross_thread is not None:
            cross_thread.join(timeout=30)
        self._emit_status("connected", self._status_detail())

    def _on_ws_closed(self, msg: dict) -> None:
        """WS 收盘帧 → 去重 → 喂引擎（与 JIT 共用一个 last_closed 记录）。"""
        try:
            k = msg["k"]
            symbol = str(k["s"]).upper()
            interval = str(k["i"])
            open_ms = int(k["t"])
            closed = bool(k.get("x"))
        except (KeyError, TypeError, ValueError):
            return
        if not closed or interval != self._interval:
            return
        if is_cross_exchange_symbol(symbol):
            return
        with self._state_lock:
            prev = self._last_closed_at.get(symbol)
            if prev is not None and open_ms <= prev:
                return
            self._last_closed_at[symbol] = open_ms
        try:
            self._on_kline_close(msg)
            logger.info("WS 收盘K线: %s@%s（%s）", symbol, interval, _fmt_ms(open_ms))
        except Exception as exc:  # noqa: BLE001
            logger.warning("WS 收盘K线回调异常 %s: %s", symbol, exc)


def _fmt_ms(ms: int) -> str:
    """把 epoch 毫秒格式化为 UTC 字符串（仅用于日志）。"""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except Exception:  # noqa: BLE001
        return str(ms)


def build_data_feed(
    on_kline_close_callback: Callable[[dict], None],
    on_status_callback: Callable[[str, str], None] | None = None,
):
    """按 config.DATA_PROVIDER / DATA_FEED_MODE 返回对应的实时数据源实例。"""
    if config.is_alltick():
        return AllTickDataFeed(on_kline_close_callback, on_status_callback)
    mode = getattr(config, "DATA_FEED_MODE", "ws")
    if mode == "hybrid":
        logger.info("数据源模式: WS+JIT 混合（DATA_FEED_MODE=hybrid）")
        return HybridKlineFeed(on_kline_close_callback, on_status_callback)
    if mode == "sched":
        logger.info("数据源模式: JIT 准时抓取（DATA_FEED_MODE=sched）")
        return ScheduledKlineFeed(on_kline_close_callback, on_status_callback)
    if mode != "ws":
        logger.warning("未知 DATA_FEED_MODE=%r，回退 WebSocket 模式", mode)
    return BinanceDataFeed(on_kline_close_callback, on_status_callback)
