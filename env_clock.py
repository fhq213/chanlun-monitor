"""环境挂起检测（R81）。

背景：2026-11-20 01:42–06:46 整个 proot 环境被冻了 5 小时 04 分，
monitor / chartapi / watchdog 的日志**全部空白**，看门狗自己也被冻住，
无法自救；恢复后才发现心跳已停 18264s。

原理：Linux 的 `CLOCK_MONOTONIC` 在系统挂起（suspend）期间**不推进**，
而 `time.time()`（wall clock）会继续走。于是：

    gap = Δwall − Δmono

就是这段时间里环境被挂起/冻结的秒数。进程只要定期写一次
`(wall, mono)` 到文件，下次醒来立刻就能算出「我刚被冻了多久」。

用途：
  · 看门狗：检测到挂起 → 记事件 + 告警 + 写 resume 标记；
  · 监控进程：检测到挂起 / 读到 resume 标记 → 忽略「数据新鲜」闸门，
    立即对所有组合强制对账（补齐缺口或全量重建引擎）。
"""
from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path

RUNTIME_DIR = Path("runtime")
RESUME_MARK = RUNTIME_DIR / "resume.mark"


# 单次挂起超过该秒数视为「不可信」（多半是设备重启后 monotonic 归零、
# 或系统时间被改），R84：实测 2026-11-23 04:00 误报 520921 秒（≈6 天）。
MAX_SANE_SUSPEND = 24 * 3600   # 超过 24h 的「挂起」不可信（多半是重启/改时间）


def suspend_gap(prev_wall: float | None, prev_mono: float | None,
                now_wall: float, now_mono: float) -> float:
    """两次采样之间「被挂起」的秒数（纯函数，便于单测）。

    不可信情形一律返回 0：
      · 无历史采样；
      · `monotonic` 回退（设备重启后 monotonic 从 0 重新计数，Δmono 变负）；
      · 算出的 gap 超过 `MAX_SANE_SUSPEND`（系统时间被改等异常）。
    """
    if prev_wall is None or prev_mono is None:
        return 0.0
    if now_mono < prev_mono:
        return 0.0                     # monotonic 重置 ⇒ 重启，不是挂起
    gap = (now_wall - prev_wall) - (now_mono - prev_mono)
    if gap <= 0:
        return 0.0
    if gap > MAX_SANE_SUSPEND:
        return 0.0                     # 明显异常（改时间/长时间关机）
    return float(gap)


def _clock_path(name: str) -> Path:
    return RUNTIME_DIR / f"{name}_clock.json"


def detect_suspend(name: str) -> float:
    """读上次采样 → 计算挂起秒数 → 写回本次采样。异常一律返回 0。"""
    path = _clock_path(name)
    now_wall, now_mono = time.time(), time.monotonic()
    prev_wall = prev_mono = None
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            prev_wall = float(data.get("wall"))
            prev_mono = float(data.get("mono"))
    except Exception:  # noqa: BLE001  坏文件不影响主链路
        prev_wall = prev_mono = None
    gap = suspend_gap(prev_wall, prev_mono, now_wall, now_mono)
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"wall": now_wall, "mono": now_mono, "ts": now_wall}),
                        encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return gap


def write_resume_mark(gap_seconds: float, source: str = "watchdog") -> None:
    """写「环境刚恢复」标记，供监控进程下一个心跳强制对账。"""
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        RESUME_MARK.write_text(
            json.dumps({"gap": float(gap_seconds), "source": source,
                        "ts": time.time()}, ensure_ascii=False),
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def read_resume_mark() -> dict | None:
    """读 resume 标记（不删除）。"""
    try:
        if not RESUME_MARK.exists():
            return None
        return json.loads(RESUME_MARK.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def clear_resume_mark() -> None:
    with contextlib.suppress(Exception):
        RESUME_MARK.unlink(missing_ok=True)


def record_suspend_event(gap_seconds: float, source: str) -> None:
    """把挂起事件追加到 runtime/suspend_events.jsonl（审计用）。"""
    try:
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with open(RUNTIME_DIR / "suspend_events.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": time.time(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "gap_seconds": round(float(gap_seconds), 1),
                "source": source,
            }, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
