"""chartapi 应用入口。

已实现：
  P0：/api/health、/api/klines（+ /api/meta）与静态前端托管。
  P1：/api/structures（复用引擎，见 serialize/service）。
  P3：/ws 实时推送（收盘K线 → 引擎增量 → 广播 kline/structure/status）。
  P6：/api/klines 与 /api/structures **共用同一份K线快照**（消除重复抓取与"两次快照差一根"）；
      /api/signals（读 SQLite 历史信号 + 作废判定复算）。
  P7：/api/segpoints（**段级历史买卖点**：逐根回放，双档 tail/full + 后台补全量 + 落盘缓存）
      —— 段点是面板回放产物，DB 里没有，故必须单独回放；见 segpoints 模块头注释。

设计铁律（见方案 §2）：
- 只读：不写库、不回写引擎判定逻辑（实时只做 `engine.update`，与监控进程同 API）。
- 前端直连本服务，不经 Streamlit 回传。
- 时间统一 naive UTC；传输用 Unix 秒（整数）。
- **引擎输入深度 = CHART_COMPUTE_BARS（与面板同口径）**，见 service.compute_limit()。
"""
from __future__ import annotations

import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

import config
import data_feed
import intervals

from . import __version__, segpoints, serialize, service
from . import live as live_mod
from . import mobile as mobile_mod
from . import mobile_quant as mobile_quant_mod
from . import symbols_api as symbols_mod

