"""MonitorContext 去重状态的**跨重启持久化**（M-3 / 阶段 1.1）。

背景
----
`MonitorContext` 的去重容器（`emitted` / `last_alert_time` / `last_alerted_bi` /
`seg_point_dead` / `tentative_live` / `seg_window_rec`）此前 **100% 只存在于内存**，
进程重启后全部归零 ⇒ 同一事件在重启后必然重新产出（10-01～10-02 实测 4 次，
每次都紧跟进程重启）。通道一旦开启即成为重复推送。

为什么不放 `signals` 表
----------------------
「暂定（provisional）不落库」是**有意取舍**（`main.py:1676` / `:1721` / `:2409`）：
暂定结论不得占用确认信号的去重键与历史记录。且实测生产库 `signals.anchor`
1727 行**全为空**（只有段级路径会写 anchor，而段级暂定又不落库）⇒ 从 `signals`
回填在物理上不可行。故单独落一个小状态文件，与业务表解耦、也不污染历史信号。

为什么 `last_alerted_bi` 必须带类型标签
--------------------------------------
它的值可能是 `datetime`（段锚点 = 离开段 `start_dt`，`segment.py:74`），
而它在 5 处参与 `==` 比较（`main.py:1353/2165/2484/3041/3042`）。JSON 化为字符串后
若直接回填，比较**恒不等** ⇒ 去重静默失效（比不回填更危险，因为更难发现）。
故用 `{__dt__: iso}` 标签往返还原，`datetime.fromisoformat` 精确还原 naive UTC。

口径一致性
----------
`emitted` 在运行期**永不失效**（只按 `_EMIT_CAP` FIFO 淘汰），所以持久化它
与运行期语义完全一致，不会"过宽"。`seg_point_dead` 是防抖名单（口径 B：价格回到
锚定侧即由 `_tent_dead_refresh` 解除），回填后同样可被解除，不会永久吞信号。

不适用场景
----------
`--scan` 回放**不走** `_build_context`、用 `_replay_bars`，因此不受本模块影响，
回放计数不会被回填抑制（这条是硬约束：回填绝不能改变回放结论）。

用法
----
    dedup_state.restore(ctx)   # 建 ctx 后（仅实时链路）
    dedup_state.save(ctx)      # 心跳 / 退出时（锁内快照、锁外 IO）
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from datetime import date, datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# datetime 的往返标签（不能与业务键冲突）
_DT = "__dt__"
_DATE = "__date__"

# 单个容器的回填上限（防坏文件/异常膨胀把内存打爆）
_MAX_ENTRIES = 2000

_BASE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runtime", "dedup")


# ------------------------------------------------------------------ 编解码
def _enc(v: Any) -> Any:
    """datetime/date 打标签；其余交给 json（不可序列化的退化为 str）。"""
    if isinstance(v, datetime):
        return {_DT: v.isoformat()}
    if isinstance(v, date):
        return {_DATE: v.isoformat()}
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _enc(x) for k, x in v.items()}
    return str(v)


def _dec(v: Any) -> Any:
    """`_enc` 的逆运算。还原失败的 datetime 退化为原字符串（宁可不等，也不崩）。"""
    if isinstance(v, dict):
        if _DT in v:
            try:
                return datetime.fromisoformat(v[_DT])
            except (TypeError, ValueError):
                return v[_DT]
        if _DATE in v:
            try:
                return date.fromisoformat(v[_DATE])
            except (TypeError, ValueError):
                return v[_DATE]
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


def _cap(d: dict, name: str) -> dict:
    """回填前裁到 `_MAX_ENTRIES`（保留**最新**的，dict 保插入序）。"""
    if not isinstance(d, dict) or len(d) <= _MAX_ENTRIES:
        return d if isinstance(d, dict) else {}
    drop = len(d) - _MAX_ENTRIES
    for k in list(d.keys())[:drop]:
        d.pop(k, None)
    logger.warning("去重状态 %s 超出上限，已丢弃最旧的 %d 项", name, drop)
    return d


# ------------------------------------------------------------------ 快照 / 回填
def _prune_stale_tentative(tl: dict, max_age_hours: float) -> tuple[dict, int, float]:
    """按**锚点年龄**丢弃过旧的暂定槽位（C，2026-10-17）。

    暂定点是「当下结构」的产物：锚点超过 `max_age_hours` 的槽位，重启后必然与当前
    结构不符 ⇒ 回填后第一轮就被判「已撤销」，形成幽灵撤销（用户报障「一打开就一堆取消」）。

    · `anchor` 是 naive UTC datetime（项目统一口径）⇒ 用 naive UTC now 相减，**不能**
      用 `.timestamp()`（会按本地时区解释，Windows UTC+8 下偏差 8 小时）；
    · 取不到 / 解析失败 → **保留**（宁可多留，不可误删 —— 本函数只做清理，不参与判定）；
    · `max_age_hours <= 0` → 不过滤。

    返回 `(保留的, 丢弃数, 最深年龄小时)`。
    """
    if not isinstance(tl, dict) or not tl:
        return (tl if isinstance(tl, dict) else {}), 0, 0.0
    if max_age_hours <= 0:
        return tl, 0, 0.0
    now = datetime.now(timezone.utc).replace(tzinfo=None)   # naive UTC
    keep: dict = {}
    drop = 0
    deepest = 0.0
    for k, v in tl.items():
        anchor = None
        if isinstance(v, dict):
            a = v.get("anchor")
            if isinstance(a, dict) and _DT in a:
                try:
                    anchor = datetime.fromisoformat(a[_DT])
                except (TypeError, ValueError):
                    anchor = None
            elif isinstance(a, str):
                try:
                    anchor = datetime.fromisoformat(a)
                except (TypeError, ValueError):
                    anchor = None
        if anchor is None:
            keep[str(k)] = v
            continue
        if anchor.tzinfo is not None:          # 防御：带时区的按 UTC 归一到 naive
            anchor = anchor.astimezone(timezone.utc).replace(tzinfo=None)
        age_h = (now - anchor).total_seconds() / 3600.0
        if age_h > deepest:
            deepest = age_h
        if age_h > max_age_hours:
            drop += 1
        else:
            keep[str(k)] = v
    return keep, drop, deepest


def snapshot(ctx, *, tentative_max_age_hours: float = 24.0) -> dict:
    """在**持锁**前提下取一份可序列化的深拷贝（调用方负责锁）。

    `tentative_max_age_hours`（C，2026-10-17）：存盘前按锚点年龄过滤暂定槽位，
    防止磁盘继续积累陈旧点（`<=0` 不过滤）。
    """
    _tl, _tl_drop, _tl_deep = _prune_stale_tentative(
        {str(k): _enc(v) for k, v in ctx.tentative_live.items()
         if isinstance(v, dict)},
        float(tentative_max_age_hours or 0.0))
    if _tl_drop:
        logger.info("暂定槽位存盘已丢弃陈旧项 %d 个（最深 %.1fh > 阈值 %.0fh）",
                    _tl_drop, _tl_deep, float(tentative_max_age_hours or 0.0))
    return {
        "v": 1,
        "ts": time.time(),
        "symbol": getattr(ctx, "symbol", ""),
        "interval": getattr(ctx, "interval", ""),
        "emitted": {str(k): None for k in ctx.emitted},
        "last_alert_time": {str(k): float(v) for k, v in ctx.last_alert_time.items()
                            if isinstance(v, (int, float))},
        "last_alerted_bi": {str(k): _enc(v) for k, v in ctx.last_alerted_bi.items()},
        "seg_point_dead": {str(k): _enc(v) for k, v in ctx.seg_point_dead.items()
                           if isinstance(v, dict)},
        "tentative_live": _tl,
        "seg_window_rec": {str(k): _enc(v) for k, v in ctx.seg_window_rec.items()},
    }


def restore(ctx, *, max_age_hours: float = 168.0,
            tentative_max_age_hours: float = 24.0) -> int:
    """把磁盘快照并回 ctx。返回回填的容器项数（0 = 没回填）。

    失败一律**静默降级为不回填**（去重归零只会导致重复推送，不会因为回填失败
    丢信号——方向必须永远偏向"宁可重复、不可漏推"）。
    """
    path = _path(ctx.symbol, ctx.interval)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logger.warning("去重状态读取失败（按空状态启动）: %s — %s", path, exc)
        return 0

    if not isinstance(data, dict) or data.get("v") != 1:
        logger.warning("去重状态版本不识别（%s），已忽略", data.get("v") if isinstance(data, dict) else "?")
        return 0

    age_h = (time.time() - float(data.get("ts", 0))) / 3600.0
    if max_age_hours > 0 and age_h > max_age_hours:
        logger.info("去重状态已过期（%.1fh > %.1fh），不回填（%s@%s）",
                    age_h, max_age_hours, ctx.symbol, ctx.interval)
        return 0

    n = 0
    with ctx.lock:
        for name, target in (
            ("emitted", ctx.emitted),
            ("last_alert_time", ctx.last_alert_time),
            ("last_alerted_bi", ctx.last_alerted_bi),
            ("seg_point_dead", ctx.seg_point_dead),
            # ⚠️ 「tentative_live」**刻意不在回填列表**（A，2026-10-17 幽灵撤销修复）：
            #    暂定点是「当下结构」的产物，重启后引擎会重新计算；回填陈旧槽位
            #    （实测快照存着 10 天前的锚点）会让第一轮检测批量判「已撤销」，
            #    形成「一打开监控系统就收到一堆取消预警」。
            #    代价：重启后可能重复推一次暂定点 —— 符合「宁可重复、不可漏推」。
            ("seg_window_rec", ctx.seg_window_rec),
        ):
            raw = data.get(name)
            if not isinstance(raw, dict) or not raw:
                continue
            raw = _cap(raw, name)
            if name == "emitted":
                for k in raw:
                    target[str(k)] = None
            else:
                for k, v in raw.items():
                    target[str(k)] = _dec(v)
            n += len(raw)
    if n:
        logger.info("去重状态已回填 %s@%s：%d 项（快照 %.1f 小时前）",
                    ctx.symbol, ctx.interval, n, age_h)
    # C（2026-10-17）：即使暂定槽位不回填，也按锚点年龄统计一次 ——
    # 让「磁盘上还有多少陈旧点」可观测（用户报障「一打开就一堆取消」的取证入口）。
    _tl_raw = data.get("tentative_live")
    if isinstance(_tl_raw, dict) and _tl_raw:
        _keep, _drop, _deep = _prune_stale_tentative(
            _tl_raw, float(tentative_max_age_hours or 0.0))
        logger.info(
            "暂定槽位不回填（A，2026-10-17）：快照 %d 项，按 %.0fh 阈值丢弃 %d 项（最深 %.1fh）",
            len(_tl_raw), float(tentative_max_age_hours or 0.0), _drop, _deep)
    return n


def save(ctx, *, tentative_max_age_hours: float = 24.0) -> bool:
    """落盘。**锁内只做快照，IO 在锁外**（`MonitorContext.lock` 的临界区纪律）。

    `tentative_max_age_hours`：透传给 `snapshot()` 的暂定槽位年龄过滤
    （mobile 包里的 main.py 已按这个关键字调用，本函数签名与之对齐）。
    """
    path = _path(ctx.symbol, ctx.interval)
    try:
        with ctx.lock:
            data = snapshot(ctx, tentative_max_age_hours=tentative_max_age_hours)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # 原子写：先写临时文件再 replace，避免进程被杀时留下半截 JSON
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, path)
        except BaseException:
            with _suppress():
                os.unlink(tmp)
            raise
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("去重状态落盘失败（不影响本轮推送）: %s — %s", path, exc)
        return False


def clear(symbol: str, interval: str) -> bool:
    """删除某个组合的状态文件（换标的/换周期/排障时用）。"""
    try:
        os.unlink(_path(symbol, interval))
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("去重状态删除失败: %s — %s", _path(symbol, interval), exc)
        return False


# ------------------------------------------------------------------ 路径
def _path(symbol: str, interval: str) -> str:
    base = os.environ.get("DEDUP_STATE_DIR") or _BASE_DIR
    safe = "".join(c if (c.isalnum() or c in "-_") else "_"
                   for c in f"{symbol}_{interval}")
    return os.path.join(base, f"{safe}.json")


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True
