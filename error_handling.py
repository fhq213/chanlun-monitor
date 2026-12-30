"""I5/H1/H2/H4（2026-09-11）：统一异常处理与失败可观测性。

审查报告问题：
  - H1：`except Exception` 达 106 处，ruff BLE001 被逐处 noqa 豁免，
    无法区分「有意降级」与「误吞异常」。
  - H2：失败静默降级用户不可感知——refresh_engine 返回 -1、fetch_live_price
    返回 None 仅 logger.debug，网络异常时用户只看到「数据没更新」无任何提示。
  - H4：on_kline_close 中 div/buy/sell 三段各自 try/except → None，异常被吞后
    该根K线完全不出信号且不告警（最危险的一类静默失败）。

本模块提供：
  - FailureCounter：模块级失败计数器（按 label 统计失败次数 / 最近成功时间 /
    最近错误），供面板「数据源状态角标」读取，让降级用户可感知。
  - safe_call：包装可能失败的调用，成功记 success、失败记 failure + 日志，
    返回 default（或 reraise）。把散落的 try/except 收敛到统一入口。

设计原则：
  - 不改变原有降级行为（失败仍返回 default，主流程不中断）；
  - 只增加「可观测性」——失败被计数 + 记日志，UI 可展示。
  - 线程安全（FailureCounter 内部加锁，监控进程多线程 / 面板多会话均可用）。
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TypeVar

from logger import get_logger

logger = get_logger("error_handling")

T = TypeVar("T")


class FailureCounter:
    """按 label 统计成功/失败，供 UI 数据源角标读取。

    每个 label 记录：连续失败次数、最近一次成功时间戳、最近一次错误消息。
    成功后失败计数归零（反映「当前是否健康」而非「历史累计失败」）。
    """

    def __init__(self) -> None:
        # label -> [fail_count, last_success_ts, last_error_msg]
        self._state: dict[str, list] = {}
        self._lock = threading.Lock()

    def record_success(self, label: str) -> None:
        with self._lock:
            self._state[label] = [0, time.time(), ""]

    def record_failure(self, label: str, exc: BaseException) -> None:
        msg = f"{type(exc).__name__}: {exc}"
        with self._lock:
            entry = self._state.get(label)
            if entry is None:
                self._state[label] = [1, 0.0, msg]
            else:
                entry[0] += 1
                entry[2] = msg

    def snapshot(self, label: str) -> dict:
        """返回某 label 的当前状态副本（不持锁外泄内部 list）。"""
        with self._lock:
            entry = self._state.get(label)
            if entry is None:
                return {"fail_count": 0, "last_success_ts": 0.0,
                        "last_error": "", "ever_seen": False}
            return {"fail_count": entry[0], "last_success_ts": entry[1],
                    "last_error": entry[2], "ever_seen": True}

    def all_labels(self) -> list[str]:
        with self._lock:
            return list(self._state.keys())

    def reset(self, label: str | None = None) -> None:
        """清空计数（测试用；label=None 清全部）。"""
        with self._lock:
            if label is None:
                self._state.clear()
            else:
                self._state.pop(label, None)


# 模块级单例：全项目共享的失败计数器
FAILURES = FailureCounter()


def safe_call(
    label: str,
    fn: Callable[..., T],
    *args,
    default: T | None = None,
    reraise: bool = False,
    log_level: str = "warning",
    **kwargs,
) -> T | None:
    """包装可能失败的调用，统一记录成功/失败到 FAILURES + 日志。

    参数：
      label      数据源/操作标识（如 "binance_rest" / "engine_build" / "check_divergence"），
                 供 UI 数据源角标读取。
      fn         被包装的可调用对象。
      default    失败时的返回值（reraise=False 时生效）。
      reraise    True 则记录后重新抛出（用于「必须让上层知道」的关键路径）。
      log_level  失败日志级别："debug"/"info"/"warning"/"error"。

    返回：成功返回 fn(*args, **kwargs)；失败返回 default（或 reraise 抛出）。

    用法示例（替换散落的 try/except）：
        # 改前
        try:
            price = fetch_live_price(sym, iv)
        except Exception:
            logger.debug("失败")
            price = None
        # 改后
        price = safe_call("live_price", fetch_live_price, sym, iv, default=None)
    """
    try:
        result = fn(*args, **kwargs)
        FAILURES.record_success(label)
        return result
    except Exception as exc:  # noqa: BLE001  # safe_call 是有意降级入口，需捕获全部
        FAILURES.record_failure(label, exc)
        log_fn = getattr(logger, log_level, logger.warning)
        log_fn("[%s] %s 失败: %s", label, getattr(fn, "__name__", fn), exc)
        if reraise:
            raise
        return default
