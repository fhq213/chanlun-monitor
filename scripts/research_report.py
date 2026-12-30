#!/usr/bin/env python3
"""研究/复盘报告生成器（P0 契约 §4，task-17）。

读 `data/monitor.db` 的买卖点信号（六类：一/二/三买 + 一/二/三卖），
按 symbol/interval 取**已收盘**K线，计算信号后 20/40 根的**方向收益**
（买点做多、卖点做空，口径同 `scripts/seg_forward_compare.py`），
汇总为 `runtime/research.json`（原子写）+ `runtime/research-report.md`（摘要）。

契约输出（P0-P2-CONTRACT.md §4）::

    {
      "generated_at": "...",
      "signals": {"total": n,
                  "by_type": {"<type>": {"n","mean20","win20","mean40","win40"}, ...},
                  "by_symbol": {"BTCUSDT|15m": {...}},
                  "overall": {"n","mean20","win20","mean40","win40"}},
      "qjt": {"total","pending","confirmed","failed","confirm_ratio","lag_p50","lag_p90"},
      "feedback": {"good","bad","neutral"},
      "period": ["...","..."]
    }

设计约定
--------
- **六类口径**：契约示例用 `seg_buy1`（段级六点），但真实 DB 当前可能只有笔级
  `buy2/buy3/sell3`（且段级尚未入库）。因此默认同时统计**段级 `seg_*` 与笔级
  `buy*/sell*` 两个层级的六类同族信号**；`--strict-seg` 可只保留契约严格段级口径。
  始终排除 `seg_fill_*`（补全点）/ `zone_*`（片区）/ `seg_win_*`（背驰窗口）/ `top|bot`。
- **只读**：DB 用 sqlite `mode=ro` 打开；不写 storage/不 import main。
- **不联网失败不崩**：K 线先读本地缓存（`/root/workspace/acceptance/data/research/`），
  缺失/过期才联网（`engine_factory.fetch_bars`）；失败记录到 `errors` 并继续，
  输出已有部分。`--no-network` 只用缓存。
- **可选依赖**：polars 用于聚合、quantstats 用于整体收益指标；任一不可用/抛错时
  自动退化为纯 Python，不影响 JSON 主体结构。

用法::

    .venv/bin/python scripts/research_report.py                  # 全量，联网
    .venv/bin/python scripts/research_report.py --symbol BTCUSDT --interval 15m
    .venv/bin/python scripts/research_report.py --no-network     # 只用本地缓存
    .venv/bin/python scripts/research_report.py --strict-seg     # 只统计 seg_* 六类
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import intervals  # noqa: E402

DB_PATH = Path(getattr(config, "DB_PATH", str(ROOT / "data" / "monitor.db")))
RUNTIME_DIR = ROOT / "runtime"
OUT_JSON = RUNTIME_DIR / "research.json"
OUT_MD = RUNTIME_DIR / "research-report.md"
# 行情缓存放 acceptance/data（与项目 data/ 隔离；task 允许）
CACHE_DIR = Path(os.getenv("RESEARCH_CACHE_DIR")
                 or "/root/workspace/acceptance/data/research")

# 契约严格口径：段级六类
SEG_POINTS = ("seg_buy1", "seg_sell1", "seg_buy2", "seg_sell2",
              "seg_buy3", "seg_sell3")
# 同族笔级六类（当前 DB 主要信号来源；--strict-seg 可排除）
BI_POINTS = ("buy1", "buy2", "buy3", "sell1", "sell2", "sell3")
HORIZONS = (20, 40)
MAX_FETCH_BARS = 5000
_TERM_SINCE_CACHE_HOURS = 6.0


def _direction(point_type: str) -> int:
    """买点做多(+1)、卖点做空(-1)。"""
    return 1 if "buy" in str(point_type) else -1


# ---------------------------------------------------------------- DB（只读）
def _connect_ro() -> sqlite3.Connection:
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone()
    return row is not None


def _parse_symbols(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [s.strip().upper() for s in str(raw).split(",") if s.strip()]


def load_signals(conn: sqlite3.Connection, *, points: tuple[str, ...],
                 symbols: list[str], interval: str | None,
                 limit: int = 0) -> list[dict]:
    """读六类买卖点信号（按 bar_dt 升序；`limit>0` 取最近 N 条）。"""
    if not points:
        return []
    placeholders = ",".join("?" for _ in points)
    where = [f"div_type IN ({placeholders})"]
    params: list[object] = list(points)
    if symbols:
        where.append("symbol IN (%s)" % ",".join("?" for _ in symbols))
        params.extend(symbols)
    if interval:
        where.append("interval = ?")
        params.append(interval)
    sql = (
        "SELECT id, symbol, interval, div_type, div_level, price, bar_dt, "
        "source, bi_engine, anchor FROM signals WHERE " + " AND ".join(where) +
        " ORDER BY bar_dt ASC, id ASC")
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    if limit and limit > 0:
        rows = rows[-limit:]
    return rows


def load_db_stats(conn: sqlite3.Connection, *, points: tuple[str, ...],
                  symbols: list[str], interval: str | None) -> dict:
    """DB 口径透明化：signals 总行数 + 被六类白名单排除的类型分布（只读）。"""
    where: list[str] = []
    params: list[object] = []
    if symbols:
        where.append("symbol IN (%s)" % ",".join("?" for _ in symbols))
        params.extend(symbols)
    if interval:
        where.append("interval = ?")
        params.append(interval)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    try:
        total = int(conn.execute(
            "SELECT count(*) FROM signals" + where_sql, params).fetchone()[0])
        grouped = {str(r[0]): int(r[1]) for r in conn.execute(
            "SELECT div_type, count(*) FROM signals" + where_sql +
            " GROUP BY div_type", params)}
    except sqlite3.Error:
        return {"db_total": 0, "excluded_by_type": {}}
    whitelist = set(points)
    excluded = {k: v for k, v in grouped.items() if k not in whitelist}
    return {"db_total": total,
            "excluded_by_type": dict(sorted(excluded.items(),
                                            key=lambda kv: -kv[1]))}


def _pct(values: list[float], p: float) -> float | None:
    """线性插值分位数（n<2 时返回唯一值）。"""
    if not values:
        return None
    xs = sorted(values)
    if len(xs) == 1:
        return round(xs[0], 2)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    frac = k - lo
    return round(xs[lo] * (1 - frac) + xs[hi] * frac, 2)


def load_qjt(conn: sqlite3.Connection, *, symbols: list[str],
             interval: str | None) -> dict:
    """QJT 生命周期统计（表不存在时返回 available=False 的空结构）。"""
    base = {"total": 0, "pending": 0, "confirmed": 0, "failed": 0,
            "confirm_ratio": 0.0, "lag_p50": None, "lag_p90": None}
    if not _table_exists(conn, "qjt_events"):
        base["available"] = False
        return base
    where: list[str] = []
    params: list[object] = []
    if symbols:
        where.append("symbol IN (%s)" % ",".join("?" for _ in symbols))
        params.extend(symbols)
    if interval:
        where.append("interval = ?")
        params.append(interval)
    sql = "SELECT state, lag_seconds FROM qjt_events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    states: Counter = Counter()
    lags: list[float] = []
    try:
        for row in conn.execute(sql, params):
            states[str(row["state"])] += 1
            lag = row["lag_seconds"]
            if lag is not None:
                with contextlib.suppress(TypeError, ValueError):
                    lags.append(float(lag))
    except sqlite3.Error:
        base["available"] = False
        return base
    total = sum(states.values())
    confirmed = states.get("confirmed", 0)
    base.update({
        "total": total,
        "pending": states.get("pending", 0),
        "confirmed": confirmed,
        "failed": states.get("failed", 0),
        "confirm_ratio": round(confirmed / total, 4) if total else 0.0,
        "lag_p50": _pct(lags, 0.50),
        "lag_p90": _pct(lags, 0.90),
        "kinds": dict(sorted(states.items())),
        "available": True,
    })
    return base


def load_feedback(conn: sqlite3.Connection, signal_ids: list[int]) -> dict:
    """信号反馈计数（good/bad/neutral；表不存在时全 0）。"""
    base = {"good": 0, "bad": 0, "neutral": 0}
    if not _table_exists(conn, "signal_feedback"):
        base["available"] = False
        return base
    sql = "SELECT rating FROM signal_feedback"
    params: list[object] = []
    if signal_ids:
        chunks = [signal_ids[i:i + 400] for i in range(0, len(signal_ids), 400)]
        counts: Counter = Counter()
        try:
            for chunk in chunks:
                q = ("SELECT rating FROM signal_feedback WHERE signal_id IN (%s)"
                     % ",".join("?" for _ in chunk))
                counts.update(str(r[0]) for r in conn.execute(q, chunk))
        except sqlite3.Error:
            base["available"] = False
            return base
        for k in base:
            if k in counts:
                base[k] = counts[k]
        base["available"] = True
        return base
    try:
        counts = Counter(str(r[0]) for r in conn.execute(sql, params))
    except sqlite3.Error:
        base["available"] = False
        return base
    for k in base:
        if k in counts:
            base[k] = counts[k]
    base["available"] = True
    return base


# ---------------------------------------------------------------- 行情
def _period_seconds(interval: str) -> int | None:
    sec = intervals.INTERVAL_SECONDS.get(interval)
    return int(sec) if sec else None


def _cache_path(symbol: str, interval: str) -> Path:
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in symbol)
    return CACHE_DIR / f"{safe}_{interval}.json"


def _read_cache(path: Path) -> tuple[list[dict], float] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    bars = data.get("bars")
    if not isinstance(bars, list) or not bars:
        return None
    fetched_at = float(data.get("fetched_at") or 0.0)
    return bars, fetched_at


def _write_cache(path: Path, symbol: str, interval: str, bars: list) -> None:
    rows = [{"dt": b.dt.strftime("%Y-%m-%d %H:%M:%S"), "o": b.open,
             "h": b.high, "l": b.low, "c": b.close, "v": b.vol} for b in bars]
    payload = {"symbol": symbol, "interval": interval,
               "fetched_at": time.time(), "bars": rows}
    _atomic_write_text(
        path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _needed_bars(earliest_dt: str, interval: str) -> int:
    """从最早信号到现在的根数 + 40 根前向余量 + 缓冲。"""
    period = _period_seconds(interval)
    if not period:
        return MAX_FETCH_BARS
    try:
        start = datetime.fromisoformat(str(earliest_dt))
    except ValueError:
        return MAX_FETCH_BARS
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    span = max(0.0, (now - start).total_seconds())
    need = int(span / period) + max(HORIZONS) + 30
    return max(max(HORIZONS) + 30, min(MAX_FETCH_BARS, need))


def _load_bars(symbol: str, interval: str, needed: int, *,
               refresh: bool, offline: bool,
               errors: list[dict]) -> list:
    """缓存优先；缺失/不足/过期时联网。失败返回 []（记录错误，不抛）。"""
    from czsc import Freq, RawBar  # 延迟导入：--help 不依赖 czsc

    cache = _cache_path(symbol, interval)
    cached = None if refresh else _read_cache(cache)
    if cached is not None:
        rows, fetched_at = cached
        fresh = (time.time() - fetched_at) < _TERM_SINCE_CACHE_HOURS * 3600
        if fresh and len(rows) >= needed:
            return _rows_to_bars(symbol, interval, rows[-needed:], Freq, RawBar)
    if offline:
        if cached is not None:
            rows, _ = cached
            errors.append({"scope": f"{symbol}|{interval}", "kind": "offline_cache",
                           "error": f"离线且缓存不足（{len(rows)}<{needed}），使用现有缓存"})
            return _rows_to_bars(symbol, interval, rows, Freq, RawBar)
        errors.append({"scope": f"{symbol}|{interval}", "kind": "offline",
                       "error": "离线且无本地缓存"})
        return []
    try:
        from engine_factory import fetch_bars  # 延迟导入，避免无网络环境 import 失败

        bars = fetch_bars(symbol, interval, needed, timeout=20, retries=2,
                          min_bars=min(10, max(HORIZONS)))
        if bars:
            _write_cache(cache, symbol, interval, bars)
        return bars
    except Exception as exc:  # noqa: BLE001 网络/依赖/数据不足一律降级
        errors.append({"scope": f"{symbol}|{interval}", "kind": "fetch",
                       "error": f"{type(exc).__name__}: {exc}"[:300]})
        if cached is not None:
            rows, _ = cached
            errors.append({"scope": f"{symbol}|{interval}", "kind": "cache_fallback",
                           "error": f"联网失败，退回本地缓存 {len(rows)} 根"})
            return _rows_to_bars(symbol, interval, rows, Freq, RawBar)
        return []


def _rows_to_bars(symbol: str, interval: str, rows: list[dict], freq_enum, raw_bar):
    freq = getattr(freq_enum, {"1m": "F1", "3m": "F3", "5m": "F5", "15m": "F15",
                               "30m": "F30", "1h": "F60", "2h": "F120",
                               "4h": "F240", "6h": "F360", "1d": "D",
                               "1w": "W", "1M": "M"}.get(interval, "F15"))
    out = []
    for r in rows:
        try:
            dt = datetime.fromisoformat(str(r["dt"]))
        except (KeyError, ValueError):
            continue
        out.append(raw_bar(symbol=symbol, dt=dt, freq=freq,
                           open=float(r["o"]), close=float(r["c"]),
                           high=float(r["h"]), low=float(r["l"]),
                           vol=float(r.get("v") or 0.0),
                           amount=float(r.get("v") or 0.0) * float(r["c"])))
    return out


# ---------------------------------------------------------------- 收益/汇总
def compute_returns(signals: list[dict], bars: list) -> tuple[list[dict], int]:
    """逐信号计算 20/40 根方向收益（%）。

    返回 `(rows, missing)`；rows 每项 = {type,symbol,interval,ret20,ret40}。
    入场 = 信号 K 线（bar_dt）收盘价；出场 = bar_dt + h 根收盘价；
    买点做多、卖点做空（同 `scripts/seg_forward_compare.py` 口径）。
    """
    if not bars:
        return [], len(signals)
    index = {b.dt.strftime("%Y-%m-%d %H:%M:%S"): i for i, b in enumerate(bars)}
    rows: list[dict] = []
    missing = 0
    for sig in signals:
        idx = index.get(str(sig.get("bar_dt") or "").strip())
        if idx is None:
            missing += 1
            continue
        direction = _direction(sig["div_type"])
        base = float(bars[idx].close)
        if base <= 0:
            missing += 1
            continue
        rec = {"type": str(sig["div_type"]),
               "symbol": str(sig["symbol"]), "interval": str(sig["interval"])}
        for h in HORIZONS:
            j = idx + h
            rec[f"ret{h}"] = (round((float(bars[j].close) / base - 1.0)
                                    * 100.0 * direction, 3)
                              if j < len(bars) else None)
        rows.append(rec)
    return rows, missing


def _agg(rows: list[dict]) -> dict:
    """一组信号的 n / mean20 / win20 / mean40 / win40（缺失期为 None）。"""
    out: dict = {"n": len(rows)}
    for h in HORIZONS:
        vals = [float(r[f"ret{h}"]) for r in rows if r.get(f"ret{h}") is not None]
        out[f"n{h}"] = len(vals)
        out[f"mean{h}"] = round(statistics.fmean(vals), 4) if vals else None
        out[f"win{h}"] = (round(sum(1 for v in vals if v > 0) / len(vals), 4)
                          if vals else None)
    return out


def _agg_with_polars(rows: list[dict]) -> dict | None:
    """用 polars 聚合（安装/调用失败返回 None → 纯 Python 兜底）。"""
    try:
        import polars as pl  # 延迟导入
    except Exception:  # noqa: BLE001
        return None
    try:
        df = pl.DataFrame(rows) if rows else pl.DataFrame(
            schema={"type": pl.Utf8})
        if df.height == 0:
            return _agg(rows)
        out: dict = {"n": int(df.height)}
        for h in HORIZONS:
            col = f"ret{h}"
            if col not in df.columns:
                out[f"n{h}"] = 0
                out[f"mean{h}"] = None
                out[f"win{h}"] = None
                continue
            s = df[col].drop_nulls()
            out[f"n{h}"] = int(s.len())
            out[f"mean{h}"] = round(float(s.mean()), 4) if s.len() else None
            out[f"win{h}"] = (round(float((s > 0).mean()), 4)
                              if s.len() else None)
        return out
    except Exception:  # noqa: BLE001
        return None


def _max_drawdown(rets: list[float]) -> float | None:
    """收益序列（小数）→ 复利权益曲线的最大回撤（负值，如 -0.05 = -5%）。"""
    if not rets:
        return None
    equity = peak = 1.0
    mdd = 0.0
    for r in rets:
        equity *= (1.0 + float(r))
        peak = max(peak, equity)
        if peak > 0:
            mdd = min(mdd, equity / peak - 1.0)
    return round(mdd, 4)


def _quantstats_metrics(rows: list[dict]) -> dict | None:
    """quantstats 整体收益指标（附加信息；逐项 try，失败不影响 JSON）。

    ⚠️ quantstats 的 `max_drawdown` 需要带 DatetimeIndex 的序列（本数据集是
    逐信号收益、无自然时间索引），故最大回撤用**同一复利权益曲线**在本地计算，
    其余 sharpe/sortino/win_rate 走 quantstats；import/单指标失败均降级为 None。
    """
    try:
        import quantstats as qs  # 延迟导入（本机 import 约 6~7s）
    except Exception:  # noqa: BLE001
        return None
    out: dict = {}
    for h in HORIZONS:
        rets = [float(r[f"ret{h}"]) / 100.0 for r in rows
                if r.get(f"ret{h}") is not None]
        if len(rets) < 2:
            out[f"h{h}"] = None
            continue
        metrics: dict = {"n": len(rets),
                         "max_drawdown": _max_drawdown(rets)}
        try:
            import pandas as pd
            series = pd.Series(rets)
        except Exception:  # noqa: BLE001
            series = None
        for name in ("sharpe", "sortino", "win_rate"):
            value = None
            if series is not None:
                try:
                    value = round(float(getattr(qs.stats, name)(series)), 4)
                except Exception:  # noqa: BLE001 单指标失败只置 None
                    value = None
            metrics[name] = value
        out[f"h{h}"] = metrics
    return out


# ---------------------------------------------------------------- 输出
def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _fmt(v: float | None, suffix: str = "") -> str:
    return "-" if v is None else f"{v:.2f}{suffix}"


def build_markdown(payload: dict) -> str:
    sig = payload.get("signals", {})
    overall = sig.get("overall", {})
    lines = [
        "# 研究/复盘摘要（research_report.py）",
        "",
        f"- 生成时间：{payload.get('generated_at', '')}",
        f"- 信号来源：六类买卖点（`{'strict-seg' if sig.get('strict_seg') else 'seg+bi'}`），"
        f"命中 **{sig.get('total', 0)}** 条（DB 总行数 {sig.get('db_total', '-')}；"
        f"其余类型已按契约排除）；行情缺失 {sig.get('missing_bars', 0)} 条",
        f"- 统计区间：{payload.get('period') or '-'}",
        "",
        "## 整体（20/40 根方向收益）",
        "",
        "| n | mean20 | win20 | mean40 | win40 |",
        "|---|---|---|---|---|",
        f"| {overall.get('n')} | {_fmt(overall.get('mean20'), '%')} "
        f"| {_fmt(overall.get('win20'), '')} | {_fmt(overall.get('mean40'), '%')} "
        f"| {_fmt(overall.get('win40'), '')} |",
        "",
        "## 按类型",
        "",
        "| 类型 | n | mean20 | win20 | mean40 | win40 |",
        "|---|---|---|---|---|---|",
    ]
    for k, v in sorted((sig.get("by_type") or {}).items()):
        lines.append(
            f"| {k} | {v.get('n')} | {_fmt(v.get('mean20'), '%')} "
            f"| {_fmt(v.get('win20'))} | {_fmt(v.get('mean40'), '%')} "
            f"| {_fmt(v.get('win40'))} |")
    lines += ["", "## 按品种/周期", "",
              "| 组合 | n | mean20 | win20 | mean40 | win40 |",
              "|---|---|---|---|---|---|"]
    for k, v in sorted((sig.get("by_symbol") or {}).items()):
        lines.append(
            f"| {k} | {v.get('n')} | {_fmt(v.get('mean20'), '%')} "
            f"| {_fmt(v.get('win20'))} | {_fmt(v.get('mean40'), '%')} "
            f"| {_fmt(v.get('win40'))} |")
    qjt = payload.get("qjt") or {}
    fb = payload.get("feedback") or {}
    lines += [
        "",
        "## QJT 生命周期",
        "",
        (f"- available={qjt.get('available')} total={qjt.get('total')} "
         f"pending={qjt.get('pending')} confirmed={qjt.get('confirmed')} "
         f"failed={qjt.get('failed')} confirm_ratio={qjt.get('confirm_ratio')} "
         f"lag_p50={qjt.get('lag_p50')} lag_p90={qjt.get('lag_p90')}"),
        "",
        "## 反馈",
        "",
        (f"- available={fb.get('available')} good={fb.get('good')} "
         f"bad={fb.get('bad')} neutral={fb.get('neutral')}"),
        "",
        "## 附加指标（quantstats，失败为 null）",
        "",
        f"```json\n{json.dumps(sig.get('overall_metrics'), ensure_ascii=False, indent=1)}\n```",
    ]
    errs = payload.get("errors") or []
    if errs:
        lines += ["", f"## 失败/降级项（{len(errs)}）", ""]
        lines += [f"- `{e.get('scope')}` [{e.get('kind')}] {e.get('error')}"
                  for e in errs[:20]]
        if len(errs) > 20:
            lines.append(f"- …（其余 {len(errs) - 20} 条见 JSON.errors）")
    return "\n".join(lines) + "\n"


def build_payload(*, symbols: list[str], interval: str | None, limit: int,
                  strict_seg: bool, offline: bool, refresh: bool) -> dict:
    errors: list[dict] = []
    points = SEG_POINTS if strict_seg else SEG_POINTS + BI_POINTS
    try:
        conn = _connect_ro()
    except sqlite3.Error as exc:
        return {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "error": f"DB 打不开: {type(exc).__name__}: {exc}",
            "signals": {"total": 0, "by_type": {}, "by_symbol": {},
                        "overall": {"n": 0, "mean20": None, "win20": None,
                                    "mean40": None, "win40": None}},
            "qjt": {"total": 0, "pending": 0, "confirmed": 0, "failed": 0,
                    "confirm_ratio": 0.0, "lag_p50": None, "lag_p90": None},
            "feedback": {"good": 0, "bad": 0, "neutral": 0},
            "period": [],
            "errors": [{"scope": "db", "kind": "open",
                        "error": f"{type(exc).__name__}: {exc}"}],
        }
    try:
        signals = load_signals(conn, points=points, symbols=symbols,
                               interval=interval, limit=limit)
        db_stats = load_db_stats(conn, points=points, symbols=symbols,
                                 interval=interval)
    except sqlite3.Error as exc:
        signals = []
        db_stats = {"db_total": 0, "excluded_by_type": {}}
        errors.append({"scope": "signals", "kind": "query",
                       "error": f"{type(exc).__name__}: {exc}"})
    qjt = load_qjt(conn, symbols=symbols, interval=interval)
    signal_ids = [int(s["id"]) for s in signals if s.get("id") is not None]
    feedback = load_feedback(conn, signal_ids)
    conn.close()

    # 按 symbol/interval 分组取行情并计算前向收益
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for sig in signals:
        groups[(str(sig["symbol"]), str(sig["interval"]))].append(sig)
    computed: list[dict] = []
    missing_total = 0
    for (symbol, iv), sigs in sorted(groups.items()):
        if _period_seconds(iv) is None:
            errors.append({"scope": f"{symbol}|{iv}", "kind": "interval",
                           "error": f"不支持的周期 {iv!r}"})
            missing_total += len(sigs)
            continue
        earliest = min(str(s["bar_dt"]) for s in sigs)
        needed = _needed_bars(earliest, iv)
        bars = _load_bars(symbol, iv, needed, refresh=refresh,
                          offline=offline, errors=errors)
        if not bars:
            missing_total += len(sigs)
            continue
        rows, missing = compute_returns(sigs, bars)
        computed.extend(rows)
        missing_total += missing

    by_type: dict[str, dict] = {}
    for t in sorted({str(r["type"]) for r in computed}):
        sub = [r for r in computed if r["type"] == t]
        by_type[t] = _agg_with_polars(sub) or _agg(sub)
    by_symbol: dict[str, dict] = {}
    for key in sorted({f"{r['symbol']}|{r['interval']}" for r in computed}):
        sub = [r for r in computed
               if f"{r['symbol']}|{r['interval']}" == key]
        by_symbol[key] = _agg_with_polars(sub) or _agg(sub)
    overall_sample = _agg_with_polars(computed) if computed else None
    agg_engine = "polars" if overall_sample is not None else "python"
    overall = (overall_sample if overall_sample is not None
               else (_agg(computed) if computed
                     else {"n": 0, "mean20": None, "win20": None,
                           "mean40": None, "win40": None}))
    overall_metrics = _quantstats_metrics(computed) if computed else None
    period = ([min(str(s["bar_dt"]) for s in signals),
               max(str(s["bar_dt"]) for s in signals)] if signals else [])
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "signals": {
            "total": len(signals),
            "by_type": by_type,
            "by_symbol": by_symbol,
            "overall": overall or {"n": 0, "mean20": None, "win20": None,
                                   "mean40": None, "win40": None},
            "missing_bars": missing_total,
            "strict_seg": bool(strict_seg),
            "overall_metrics": overall_metrics,
            # 透明化：聚合/指标分别用了哪个引擎（polars/quantstats 不可用时自动退化）
            "agg_engine": agg_engine,
            "metrics_engine": ("quantstats" if overall_metrics is not None
                               else "none"),
            # 口径透明：DB 里还有多少非六类信号被排除（面板/复盘可解释 n 的差异）
            "db_total": db_stats["db_total"],
            "excluded_by_type": db_stats["excluded_by_type"],
        },
        "qjt": qjt,
        "feedback": feedback,
        "period": period,
        "errors": errors,
    }
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="研究/复盘报告：六类买卖点前向收益 + QJT/反馈统计")
    parser.add_argument("--symbol", default="",
                        help="只统计该品种（可逗号分隔多个）")
    parser.add_argument("--interval", default="",
                        help="只统计该周期（如 15m/4h）")
    parser.add_argument("--limit", type=int, default=0,
                        help="只取最近 N 条信号（默认全部）")
    parser.add_argument("--strict-seg", action="store_true",
                        help="只统计契约严格口径的段级六类 seg_*（默认含笔级六类）")
    parser.add_argument("--no-network", action="store_true",
                        help="只用本地缓存，不联网（缓存缺失记录到 errors）")
    parser.add_argument("--refresh", action="store_true", help="忽略缓存重新拉取")
    parser.add_argument("--out", default=str(OUT_JSON), help="JSON 输出路径")
    parser.add_argument("--md", default=str(OUT_MD), help="Markdown 输出路径")
    parser.add_argument("--quiet", action="store_true", help="不打印摘要")
    args = parser.parse_args(argv)

    start = time.time()
    payload = build_payload(
        symbols=_parse_symbols(args.symbol),
        interval=(args.interval or "").strip() or None,
        limit=max(0, int(args.limit or 0)),
        strict_seg=bool(args.strict_seg),
        offline=bool(args.no_network),
        refresh=bool(args.refresh),
    )
    out = Path(args.out)
    md = Path(args.md)
    _atomic_write_text(out, json.dumps(payload, ensure_ascii=False, indent=1))
    with contextlib.suppress(OSError):
        _atomic_write_text(md, build_markdown(payload))
    if not args.quiet:
        sig = payload["signals"]
        print(f"[research] 信号 {sig.get('total')} 条 / 有效 {sig.get('overall', {}).get('n')} 条，"
              f"missing_bars={sig.get('missing_bars')}，errors={len(payload.get('errors') or [])}")
        print(f"[research] overall: {json.dumps(sig.get('overall'), ensure_ascii=False)}")
        print(f"[research] qjt: {json.dumps(payload.get('qjt'), ensure_ascii=False)}")
        print(f"[research] feedback: {json.dumps(payload.get('feedback'), ensure_ascii=False)}")
        print(f"[research] 输出 {out} / {md}（{time.time() - start:.1f}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
