"""引擎缓存池 + K线快照缓存：{(symbol, interval) → 引擎 / 已收盘K线}。

口径（**与面板完全一致**）：
    取 `config.CHART_COMPUTE_BARS` 根（默认 5000，**不是** `HISTORY_LIMIT`=500）
    → `engine_factory.compute_window` → `engine_factory.build_engine_from_bars`。
⚠️ 踩过的坑：初版用 `HISTORY_LIMIT`(500) → 引擎只吃 499 根 → 与面板不一致。见 DECISIONS D7。

**P6 起：K线与引擎共用同一份快照**（`get_bars`）。此前 `/api/klines` 与 `/api/structures`
各自抓一次数（共 10 次分页请求），两次快照可能相差一根K线 → 结构端点会落到已加载K线之外
（前端画不出来，形似"笔断掉"）。共用快照后：
  · 请求数减半（5 次而非 10 次）；
  · 前端拿到的**K线与结构严格同源**，不会再错位。

并发：每个 (symbol, interval) 一把 **RLock**（`get_engine` 内会重入 `get_bars`）。
实时：`update_with_bar` 增量喂引擎，并同步维护 K线快照（按 compute_limit 截尾，防无界增长）。
"""
from __future__ import annotations

import os
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any

import config
import engine_factory
from intervals import INTERVAL_SECONDS
from logger import get_logger

from . import serialize

logger = get_logger("chartapi.service")

# 缓存存活时间（秒）：期内重复请求直接复用，避免每次点"加载"都打一次网络。
# 2026-11-12 验收整改（performance）：
#   · 旧值固定 15s 在 15m/30m/4h 图上意味着 TTL 内只复用 15s，之后第一个请求要全量重拉
#     5000 根（冷 2.3–3.7s）；
#   · 2026-11-16 R54：H5 已接 /ws 收盘增量更新；HTTP 缓存改为“半周期”兜底
#     （周期 × 0.5，夹在 15–60s），避免 15m/5m 图在 TTL 120s 内明显落后；
#   · 缓存键数上限 32，按 fetched_at/built_at 淘汰最旧，避免手机长跑内存无界增长。
_DEFAULT_TTL_S = 15.0
_MIN_TTL_S = 15.0
_MAX_TTL_S = 60.0
_CACHE_MAX_KEYS = 32


def _ttl_for(interval: str) -> float:
    """按K线周期估算缓存 TTL（秒）。未知周期回退 15s。"""
    sec = int(INTERVAL_SECONDS.get(interval, 0) or 0)
    if sec <= 0:
        return _DEFAULT_TTL_S
    return max(_MIN_TTL_S, min(_MAX_TTL_S, sec * 0.5))


def _evict_caches() -> None:
    """缓存超过上限时按最后访问时间淘汰最旧 key（bars/engine/locks 一起清）。"""
    with _guard:
        keys = set(_bars_cache) | set(_engine_cache)
        if len(keys) <= _CACHE_MAX_KEYS:
            return
        def _age(k: tuple[str, str]) -> float:
            be = _bars_cache.get(k)
            ee = _engine_cache.get(k)
            return max(be.fetched_at if be else 0.0,
                       ee.built_at if ee else 0.0)
        for key in sorted(keys, key=_age)[:len(keys) - _CACHE_MAX_KEYS]:
            _bars_cache.pop(key, None)
            _engine_cache.pop(key, None)
            _locks.pop(key, None)


def compute_limit() -> int:
    """引擎输入深度（＝面板同口径）。

    取 `CHART_COMPUTE_BARS` 而非 `HISTORY_LIMIT`：后者是监控进程的口径（500），
    面板与 chartapi 都用前者（默认 5000），否则笔/段/中枢数量对不上。
    """
    return int(getattr(config, "CHART_COMPUTE_BARS", 5000) or 5000)


@dataclass
class _BarsEntry:
    bars: list
    fetched_at: float


