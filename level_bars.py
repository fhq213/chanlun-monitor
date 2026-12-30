"""LevelGraph Phase 1：K 线归属（bar_map）纯函数。

只负责「低级别 K 线 → 父级别 K 线」的时间包含映射，不建引擎、不取网络、不推送。
窗口口径：低级别某根 K 线的**开盘时间**落在父级别某根 K 线的
`[父开盘, 父开盘 + 父周期秒数)` 内，即归入该父 K 线；否则为 None（缺口/超出范围）。

注意：这是**周期代理**的时间对齐，不是理论级别的严格分解；理论级别关系见
`level_graph.py` 与 `level-qjt-design.md`。
"""
from __future__ import annotations

import bisect
from datetime import datetime

from intervals import interval_seconds

__all__ = [
    "bar_open_ms",
    "map_lower_to_parent",
    "map_stats",
    "bars_last_dt",
]


def _to_ms(dt) -> int | None:
    """把 datetime / pandas.Timestamp / 数值时间戳转成毫秒。"""
    if dt is None:
        return None
    if isinstance(dt, (int, float)):
        # 约定：>=1e12 视为毫秒，否则视为秒
        return int(dt if dt >= 1e12 else dt * 1000)
    ts = getattr(dt, "timestamp", None)
    if callable(ts):
        try:
            return int(float(ts()) * 1000)
        except Exception:  # noqa: BLE001
            return None
    if isinstance(dt, str):
        try:
            return int(datetime.fromisoformat(dt.replace("Z", "+00:00")).timestamp() * 1000)
        except ValueError:
            return None
    return None


def bar_open_ms(bar) -> int | None:
    """K 线对象的开盘时间（毫秒）；取不到返回 None。"""
    return _to_ms(getattr(bar, "dt", None))


def map_lower_to_parent(lower_bars: list, parent_bars: list,
                        parent_interval: str) -> list[int | None]:
    """逐根返回低级别 K 线归属的父级别下标（None = 不在任何父 K 线窗口内）。

    要求 `parent_bars` 按开盘时间升序（引擎 `engine.bars` 满足）；函数只读。
    """
    if not lower_bars or not parent_bars:
        return [None] * len(lower_bars or [])
    opens: list[int] = []
    for p in parent_bars:
        ms = bar_open_ms(p)
        if ms is not None:
            opens.append(ms)
    if not opens:
        return [None] * len(lower_bars)
    # 父周期窗口宽度；用 interval_seconds 而不是相邻差，避免缺口把窗口拉长
    span_ms = int(interval_seconds(parent_interval, default=0) * 1000)
    out: list[int | None] = []
    for low in lower_bars:
        ms = bar_open_ms(low)
        if ms is None:
            out.append(None)
            continue
        i = bisect.bisect_right(opens, ms) - 1
        if i < 0:
            out.append(None)
            continue
        if span_ms > 0 and ms >= opens[i] + span_ms:
            out.append(None)          # 落在父 K 线缺口里
            continue
        out.append(i)
    return out


def map_stats(mapping: list[int | None]) -> dict:
    """bar_map 的覆盖率统计（供 payload/日志，不参与判定）。"""
    total = len(mapping)
    mapped = sum(1 for x in mapping if x is not None)
    unmapped = total - mapped
    parent_idxs = [x for x in mapping if x is not None]
    return {
        "total": total,
        "mapped": mapped,
        "unmapped": unmapped,
        "coverage": round(mapped / total, 4) if total else 0.0,
        "first_parent_idx": parent_idxs[0] if parent_idxs else None,
        "last_parent_idx": parent_idxs[-1] if parent_idxs else None,
        "distinct_parents": len(set(parent_idxs)),
    }


def bars_last_dt(bars: list) -> str | None:
    """最后一根 K 线的开盘时间字符串（只用于展示/日志）。"""
    if not bars:
        return None
    dt = getattr(bars[-1], "dt", None)
    return str(dt) if dt is not None else None