_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = _ROOT / "frontend"
# 移动端 H5（R18）。与桌面前端**同源同进程**：手机上少起一个服务，
# 也不用给 chartapi 加 CORS 中间件。
MOBILE_DIR = _ROOT / "frontend-mobile"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动/停止实时中枢（LiveHub 需要事件循环，故放在 lifespan 里）。"""
    # 预热 SQLite 长连接：首次 _connect() 在 Windows 上要跑 icacls 收紧目录 ACL
    # （实测 240ms），放到启动期，避免用户第一次打开手机页面就卡半秒。
    mobile_mod.warm()
    # 启动后**后台**预热当前监控组合（CHARTAPI_WARM=0 可关）；不阻塞服务就绪。
    try:
        service.start_warmup()
    except Exception as exc:  # noqa: BLE001  预热失败绝不能影响服务可用性
        print(f"[chartapi] 预热启动失败（忽略）: {exc}")
    await live_mod.live.start()
    try:
        yield
    finally:
        await live_mod.live.stop()


app = FastAPI(title="chanlun-monitor chartapi", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def _log_slow_api(request, call_next):
    """R92：>3s 的 API 请求记 WARNING（性能审计入口，只记不拦）。"""
    import time as _t
    t0 = _t.perf_counter()
    resp = await call_next(request)
    dt = _t.perf_counter() - t0
    if dt > 3.0 and request.url.path.startswith("/api/"):
        import logging
        logging.getLogger("chartapi.slow").warning(
            "慢请求 %s?%s %.1fs", request.url.path, request.url.query, dt)
    return resp


@app.middleware("http")
async def _reset_legacy_app_shell(request, call_next):
    """2026-11-15 R47：旧「缠论监测」WebView 外壳固定加载 /m/?v=16。

    这个查询串会把旧 Service Worker/外壳缓存带回来；直接把它导向 reset.html，
    由页面注销旧 SW、清 cache 后进入最新 /m/。只针对这一条旧入口，不影响正常 URL。
    """
    if request.url.path == "/m/" and request.query_params.get("v") == "16":
        return RedirectResponse(url="/m/reset.html", status_code=302)
    return await call_next(request)


@app.middleware("http")
async def _no_cache_mobile(request, call_next):
    """手机页外壳禁止 HTTP 缓存：改版后 WebView 不拿旧 JS/CSS。"""
    response = await call_next(request)
    if request.url.path.startswith("/m") or request.url.path.startswith("/m2") or request.url.path.startswith("/m3"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

# ---------------------------------------------------------------- 可选鉴权
# `CHARTAPI_TOKEN` 默认空 = 不启用（完全兼容旧行为）。启用后：
#   · 除 `/api/health` 外所有 `/api/*` 必须带 `X-Chanlun-Token`（或 `?token=`，
#     给不能自定义头的 EventSource/SSE 用）；
#   · 默认空配置下 dsh-go 插件、H5、现有脚本行为不变。
def _api_token() -> str:
    return (os.getenv("CHARTAPI_TOKEN") or "").strip()


@app.middleware("http")
async def _require_token(request, call_next):
    token = _api_token()
    path = request.url.path
    if token and path.startswith("/api/") and path != "/api/health":
        got = (request.headers.get("X-Chanlun-Token") or "").strip() \
            or (request.query_params.get("token") or "").strip()
        if got != token:
            return JSONResponse(
                {"ok": False, "detail": "缺少或错误的 X-Chanlun-Token"},
                status_code=401)
    return await call_next(request)


# 移动端只读接口（/api/m/*）。放在根静态挂载之前注册，保证优先级。
app.include_router(mobile_mod.router)
# 量化只读/命令接口（/api/m/quant/*），同样只读 state 文件、不 import 引擎。
app.include_router(mobile_quant_mod.router)
# 监控品种/周期管理 + 标的联想（/api/m/symbols*）：唯一需要联网的移动端接口。
app.include_router(symbols_mod.router)


def monitor_bars() -> int:
    """监控进程的引擎口径（`HISTORY_LIMIT`，默认 500）。"""
    return int(getattr(config, "HISTORY_LIMIT", 500) or 500)


def basis() -> dict:
    """计算口径说明（单一来源，供 /api/health、/api/basis、/api/m/overview 复用）。"""
    chart = service.compute_limit()
    mon = monitor_bars()
    return {
        "chart_compute_bars": chart,
        "monitor_bars": mon,
        "same": chart == mon,
        "note": ("图表/结构口径 = CHART_COMPUTE_BARS（深，看图用）；"
                 "监控推送口径 = HISTORY_LIMIT（浅，判信号用）—— 两者本就不一致，"
                 "以推送口径为准；见 DECISIONS D7。"),
    }


def _market(symbol: str | None = None) -> str:
    """市场类型：`ashare` / `futures` / `spot`。

    2026-12-05：A 股只读接入后，同一服务要同时服务两类品种，
    因此市场判定必须**按 symbol**（`600519.SH` → ashare），不能只看全局配置。
    """
    if symbol:
        return data_feed.market_of(symbol)
    return "futures" if config.is_futures() else "spot"


def _unix_s(row) -> int:
    """币安K线行的开盘时间（毫秒）→ Unix 秒（UTC）。前端 time 直接吃秒。"""
    return int(row[0]) // 1000


def _bar_of(row) -> dict:
    """**原始K线行**（fetch_klines 返回）→ 前端 bar 字典。"""
    return {
        "t": _unix_s(row),
        "o": float(row[1]),
        "h": float(row[2]),
        "l": float(row[3]),
        "c": float(row[4]),
        "v": float(row[5]),
    }


def _bar_of_rawbar(b) -> dict:
    """**RawBar**（引擎同源快照）→ 前端 bar 字典。"""
    return {
        "t": serialize.ts(b.dt),
        "o": float(b.open), "h": float(b.high),
        "l": float(b.low), "c": float(b.close), "v": float(b.vol),
    }


def _ashare_intervals() -> tuple[str, ...]:
    import ashare_feed  # 局部导入：只有 A 股请求才需要
    return ashare_feed.ASHARE_INTERVALS


def _validate_interval(interval: str, symbol: str | None = None) -> None:
    """周期校验。A 股只支持 1m/5m/15m/30m/1h/1d（无 3m/2h/4h/6h/1w/1M）。"""
    if symbol and data_feed.is_ashare_symbol(symbol):
        allowed = _ashare_intervals()
        if interval not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"A 股不支持周期 {interval}，可选：{list(allowed)}",
            )
        return
    if interval not in intervals.SUPPORTED_INTERVALS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的周期 {interval}，可选：{list(intervals.SUPPORTED_INTERVALS)}",
        )


# 交易对白名单：只允许「大写字母 + 数字」，长度 2~20。
#
# 🔴 安全（2026-10-02 审计 M-2）：此前 5 个路由只有 `min_length=3`，而
# `segpoints._disk_file()` 把 symbol 直接拼进落盘路径 `data/segpoints/{sym}_{iv}.json`
# ⇒ 路径穿越。**已实测**：`symbol="../../../../tmp/pwn"` 会写到
# `C:\Users\<user>\tmp\pwn_15m.json`（逃逸出 data 目录）。本服务无鉴权、默认绑
# 127.0.0.1、且**未启用 CORS 中间件** ⇒ 恶意网页可跨源 GET 触发任意可写路径创建 JSON
# （写入发生在 `_warm_worker` 后台线程，响应已返回后才落盘）。
#
# 白名单而非黑名单：`..` `/` `\` 全部不在字符集内，Windows 保留设备名（CON/PRN…）
# 也不匹配（都需含非字母数字字符）。加密标的形如 `BTCUSDT`/`1000PEPE`/含数字的
# `1INCH` 均命中。
# 2026-12-05：A 股代码需要 `.`（600519.SH），白名单扩展为「大写字母/数字/点」，
# 同时仍**显式拒绝** `..` 与首尾点 ⇒ 路径穿越防护不退化（dot 本身不能组成目录跳转）。
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.]{1,23}$")


def _validate_symbol(symbol: str) -> str:
    """校验并归一化交易对；不合法直接 422（FastAPI 语义：语法/取值非法）。"""
    sym = (symbol or "").strip().upper()
    if (not _SYMBOL_RE.match(sym) or ".." in sym or sym.endswith(".")
            or sym.count(".") > 1):
        raise HTTPException(
            status_code=422,
            detail=f"非法交易对 {symbol!r}：只允许字母/数字/点（如 BTCUSDT、600519.SH）",
        )
    return sym


@app.get("/api/health")
def health() -> dict:
    """环境就绪探针：服务/市场/周期/计算深度/缓存/实时订阅概况。"""
    return {
        "ok": True,
        "service": "chartapi",
        "version": __version__,
        "market": _market(),
        "rest_base": config.rest_base(),
        "supported_intervals": list(intervals.SUPPORTED_INTERVALS),
        "compute_bars": service.compute_limit(),
        "monitor_bars": monitor_bars(),
        "basis": basis(),
        "warm": service.warm_status(),
        "token_required": bool(_api_token()),
        "server_time_utc": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "cached_engines": [list(k) for k in service.cached_keys()],
        "cache": service.cache_status(),
        "live": live_mod.live.status(),
        "segpoints": segpoints.status(),
    }


@app.get("/api/basis")
def basis_info() -> dict:
    """计算口径说明：图表深度 vs 推送口径（验收 P2-11 的显性化）。"""
    return {
        "ok": True,
        "version": __version__,
        **basis(),
    }


@app.get("/api/meta")
def meta(symbol: str = Query(..., min_length=3), interval: str = Query("15m")) -> dict:
    """标的/周期的元信息（含市场、复权、交易时段）。"""
    sym = _validate_symbol(symbol)
    _validate_interval(interval, sym)
    base = {
        "symbol": sym,
        "interval": interval,
        "market": _market(sym),
        "pricePrecision": None,
        "qtyPrecision": None,
        "supportedIntervals": list(intervals.SUPPORTED_INTERVALS),
        "computeBars": service.compute_limit(),
        "features": {},
    }
    if data_feed.is_ashare_symbol(sym):
        import ashare_feed  # 局部导入
        base.update(ashare_feed.meta(sym, interval))
        base["supportedIntervals"] = list(ashare_feed.ASHARE_INTERVALS)
    return base


@app.get("/api/ashare/search")
def ashare_search(q: str = Query("", max_length=32),
                  limit: int = Query(20, ge=1, le=50)) -> dict:
    """A 股「键盘精灵」：代码 / 名称 / 拼音首字母联想（只读，无鉴权）。"""
    import ashare_feed  # 局部导入
    try:
        items = ashare_feed.search(q, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"A 股列表不可用: {exc}") from exc
    return {"ok": True, "q": q, "items": items, "count": len(items)}


@app.get("/api/ashare/resolve")
def ashare_resolve(q: str = Query(..., min_length=1, max_length=32)) -> dict:
    """把「中国平安 / gzmt / 601318」解析成标准代码（前端点查看时用）。"""
    import ashare_feed  # 局部导入
    code = ashare_feed.resolve(q)
    if not code:
        raise HTTPException(status_code=404, detail=f"找不到 A 股标的: {q!r}")
    return {"ok": True, "q": q, "code": code}


@app.get("/api/klines")
def klines(
    symbol: str = Query(..., min_length=3),
    interval: str = Query("15m"),
    limit: int | None = Query(None, ge=1, le=20000,
                              description="只取快照尾部 N 根；缺省取全部（= compute_bars）"),
    end: int | None = Query(None, description="结束时间（Unix 秒）——给定则**显式翻页**，不进快照"),
    refresh: bool = Query(False, description="强制刷新 K线快照（忽略 TTL）"),
) -> dict:
    """历史K线（已收盘，**与 /api/structures 同源快照**）+ 未收盘一根（live，只画不入引擎）。

    · 常规调用（无 `end`）：走 `service.get_bars` 快照，与结构严格同源；
      若前端先请求结构，这里**零额外网络**。
    · 显式翻页（带 `end`）：一次性抓取该区间，不进快照（用于"向左加载更早历史"）。
    """
    sym = _validate_symbol(symbol)
    _validate_interval(interval, sym)

    if end is not None:
        lim = int(limit or 1000)
        try:
            rows = data_feed.fetch_klines(sym, interval, limit=lim,
                                          end_time=int(end) * 1000)
        except data_feed.DataFeedError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        closed = data_feed.drop_unclosed(rows, interval=interval)
        return {
            "symbol": sym, "interval": interval, "market": _market(sym),
            "bars": [_bar_of(k) for k in closed], "live": None, "source": "page",
        }

    try:
        raw = service.get_bars(sym, interval, refresh=refresh)
    except data_feed.DataFeedError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    sel = raw[-int(limit):] if limit else raw
    return {
        "symbol": sym, "interval": interval, "market": _market(sym),
        "bars": [_bar_of_rawbar(b) for b in sel],
        "live": None if data_feed.is_ashare_symbol(sym)
                else service.fetch_live_bar(sym, interval),
        "source": "snapshot",
    }


@app.get("/api/structures")
def structures(
    symbol: str = Query(..., min_length=3),
    interval: str = Query("15m"),
    refresh: bool = Query(False, description="强制重建引擎（忽略缓存 TTL）"),
    segMode: str = Query("", description="留空=生产口径；strict=严格 67 课档（教学/视频用）"),
    sameLevel: bool = Query(False, description="附带同级别分解（38/39 课，只读看图用）"),
) -> dict:
    """缠论结构（分型/笔/中枢/段/段中枢/高等级中枢/MACD/信号/段背驰/窗口/片区/趋势）。

    计算口径与面板一致：CHART_COMPUTE_BARS 根 → compute_window → 引擎；K线来自同一份快照。
    """
    sym = _validate_symbol(symbol)
    _validate_interval(interval, sym)
    if str(segMode).strip().lower() == "strict":
        # 严格 67 课档：只读教学口径（关掉非原文判据，段终点钳回极值）。
        # 不写缓存、不影响生产引擎——视频/复盘临时请求用。
        try:
            bars = service.get_bars(sym, interval, refresh=refresh)
            from chanlun_engine import ChanlunEngine  # 局部导入
            engine = ChanlunEngine(sym, interval, bars,
                                   seg_mode="feature_seq", seg_strict=True)
        except data_feed.DataFeedError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        payload = serialize.build_payload(engine)
        payload.update({"symbol": sym, "interval": interval,
                        "market": _market(sym), "segMode": "strict"})
        return payload
    try:
        engine = service.get_engine(sym, interval, refresh=refresh)
    except data_feed.DataFeedError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    payload = serialize.build_payload(engine, same_level=bool(sameLevel))
    payload.update({
        "symbol": sym,
        "interval": interval,
        "market": _market(sym),
    })
    return payload


@app.get("/api/signals")
def signals_history(
    symbol: str = Query(..., min_length=3),
    interval: str = Query("15m"),
    limit: int = Query(300, ge=1, le=5000),
) -> dict:
    """**历史信号**（读 SQLite `signals` 表 + 复算「已作废」）。

    与 `/api/structures.signals`（引擎"当下"判定）互补；前端把两者合并展示，
    即与面板 `chart.py` 的 signals 口径一致（见 DECISIONS D9）。
    """
    sym = _validate_symbol(symbol)
    _validate_interval(interval, sym)
    if data_feed.is_ashare_symbol(sym):
        # 只读看图阶段：A 股不接信号库，返回空结构让前端照常渲染
        return {"symbol": sym, "interval": interval, "market": "ashare",
                "signals": [], "count": 0, "broken": 0}
    from . import history as history_mod  # 局部导入：避免无谓的依赖加载
    items = history_mod.query_signal_items(sym, interval, limit=limit)
    return {
        "symbol": sym,
        "interval": interval,
        "signals": items,
        "count": len(items),
        "broken": sum(1 for s in items if s["broken"]),
    }


@app.get("/api/segpoints")
def seg_points(
    symbol: str = Query(..., min_length=3),
    interval: str = Query("15m"),
    warm: bool = Query(True, description="是否在后台补全量（False = 只看近端尾部档）"),
    keep_broken: bool = Query(
        config.CHART_KEEP_BROKEN_POINTS,
        description="冻结「已作废」点。默认对齐 CHART_KEEP_BROKEN_POINTS —— "
                    "2026-09-27 起为 True：打穿过即**永久 ×**（同段报出的每条都留）"),
) -> dict:
    """**段级历史买卖点**（逐根回放；面板 `panels/data._replay_seg_point_history` 的 chartapi 侧）。

    ⚠️ 与 `/api/signals` 的区别：那里读 SQLite（DB 里**没有真段级点行** ——
    唯一例外是 P2 嵌套落库 `source='nest'`，它**借用** `seg_buy1`/`seg_sell1` 的
    `div_type`，见 `nest_trigger._maybe_record_point`），
    本接口才是段级买卖点的**唯一来源** —— 与面板完全同口径（单一来源，不复制实现）。

    单一 URL 契约：无论何时都保证**尾部档已算**（~1.4s，所以响应里总有内容可画），
    全量就绪则 `stage == "full"` 并直接给全量。`fullPending` 为真时客户端应每隔几秒
    再调本接口（幂等）直到 `stage == "full"`；全量结果会落盘，重启后命中即 0 秒。
    """
    sym = _validate_symbol(symbol)
    _validate_interval(interval, sym)
    if data_feed.is_ashare_symbol(sym):
        return {"symbol": sym, "interval": interval, "market": "ashare",
                "points": [], "count": 0, "broken": 0, "stage": "full",
                "fullPending": False}
    try:
        return segpoints.query(sym, interval, warm=warm, keep_broken=keep_broken)
    except data_feed.DataFeedError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    """实时通道（P3）。

    客户端 → 服务端：
        {"action":"subscribe","symbol":"BTCUSDT","interval":"15m"}
        {"action":"unsubscribe","symbol":"BTCUSDT","interval":"15m"}
        {"action":"ping"}
    服务端 → 客户端：
        {"type":"subscribed", ...} / {"type":"kline", bar, closed:true}
        {"type":"structure", rev}  / {"type":"status", feed:"connected|disconnected|..."}
    """
    await ws.accept()
    client = await live_mod.live.register(ws)
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            action = msg.get("action")
            if action == "subscribe":
                sym = str(msg.get("symbol", "")).strip().upper()
                iv = str(msg.get("interval", "15m")).strip()
                if not sym or iv not in intervals.SUPPORTED_INTERVALS:
                    await client.send({"type": "error",
                                       "detail": f"非法订阅 {sym}@{iv}"})
                    continue
                await live_mod.live.subscribe(client, sym, iv)
            elif action == "unsubscribe":
                await live_mod.live.unsubscribe(
                    client, str(msg.get("symbol", "")), str(msg.get("interval", "")))
            elif action == "ping":
                await client.send({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        await live_mod.live.unregister(client)


# 静态前端（**放在 API 路由之后**挂载，保证 /api/* 与 /ws 优先匹配）
if MOBILE_DIR.is_dir():
    # 手机端 H5：http://127.0.0.1:<port>/m
    app.mount("/m", StaticFiles(directory=str(MOBILE_DIR), html=True), name="mobile")
    # 2026-11-15 R50：App WebView 的干净入口，避免旧 /m/ Service Worker 污染
    app.mount("/m2", StaticFiles(directory=str(MOBILE_DIR), html=True), name="mobile2")
    # 2026-11-17 R57：m3 是版本可见的最终干净入口，彻底绕开所有旧壳/旧缓存
    app.mount("/m3", StaticFiles(directory=str(MOBILE_DIR), html=True), name="mobile3")

if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
