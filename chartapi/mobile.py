"""移动端 H5 数据接口（`/api/m/*`）—— 只读 SQLite，不建引擎、不抓K线。

为什么不复用 `/api/structures`
------------------------------
总览页要在**手机 CPU** 上 <100ms 返回。`/api/structures` 会
`service.get_engine()` → 抓 5000 根K线 + 跑完整缠论引擎；11 个监控组合就是
11 次。而手机上 90% 的打开动作只是「看一眼有没有新信号」，
为此重建 11 个引擎是纯浪费 —— 关掉面板再打开会明显卡顿。

本模块因此**只碰 SQLite 与日志文件**，图表页才走既有 `/api/klines` 与
`/api/structures`（那里本来就要算结构，且已有缓存）。

铁律（与 `chartapi/app.py` 同）
------------------------------
· **不得 import streamlit** —— `tests/test_chartapi_no_streamlit.py` 会因此变红；
· **不得 import engine / data_feed / service** —— 本模块不产生任何网络请求；
· 只读为主。写路径仅两个：`POST /api/m/settings`（推送开关）与
  `POST /api/m/positions/adjust`（用户主动改持仓止损/止盈，写命令文件给引擎）。

时间口径
--------
DB 里全是 **naive UTC**（见 `docs/memory/40-手机部署.md`）。对外统一给
「naive UTC 字符串 + Unix 秒」两套，**绝不做 ±8h 换算** —— 前端按 UTC 展示。
"""
from __future__ import annotations

import asyncio
import calendar
import json
import logging
import os
import re
import socket
import subprocess
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

import config
import storage
from . import oplog as _oplog

# kind → 展示名 / 阵营：**唯一来源是 `chartapi/kinds.py`**（`/api/structures`、
# `/api/signals` 走的也是同一张表）。本模块此前自带一份，导致移动端与图表页
# 文案不一致、且前端还得再抄一份中文表（漏抄就渲染成 `undefined`）。现只做转出。
from .kinds import kind_label, kind_side

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/m", tags=["mobile"])

