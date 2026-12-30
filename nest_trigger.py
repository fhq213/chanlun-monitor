"""按需嵌套监测 · 触发与激活（P0，2026-10-01）。

方案：`docs/03-方案与实施/按需嵌套监测_落实计划_2026-10-01.md`

## 职责（单一）

判定「某 `(symbol, base_iv)` 是否满足**激活其次级别**的条件」，满足时往
`monitor_intervals` 插一行 `source='auto_nest'` —— 热加载（`sync_monitor_targets`，
默认 5 s 轮询）会据此自动建引擎 + 重组 WS 订阅。
**本模块不建引擎、不订阅、不判定次级别结构**（那是 P1 `sublevel_slice` 的事）。

## 边界（2026-10-01 用户拍板）

- **不做退出**：用户明确「不需要冷却期」。而"背驰一消失就退订"会随**虚拟段重锚**反复抖动
  ⇒ 本阶段**只单向激活**，退订单独立项。
- **不推送**：只插行 + 记日志。段背驰本身是"窗口、只上图不推送"，级联只需**内部感知**。
- **深度恒为 1**：只有**手动**监控的周期能下探；被自动激活的周期不再往下（两处共用 `_drill_allowed`）。
- **零侵入**：`on_bar_close` 的异常一律吞掉，绝不影响 `on_kline_close` 主流程。

## 去抖

段背驰会随虚拟段重锚反复出现 / 消失 ⇒ 需**连续** `NEST_TRIGGER_BARS` 根收盘都判定为背驰
才触发，且**只在刚好达标那一根**动作（避免达标后每根都尝试）。

## 状态

`_STATE` 是**进程内内存态**，重启后清零重新计数；与之配套的是"激活行已落库" ——
次级别已在监控列表里会被直接跳过（幂等），故重启不会重复激活。
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import config
import storage
import sublevel_slice
from logger import get_logger

# ---------------------------------------------------------------- 后台执行器
# 2026-10-01 晚：`_maybe_record_point` 可能触发**按需拉取次级别历史**（网络，秒级）
# ＋建切片引擎，而 `on_bar_close` 是在**收盘链路**上被同步调用的
# ⇒ 必须丢后台，否则拖慢 WS 收盘处理（本项目有「临界区不做 IO」纪律）。
# 1 个 worker 足够（嵌套极稀），串行还能避免同时对多份历史发起拉取。
_EXEC = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nest")

logger = get_logger("nest")

_STATE: dict[tuple[str, str], dict] = {}
_STATE_LOCK = threading.Lock()
_RECENT: list[float] = []          # 激活时间戳（单调钟），用于每分钟限流
_POINT_DONE: dict[tuple, None] = {}   # 已落库的嵌套暂定点 (symbol, base_iv, p_start, is_buy)

# O-3（2026-10-02）：`_POINT_DONE` **只增不减** —— 每出现一个嵌套暂定点就多一条，
# 长期运行（7 标的 × 3 周期 × 数月）会单调膨胀。它只需覆盖「最近一段时间内
# 可能被重试/去重的点」，故按插入顺序 FIFO 裁到上限。
# 注：`_STATE` 的键是 `(symbol, base_iv)` —— 受 `MAX_MONITOR_SYMBOLS`
# 与 `MAX_INTERVALS_PER_SYMBOL` 天然约束（≤ 21），**不需要**上界；
# `_RECENT` 已按 60s 时间窗裁剪（见 `_allow_now`），同样有界。
_POINT_DONE_CAP = 5000


def _cap_point_done() -> None:
    """FIFO 裁剪 `_POINT_DONE`（**必须在 `_STATE_LOCK` 内调用**）。

    dict 自 3.7 起保插入序 ⇒ `next(iter(...))` 即最早登记的键。
    """
    if len(_POINT_DONE) <= _POINT_DONE_CAP:
        return
    drop = len(_POINT_DONE) - _POINT_DONE_CAP
    for k in list(_POINT_DONE)[:drop]:
        _POINT_DONE.pop(k, None)
    logger.info("嵌套暂定点去重表超过上限，已丢弃最旧的 %d 条", drop)


def reset_state() -> None:
    """清空内存态（供测试与运行期复位）。"""
    with _STATE_LOCK:
        _STATE.clear()
        _RECENT.clear()
        _POINT_DONE.clear()


def point_recorded_count() -> int:
    """已落库的嵌套暂定点数（观测用）。"""
    with _STATE_LOCK:
        return len(_POINT_DONE)


def streak_of(symbol: str, base_iv: str) -> int:
    """当前连续背驰根数（观测用）。"""
    with _STATE_LOCK:
        return int(_STATE.get((symbol, base_iv), {}).get("streak", 0))


def sub_interval_of(base_iv: str) -> str | None:
    """取比 `base_iv` 向下 **`NEST_SUB_STEPS` 档** 的受支持周期；越界返回 None。

    `NEST_SUB_STEPS=0`（不限，现行默认）在本函数取 `max(1,·)` = **最近一档**：
    `4h→2h`、`1h→30m`（激活只补**最近一档**；更深的档由 P2 切片**自适应下钻**负责）。
    **受 `NEST_MIN_SUB_INTERVAL` 下限约束**：低于下限时**夹到下限**
    （下限唯一作用是控噪音；现行下限 **1m** 由用户拍板 —— "最多放大到 1 分钟"）。

    注：自适应下钻（直到切片能出段中枢）由 **P2 切片分析**负责
    （`sublevel_slice.candidate_intervals` 遍历全部候选）；本函数只服务**激活**。
    """
    order = tuple(config.SUPPORTED_INTERVALS)
    if base_iv not in order:
        return None
    steps = max(1, int(getattr(config, "NEST_SUB_STEPS", 4) or 1))
    i = order.index(base_iv) - steps
    if i < 0:
        return None
    sub = order[i]
    floor_iv = str(getattr(config, "NEST_MIN_SUB_INTERVAL", "") or "").strip()
    if floor_iv in order and order.index(sub) < order.index(floor_iv):
        sub = floor_iv                       # 夹到下限
    return None if sub == base_iv else sub


def _rate_allow() -> bool:
    """每分钟激活限流（避免多品种在同一根大周期收盘同时拉历史）。"""
    limit = int(getattr(config, "NEST_ACTIVATE_PER_MIN", 2) or 0)
    if limit <= 0:
        return True
    now = time.monotonic()
    with _STATE_LOCK:
        _RECENT[:] = [t for t in _RECENT if now - t < 60.0]
        if len(_RECENT) >= limit:
            return False
        _RECENT.append(now)
    return True


def on_bar_close(symbol: str, base_iv: str, engine, bars_of=None) -> None:
    """每根收盘由 `main.on_kline_close` 调用。**异常绝不外抛**（热路径纪律）。

    `bars_of(iv) -> list | None`：取**次级别** K 线的回调（未就绪请返回 `None`）。
    P2 的嵌套暂定点需要它；不传则 P2 部分自动跳过（**P0 的激活不受影响**）。

    ⚠️ **分工（2026-10-01 晚）**：
      · `_evaluate`（激活：纯 DB 读写，微秒级）⇒ **留在收盘线程**同步做；
      · `_maybe_record_point`（切片分析：可能含**按需拉网络 + 建引擎**，秒级）
        ⇒ **投递到后台线程**（`_EXEC`）。否则会拖住 WS 收盘处理。
    """
    try:
        _evaluate(symbol, base_iv, engine)
        if not bool(getattr(config, "NEST_POINT_ENABLED", False)) or bars_of is None:
            return
        try:
            _EXEC.submit(_record_guarded, symbol, base_iv, engine, bars_of)
        except RuntimeError as exc:
            # 2026-11-20 日志审计：停机/重启窗口里线程池可能已 shutdown，
            # 而 WS 收盘回调仍在投递最后一根 → `cannot schedule new futures after shutdown`。
            # 这不是故障：本次后台任务跳过即可，否则每次重启都刷一条 ERROR + 堆栈
            # （实测 149 次，其中 80 次集中在一次重启窗口，淹没有效告警）。
            logger.debug("嵌套后台任务未投递（线程池已关闭）：%s", exc)
    except Exception:  # noqa: BLE001
        logger.exception("嵌套触发评估异常: %s @ %s", symbol, base_iv)


def _record_guarded(symbol: str, base_iv: str, engine, bars_of) -> None:
    """后台线程入口：**异常绝不外抛**（线程池会静默吞掉异常，必须自己记日志）。"""
    try:
        _maybe_record_point(symbol, base_iv, engine, bars_of)
    except Exception:  # noqa: BLE001
        logger.exception("嵌套暂定点落库异常: %s @ %s", symbol, base_iv)


def _drill_allowed(live: dict, base_iv: str) -> bool:
    """🔴 `NEST_MAX_DEPTH=1` 的**真实现**（2026-10-01）：只有**手动监控**的
    周期能下探；被本功能自动激活（`source='auto_nest'`）的那一档**不再往下**
    —— 否则 4h→2h→1h→30m… 一路递归 / 继续下探，监控列表会自己长起来。
    用户口径：「监测**维持在命中中枢的那一档**，不再继续下探，等该级别走出买卖点」。

    ⚠️ 旧实现只打一句 warning、**没有任何拦截** ⇒ 名不副实（2026-10-01 晚修正）。
    ⚠️ **两处共用**：`_evaluate`（激活层）与 `_maybe_record_point`（P2 分析层）——
       后者是当晚**实测补漏**发现的残余：只封激活层时，auto_nest 基准自己
       出现背驰仍会下探并落库（脚本实测复现）。
    ⚠️ base 不在列表则**放行**：生产中必在（收盘事件只来自已监控周期），
       放行也让单测不必为每个用例额外构造 base 行。
    """
    if int(getattr(config, "NEST_MAX_DEPTH", 1) or 1) > 1:
        return True
    src = live.get(base_iv)
    return src is None or src == "manual"


def _evaluate(symbol: str, base_iv: str, engine) -> None:
    if not bool(getattr(config, "NEST_ENABLED", False)):
        return

    # 一次查询监控列表，两处用途：① 防递归（判断自己是不是**手动基准**）② 幂等（目标是否已在监控）
    try:
        rows = storage.list_monitor_intervals_with_source(symbol)
    except Exception:  # noqa: BLE001
        logger.exception("读取监控列表失败: %s", symbol)
        return
    live = {str(r.get("interval")): str(r.get("source") or "manual")
            for r in rows if int(r.get("enabled", 1) or 0) != 0}

    # 🔴 防递归（**激活层**）：只允许「**用户手动监控**的周期」触发下探/激活。
    # 判据单一来源 = `_drill_allowed`（P2 分析层共用同一把闸，见该函数注释）。
    if not _drill_allowed(live, base_iv):
        logger.debug("非手动监控周期，不触发下探: %s @ %s（source=%s）",
                     symbol, base_iv, live.get(base_iv, "?"))
        return

    # 引擎侧有缓存，且段体系关闭时 has_divergence 恒 False ⇒ 天然被门控
    sdiv = engine.check_segment_divergence()
    has_div = bool(getattr(sdiv, "has_divergence", False))

    need = max(1, int(getattr(config, "NEST_TRIGGER_BARS", 3) or 1))
    key = (symbol, base_iv)
    with _STATE_LOCK:
        st = _STATE.setdefault(key, {"streak": 0})
        st["streak"] = int(st["streak"]) + 1 if has_div else 0
        streak = int(st["streak"])

    if streak != need:                 # 只在**刚好达标**那一根动作
        return

    sub_iv = sub_interval_of(base_iv)
    if sub_iv is None:
        logger.debug("已是最小周期，无法下钻: %s @ %s", symbol, base_iv)
        return

    if sub_iv in live:
        logger.debug("次级别已在监控中，无需激活: %s @ %s", symbol, sub_iv)
        return

    ratio = getattr(sdiv, "ratio", None)

    # 只判定不写入（用于先观察激活频率）
    if not bool(getattr(config, "NEST_WRITE_ENABLED", True)):
        logger.signal("★ 嵌套激活（仅判定，未写入） | %s | %s ← %s | ratio=%s",
                      symbol, sub_iv, base_iv, ratio)
        return

    cap = int(getattr(config, "NEST_MAX_ACTIVE", 20) or 0)
    n_active = storage.count_auto_nest_intervals()
    if cap > 0 and n_active >= cap:
        logger.info("自动激活已达上限 %d，跳过 %s @ %s", cap, symbol, sub_iv)
        return
    if not _rate_allow():
        logger.info("激活速率受限（NEST_ACTIVATE_PER_MIN），跳过 %s @ %s",
                    symbol, sub_iv)
        return

    if storage.upsert_auto_nest_interval(symbol, sub_iv):
        logger.signal("★ 嵌套激活 | %s | %s ← %s | 背驰 ratio=%s | 现有自动 %d",
                      symbol, sub_iv, base_iv, ratio, n_active + 1)
    else:
        logger.warning("嵌套激活写入失败: %s @ %s", symbol, sub_iv)


# ---------------------------------------------------------------- P2：嵌套暂定点（只落库）

def _iso(dt) -> str:
    from datetime import datetime as _dt  # noqa: PLC0415
    return dt.isoformat() if isinstance(dt, _dt) else str(dt or "")


def _maybe_record_point(symbol: str, base_iv: str, engine, bars_of) -> None:
    """P2：**回锚复核 + 次级别确认** ⇒ 落库一条嵌套暂定点（**只落库**）。

    复合条件（三条全满足才记）：
      ① **回锚复核通过**：P 级别此刻仍有段背驰（`has_divergence` 已含 `ratio < 阈值`）；
      ② 次级别切片内出现 **≥ `NEST_SLICE_MIN_ZS` 个段中枢**；
      ③ 该切片末端给出**同向**段级点（`has_same_dir_point`）。

    **不推送、不登记 `_tent_*` 槽位** —— 只写 `signals` 表（`source='nest'`），
    供后续离线统计「坐实率 / 撤销率」。理由：`_tent_key` **不含 src**，
    同锚点会与段一买争抢槽位，且会撞上未修的 **P1-2 永久漏报**。
    """
    if bars_of is None:
        return
    # 🔴 防递归（**P2 层**，2026-10-01 晚**实测补漏**）：与激活层共用 `_drill_allowed`
    # —— 只有**手动监控**的基准周期才下探。此前只封了 `_evaluate`：实测复现
    # 「auto_nest 基准自己出现背驰 ⇒ 仍走本函数下探、并落一条以它为基准的嵌套点」，
    # 与用户口径「维持在命中中枢的那一档，**不再继续下探**」不符（已修正）。
    try:
        live = {str(r.get("interval")): str(r.get("source") or "manual")
                for r in storage.list_monitor_intervals_with_source(symbol)
                if int(r.get("enabled", 1) or 0) != 0}
    except Exception:  # noqa: BLE001
        return                               # 查不到列表 ⇒ 宁漏不误（下根再试）
    if not _drill_allowed(live, base_iv):
        logger.debug("非手动监控周期，不下探（P2）: %s @ %s（source=%s）",
                     symbol, base_iv, live.get(base_iv, "?"))
        return
    sdiv = engine.check_segment_divergence()
    if not bool(getattr(sdiv, "has_divergence", False)):
        return                               # ① 回锚复核未通过
    kind = str(getattr(sdiv, "div_type", None) or "")
    if not kind:
        return
    is_buy = kind.endswith("bot")            # EV_SEG_BOT='seg_bot' / EV_SEG_TOP='seg_top'
    try:
        segs = list(engine.seg_list)
    except Exception:  # noqa: BLE001
        return
    if not segs:
        return
    p_start = getattr(segs[-1], "start_dt", None)      # 锚定段起点（虚拟段下笔对齐、稳定）
    p_end = getattr(engine, "last_dt", None)
    if p_start is None or p_end is None:
        return

    key = (symbol, base_iv, _iso(p_start), is_buy)
    with _STATE_LOCK:
        if key in _POINT_DONE:
            return
        _POINT_DONE[key] = None              # 先占位，防并发重复落库
        _cap_point_done()                    # O-3：有界化（锁内）

    def _retry_later() -> None:
        with _STATE_LOCK:
            _POINT_DONE.pop(key, None)

    try:
        res = sublevel_slice.analyze(symbol, base_iv, p_start, p_end, bars_of,
                                     1 if is_buy else -1)
    except Exception:  # noqa: BLE001
        _retry_later()
        raise
    min_zs = int(getattr(config, "NEST_SLICE_MIN_ZS", 1) or 1)
    if not (res.ok and res.seg_zs_n >= min_zs and res.has_same_dir_point):
        _retry_later()                       # ②③ 未满足 ⇒ 允许后续根再试
        return

    payload = {
        "div_type": "seg_buy1" if is_buy else "seg_sell1",
        "div_level": getattr(sdiv, "div_level", None),
        "zs_zd": getattr(sdiv, "zs_zd", None),
        "zs_zg": getattr(sdiv, "zs_zg", None),
        "area_in": getattr(sdiv, "area_in", None),
        "area_out": getattr(sdiv, "area_out", None),
        "ratio": getattr(sdiv, "ratio", None),
        # v17 锚定键：切片基准段起点（与上面的去重键同源）⇒ 与真实的 P 级别点
        # 共用同一把锚定键，坐实配对才是**精确**的（此前只能"同类型 + 时间在后"近似）。
        "anchor": _iso(p_start),
        "message": (f"嵌套确认：{res.sub_iv} 切片 {res.n_bars} 根／"
                    f"段中枢 {res.seg_zs_n}／同向点 {res.q_kind}"),
    }
    price = float(getattr(engine, "current_price", 0.0) or 0.0)
    try:
        sig_id = storage.save_signal(symbol, base_iv, payload, price, p_end,
                                     pushed=False, source="nest")
    except Exception:  # noqa: BLE001
        _retry_later()
        raise
    if not sig_id:
        _retry_later()
        return
    logger.signal("★ 嵌套暂定点(仅落库) | %s %s | %s | %s | id=%s",
                  symbol, base_iv, payload["div_type"], payload["message"], sig_id)
