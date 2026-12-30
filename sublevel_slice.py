"""次级别切片分析（P1，2026-10-01）。

方案：`docs/03-方案与实施/按需嵌套监测_落实计划_2026-10-01.md` P1

## 做什么

给定大级别（`base_iv`）的一个背驰段（`Pc`）的**时间范围** `[p_start, p_end]`，
在**更小的周期**上取同一段时间的 K 线（带预热），**独立重跑**一套缠论结构，
回答三件事：

  ① 这个切片里有没有**段中枢**（几个）；
  ② 是否 ≥2 个（＝**两个连续不重叠中枢 ⇒ 可判趋势**）；
  ③ 切片末端是否给出**同向**的段级一类/二类/三类点（P2 的回锚复核要用）。

## 关键设计

- **自适应下钻**：按 `SUPPORTED_INTERVALS` 从 `base_iv` 逐档向下，取**第一个**
  「段中枢数 ≥ `NEST_SLICE_MIN_ZS`（默认 1）」的周期 —— 用户 2026-10-01 拍板口径
  「直到找到至少一个段中枢为止」。
- **预热**：切片向前多取 `NEST_SLICE_PRE_BARS`（默认 900 > 回放 warmup 500），
  否则切片起点的假笔/假分型会污染结构。
- **锚点缓存**：**只在 `Pc` 锚点（`p_start`）变化时重新选周期**；锚点不变时每根只
  对已定周期做一次分析（成本 ≈ 建一次引擎，实测 ~23 ms / 1500 根）。
- **诚实标注**：一切结论带 `level_proxy=True` —— 这是**周期代理**，
  **不是**"几分几级中枢"（项目是单周期 + 级别代理，见理论总则 T1）。

## 边界

- 本模块**不取数据、不建订阅、不推送**：K 线由调用方通过 `bars_of(iv)` 回调提供，
  未就绪返回 `None` ⇒ 本模块返回 `ok=False` 且 `reason` 说明原因（**宁漏不误**）。
- `has_same_dir_point` 是引擎对**当前末段**的判定（不是历史扫描）；
  历史扫描见 `panels.data._replay_seg_point_history`。
"""
from __future__ import annotations

import bisect
import threading
from dataclasses import dataclass
from datetime import datetime

import config
from logger import get_logger

logger = get_logger("nest.slice")


@dataclass
class SliceResult:
    """一次切片分析的结果。`ok=False` 时看 `reason`。"""

    ok: bool = False
    base_iv: str = ""
    sub_iv: str = ""
    p_start: str = ""
    p_end: str = ""
    n_bars: int = 0
    seg_n: int = 0
    seg_zs_n: int = 0
    trend: bool = False                 # seg_zs_n >= 2
    has_same_dir_point: bool = False
    q_kind: str | None = None
    reason: str = ""
    level_proxy: bool = True            # 🔴 恒 True：本结论是周期代理，非"几分几级"


_SUB_CACHE: dict[tuple, str] = {}       # (symbol, base_iv, p_start_iso) -> 已选 sub_iv
_CACHE_LOCK = threading.Lock()

# O-3（2026-10-02）：缓存键含**段起点** `p_start_iso` ⇒ 每出现一个新段就多一条，
# 长期运行只增不减（段是不断新生的）。它只是"这个段已经选过哪个次级别周期"的
# 记忆，段走完即无用，故按插入顺序 FIFO 裁到上限。
_SUB_CACHE_CAP = 2000


def _cap_sub_cache() -> None:
    """FIFO 裁剪 `_SUB_CACHE`（**必须在 `_CACHE_LOCK` 内调用**）。"""
    if len(_SUB_CACHE) <= _SUB_CACHE_CAP:
        return
    drop = len(_SUB_CACHE) - _SUB_CACHE_CAP
    for k in list(_SUB_CACHE)[:drop]:
        _SUB_CACHE.pop(k, None)
    logger.info("次级别选择缓存超过上限，已丢弃最旧的 %d 条", drop)


def reset_cache() -> None:
    with _CACHE_LOCK:
        _SUB_CACHE.clear()


def cache_size() -> int:
    with _CACHE_LOCK:
        return len(_SUB_CACHE)


def _iso(dt) -> str:
    return dt.isoformat() if isinstance(dt, datetime) else str(dt or "")


def candidate_intervals(base_iv: str, steps: int | None = None) -> list[str]:
    """从 `base_iv` 向下逐档给出候选周期（**近 → 远**）。

    两个约束（2026-10-01 晚用户口径「不限级别，最多到 **1 分钟**」）：
    - `NEST_SUB_STEPS`：档数**上限**，**0 = 不限**（默认）⇒ 一路取到下限为止；
    - `NEST_MIN_SUB_INTERVAL`：**下限**（默认 **1m**），低于它的周期一律剔除
      —— 唯一作用是控噪音（1m 噪音极大、根数约为 15m 的 15 倍）。
    """
    order = tuple(config.SUPPORTED_INTERVALS)
    if base_iv not in order:
        return []
    if steps is None:
        steps = int(getattr(config, "NEST_SUB_STEPS", 0) or 0)      # 0 = 不限
    i = order.index(base_iv)
    floor_iv = str(getattr(config, "NEST_MIN_SUB_INTERVAL", "") or "").strip()
    fi = order.index(floor_iv) if floor_iv in order else 0
    if steps <= 0:
        # 不限档数：一路向下取到「下限」为止（含下限本身）
        return [order[j] for j in range(i - 1, fi - 1, -1)]
    out = [order[i - j] for j in range(1, steps + 1) if i - j >= 0]
    return [x for x in out if order.index(x) >= fi]


