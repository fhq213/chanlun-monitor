"""监控进程资源指标采集（CPU / 内存），供健康检查与微信告警使用。

CPU / 内存依赖 psutil（可选）：未安装时相应指标返回 None，健康检查自动跳过
对应规则，绝不阻断主流程（与 alert.py 的 python-telegram-bot 可选降级同思路）。
"""
from __future__ import annotations

from logger import get_logger

logger = get_logger("metrics")

try:
    import psutil
    _HAS_PSUTIL = True
except Exception as _exc:  # noqa: BLE001
    psutil = None
    _HAS_PSUTIL = False
    logger.warning("psutil 未安装，CPU/内存监控指标不可用: %s", _exc)


def has_psutil() -> bool:
    """是否可用 psutil 采集资源指标。"""
    return _HAS_PSUTIL


def _proc(pid) -> object | None:
    if not _HAS_PSUTIL or not pid:
        return None
    try:
        return psutil.Process(pid)
    except Exception:  # noqa: BLE001
        return None


def cpu_percent(pid) -> float | None:
    """当前进程 CPU 使用率（%）。无法采集返回 None。

    注意：psutil 的 cpu_percent 首次调用会返回 0.0（需两次采样），
    因此健康检查里用「连续 N 次超阈值」而非单次，避免误报。
    """
    proc = _proc(pid)
    if proc is None:
        return None
    try:
        return proc.cpu_percent(interval=None)
    except Exception:  # noqa: BLE001
        return None


def memory_mb(pid) -> float | None:
    """当前进程常驻内存 RSS（MB）。无法采集返回 None。"""
    proc = _proc(pid)
    if proc is None:
        return None
    try:
        return proc.memory_info().rss / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return None


def snapshot(pid) -> dict:
    """采集一份资源指标快照（供面板/告警展示）。"""
    return {
        "psutil": _HAS_PSUTIL,
        "cpu_percent": cpu_percent(pid),
        "memory_mb": memory_mb(pid),
    }