@dataclass
class _EngineEntry:
    engine: Any
    built_at: float


_bars_cache: dict[tuple[str, str], _BarsEntry] = {}
_engine_cache: dict[tuple[str, str], _EngineEntry] = {}
_locks: dict[tuple[str, str], threading.RLock] = {}
_guard = threading.Lock()


def _lock_for(key: tuple[str, str]) -> threading.RLock:
    with _guard:
        lk = _locks.get(key)
        if lk is None:
            lk = _locks[key] = threading.RLock()      # 可重入：get_engine → get_bars
        return lk


# ---------------------------------------------------------------- 刷新状态
# **single-flight**：同一 (symbol, interval) 同时只允许一个"全量刷新"在跑。
#   · 冷路径（缓存没有）→ 后来的请求等待这次刷新，共享结果（避免重复 5 次分页）；
#   · 热路径（缓存过期）→ 直接返回旧快照（SWR），只登记一次后台刷新。
# 事件登记放在 `_guard` 内保证原子；完成时 set() 唤醒所有等待者。
_REFRESHING: dict[tuple[str, str], threading.Event] = {}

# 轻量计数器：只用于 /api/health 观测（验收要求"单飞可验证"，不参与业务判定）。
_STATS: dict[str, int] = {
    "snapshot_fetches": 0,   # 真正发生的 K线全量拉取次数（网络）
    "engine_builds": 0,      # 引擎重建次数
    "singleflight_waits": 0,  # 并发请求共享前一次刷新（避免的重复拉取）
    "swr_returns": 0,        # 返回旧快照并后台刷新的次数
    "live_fetches": 0,       # live 未收盘K线的网络探活次数
    "live_cache_hits": 0,    # live 探活命中短缓存
}
_STATS_LOCK = threading.Lock()
# 按 key 的 K线全量拉取次数：用于验证单飞（同一 key 并发只应 +1）
_STATS_BY_KEY: dict[str, int] = {}


