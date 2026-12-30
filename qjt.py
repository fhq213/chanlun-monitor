"""区间套（QJT）Phase 2/3：一/二/三类买卖点的子级别确认状态机（**log 模式**）。

## 三类点的级别关系（原文第 17 课/实操口径）

- 一买/一卖：父级趋势背驰 → **子级别一类点**确认（区间套主战场）；
- 二买/二卖：父级一买/一卖后，**次级别相应走势的一类点**（买卖点定律一）；
- 三买/三卖：父级中枢突破后回试不破 ZG/ZD 的**形态学**结论，不做子级背驰确认；
  这里标记 confirmed（lag=0），只作为结构标签，不冒充区间套。

## 边界

- **不改变买卖点数量、不改变推送**；v20 起把生命周期 upsert 到 `qjt_events`
  （提交 pending → 结果 confirmed/pending/failed/timeout 更新同一行，契约 §2）；
- 子级别数据按需现拉（`bars_of` 回调），不建常驻引擎、不写监控表；
- Phase 3 增加：三类点识别、二类点用「次级别一类点」、pending 候选按父级 K 线重试并统计滞后。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import config
import segpoint_replay
import storage
import sublevel_slice
from intervals import interval_seconds
from logger import get_logger

logger = get_logger("qjt")

_POINT_TYPES = (
    "seg_buy1", "seg_sell1",
    "seg_buy2", "seg_sell2",
    "seg_buy3", "seg_sell3",
)
_THIRD = ("seg_buy3", "seg_sell3")
_MAX_RESULTS = 500
_exec = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qjt")
_lock = threading.Lock()
_candidates: dict[tuple, dict] = {}
_results: deque[dict] = deque(maxlen=_MAX_RESULTS)


@dataclass
class QJTResult:
    state: str                      # confirmed / pending / failed / skipped
    reason: str = ""
    symbol: str = ""
    interval: str = ""
    point_type: str = ""
    direction: int = 0
    anchor: str = ""
    p_end: str = ""
    child_iv: str = ""
    n_bars: int = 0
    seg_n: int = 0
    seg_zs_n: int = 0
    trend: bool = False
    q_kind: str | None = None
    child_point: bool = False
    level_proxy: bool = True
    lag_s: float = 0.0
    created_at: float = field(default_factory=time.time)

    @property
    def kind(self) -> str:
        return ("third" if self.point_type in _THIRD
                else "second" if self.point_type.endswith("2") else "first")

    def payload(self) -> dict:
        return {
            "qjtState": self.state,
            "qjtKind": self.kind,
            "qjtReason": self.reason,
            "qjtChildInterval": self.child_iv or None,
            "qjtChildZs": self.seg_zs_n,
            "qjtChildTrend": self.trend,
            "qjtChildPoint": self.q_kind,
            "qjtChildConfirmed": self.child_point,
            "qjtLagSeconds": round(self.lag_s, 1),
            "qjtLevelProxy": self.level_proxy,
        }


def enabled() -> bool:
    return bool(getattr(config, "QJT_ENABLED", True))


def mode() -> str:
    return str(getattr(config, "QJT_MODE", "log") or "log").strip().lower()


def _historical_child_point(symbol: str, child_iv: str, bars: list,
                           anchor_dt, p_end, direction: int):
    """在子级**已收盘**K线里找窗口内同向一类点（无未来函数）。

    为什么需要：父级一买/一卖报出时，子级的一类点往往**已经在前面几根**出现了，
    而 `sublevel_slice` 只看切片末端 ⇒ 会误判 pending。区间套的本质是
    「父级候选 + 子级已出现/正在出现的一类点」，所以这里做一次有界历史回放。
    有界：只取 [anchor - NEST_SLICE_PRE_BARS, p_end]，最多 2000 根，避免每次扫描
    整段历史；结果只用于 log/统计，不改变推送。
    """
    if not bars:
        return None
    iv_sec = interval_seconds(child_iv, default=60)
    pre = int(getattr(config, "NEST_SLICE_PRE_BARS", 900) or 900) * iv_sec
    lo = anchor_dt - timedelta(seconds=pre * 2)
    try:
        sl = [b for b in bars if lo <= b.dt <= p_end]
    except TypeError:
        return None
    if len(sl) <= segpoint_replay._SEG_REPLAY_WARMUP + 20:
        return None
    if len(sl) > 2000:
        sl = sl[-2000:]
    try:
        pts = segpoint_replay._replay_seg_point_history(
            symbol, child_iv, sl, keep_broken=True)
    except Exception:  # noqa: BLE001
        return None
    want = "buy" if direction > 0 else "sell"
    out = None
    for p in pts:
        ptype = str(p.get("div_type") or "")
        if ptype not in ("seg_buy1", "seg_sell1") or want not in ptype:
            continue
        dt = p.get("bar_dt")
        if not isinstance(dt, datetime):
            try:
                dt = datetime.fromisoformat(str(dt))
            except ValueError:
                continue
        if anchor_dt <= dt <= p_end:
            out = p
    return out


def evaluate(symbol: str, base_iv: str, point_type: str, anchor_dt,
             p_end, direction: int, bars_of) -> QJTResult:
    """同步评估一次（不建常驻引擎；bars_of 由调用方提供，可能触发按需拉取）。"""
    result = QJTResult(
        state="pending", symbol=symbol, interval=base_iv,
        point_type=point_type, direction=int(direction),
        anchor=str(anchor_dt or ""), p_end=str(p_end or ""),
    )
    t0 = time.time()
    if point_type not in _POINT_TYPES:
        result.state = "skipped"
        result.reason = "仅处理段一/二/三类买卖点"
        return result
    if anchor_dt is None or p_end is None:
        result.state = "failed"
        result.reason = "缺父级锚定段/窗口"
        return result
    # 三买/三卖：形态学结论，不套背驰；本层只做结构标签。
    if point_type in _THIRD:
        result.state = "confirmed"
        result.reason = "三买/三卖形态学（父级结构已成立；不做子级背驰）"
        result.lag_s = time.time() - t0
        return result
    try:
        sl = sublevel_slice.analyze(
            symbol, base_iv, anchor_dt, p_end, bars_of, direction=direction)
    except Exception as exc:  # noqa: BLE001
        result.state = "failed"
        result.reason = f"切片异常：{type(exc).__name__}"
        result.lag_s = time.time() - t0
        return result
    result.child_iv = str(getattr(sl, "sub_iv", "") or "")
    result.n_bars = int(getattr(sl, "n_bars", 0) or 0)
    result.seg_n = int(getattr(sl, "seg_n", 0) or 0)
    result.seg_zs_n = int(getattr(sl, "seg_zs_n", 0) or 0)
    result.trend = bool(getattr(sl, "trend", False))
    result.q_kind = getattr(sl, "q_kind", None)
    result.child_point = bool(getattr(sl, "has_same_dir_point", False))
    result.level_proxy = bool(getattr(sl, "level_proxy", True))
    result.lag_s = time.time() - t0
    if not bool(getattr(sl, "ok", False)):
        result.state = "pending"
        result.reason = str(getattr(sl, "reason", "") or "子级切片未就绪")
        return result
    need_zs = int(getattr(config, "NEST_SLICE_MIN_ZS", 1) or 1)
    if result.seg_zs_n < need_zs:
        result.state = "pending"
        result.reason = f"子级段中枢 {result.seg_zs_n} < {need_zs}"
        return result
    # 子级末段没有点 → 再做一次有界历史扫描（子级一类点常已出现在父级信号之前）
    if not result.child_point and bool(getattr(config, "QJT_HISTORICAL_SCAN", True)):
        scan_levels = int(getattr(config, "QJT_SCAN_LEVELS", 3) or 3)
        for civ in sublevel_slice.candidate_intervals(base_iv)[:scan_levels]:
            try:
                cbars = bars_of(civ) if bars_of else None
            except Exception:  # noqa: BLE001
                cbars = None
            cp = _historical_child_point(symbol, civ, list(cbars or []),
                                         anchor_dt, p_end, direction)
            if cp is not None:
                result.state = "confirmed"
                result.child_iv = civ
                result.q_kind = str(cp.get("div_type") or "")
                result.child_point = True
                result.reason = f"子级历史一类点 {result.q_kind} @ {cp.get('bar_dt')}"
                result.lag_s = time.time() - t0
                return result
    if not result.child_point:
        result.state = "pending"
        result.reason = "子级未见同向一类点"
        return result
    result.state = "confirmed"
    result.reason = ("次级别一类点已出现（二类买卖点定理）"
                     if point_type.endswith("2") else "子级同向一类点已出现")
    return result


def _log_result(res: QJTResult) -> None:
    if res.state == "confirmed":
        logger.signal(
            "★ QJT 确认(log) | %s %s | %s(%s) | 子级=%s 中枢=%s 点=%s | 父锚=%s 耗时=%.2fs",
            res.symbol, res.interval, res.point_type, res.kind,
            res.child_iv or "-", res.seg_zs_n, res.q_kind or "-",
            res.anchor, res.lag_s)
    elif res.state == "pending":
        logger.info(
            "QJT 待确认 | %s %s | %s(%s) | 子级=%s 中枢=%s 点=%s | %s | 耗时=%.2fs",
            res.symbol, res.interval, res.point_type, res.kind,
            res.child_iv or "-", res.seg_zs_n, res.q_kind or "-",
            res.reason, res.lag_s)
    else:
        logger.warning("QJT 未通过 | %s %s | %s(%s) | %s",
                       res.symbol, res.interval, res.point_type, res.kind,
                       res.reason)


def _kind_of(point_type: str) -> str:
    """点类型 → first / second / third（与 QJTResult.kind 同一口径）。"""
    if point_type in _THIRD:
        return "third"
    return "second" if str(point_type).endswith("2") else "first"


def _db_upsert(candidate: dict, res: QJTResult | None = None, *,
               state: str | None = None, reason: str | None = None) -> None:
    """把候选/结果 upsert 到 `qjt_events`（v20，契约 §2）。

    ⚠️ **绝不影响信号链路**：DB 异常只 warning（契约：qjt 后台异常不得外抛）。
    state 映射：结果 skipped 不落库（契约只允许 pending/confirmed/failed）；
    超时在调用方用 state="failed" + reason 表达。
    """
    try:
        if res is not None:
            if res.state == "skipped":
                return
            db_state = res.state
            if db_state not in ("pending", "confirmed", "failed"):
                db_state = "failed"
            fields = {
                "bar_dt": candidate.get("bar_dt"),
                "state": db_state,
                "kind": res.kind,
                "child_interval": res.child_iv or None,
                "child_zs": res.seg_zs_n,
                "child_point": res.q_kind or None,
                "lag_seconds": round(float(res.lag_s), 1),
                "reason": res.reason,
            }
        else:
            db_state = state or "pending"
            fields = {
                "bar_dt": candidate.get("bar_dt"),
                "state": db_state,
                "kind": candidate.get("kind") or _kind_of(candidate["point_type"]),
                "reason": reason,
            }
        anchor = candidate.get("anchor")
        if not anchor:
            return
        storage.upsert_qjt_event(
            candidate["symbol"], candidate["interval"],
            candidate["point_type"], anchor, **fields)
    except Exception as exc:  # noqa: BLE001
        logger.warning("QJT 生命周期落库失败（已忽略，不影响信号）：%s", exc)


def _append_result(res: QJTResult) -> None:
    with _lock:
        _results.append(res.payload() | {
            "symbol": res.symbol, "interval": res.interval,
            "pointType": res.point_type, "kind": res.kind,
            "anchor": res.anchor, "state": res.state, "reason": res.reason,
            "childIv": res.child_iv, "segZs": res.seg_zs_n,
            "qKind": res.q_kind,
            "createdAt": datetime.now().isoformat(timespec="seconds"),
        })


def _submit_eval(candidate: dict, bars_of) -> None:
    with _lock:
        if candidate.get("running"):
            return
        candidate["running"] = True
    _exec.submit(_run_guarded, candidate, bars_of)


def _run_guarded(candidate: dict, bars_of) -> None:
    key = candidate["key"]
    try:
        res = evaluate(candidate["symbol"], candidate["interval"],
                       candidate["point_type"], candidate["anchor_dt"],
                       candidate["p_end"], candidate["direction"], bars_of)
    except Exception as exc:  # noqa: BLE001
        with _lock:
            candidate["running"] = False
            _candidates.pop(key, None)
        logger.exception("QJT 后台评估异常: %s @ %s",
                         candidate.get("symbol"), candidate.get("interval"))
        if not candidate.get("cancelled"):
            _db_upsert(candidate, state="failed",
                       reason=f"后台评估异常：{type(exc).__name__}")
        return
    with _lock:
        candidate["running"] = False
        candidate["last_eval_dt"] = str(candidate.get("p_end") or "")
        if res.state in ("confirmed", "failed"):
            _candidates.pop(key, None)
        cancelled = bool(candidate.get("cancelled"))
    # 候选已被 on_bar_close 判超时并落库 failed 时，**迟到的 pending 结果不得把状态写回
    # pending**（否则 qjt_events 永远停在"待确认"）；confirmed 仍允许覆盖（真实确认更晚
    # 到达是有效信息）。日志同理：超时后不再重复打"待确认"。
    if cancelled and res.state == "pending":
        logger.debug("QJT 超时后到达的 pending 结果已忽略 | %s %s | %s",
                     res.symbol, res.interval, res.point_type)
        return
    _append_result(res)
    _log_result(res)
    _db_upsert(candidate, res)


def submit(symbol: str, base_iv: str, point_type: str, anchor_dt, p_end,
           direction: int, bars_of, *, bar_dt=None,
           level_payload: dict | None = None) -> QJTResult | None:
    """非阻塞提交；同一候选保留 pending，由 `on_bar_close` 逐根重试。

    v20（契约 §2）：提交时立即 upsert `qjt_events` 为 **pending**（同一
    symbol/interval/point_type/anchor 四元组），后台结果/超时再更新同一行。
    `bar_dt` = 父级信号 K 线时间；`level_payload` = 提交时的 LevelGraph 快照
    （当前仅随候选保存供排障/后续扩展，独立快照由 main._attach_level_graph 落
    `level_snapshots`）。
    """
    if not enabled() or mode() == "off":
        return None
    if point_type not in _POINT_TYPES:
        return None
    if anchor_dt is None or p_end is None or bars_of is None:
        return None
    key = (str(symbol), str(base_iv), str(point_type), str(anchor_dt))
    with _lock:
        if key in _candidates:
            return None
        candidate = {
            "key": key, "symbol": str(symbol), "interval": str(base_iv),
            "point_type": point_type, "anchor_dt": anchor_dt,
            "anchor": str(anchor_dt), "p_end": str(p_end),
            "direction": int(direction), "waited": 0,
            "last_eval_dt": str(p_end), "running": False,
            "created_at": time.time(),
            "bar_dt": bar_dt, "level_payload": level_payload,
        }
        _candidates[key] = candidate
    # 契约 §2：提交即 pending 落库（DB 失败只 warning，不影响后台评估/信号）
    _db_upsert(candidate, state="pending", reason="后台评估中")
    _submit_eval(candidate, bars_of)
    return QJTResult(
        state="pending", reason="后台评估中", symbol=symbol, interval=base_iv,
        point_type=point_type, direction=int(direction),
        anchor=str(anchor_dt), p_end=str(p_end),
    )


def on_bar_close(symbol: str, interval: str, engine, bars_of=None) -> None:
    """父级新 K 线收盘：推进 pending 候选（在后台重试，不阻塞收盘线程）。"""
    if not enabled() or mode() == "off" or bars_of is None:
        return
    last_dt = str(getattr(engine, "last_dt", "") or "")
    if not last_dt:
        return
    max_wait = int(getattr(config, "QJT_MAX_WAIT_BARS", 6) or 6)
    to_submit = []
    timeout_items = []
    with _lock:
        for key, c in list(_candidates.items()):
            if c["symbol"] != str(symbol) or c["interval"] != str(interval):
                continue
            if c.get("last_eval_dt") == last_dt:
                continue
            if int(c.get("waited", 0)) >= max_wait:
                c["cancelled"] = True
                _candidates.pop(key, None)
                res = QJTResult(
                    state="failed", reason=f"等待超时（>{max_wait} 根父级K线）",
                    symbol=symbol, interval=interval,
                    point_type=c["point_type"], direction=c["direction"],
                    anchor=c["anchor"], p_end=last_dt)
                timeout_items.append((c, res))
                continue
            c["waited"] = int(c.get("waited", 0)) + 1
            c["p_end"] = last_dt
            if not c.get("running"):
                to_submit.append(c)
    for c in to_submit:
        _submit_eval(c, bars_of)
    for cand, res in timeout_items:
        _append_result(res)
        _log_result(res)
        # 契约 §2：timeout 也 upsert 同一行（state=failed + reason）
        _db_upsert(cand, res)


def status() -> dict:
    with _lock:
        return {
            "enabled": enabled(), "mode": mode(),
            "pending": len(_candidates),
            "candidates": [
                {"symbol": c["symbol"], "interval": c["interval"],
                 "pointType": c["point_type"], "anchor": c["anchor"],
                 "waited": c.get("waited", 0)}
                for c in _candidates.values()
            ],
            "results": list(_results),
        }


def reset() -> None:
    """测试用：清空状态（不取消正在跑的任务）。"""
    with _lock:
        _candidates.clear()
        _results.clear()