@router.get("/appversion")
def get_appversion() -> dict:
    """当前手机安装的「缠论监测」APK 版本（versionCode → versionName）。

    首页展示版本号，避免用户分不清装的是 v2.0 还是 v2.1。
    直接问 Android 包管理器，不依赖 WebView 页面自身缓存。
    """
    global _APPVER_CACHE
    now = time.time()
    if _APPVER_CACHE and now - _APPVER_CACHE[0] < 30:
        return _APPVER_CACHE[1]
    code = 0
    try:
        env = dict(os.environ)
        env["PATH"] = "/system/bin:/system/xbin:" + env.get("PATH", "")
        r = subprocess.run(
            ["/system/bin/cmd", "package", "list", "packages", "--show-versioncode"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
        out = (r.stdout or b"").decode("utf-8", "replace")
        m = re.search(r"package:com\.chanlun\.web\s+versionCode:(\d+)", out)
        if m:
            code = int(m.group(1))
    except Exception:
        pass
    names = {8: "1.7", 9: "1.8", 10: "1.9", 11: "2.0", 12: "2.1", 13: "2.2"}
    name = names.get(code, "未知" if code == 0 else str(code))
    payload = {"code": code, "name": name, "label": "v" + name if code else "v?"}
    _APPVER_CACHE = (now, payload)
    return payload


_APPVER_CACHE: tuple[float, dict] | None = None

_DT_FMT = "%Y-%m-%d %H:%M:%S"

# ------------------------------------------------------------------ 小工具
def _parse_dt(value: Any) -> datetime | None:
    """DB 时间（字符串 / datetime）→ naive datetime。"""
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str):
        try:
            return datetime.strptime(value, _DT_FMT)
        except ValueError:
            return None
    return None


def _unix(value: Any) -> int | None:
    """naive UTC → Unix 秒。`calendar.timegm` 而非 `.timestamp()`：
    后者在 Windows 上按本地时区解释，会整体偏 8 小时（踩过）。"""
    d = _parse_dt(value)
    return int(calendar.timegm(d.timetuple())) if d else None


def _now() -> datetime:
    """naive UTC 当前时刻（与 DB 同口径）。

    用 `storage.utcnow_naive()` 而非 `datetime.utcnow()`：后者在 Python 3.12+
    已标废弃，且项目里所有落库时间都走同一个函数，口径必须单一。
    """
    return storage.utcnow_naive()


def _age_s(value: Any, now: datetime | None = None) -> int | None:
    d = _parse_dt(value)
    if not d:
        return None
    return max(0, int(((now or _now()) - d).total_seconds()))


def _signal_item(row: dict) -> dict:
    """signals 行 → 前端信号项。"""
    kind = str(row.get("div_type") or "")
    t = _unix(row.get("bar_dt"))
    return {
        "id": row.get("id"),
        # v20（契约 §3）：锚定键 + QJT 生命周期 + 用户反馈。
        # qjt/feedback 先占位 None，由 `_enrich_signal_items()` 批量补齐
        # （避免每条信号单独查库的 N+1）。
        "anchor": row.get("anchor"),
        "qjt": None,
        "feedback": None,
        "t": t,
        "t_str": row.get("bar_dt"),
        "created_at": row.get("created_at"),
        "symbol": row.get("symbol"),
        "interval": row.get("interval"),
        "kind": kind,
        "label": kind_label(kind),
        "side": kind_side(kind),
        "price": row.get("price"),
        "ratio": row.get("ratio"),
        "level": row.get("div_level"),
        "pushed": bool(row.get("pushed")),
        "source": row.get("source"),
        # 折叠视图下 = 该事件被重复报出的次数（原始视图恒 1）
        "dup": int(row.get("dup") or 1),
        "message": (row.get("message") or "")[:300],
    }


# ------------------------------------------------------------------ QJT 生命周期 / 反馈（v20）
def _latest_qjt_map(limit: int = 1000) -> dict[tuple, dict]:
    """最近 QJT 事件 → `{(symbol, interval, point_type, anchor): event}`（只留最新一条）。

    `list_qjt_events` 已按 updated_at 倒序；同一四元组只保留第一条 = 最新状态。
    读库失败返回空 map（页面降级为 qjt=None，绝不 500）。
    """
    try:
        rows = storage.list_qjt_events(limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.warning("移动端读取 qjt_events 失败（降级为空）: %s", exc)
        return {}
    out: dict[tuple, dict] = {}
    for row in rows:
        key = (row.get("symbol"), row.get("interval"),
               row.get("point_type"), row.get("anchor"))
        if key not in out:
            out[key] = row
    return out


def _enrich_signal_items(items: list[dict]) -> None:
    """给信号 item 批量补 `qjt`（按 symbol/interval/div_type/anchor 匹配最新事件）与
    `feedback`（按 signal id）。原地修改；任何异常都降级为 None，页面不报错。"""
    if not items:
        return
    qjt_map = _latest_qjt_map()
    ids = [it["id"] for it in items if it.get("id") is not None]
    try:
        fb_map = storage.feedback_map(ids) if ids else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("移动端读取 signal_feedback 失败（降级为空）: %s", exc)
        fb_map = {}
    for it in items:
        it.setdefault("qjt", None)
        it.setdefault("feedback", None)
        ev = qjt_map.get((it.get("symbol"), it.get("interval"),
                          it.get("kind"), it.get("anchor")))
        if ev is not None:
            it["qjt"] = {
                "id": ev.get("id"),
                "state": ev.get("state"),
                "kind": ev.get("kind"),
                "child_interval": ev.get("child_interval"),
                "child_zs": ev.get("child_zs"),
                "child_point": ev.get("child_point"),
                "lag_seconds": ev.get("lag_seconds"),
                "reason": ev.get("reason"),
                "updated_at": ev.get("updated_at"),
            }
        fb = fb_map.get(it.get("id"))
        if fb:
            it["feedback"] = {"rating": fb.get("rating"),
                              "note": fb.get("note") or ""}


def _qjt_counts() -> dict:
    """overview 的 QJT 状态计数（读库失败返回全 0）。"""
    try:
        return storage.qjt_state_counts()
    except Exception as exc:  # noqa: BLE001
        logger.warning("移动端读取 qjt 计数失败（降级为 0）: %s", exc)
        return {"pending": 0, "confirmed": 0, "failed": 0}


_SOURCE_HEALTH_CACHE: tuple[float, dict] | None = None
_SOURCE_HEALTH_TTL_S = 60.0
_SOURCE_SWITCH_RE = re.compile(r"★\s*多源换源[：:].*?改由\s+([A-Za-z0-9_]+)\s+提供")


def _source_health(window_hours: int = 24) -> dict:
    """解析 `logs/monitor.log` 近 24h 的「多源换源」→ 数据源健康摘要（契约 §3）。

    返回 `{failovers_24h, by_source:{source:n}, last_ts, window_hours}`；
    日志读不到 / 解析失败一律返回空计数（**绝不报错**，总览页不能因日志问题 500）。
    60s 缓存：monitor.log 可能有数 MB，轮询总览不重复解析。
    """
    global _SOURCE_HEALTH_CACHE
    now = time.time()
    if _SOURCE_HEALTH_CACHE is not None and now - _SOURCE_HEALTH_CACHE[0] < _SOURCE_HEALTH_TTL_S:
        return _SOURCE_HEALTH_CACHE[1]
    empty = {"failovers_24h": 0, "by_source": {}, "last_ts": None,
             "window_hours": int(window_hours)}
    path = Path(config.LOG_DIR) / "monitor.log"
    cutoff = datetime.now() - timedelta(hours=int(window_hours))
    failovers = 0
    by_source: dict[str, int] = {}
    last_ts: str | None = None
    try:
        size = path.stat().st_size
        start = max(0, size - 4 * 1024 * 1024)   # 只扫尾部 4MB（换源行稀疏）
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
        text = _decode(data)
        if start > 0:                            # 首行大概率被截断，丢掉
            text = text.split("\n", 1)[-1]
        for line in text.splitlines():
            # 只数 data_feed 的「★ 多源换源：…」行；multi_source 日志里还有一条
            # 「多源换源成功：…」，不排除会把每次换源算成两次。
            if "★" not in line or "多源换源" not in line:
                continue
            stamp = line[:19]
            try:
                line_dt = datetime.strptime(stamp, _DT_FMT)
            except ValueError:
                continue
            if line_dt < cutoff:
                continue
            failovers += 1
            m = _SOURCE_SWITCH_RE.search(line)
            src = (m.group(1) if m else "unknown").lower()
            by_source[src] = by_source.get(src, 0) + 1
            last_ts = stamp
    except OSError as exc:
        logger.info("source_health：monitor.log 不可读（返回空）：%s", exc)
        _SOURCE_HEALTH_CACHE = (now, empty)
        return empty
    result = {"failovers_24h": failovers, "by_source": by_source,
              "last_ts": last_ts, "window_hours": int(window_hours)}
    _SOURCE_HEALTH_CACHE = (now, result)
    return result


def _port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """TCP 探测。连接被拒是**立刻**返回的，不会真等 timeout。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# 端口探测结果带 TTL 缓存。原因：端口**关闭**时（面板没起）Windows 不返回
# RST 而是静默丢弃 ⇒ `create_connection` 会一直等到 timeout。实测单次 265ms，
# 总览页 5 秒轮询下这是纯粹的浪费，而且手机端重启面板的瞬间会连续超时。
# 缓存 3 秒 + 更短的超时，把最坏情况从 265ms 压到 ~50ms。
_PORT_CACHE: dict[tuple[str, int], tuple[float, bool]] = {}
_PORT_TTL_S = 3.0


def _port_open_cached(host: str, port: int, ttl: float = _PORT_TTL_S) -> bool:
    now = time.monotonic()
    hit = _PORT_CACHE.get((host, port))
    if hit is not None and (now - hit[0]) < ttl:
        return hit[1]
    ok = _port_open(host, port, timeout=0.12)
    _PORT_CACHE[(host, port)] = (now, ok)
    return ok


def _panel_port() -> int:
    for key in ("CHANLUN_PANEL_PORT", "PANEL_PORT"):
        raw = os.getenv(key)
        if raw and raw.isdigit():
            return int(raw)
    return 8512


def _chartapi_addr() -> tuple[str, int]:
    from urllib.parse import urlparse

    u = urlparse(str(getattr(config, "CHARTAPI_URL", "http://127.0.0.1:8765")))
    return (u.hostname or "127.0.0.1", int(u.port or 8765))


# ------------------------------------------------------------------ 通知队列
# 通知桥（mobile/dshgo/notify_bridge.py）把信号写成 JSON 投进队列，再由 DSH 手机桥
# 弹通知栏；发送成功移入 sent/，坏文件/节流直接丢弃。这里只 **stat** 目录与文件 mtime，
# 绝不读文件内容（内容可能含信号正文/链接，属用户隐私）。
_NOTIFY_DIR = Path(os.environ.get("CHANLUN_BRIDGE_DIR", "/opt/chanlun-bridge/notify"))
_NOTIFY_TTL_S = 3.0
_NOTIFY_CACHE: tuple[float, dict] | None = None
_NOTIFY_STUCK_S = 120.0   # 桥轮询 <1s；队列文件超 120s 未消费视为积压/异常


def _scan_notify_dir(path: Path) -> dict:
    """统计一个队列目录：文件数 + 最新/最旧 mtime（只 stat，不读内容）。"""
    try:
        files = [p for p in path.iterdir()
                 if p.suffix == ".json" and not p.name.startswith(".")]
    except OSError:
        return {"present": path.is_dir(), "count": 0, "newest": None, "oldest": None}
    stamps: list[float] = []
    for f in files:
        try:
            stamps.append(f.stat().st_mtime)
        except OSError:
            continue
    return {
        "present": path.is_dir(),
        "count": len(files),
        "newest": max(stamps) if stamps else None,
        "oldest": min(stamps) if stamps else None,
    }


def _iso_utc(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).replace(
        tzinfo=None).strftime(_DT_FMT)


def notify_stats() -> dict:
    """通知队列观测：待发数 / 积压(疑似失败) / 最后推送时间（3s 缓存）。"""
    global _NOTIFY_CACHE
    now = time.time()
    if _NOTIFY_CACHE is not None and now - _NOTIFY_CACHE[0] < _NOTIFY_TTL_S:
        return _NOTIFY_CACHE[1]
    queue = _scan_notify_dir(_NOTIFY_DIR)
    sent = _scan_notify_dir(_NOTIFY_DIR.parent / "sent")
    failed = _scan_notify_dir(_NOTIFY_DIR.parent / "failed")
    q_old = queue["oldest"]
    stuck = queue["count"] if (q_old is not None and now - q_old > _NOTIFY_STUCK_S) else 0
    last_sent = sent["newest"]
    result = {
        "queue": {
            "pending": queue["count"],
            "oldest_age_s": (int(now - q_old) if q_old else None),
            "stuck_over_120s": stuck,
        },
        "sent": {
            "count": sent["count"],
            "last_at": _iso_utc(last_sent),
            "last_age_s": (int(now - last_sent) if last_sent else None),
        },
        "failed": {
            "dir_present": failed["present"],
            "count": failed["count"],
        },
        # 队列为空，或最旧一条还没超 120s ⇒ 视为健康（桥在正常消费）
        "healthy": queue["count"] == 0 or stuck == 0,
    }
    _NOTIFY_CACHE = (now, result)
    return result


# ------------------------------------------------------------------ 总览
def build_overview(recent: int = 20) -> dict:
    """总览页一次拿全：进程存活 + KPI + 各品种状态 + 最近信号。

    全部来自 4 条 SQL（status/targets/latest/count）与 2 次 TCP 探测，
    实测本机 ~8ms。
    """
    now = _now()
    targets = storage.get_enabled_interval_targets()
    status_rows = storage.query_status()
    status_map = {(r.get("symbol"), r.get("interval")): r for r in status_rows}
    latest = storage.latest_signal_per_target()

    health = storage.get_monitor_health() or {}
    wd = storage.get_watchdog_health() or {}

    mon_age = _age_s(health.get("last_heartbeat"), now)
    wd_age = _age_s(wd.get("last_heartbeat"), now)
    alive_mon = mon_age is not None and mon_age <= int(
        getattr(config, "ALIVE_STALE_SECONDS", 30))
    alive_wd = wd_age is not None and wd_age <= int(
        getattr(config, "WATCHDOG_STALE_SECONDS", 90))
    host, cport = _chartapi_addr()

    # 最新K线时刻（全部组合里的最大值）—— "数据到底更到哪了"
    last_bar = max((r.get("last_bar_dt") or "" for r in status_rows), default="")

    items: list[dict] = []
    for tgt in targets:
        # 用 str() 归一：`get_enabled_interval_targets()` 返回的是 sqlite Row 转 dict，
        # 值类型在 mypy 眼里是 `Any | None`，直接当 dict 键会报 arg-type。
        sym = str(tgt.get("symbol") or "")
        iv = str(tgt.get("interval") or "")
        st = status_map.get((sym, iv), {})
        sig = latest.get((sym, iv))
        items.append({
            "symbol": sym,
            "interval": iv,
            "price": st.get("price"),
            "bars": st.get("bars"),
            "bi": st.get("bi_count"),
            "zs": st.get("zs_count"),
            "seg": st.get("seg_count"),
            "last_bar_dt": st.get("last_bar_dt"),
            "updated_at": st.get("updated_at"),
            "age_s": _age_s(st.get("updated_at"), now),
            "last_signal": _signal_item(sig) if sig else None,
        })
    items.sort(key=lambda x: (x["last_signal"] or {}).get("t") or 0, reverse=True)

    day_ago = (now - timedelta(hours=24)).strftime(_DT_FMT)
    _, recent_rows = storage.query_signals_page(limit=recent)
    total_all = storage.query_signals_page(limit=1)[0]

    # v20（契约 §3）：recent 与各组合 last_signal 批量补 qjt / feedback
    recent_items = [_signal_item(r) for r in recent_rows]
    _enrich_signal_items(
        recent_items + [it["last_signal"] for it in items if it.get("last_signal")])

    return {
        "ok": True,
        "now": now.strftime(_DT_FMT),
        "now_ts": int(calendar.timegm(now.timetuple())),
        # 口径显性化（验收 P2-11）：图表深度 vs 监控推送口径，避免"图上有、推送没有"误判
        "compute_bars": int(getattr(config, "CHART_COMPUTE_BARS", 5000) or 5000),
        "monitor_bars": int(getattr(config, "HISTORY_LIMIT", 500) or 500),
        "basis": {
            "chart_compute_bars": int(getattr(config, "CHART_COMPUTE_BARS", 5000) or 5000),
            "monitor_bars": int(getattr(config, "HISTORY_LIMIT", 500) or 500),
            "note": "图表/结构口径=CHART_COMPUTE_BARS；推送口径=HISTORY_LIMIT",
        },
        "notify": notify_stats(),
        "process": {
            "monitor": {
                "alive": alive_mon, "age_s": mon_age,
                "pid": health.get("pid"),
                "ws": health.get("ws_status") or "",
                "detail": health.get("ws_detail") or "",
                "error": bool(health.get("error_flag")),
                "error_message": health.get("error_message") or "",
            },
            "watchdog": {"alive": alive_wd, "age_s": wd_age, "pid": wd.get("pid")},
            # 能响应这个请求 ⇒ chartapi 必然是活的，无需探测
            "chartapi": {"alive": True},
            "panel": {"alive": _port_open_cached(host, _panel_port())},
        },
        "kpi": {
            "targets": len(targets),
            "signals_total": total_all,
            "signals_24h": storage.count_signals_since(day_ago),
            "pushed_24h": storage.count_signals_since(day_ago, pushed_only=True),
            "last_bar_dt": last_bar,
        },
        "targets": items,
        "recent": recent_items,
        # v20（契约 §3）：QJT 生命周期计数 + 数据源健康（多源换源 24h）
        "qjt": _qjt_counts(),
        "source_health": _source_health(),
    }


@router.get("/overview")
def overview(recent: int = Query(20, ge=1, le=100)) -> dict:
    """总览：进程存活 + KPI + 各监控组合状态 + 最近信号。"""
    try:
        return build_overview(recent=recent)
    except Exception as exc:  # noqa: BLE001
        logger.exception("移动端总览查询失败")
        raise HTTPException(status_code=500, detail=f"查询失败: {exc}") from exc


# ------------------------------------------------------------------ 实盘/模拟持仓
# 量化系统的状态文件（paper/testnet/live 共用一份结构）。**只读**，不 import 引擎。
# 路径可用环境变量覆盖（例如把量化项目放到别处）。
_CQT_STATUS = Path(os.environ.get(
    "CQT_STATUS_PATH", "/root/workspace/chanlun-quant/state/status.json"))
# 引擎消费的下单/调整命令文件（与 state/status.json 同目录）
_CQT_ADJUST = _CQT_STATUS.parent / "adjust.json"


@router.get("/positions")
def positions() -> dict:
    """当前持仓（成本/止损/止盈/进场K线时间），供图表画仓位线。

    返回 `{ok, available, age, mode, market_type, positions: [...]}`；
    量化引擎没跑或没持仓时 `ok=true available=false`，前端据此不画即可。
    """
    try:
        raw = _CQT_STATUS.read_text(encoding="utf-8")
        data = json.loads(raw)
    except FileNotFoundError:
        return {"ok": True, "available": False, "reason": "status-missing",
                "mode": None, "market_type": None, "age": None, "positions": []}
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "available": False, "reason": str(exc)[:120],
                "mode": None, "market_type": None, "age": None, "positions": []}
    try:
        age = max(0.0, time.time() - _CQT_STATUS.stat().st_mtime)
    except OSError:
        age = None
    rows = []
    for p in (data.get("positions") or []):
        if not isinstance(p, dict):
            continue
        try:
            rows.append({
                "symbol": str(p.get("symbol") or ""),
                "interval": str(p.get("interval") or ""),
                "kind": str(p.get("kind") or ""),
                "side": str(p.get("side") or "long"),
                "qty": float(p.get("qty") or 0),
                "entry_price": float(p.get("entry_price") or 0),
                "price": float(p.get("price") or 0),
                "stop": float(p.get("stop") or 0),
                "take_profit": float(p.get("take_profit") or 0),
                "leverage": float(p.get("leverage") or 1),
                "margin": float(p.get("margin") or 0),
                "unrealized": float(p.get("unrealized") or 0),
                "unrealized_pct": float(p.get("unrealized_pct") or 0),
                "hold_seconds": int(p.get("hold_seconds") or 0),
                "entry_ts": int(p.get("entry_ts") or 0),
                "origin": str(p.get("origin") or "signal"),
                "max_hold_seconds": int(p.get("max_hold_seconds") or 0),
            })
        except (TypeError, ValueError):
            continue
    return {
        "ok": True,
        "available": bool(rows),
        # 引擎状态超过 3 分钟没更新 ⇒ 大概率已停，前端标注「已停」而不是画旧仓位
        "stale": bool(age is not None and age > 180),
        "age": round(age, 1) if age is not None else None,
        "mode": data.get("mode"),
        "market_type": data.get("market_type"),
        "leverage": data.get("leverage"),
        "equity": data.get("equity"),
        "positions": rows,
    }


# ------------------------------------------------------------------ 人工调整止盈止损
@router.post("/positions/adjust")
async def adjust_position(request: Request) -> dict:
    """写 `state/adjust.json`，由量化引擎下一轮读取并校验后生效。

    只做「落命令」，不直接改 status.json（引擎持锁、单实例）。
    """
    if request.headers.get("X-Chanlun-Client") != "mobile":
        raise HTTPException(status_code=403, detail="仅允许手机页调用")
    ts = time.time()
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"JSON 解析失败: {exc}") from exc
    symbol = str((body or {}).get("symbol") or "").upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="缺少 symbol")
    op_id = _oplog.make_op_id(ts)
    ops_path = _oplog.ops_dir_from_status(_CQT_STATUS) / "requests.jsonl"

    def _record(accepted: bool, error: str = "", context: dict | None = None) -> None:
        try:
            rec = _oplog.request_record(
                op_id=op_id, ts=ts, source="mobile_adjust", action="adjust",
                symbol=symbol, payload=dict(body or {}), accepted=accepted,
                error=error, context=context or {},
                extra={"client": request.headers.get("user-agent", "")[:120]})
            _oplog.append_jsonl(ops_path, rec)
        except Exception as exc2:  # noqa: BLE001 - 留痕失败不影响下单接口
            logger.warning("写人工操作请求记录失败: %s", exc2)

    def _fail(status_code: int, detail: str, context: dict | None = None):
        _record(False, detail, context)
        raise HTTPException(status_code=status_code, detail=detail)

    try:
        raw = json.loads(_CQT_STATUS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _record(False, f"读不到引擎状态: {exc}", {})
        raise HTTPException(status_code=503, detail=f"读不到引擎状态: {exc}") from exc
    try:
        age = max(0.0, time.time() - _CQT_STATUS.stat().st_mtime)
    except OSError:
        age = None
    context = _oplog.status_context(raw, symbol, age)
    have = {str(x.get("symbol") or "").upper()
            for x in (raw.get("positions") or []) if isinstance(x, dict)}
    if symbol not in have:
        _fail(404, f"没有 {symbol} 的持仓", context)
    payload: dict[str, Any] = {"symbol": symbol}
    for key, src in (("stop", "stop"), ("take_profit", "take_profit")):
        value = (body or {}).get(src)
        if value is None or value == "":
            continue
        try:
            payload[key] = float(value)
        except (TypeError, ValueError) as exc:
            _fail(400, f"{src} 不是数字", context)
    if len(payload) == 1:
        _fail(400, "stop / take_profit 至少给一个", context)
    meta = {"op_id": op_id, "requested_ts": ts, "source": "mobile_adjust",
            "context": context}
    command = dict(payload)
    command["_op"] = meta
    tmp = _CQT_ADJUST.with_suffix(".json.tmp")
    try:
        _CQT_ADJUST.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(command, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _CQT_ADJUST)
    except OSError as exc:
        _fail(500, f"写命令文件失败: {exc}", context)
    _record(True, "", context)
    logger.info("移动端提交止盈止损调整: %s", payload)
    return {"ok": True, "symbol": symbol, "queued": payload, "op_id": op_id}


# ------------------------------------------------------------------ 信号列表
@router.get("/signals")
def signals(
    pushed: str = Query("all", pattern="^(all|yes|no)$"),
    symbol: str | None = Query(None, max_length=24),
    interval: str | None = Query(None, max_length=8),
    kind: str | None = Query(None, max_length=24,
                             description="逗号分隔的 div_type 白名单"),
    group: bool = Query(True, description="按事件折叠（同一信号的重复报出合并）"),
    limit: int = Query(60, ge=1, le=300),
    offset: int = Query(0, ge=0),
) -> dict:
    """信号分页。`pushed` 三态：all / yes（已推送）/ no（未推送）。

    `group=True`（默认）会把「同一事件被反复报出」合并成一行并给出 `dup` 次数。
    实测全库 1966 行 → 1141 个事件，最多的一个事件被报了 15 次。
    """
    pushed_flag = {"all": None, "yes": True, "no": False}[pushed]
    kinds = [k.strip() for k in (kind or "").split(",") if k.strip()] or None
    sym = (symbol or "").strip().upper() or None
    iv = (interval or "").strip() or None
    if group:
        total, rows = storage.query_signals_grouped(
            pushed=pushed_flag, symbol=sym, interval=iv, kinds=kinds,
            limit=limit, offset=offset)
    else:
        total, rows = storage.query_signals_page(
            pushed=pushed_flag, symbol=sym, interval=iv, kinds=kinds,
            limit=limit, offset=offset)
    items = [_signal_item(r) for r in rows]
    # v20（契约 §3）：每个 item 补 anchor（已在 _signal_item）、qjt、feedback
    _enrich_signal_items(items)
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "grouped": bool(group),
        "items": items,
    }


@router.get("/kinds")
def kinds() -> dict:
    """信号类型直方图（筛选条用）。"""
    return {
        "kinds": [
            {"kind": k, "label": kind_label(k), "side": kind_side(k), "count": n}
            for k, n in storage.query_signal_kinds()
        ]
    }


# ------------------------------------------------------------------ QJT / 级别快照 / 反馈（v20）
@router.get("/qjt")
def qjt_events(
    symbol: str | None = Query(None, max_length=24),
    interval: str | None = Query(None, max_length=8),
    point_type: str | None = Query(None, max_length=24),
    anchor: str | None = Query(None, max_length=32),
    state: str | None = Query(None, pattern="^(pending|confirmed|failed)$"),
    limit: int = Query(50, ge=1, le=500),
) -> dict:
    """QJT 生命周期事件（契约 §3）：`{items, total}`，按 updated_at 倒序。"""
    try:
        items = storage.list_qjt_events(
            symbol=symbol, interval=interval, point_type=point_type,
            anchor=anchor, state=state, limit=limit)
        total = storage.count_qjt_events(
            symbol=symbol, interval=interval, point_type=point_type,
            anchor=anchor, state=state)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("移动端 QJT 查询失败")
        raise HTTPException(status_code=500, detail=f"查询失败: {exc}") from exc
    return {"items": items, "total": total}


@router.get("/levels")
def levels(
    symbol: str | None = Query(None, max_length=24),
    interval: str | None = Query(None, max_length=8),
    limit: int = Query(200, ge=1, le=500),
) -> dict:
    """级别图快照（契约 §3）：`{items:[{symbol,interval,updated_at,payload}], total}`。"""
    try:
        items = storage.list_level_snapshots(
            symbol=symbol, interval=interval, limit=limit)
    except Exception as exc:  # noqa: BLE001
        logger.exception("移动端级别快照查询失败")
        raise HTTPException(status_code=500, detail=f"查询失败: {exc}") from exc
    return {"items": items, "total": len(items)}


@router.post("/feedback")
def save_feedback(body: dict[str, Any], request: Request) -> dict:
    """保存单条信号的用户反馈（契约 §3，P2 告警反馈闭环）。

    body: `{signal_id:int, rating:"good|bad|neutral", note?:str}`；
    沿用 `require_write_client`（X-Chanlun-Client: mobile）。
    校验：signal_id 必须存在（否则 404）、rating 合法（否则 422）、note ≤500（否则 422）。
    """
    from chartapi.write_guard import require_write_client
    require_write_client(request)
    raw_id = body.get("signal_id")
    try:
        signal_id = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422,
                            detail=f"signal_id 非法: {raw_id!r}") from exc
    rating = str(body.get("rating") or "").strip().lower()
    if rating not in ("good", "bad", "neutral"):
        raise HTTPException(
            status_code=422,
            detail='rating 必须是 good / bad / neutral 之一')
    note_raw = body.get("note", "")
    if note_raw is None:
        note_raw = ""
    if not isinstance(note_raw, str):
        raise HTTPException(status_code=422, detail="note 必须是字符串")
    note = note_raw.strip()
    if len(note) > 500:
        raise HTTPException(status_code=422, detail="note 不能超过 500 字")
    try:
        signal = storage.get_signal(signal_id)
    except Exception as exc:  # noqa: BLE001
        logger.exception("移动端反馈查询信号失败")
        raise HTTPException(status_code=500, detail=f"查询失败: {exc}") from exc
    if signal is None:
        raise HTTPException(status_code=404, detail=f"signal_id={signal_id} 不存在")
    try:
        feedback = storage.save_signal_feedback(signal_id, rating, note)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("移动端反馈落库失败")
        raise HTTPException(status_code=500, detail=f"保存失败: {exc}") from exc
    logger.info("手机端信号反馈: signal_id=%s rating=%s", signal_id, rating)
    return {"ok": True,
            "feedback": {"rating": feedback["rating"],
                         "note": feedback["note"],
                         "updated_at": feedback["updated_at"]}}


# ------------------------------------------------------------------ 日志
# 白名单映射，**绝不拼接用户输入到路径**（chartapi 无鉴权，防路径穿越）
_LOG_FILES: dict[str, str] = {
    "monitor": "monitor.log",
    "monitor_stdout": "monitor_stdout.log",
    "panel": "panel.log",
    "panel_stdout": "panel_stdout.log",
    "chartapi": "chartapi.out.log",
    "chartapi_stdout": "chartapi_stdout.log",
    "watchdog": "watchdog.log",
}


def _log_path(name: str) -> Path:
    fname = _LOG_FILES.get((name or "").strip())
    if not fname:
        raise HTTPException(
            status_code=422,
            detail=f"未知日志 {name!r}，可选：{sorted(_LOG_FILES)}")
    base = Path(config.LOG_DIR)
    # 手机部署（mobile/inner_ctl.sh）把面板/图表进程的 stdout 重定向到
    # *_stdout.log，没有 PC 上的 panel.log / chartapi.out.log ⇒ 链路页
    # 那两个源会一直是空的。这里按「同名优先、stdout 兜底」解析。
    for cand in (fname,
                 fname.replace(".out.log", "_stdout.log"),
                 fname.replace(".log", "_stdout.log")):
        p = base / cand
        if p.exists():
            return p
    return base / fname


def _decode(raw: bytes) -> str:
    """日志编码自适应。

    `*_stdout.log` 是 `subprocess` 重定向产物 —— Windows 下按 cp936 写盘，
    而 `monitor.log` 是 logging 的 UTF-8。先试 UTF-8，失败再退 GBK，
    否则中文日志在手机上全是 `��`。
    """
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_line(line: str) -> dict:
    """`2026-10-19 22:00:43 | INFO    | data_feed | msg` → 结构化行。

    不是该格式（stdout 裸文本、traceback 续行）就原样进 `text`，
    `level` 留空 —— 前端按有无结构和有无 `level` 决定配色。
    """
    parts = line.split(" | ", 3)
    if len(parts) == 4:
        ts, level, tag, text = parts
        return {
            "ts": ts.strip(), "time": ts.strip()[11:19],
            "level": level.strip(), "tag": tag.strip(), "text": text.rstrip(),
        }
    return {"ts": "", "time": "", "level": "", "tag": "", "text": line.rstrip()}


def _read_tail(path: Path, n: int, max_bytes: int = 512 * 1024) -> tuple[list[str], int]:
    """读文件末尾 n 行 → (行列表, 文件字节数)。不整文件读（stdout 有 56MB）。"""
    try:
        size = path.stat().st_size
    except OSError:
        return [], 0
    start = max(0, size - max_bytes)
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return [], size
    lines = _decode(data).splitlines()
    if start > 0 and lines:
        lines = lines[1:]          # 首行多半被截断，丢掉
    return lines[-n:], size


@router.get("/logs")
def logs(name: str = Query("monitor"), lines: int = Query(200, ge=1, le=2000)) -> dict:
    """日志尾部快照（首屏）。持续滚动走 `/api/m/logs/stream`。"""
    path = _log_path(name)
    tail, size = _read_tail(path, lines)
    return {
        "name": name,
        "file": path.name,
        "size": size,
        "lines": [_parse_line(x) for x in tail],
    }


@router.get("/logs/stream")
def logs_stream(name: str = Query("monitor")) -> StreamingResponse:
    """SSE 实时日志流 —— 面板"命令行滚动"的数据源。

    语义：先补发尾部 80 行（新连接不空屏），再从 EOF 持续推送新行。
    ⚠️ 日志轮转（`monitor.log.1` 之类）会让文件变小 ⇒ offset 回退到 0 重读，
    否则会永远卡在越界位置读到空。
    """
    path = _log_path(name)

    async def gen() -> AsyncIterator[bytes]:
        tail, size = _read_tail(path, 80)
        yield _sse({"type": "init", "file": path.name,
                    "lines": [_parse_line(x) for x in tail]})
        offset = size
        idle = 0
        while True:
            await asyncio.sleep(0.8)
            try:
                cur = path.stat().st_size
            except OSError:
                yield _sse({"type": "wait", "msg": "日志文件暂不可读"})
                continue
            if cur < offset:                       # 轮转/截断
                offset = 0
                yield _sse({"type": "reset"})
            if cur > offset:
                try:
                    with path.open("rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                except OSError:
                    continue
                offset += len(chunk)
                out = [_parse_line(x)
                       for x in _decode(chunk).splitlines() if x.strip()]
                if out:
                    yield _sse({"type": "lines", "lines": out})
                idle = 0
            else:
                idle += 1
                if idle % 20 == 0:                 # ~16s 一次心跳，防中间层掐连接
                    yield b": ping\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


def _sse(payload: dict) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


# ------------------------------------------------------------------ 设置
# 可在手机上切换的推送开关。**白名单**：只放 0/1 通道列，
# 不放 webhook_url / tg_token 这类密钥（手机页面不该有写密钥的能力）。
_TOGGLE_LABELS: list[tuple[str, str, str]] = [
    # (列名, 展示名, 分组)
    ("seg_bp_alert", "段买卖点", "段级"),
    ("seg_div_alert", "段背驰", "段级"),
    ("div_alert", "笔背驰", "笔级"),
    ("buy1_alert", "一买", "笔级"),
    ("buy2_alert", "二买", "笔级"),
    ("buy3_alert", "三买", "笔级"),
    ("sell1_alert", "一卖", "笔级"),
    ("sell2_alert", "二卖", "笔级"),
    ("sell3_alert", "三卖", "笔级"),
]
_TOGGLE_KEYS = frozenset(k for k, _, _ in _TOGGLE_LABELS) | {"enabled"}


def _settings_payload() -> dict:
    st = storage.get_alert_settings()
    return {
        "enabled": bool(st.get("enabled")),
        "updated_at": st.get("updated_at"),
        "toggles": [
            {"key": k, "label": label, "group": grp,
             "value": bool(int(st.get(k) or 0))}
            for k, label, grp in _TOGGLE_LABELS
        ],
        # 只回报"是否配置过"，**不回传密钥本身**
        "channels": {
            "webhook": bool(st.get("webhook_url")),
            "telegram": bool(st.get("tg_token") and st.get("tg_chat_id")),
        },
        "symbols": st.get("symbols") or "",
        "trigger_mode": st.get("trigger_mode") or "",
    }


@router.get("/settings")
def get_settings() -> dict:
    return _settings_payload()


@router.post("/settings")
def save_settings(patch: dict[str, Any], request: Request) -> dict:
    """按 patch 局部更新开关。

    写路径已收口：chartapi 不再直接写 monitor.db，只写命令文件交给 monitor
    进程应用（monitor 是预警设置的唯一 DB 写入者）。合并/类型收敛沿用
    storage.merge_alert_settings()，避免全量 UPSERT 把未改字段重置成默认。
    """
    import settings_cmd

    from chartapi.write_guard import require_write_client
    require_write_client(request)
    unknown = sorted(set(patch) - _TOGGLE_KEYS)
    if unknown:
        raise HTTPException(status_code=422,
                            detail=f"不允许修改的字段: {unknown}")
    try:
        settings_cmd.submit({k: bool(v) for k, v in patch.items()},
                            source="chartapi")
    except settings_cmd.SettingsCommandError as exc:
        logger.warning("移动端修改推送设置失败: %s", exc)
        raise HTTPException(status_code=503,
                            detail=f"设置未保存：{exc}") from exc
    logger.info("移动端修改推送设置: %s", sorted(patch))
    return {"ok": True, "settings": _settings_payload()}


def warm() -> None:
    """启动预热：先把 SQLite 长连接建好。

    第一次 `_connect()` 会走 `_db_path()` → Windows 上执行一次 `icacls` 收紧
    目录 ACL（实测 240ms）、POSIX 上 chmod。放在 lifespan 里做，
    比"用户第一次打开页面是空的、等半秒"要好。
    """
    try:
        storage.query_status()
        _now()
    except Exception as exc:  # noqa: BLE001
        logger.warning("移动端预热失败（不影响服务）: %s", exc)