def _bump(name: str, n: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[name] = _STATS.get(name, 0) + n


def _bump_key(symbol: str, interval: str) -> None:
    key = f"{symbol.upper()}@{interval}"
    with _STATS_LOCK:
        _STATS_BY_KEY[key] = _STATS_BY_KEY.get(key, 0) + 1


def stats() -> dict:
    with _STATS_LOCK:
        out = dict(_STATS)
        out["snapshot_fetches_by_key"] = dict(_STATS_BY_KEY)
    return out

# 预热状态（/api/health → warm 字段；仅观测用，不参与业务判定）
_WARM: dict[str, Any] = {
    "enabled": True,
    "running": False,
    "total": 0,
    "done": 0,
    "errors": 0,
    "keys": [],
    "started_at": None,
    "finished_at": None,
    "reason": "",
}


def _is_fresh(stamp: float | None, ttl: float) -> bool:
    return stamp is not None and (time.monotonic() - stamp) < ttl


def _begin_refresh(key: tuple[str, str]) -> threading.Event | None:
    """登记一次刷新：返回 Event 表示"我是 owner"；None 表示同 key 已有人在刷。"""
    with _guard:
        if key in _REFRESHING:
            return None
        ev = threading.Event()
        _REFRESHING[key] = ev
        return ev


def _end_refresh(key: tuple[str, str], ev: threading.Event) -> None:
    with _guard:
        if _REFRESHING.get(key) is ev:
            _REFRESHING.pop(key, None)
    ev.set()


def _wait_inflight(key: tuple[str, str], timeout: float = 60.0) -> None:
    with _guard:
        ev = _REFRESHING.get(key)
    if ev is not None:
        ev.wait(timeout)


def _fetch_bars(symbol: str, interval: str) -> list:
    """全量拉取（5 次分页，唯一网络入口）。异常向上抛，由调用方决定是否吞掉。"""
    return engine_factory.fetch_bars(
        symbol, interval, limit=compute_limit(), timeout=15, retries=2)


def _do_refresh(symbol: str, interval: str, ttl: float, *,
                want_engine: bool, force: bool,
                raise_errors: bool) -> bool:
    """执行一次刷新（**调用方必须已通过 `_begin_refresh` 持有 owner**）。

    - K线：只有"没有缓存 / 已过期 / force"才全量拉；
    - 引擎：want_engine 或已有引擎缓存时，按 built_at 超过 ttl 重建
      （引擎构建实测 10–20ms；顺带修掉「K线刷了但引擎还是旧快照」的隐患）。
    """
    sym, iv = symbol.upper(), interval
    key = (sym, iv)
    try:
        bars_entry = _bars_cache.get(key)
        if force or bars_entry is None or not _is_fresh(bars_entry.fetched_at, ttl):
            bars = _fetch_bars(sym, iv)
            _bump("snapshot_fetches")
            _bump_key(sym, iv)
            # ⚠️ `fetched_at` 必须记在**取数之后**。旧版记在取数之前：5 次分页在慢网络下
            # 实测可耗 20~50s（> TTL 15s），于是写进缓存的条目**一出生就已过期** →
            # 每个请求都重拉全量（实测 `/api/segpoints` wall 52s 而回放只占 1.15s）。
            with _lock_for(key):
                _bars_cache[key] = _BarsEntry(bars=bars, fetched_at=time.monotonic())
            logger.info("chartapi K线快照更新: %s %s（%d 根，ttl=%.0fs）",
                        sym, iv, len(bars), ttl)
            bars_entry = _bars_cache.get(key)

        if (want_engine or key in _engine_cache) and bars_entry is not None:
            ent = _engine_cache.get(key)
            if force or ent is None or not _is_fresh(ent.built_at, ttl):
                win = engine_factory.compute_window(bars_entry.bars)
                engine = engine_factory.build_engine_from_bars(sym, iv, win)
                _bump("engine_builds")
                # 同 K线：`built_at` 记在**构建完成之后**（取数可能长达数十秒，
                # 记在之前会让缓存条目一出生就过期 → 每请求全量重建）。
                with _lock_for(key):
                    _engine_cache[key] = _EngineEntry(
                        engine=engine, built_at=time.monotonic())
        _evict_caches()
        return True
    except Exception as exc:  # noqa: BLE001  后台路径不能把线程打崩
        logger.warning("chartapi 刷新失败 %s@%s: %s", sym, iv, exc)
        if raise_errors:
            raise
        return False


def _refresh_key(symbol: str, interval: str, ttl: float, *,
                 want_engine: bool, force: bool = False,
                 raise_errors: bool = False, _retry: bool = True) -> bool:
    """刷新一条 key；同 key 并发时共享一次刷新（single-flight）。"""
    sym, iv = symbol.upper(), interval
    key = (sym, iv)
    ev = _begin_refresh(key)
    if ev is None:
        # 已有刷新在飞：等它完成再共享结果
        _bump("singleflight_waits")
        _wait_inflight(key)
        if _bars_cache.get(key) is not None:
            return True
        if not raise_errors or not _retry:
            if raise_errors:
                raise engine_factory.DataFeedError(
                    f"{sym}@{iv} 快照刷新等待超时（已有刷新失败）")
            return False
        # 对方失败且没写缓存：自己再抢一次
        return _refresh_key(sym, iv, ttl, want_engine=want_engine, force=force,
                            raise_errors=raise_errors, _retry=False)
    try:
        return _do_refresh(sym, iv, ttl, want_engine=want_engine,
                           force=force, raise_errors=raise_errors)
    finally:
        _end_refresh(key, ev)


def _refresh_async(symbol: str, interval: str, ttl: float, *,
                   want_engine: bool) -> bool:
    """SWR 的后台刷新：**立即返回**，同 key 只登记一次。返回是否真正排上了任务。"""
    sym, iv = symbol.upper(), interval
    key = (sym, iv)
    ev = _begin_refresh(key)
    if ev is None:
        return False
    def _run() -> None:
        try:
            _do_refresh(sym, iv, ttl, want_engine=want_engine,
                        force=False, raise_errors=False)
        finally:
            _end_refresh(key, ev)
    threading.Thread(target=_run, name=f"chartapi-refresh-{sym}-{iv}",
                     daemon=True).start()
    return True


def get_bars(symbol: str, interval: str, *, refresh: bool = False,
             ttl: float | None = None) -> list:
    """取（未过期则复用）**已收盘** K 线（RawBar 列表）。

    K线接口与引擎共用本快照 —— 两端口必须看到同一批K线。
    缓存过期时**先返回旧快照**（stale-while-revalidate），后台只刷新一次；
    完全没有快照时才阻塞（并与其他并发请求共享同一次刷新）。
    """
    sym = symbol.upper()
    key = (sym, interval)
    ttl = _ttl_for(interval) if ttl is None else float(ttl)
    if not refresh:
        entry = _bars_cache.get(key)
        if entry is not None:
            if _is_fresh(entry.fetched_at, ttl):
                return entry.bars
            # SWR：旧数据先给前端，后台刷新一次（不阻塞本次请求）
            _bump("swr_returns")
            _refresh_async(sym, interval, ttl, want_engine=key in _engine_cache)
            return entry.bars
    _refresh_key(sym, interval, ttl, want_engine=key in _engine_cache,
                 force=refresh, raise_errors=True)
    entry = _bars_cache.get(key)
    if entry is None:
        raise engine_factory.DataFeedError(f"{sym}@{interval} 无可用K线快照")
    return entry.bars


def get_engine(symbol: str, interval: str, *, refresh: bool = False,
               ttl: float | None = None):
    """取（未过期则复用）或构建引擎。K线来自同一份快照（见 `get_bars`）。

    与 `get_bars` 同样的 SWR 语义：引擎过期时先返回旧引擎（页面秒开），
    后台刷新 K线 + 重建引擎；完全没引擎时才阻塞（single-flight 共享）。
    """
    sym = symbol.upper()
    key = (sym, interval)
    ttl = _ttl_for(interval) if ttl is None else float(ttl)
    if not refresh:
        entry = _engine_cache.get(key)
        if entry is not None:
            if _is_fresh(entry.built_at, ttl):
                return entry.engine
            _bump("swr_returns")
            _refresh_async(sym, interval, ttl, want_engine=True)
            return entry.engine
    _refresh_key(sym, interval, ttl, want_engine=True,
                 force=refresh, raise_errors=True)
    entry = _engine_cache.get(key)
    if entry is None:
        raise engine_factory.DataFeedError(f"{sym}@{interval} 引擎不可用")
    return entry.engine


# live 未收盘K线短缓存：一次网络探活 ~0.3–15s（弱网），而页面 5s 轮询一次；
# 缓存 3s 可把 `/api/klines` 的重复请求从"每次 1 次网络"降到"每 3s 至多 1 次"，
# 且未收盘蜡烛最多晚 3s —— 对图表显示无感（不计入引擎/信号）。
_LIVE_TTL_S = float(os.getenv("CHARTAPI_LIVE_TTL_S", "3") or 3)
_LIVE_CACHE: dict[tuple[str, str], tuple[float, dict | None]] = {}


def fetch_live_bar(symbol: str, interval: str) -> dict | None:
    """轻量探活**未收盘**那一根（只画不入引擎）。

    只抓最后 2 根（1 次请求），不走大快照 —— 让实时蜡烛的成本降到最低。
    已收盘则返回 None（收盘价已在快照里）。带 3s 短缓存（`CHARTAPI_LIVE_TTL_S`）。
    """
    sym, iv = symbol.upper(), interval
    key = (sym, iv)
    now = time.monotonic()
    hit = _LIVE_CACHE.get(key)
    if hit is not None and (now - hit[0]) < _LIVE_TTL_S:
        _bump("live_cache_hits")
        return hit[1]
    try:
        import data_feed
        rows = data_feed.fetch_klines(sym, iv, limit=2, timeout=8, retries=1)
        _bump("live_fetches")
    except Exception as exc:  # noqa: BLE001
        logger.debug("live 探活失败 %s@%s: %s", sym, iv, exc)
        return None
    if not rows:
        _LIVE_CACHE[key] = (time.monotonic(), None)
        return None
    last = rows[-1]
    try:
        import data_feed
        if data_feed.is_kline_closed(last):
            _LIVE_CACHE[key] = (time.monotonic(), None)
            return None
        bar = {
            "t": int(last[0]) // 1000,
            "o": float(last[1]), "h": float(last[2]),
            "l": float(last[3]), "c": float(last[4]), "v": float(last[5]),
        }
        _LIVE_CACHE[key] = (time.monotonic(), bar)
        return bar
    except (IndexError, TypeError, ValueError):
        return None


def update_with_bar(symbol: str, interval: str, bar) -> int | None:
    """把收盘K线**增量**喂进缓存引擎（并同步 K线快照），返回新的 rev。

    由 `chartapi.live` 在每根K线收盘时调用（feed 线程）。无缓存引擎则返回 None。

    同时刷新 `built_at`：否则 TTL 到期后一次 HTTP 请求就会触发**全量重建**
    （5 次分页往返），实时场景下不可接受。
    """
    sym, iv = symbol.upper(), interval
    key = (sym, iv)
    with _lock_for(key):
        # ① K线快照：追加 + 按 compute_limit 截尾（防长期运行无界增长）
        bars_entry = _bars_cache.get(key)
        if bars_entry is not None and (not bars_entry.bars
                                       or bar.dt > bars_entry.bars[-1].dt):
            bars_entry.bars.append(bar)
            lim = compute_limit()
            if len(bars_entry.bars) > lim:
                bars_entry.bars = bars_entry.bars[-lim:]
            bars_entry.fetched_at = time.monotonic()
        # ② 引擎增量更新
        entry = _engine_cache.get(key)
        if entry is None:
            return None
        try:
            entry.engine.update(bar)
        except Exception as exc:  # noqa: BLE001
            logger.warning("引擎增量更新失败 %s@%s: %s", sym, iv, exc)
            return None
        entry.built_at = time.monotonic()
        return serialize.rev_of(entry.engine)


def invalidate(symbol: str | None = None, interval: str | None = None) -> None:
    """清缓存（引擎 + K线快照）：给 symbol+interval 清单条；symbol=None 清全部。"""
    with _guard:
        if symbol is None:
            _engine_cache.clear()
            _bars_cache.clear()
            _locks.clear()
            return
        key = (symbol.upper(), interval or "")
        _engine_cache.pop(key, None)
        _bars_cache.pop(key, None)
        _locks.pop(key, None)


def cached_keys() -> list[tuple[str, str]]:
    """当前已缓存的 (symbol, interval) 列表（自检/运维用）。"""
    return sorted(_engine_cache.keys())


def cache_status() -> dict:
    """缓存概况（/api/health 用）。"""
    with _guard:
        keys = sorted(set(_bars_cache) | set(_engine_cache))
        refreshing = sorted(_REFRESHING.keys())
    return {
        "bars": [list(k) for k in sorted(_bars_cache)],
        "engines": [list(k) for k in sorted(_engine_cache)],
        "keys": [list(k) for k in keys],
        # 正在后台刷新/预热的 key（single-flight 可观测性）
        "refreshing": [list(k) for k in refreshing],
        "stats": stats(),
    }


# ---------------------------------------------------------------- 启动预热
# 冷启动首访 `/api/klines` 实测 2.3–7.8s（5000 根 × 5 次分页 + 引擎构建）。
# 启动后由这里在**后台**（延迟 0.8s、2 个 worker、最多 8 个组合）把当前监控组合
# 预热进缓存；就绪不受影响，预热完成前请求走原有冷/热路径，行为不变。
_WARM_MAX_KEYS = 8
_WARM_WORKERS = 2


def warm_targets(limit: int = _WARM_MAX_KEYS) -> list[tuple[str, str]]:
    """当前启用的监控组合（从 SQLite 读，**只读**）；读不到就返回空表。"""
    try:
        import storage  # 延迟导入：服务层默认不依赖 DB，读失败不影响服务
        rows = storage.get_enabled_interval_targets()
    except Exception as exc:  # noqa: BLE001
        logger.warning("预热读取监控组合失败（跳过预热）: %s", exc)
        return []
    keys: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows or []:
        try:
            sym = str(row.get("symbol") or "").strip().upper()
            iv = str(row.get("interval") or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not sym or not iv or (sym, iv) in seen:
            continue
        seen.add((sym, iv))
        keys.append((sym, iv))
        if len(keys) >= max(1, int(limit)):
            break
    return keys


def start_warmup(*, limit: int = _WARM_MAX_KEYS, workers: int = _WARM_WORKERS,
                 delay_s: float = 0.8) -> None:
    """后台预热（非阻塞，可重复调用；CHARTAPI_WARM=0 可关闭）。"""
    enabled = (os.getenv("CHARTAPI_WARM", "1").strip().lower()
               not in ("0", "false", "off", "no"))
    _WARM["enabled"] = enabled
    if not enabled:
        _WARM["reason"] = "disabled by CHARTAPI_WARM"
        logger.info("chartapi 预热已关闭（CHARTAPI_WARM=0）")
        return
    if _WARM["running"]:
        return
    _WARM.update(running=True, total=0, done=0, errors=0, keys=[],
                 started_at=time.time(), finished_at=None, reason="")

    def _orchestrate() -> None:
        try:
            # 先让 uvicorn 绑定端口、lifespan 走完 —— 预热绝不影响"服务就绪"
            time.sleep(max(0.0, float(delay_s)))
            keys = warm_targets(limit)
            _WARM["total"] = len(keys)
            _WARM["keys"] = [list(k) for k in keys]
            if not keys:
                _WARM["reason"] = "no targets"
                return
            tasks: queue.Queue = queue.Queue()
            for key in keys:
                tasks.put(key)
            counter_lock = threading.Lock()

            def _worker() -> None:
                while True:
                    try:
                        sym, iv = tasks.get_nowait()
                    except queue.Empty:
                        return
                    ok = False
                    try:
                        ok = _refresh_key(sym, iv, _ttl_for(iv), want_engine=True)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("预热失败 %s@%s: %s", sym, iv, exc)
                    with counter_lock:
                        if ok:
                            _WARM["done"] += 1
                        else:
                            _WARM["errors"] += 1

            pool = [threading.Thread(target=_worker, name=f"chartapi-warm-{i}",
                                     daemon=True)
                    for i in range(max(1, int(workers)))]
            for t in pool:
                t.start()
            for t in pool:
                t.join()
            logger.info("chartapi 预热完成：%d/%d 个组合（失败 %d）",
                        _WARM["done"], _WARM["total"], _WARM["errors"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("chartapi 预热异常: %s", exc)
            _WARM["reason"] = str(exc)
        finally:
            _WARM["running"] = False
            _WARM["finished_at"] = time.time()

    threading.Thread(target=_orchestrate, name="chartapi-warm",
                     daemon=True).start()


def warm_status() -> dict:
    """预热进度（/api/health 用）。"""
    with _guard:
        st = dict(_WARM)
    started = st.get("started_at")
    finished = st.get("finished_at")
    if started:
        st["duration_s"] = round((finished or time.time()) - started, 1)
    else:
        st["duration_s"] = None
    return st
