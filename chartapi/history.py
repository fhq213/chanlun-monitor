"""历史信号（SQLite `signals` 表）→ 前端信号项（P6-G）。

面板 `chart.py` 的 `signals` 参数 = **「DB 历史信号」+「实时暂定点」**；本模块补上前者，
使前端能看到与面板同样的**历史买卖点/背驰段标记**（此前只有引擎"当下"信号，见 D9）。

**已作废(broken)复算**（面板口径，`chart.py::_add_signal_markers` 的灰色 + ×）：
  · 买点类（`buy*` / `seg_buy*`）：其后任一K线的 `low  < price` → 作废
  · 卖点类（`sell*` / `seg_sell*`）：其后任一K线的 `high > price` → 作废
  · 背驰段（`top`/`bot`）与背驰窗口（`seg_win_*`）**不参与**作废判定
实现用「后缀极值 + 二分」而非逐行扫描，O(bars + rows·log bars)。
"""
from __future__ import annotations

import bisect
import calendar
from datetime import datetime

import storage

from . import kinds, service

# 买卖点前缀（用于作废判定方向）
_BUY_PREFIX = ("buy", "seg_buy")
_SELL_PREFIX = ("sell", "seg_sell")

# 面板 `_add_signal_markers` **只画**这些 kind（其余如 zone_cnl_top / seg_win_* 一律忽略）。
# 与 `theme.SIGNAL_LABEL` 保持一致 —— 由 tests/test_chartapi_structures.py 锁死。
CANON_KINDS = frozenset({
    "top", "bot",
    "buy1", "buy2", "buy3", "sell1", "sell2", "sell3",
    "seg_buy1", "seg_buy2", "seg_buy3", "seg_sell1", "seg_sell2", "seg_sell3",
    # 补全买卖点（2026-10-05，R7）：与 `theme.SIGNAL_LABEL` 同步 ——
    # 漏了会让面板画出"没样式"的野标记（`test_chartapi_structures` 有锁）。
    "seg_fill_buy", "seg_fill_sell",
})

_STR_FMT = "%Y-%m-%d %H:%M:%S"


def _ts(v) -> int | None:
    if isinstance(v, datetime):
        return int(calendar.timegm(v.timetuple()))
    if isinstance(v, str):
        try:
            return int(calendar.timegm(datetime.strptime(v, _STR_FMT).timetuple()))
        except ValueError:
            return None
    return None


def _suffix_extremes(bars) -> tuple[list[int], list[float], list[float]]:
    """返回 (时间戳升序, 后缀最低价, 后缀最高价) —— 供 O(log n) 判「其后是否有穿越」。"""
    ts_list: list[int] = []
    lows: list[float] = []
    highs: list[float] = []
    for b in bars:
        t = _ts(getattr(b, "dt", None))
        if t is None:
            continue
        ts_list.append(t)
        lows.append(float(b.low))
        highs.append(float(b.high))
    n = len(ts_list)
    suf_min = [0.0] * n
    suf_max = [0.0] * n
    mn, mx = float("inf"), float("-inf")
    for i in range(n - 1, -1, -1):
        mn = min(mn, lows[i])
        mx = max(mx, highs[i])
        suf_min[i] = mn
        suf_max[i] = mx
    return ts_list, suf_min, suf_max


def query_signal_items(symbol: str, interval: str, limit: int = 300) -> list[dict]:
    """历史信号 → 前端项：[{t, p, kind, label, side, provisional, broken, level, source}]。

    `label` / `side` 由 `chartapi.kinds` 统一补（与 `/api/structures`、`/api/m/signals`
    同源）—— 前端不再自带中文表，避免"漏抄一个 kind 就渲染成 undefined"。
    """
    sym = symbol.upper()
    rows = storage.query_signals(sym, interval, limit=int(limit))
    if not rows:
        return []
    try:
        bars = service.get_bars(sym, interval)
    except Exception:  # noqa: BLE001  取数失败则不作废判定（不阻塞历史标记）
        bars = []
    ts_list, suf_min, suf_max = _suffix_extremes(bars) if bars else ([], [], [])

    items: list[dict] = []
    for r in rows:
        kind = str(r.get("div_type") or "")
        if kind not in CANON_KINDS:        # 与面板一致：非图形化 kind 直接忽略
            continue
        t = _ts(r.get("bar_dt"))
        price = r.get("price")
        if t is None or price is None:
            continue
        price = float(price)
        broken = False
        if ts_list:
            i = bisect.bisect_right(ts_list, t)      # 其后第一根
            if i < len(ts_list):
                if kind.startswith(_BUY_PREFIX):
                    broken = suf_min[i] < price
                elif kind.startswith(_SELL_PREFIX):
                    broken = suf_max[i] > price
        items.append(kinds.tag({
            "t": t, "p": price, "kind": kind,
            "provisional": False, "broken": broken,
            "level": r.get("div_level"),
            "source": r.get("source"),
        }))
    items.sort(key=lambda x: x["t"])
    return items