def slice_bars(bars: list, p_start, p_end, pre_bars: int | None = None) -> list:
    """按时间取 `[p_start - 预热, p_end]` 的切片。要求 `bars` 按 `dt` 升序。"""
    if not bars:
        return []
    pre = int(pre_bars if pre_bars is not None
              else getattr(config, "NEST_SLICE_PRE_BARS", 900) or 900)
    dts = [b.dt for b in bars]
    lo = bisect.bisect_left(dts, p_start)
    hi = bisect.bisect_right(dts, p_end)
    return list(bars[max(0, lo - pre):hi])


def accept_point(pt_type: str | None, has_signal: bool) -> bool:
    """该切片的末端点是否被接受为「等到的点」。

    `NEST_REQUIRE_FIRST_POINT`（默认开）⇒ **只认段级一类买卖点**（一类 ≡ 背驰点）。
    用户 2026-10-01 口径：「下探到命中中枢的那一档后，等该级别走出**一类**买卖点」。
    宽松口径会把二类/三类也算数 —— 那不是"背驰点"，语义不同。
    """
    if not has_signal:
        return False
    if not bool(getattr(config, "NEST_REQUIRE_FIRST_POINT", True)):
        return True
    return str(pt_type or "") in ("seg_buy1", "seg_sell1")


def analyze_slice(symbol: str, sub_iv: str, bars: list, p_start, p_end,
                  direction: int | None = None,
                  base_iv: str = "") -> SliceResult:
    """在给定周期上切 `[p_start, p_end]` 并**独立重跑**缠论结构。"""
    res = SliceResult(base_iv=base_iv, sub_iv=sub_iv,
                      p_start=_iso(p_start), p_end=_iso(p_end))
    sl = slice_bars(bars, p_start, p_end)
    res.n_bars = len(sl)
    min_bars = int(getattr(config, "NEST_SLICE_MIN_BARS", 60) or 60)
    if len(sl) < min_bars:
        res.reason = f"切片仅 {len(sl)} 根 < 下限 {min_bars}"
        return res
    try:
        # 局部导入：避免与引擎模块形成导入环，也让本模块可单独测试
        from chanlun_engine import ChanlunEngine  # noqa: PLC0415
        eng = ChanlunEngine(symbol, sub_iv, sl)
        res.seg_n = len(list(eng.seg_list))
        res.seg_zs_n = len(list(eng.seg_zs_list))
        res.trend = res.seg_zs_n >= 2
        if direction:
            pt = (eng.check_segment_buy_point() if direction > 0
                  else eng.check_segment_sell_point())
            res.q_kind = getattr(pt, "point_type", None)
            res.has_same_dir_point = accept_point(
                res.q_kind, bool(getattr(pt, "has_signal", False)))
    except Exception as exc:  # noqa: BLE001
        res.reason = f"建引擎/判定失败：{type(exc).__name__}"
        logger.debug("切片分析失败 %s @ %s: %s", symbol, sub_iv, exc)
        return res
    res.ok = True
    return res


def analyze_auto(symbol: str, base_iv: str, p_start, p_end, bars_of,
                 direction: int | None = None) -> SliceResult:
    """**自适应下钻**：取第一个「段中枢数 ≥ NEST_SLICE_MIN_ZS」的候选周期。

    `bars_of(iv) -> list | None`：取该周期 K 线的回调（**未就绪请返回 None**）。
    逐档尝试的成本 ≈ 每档建一次引擎，故 `NEST_SUB_STEPS` 不宜过大。
    """
    need_zs = int(getattr(config, "NEST_SLICE_MIN_ZS", 1) or 1)
    tried: list[str] = []
    for iv in candidate_intervals(base_iv):
        bars = bars_of(iv)
        if not bars:
            tried.append(f"{iv}:无数据")
            continue
        r = analyze_slice(symbol, iv, bars, p_start, p_end, direction, base_iv)
        if r.ok and r.seg_zs_n >= need_zs:
            r.reason = f"自适应命中（试 {len(tried) + 1} 档）"
            return r
        tried.append(f"{iv}:{r.reason or f'中枢{r.seg_zs_n}'}")
    return SliceResult(base_iv=base_iv, sub_iv="", p_start=_iso(p_start),
                       p_end=_iso(p_end),
                       reason="无候选满足：" + "；".join(tried) if tried else "无候选周期")


def analyze(symbol: str, base_iv: str, p_start, p_end, bars_of,
            direction: int | None = None) -> SliceResult:
    """带**锚点缓存**的入口。

    - 首次（或 `p_start` 变化）：走 `analyze_auto` 自适应选周期，并把结果周期缓存；
    - 之后锚点不变：**只对已定周期现算**（切片末端随时间推进，结论必须新鲜）。
    """
    key = (symbol, base_iv, _iso(p_start))
    with _CACHE_LOCK:
        sub_iv = _SUB_CACHE.get(key)
    if sub_iv is None:
        r = analyze_auto(symbol, base_iv, p_start, p_end, bars_of, direction)
        if r.ok and r.sub_iv:
            with _CACHE_LOCK:
                _SUB_CACHE[key] = r.sub_iv
                _cap_sub_cache()          # O-3：有界化（锁内）
        return r
    bars = bars_of(sub_iv)
    if not bars:
        return SliceResult(base_iv=base_iv, sub_iv=sub_iv, p_start=_iso(p_start),
                           p_end=_iso(p_end),
                           reason=f"已选周期 {sub_iv} 数据未就绪")
    return analyze_slice(symbol, sub_iv, bars, p_start, p_end, direction, base_iv)
