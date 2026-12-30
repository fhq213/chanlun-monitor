"""实时推送（P3）：订阅 Binance K 线 WS，收盘即更新引擎并广播。

数据流：
    Binance WS ──(仅收盘K线)──► BinanceDataFeed 回调（feed 线程）
        ├─ service.update_with_bar()  增量喂引擎，返回新 rev
        └─ call_soon_threadsafe 投递 ──► asyncio 队列 ──► LiveHub._pump ──► 各 WS 客户端

设计要点：
- `BinanceDataFeed._on_message` **只对已收盘K线触发回调**（`if not k.get("x"): return`），
  天然满足「K 线收盘才更新结构」，无需另设判据。
- 回调在 feed 自己的线程执行；跨线程投递统一用 `loop.call_soon_threadsafe`。
- 广播按客户端订阅集合 (symbol, interval) 精确路由。
- 结构变化**只推 rev**（不回传整包）：前端发现 rev 变了再拉 `/api/structures`
  （此时命中的是已被实时更新的缓存引擎，**无网络往返**）。
"""
from __future__ import annotations

import asyncio
import calendar
import contextlib
import json
import threading
from dataclasses import dataclass
from typing import Any

import data_feed
from logger import get_logger

from . import service

logger = get_logger("chartapi.live")


def _bar_dict(bar) -> dict:
    """RawBar → 前端 bar 字典（时间 = Unix 秒 UTC）。"""
    return {
        "t": int(calendar.timegm(bar.dt.timetuple())),
        "o": float(bar.open),
        "h": float(bar.high),
        "l": float(bar.low),
        "c": float(bar.close),
        "v": float(bar.vol),
    }


@dataclass
class _FeedEntry:
    feed: Any
    subscribers: int = 0


class _Client:
    """一个 WebSocket 连接 + 它的订阅集合。"""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.subs: set[tuple[str, str]] = set()
        self._send_lock = asyncio.Lock()

    async def send(self, msg: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(msg, ensure_ascii=False))


class LiveHub:
    """管理 (symbol, interval) 的实时订阅与广播。"""

    def __init__(self) -> None:
        self._feeds: dict[tuple[str, str], _FeedEntry] = {}
        self._clients: set[_Client] = set()
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._pump_task: asyncio.Task | None = None

    # ------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._pump_task = asyncio.create_task(self._pump())
        logger.info("LiveHub 已启动")

    async def stop(self) -> None:
        if self._pump_task is not None:
            self._pump_task.cancel()
            self._pump_task = None
        with self._lock:
            for ent in self._feeds.values():
                with contextlib.suppress(Exception):
                    ent.feed.stop()
            self._feeds.clear()
        self._clients.clear()
        logger.info("LiveHub 已停止")

    # ------------------------------------------------------------ 客户端
    async def register(self, ws: Any) -> _Client:
        c = _Client(ws)
        self._clients.add(c)
        return c

    async def unregister(self, c: _Client) -> None:
        self._clients.discard(c)
        for key in list(c.subs):
            self._release(key)
        c.subs.clear()

    async def subscribe(self, c: _Client, symbol: str, interval: str) -> None:
        sym = symbol.upper()
        key = (sym, interval)
        if key in c.subs:
            return
        self._ensure_feed(key)
        c.subs.add(key)
        await c.send({"type": "subscribed", "symbol": sym, "interval": interval})

    async def unsubscribe(self, c: _Client, symbol: str, interval: str) -> None:
        key = (symbol.upper(), interval)
        if key in c.subs:
            c.subs.discard(key)
            self._release(key)

    # ------------------------------------------------------------ feed 管理
    def _ensure_feed(self, key: tuple[str, str]) -> None:
        with self._lock:
            ent = self._feeds.get(key)
            if ent is None:
                sym, iv = key
                feed = data_feed.build_data_feed(
                    lambda msg, k=key: self._on_bar_close(k, msg),
                    lambda st, detail="", k=key: self._on_status(k, st, detail),
                )
                feed.subscribe_kline(sym, iv)
                feed.start()
                ent = _FeedEntry(feed=feed)
                self._feeds[key] = ent
                logger.info("实时订阅已建立: %s@%s", sym, iv)
            ent.subscribers += 1

    def _release(self, key: tuple[str, str]) -> None:
        with self._lock:
            ent = self._feeds.get(key)
            if ent is None:
                return
            ent.subscribers -= 1
            if ent.subscribers <= 0:
                with contextlib.suppress(Exception):
                    ent.feed.stop()
                self._feeds.pop(key, None)
                logger.info("实时订阅已释放: %s@%s", key[0], key[1])

    # ------------------------------------------------------------ 回调（feed 线程）
    def _on_bar_close(self, key: tuple[str, str], msg: dict) -> None:
        sym, iv = key
        try:
            bar = data_feed.kline_msg_to_raw_bar(msg, sym, iv)
        except Exception as exc:  # noqa: BLE001
            logger.warning("实时K线解析失败 %s@%s: %s", sym, iv, exc)
            return
        if bar is None:
            # 数值非法（NaN / 非正价格 / high<low …）；data_feed 侧已记 warning。
            return
        try:
            rev = service.update_with_bar(sym, iv, bar)
        except Exception as exc:  # noqa: BLE001
            logger.warning("实时引擎更新失败 %s@%s: %s", sym, iv, exc)
            rev = None
        self._emit({"type": "kline", "symbol": sym, "interval": iv,
                    "bar": _bar_dict(bar), "closed": True})
        if rev is not None:
            self._emit({"type": "structure", "symbol": sym, "interval": iv,
                        "rev": rev})

    def _on_status(self, key: tuple[str, str], status: str, detail: str = "") -> None:
        self._emit({"type": "status", "symbol": key[0], "interval": key[1],
                    "feed": status, "detail": detail})

    def _emit(self, msg: dict) -> None:
        loop, q = self._loop, self._queue
        if loop is None or q is None:
            return
        with contextlib.suppress(RuntimeError):   # 事件循环已关闭
            loop.call_soon_threadsafe(q.put_nowait, msg)

    # ------------------------------------------------------------ 广播
    async def _pump(self) -> None:
        assert self._queue is not None
        while True:
            msg = await self._queue.get()
            key = (msg.get("symbol"), msg.get("interval"))
            dead: list[_Client] = []
            for c in list(self._clients):
                if key in c.subs:
                    try:
                        await c.send(msg)
                    except Exception:  # noqa: BLE001
                        dead.append(c)
            for c in dead:
                await self.unregister(c)

    # ------------------------------------------------------------ 自检
    def status(self) -> dict:
        """当前订阅与连接概况（/api/health 用）。"""
        with self._lock:
            feeds = [
                {"symbol": k[0], "interval": k[1],
                 "subscribers": e.subscribers, "alive": bool(e.feed.is_alive())}
                for k, e in self._feeds.items()
            ]
        return {"clients": len(self._clients), "feeds": feeds}


live = LiveHub()
