#!/usr/bin/env python3
"""资源采样器（task-11，2026-11-13）：monitor / chartapi 的 RSS、VmSwap、线程数。

为什么需要
----------
2026-11-12 验收指出：SIGKILL/OOM 没有退出记录，只能推断 137；即便有
`runtime/monitor.exit` 也无从判断"死前内存有没有涨起来"。本脚本每 60s 读
`/proc/<pid>/status`，把 monitor / chartapi 的 VmRSS、VmSwap、Threads 写到
`runtime/resource.json`（滚动保留最近 N 条 + 各进程峰值），供 proc_watchdog、
面板与事后排查判断是否 OOM / 内存泄漏。

运行方式
--------
1) 生产：由 `proc_watchdog` 起一个守护线程调用 `sample_once()`（随看门狗常驻，
   不新增第 5 个受管进程、不改 `ctl.sh` 命令语义）；
2) 手工排障：
       .venv/bin/python scripts/resource_sampler.py --once   # 采一次并打印
       .venv/bin/python scripts/resource_sampler.py          # 前台 60s 循环

文件格式（runtime/resource.json）
---------------------------------
{
  "updated": "2026-11-13T20:00:00+08:00",
  "interval_s": 60,
  "targets": ["monitor", "chartapi"],
  "latest": {"time": ..., "time_utc": ..., "procs": {
        "monitor": {"pid": 123, "alive": true, "rss_kb": 80000,
                    "swap_kb": 0, "threads": 12}, ...},
      "total_rss_kb": 0, "total_swap_kb": 0},
  "samples": [ ... 最近 max_samples 条 ... ],
  "peaks": {"monitor": {"rss_kb": 0, "swap_kb": 0, "at": "..."},
            "chartapi": {...}, "total_rss_kb": 0, "total_swap_kb": 0}
}
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone

TARGETS: tuple[str, ...] = ("monitor", "chartapi")
DEFAULT_INTERVAL = max(5, int(os.environ.get("CHANLUN_RESOURCE_INTERVAL", "60") or 60))
DEFAULT_MAX_SAMPLES = max(2, int(os.environ.get("CHANLUN_RESOURCE_SAMPLES", "120") or 120))
RESOURCE_FILENAME = "resource.json"


def _default_base_dir() -> str:
    """项目根目录：CHANLUN_DIR > 本文件上一级（scripts/ 的父目录）。"""
    env = os.environ.get("CHANLUN_DIR", "").strip()
    if env:
        return env
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


BASE_DIR = _default_base_dir()
RUNTIME_DIR = os.path.join(BASE_DIR, "runtime")
RESOURCE_PATH = os.path.join(RUNTIME_DIR, RESOURCE_FILENAME)


def resource_path(base_dir: str | None = None) -> str:
    return os.path.join(base_dir or BASE_DIR, "runtime", RESOURCE_FILENAME)


def _read_pid_file(path: str) -> int:
    try:
        with open(path, encoding="utf-8") as f:
            return int((f.read() or "").strip())
    except (OSError, ValueError):
        return 0


def _read_proc_status(pid: int) -> dict | None:
    """读 /proc/<pid>/status 的 VmRSS/VmSwap/Threads；进程不存在/僵尸返回 None。"""
    if pid <= 0:
        return None
    # Linux（手机 proot 也是 Linux）：/proc 是权威来源，零依赖
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{int(pid)}/status", encoding="utf-8",
                      errors="replace") as f:
                fields: dict[str, int] = {}
                for line in f:
                    key, _, value = line.partition(":")
                    value = value.strip()
                    if key in ("VmRSS", "VmSwap", "VmSize", "Threads"):
                        with_ = value.split()
                        if with_:
                            with contextlib.suppress(ValueError):
                                fields[key] = int(with_[0])
            if fields:
                # State 字段单独判定僵尸（Z 状态 VmRSS 归零但仍是"进程存在"）
                return {
                    "alive": True,
                    "rss_kb": fields.get("VmRSS", 0),
                    "vm_kb": fields.get("VmSize", 0),
                    "swap_kb": fields.get("VmSwap", 0),
                    "threads": fields.get("Threads", 0),
                }
        except OSError:
            pass
    # 非 Linux / /proc 不可读：psutil 兜底（项目核心依赖）
    try:
        import psutil
        proc = psutil.Process(int(pid))
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        mem = proc.memory_info()
        swap = proc.memory_full_info().swap if hasattr(proc, "memory_full_info") else 0
        return {
            "alive": True,
            "rss_kb": int(mem.rss // 1024),
            "vm_kb": int(getattr(mem, "vms", 0) // 1024),
            "swap_kb": int(swap // 1024),
            "threads": int(proc.num_threads()),
        }
    except Exception:  # noqa: BLE001  NoSuchProcess / AccessDenied / 无 psutil
        return None


def read_doc(base_dir: str | None = None) -> dict | None:
    """读回 resource.json（缺失/损坏返回 None）。"""
    try:
        with open(resource_path(base_dir), encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def sample_once(base_dir: str | None = None, *,
                interval: int = DEFAULT_INTERVAL,
                max_samples: int = DEFAULT_MAX_SAMPLES) -> dict:
    """采样一次并原子写 runtime/resource.json（滚动 samples + 更新 peaks）。返回 doc。"""
    base = base_dir or BASE_DIR
    runtime = os.path.join(base, "runtime")
    path = resource_path(base)
    now_local = datetime.now().astimezone()
    now_utc = datetime.now(timezone.utc)
    procs: dict[str, dict] = {}
    total_rss = 0
    total_swap = 0
    for name in TARGETS:
        pid = _read_pid_file(os.path.join(runtime, f"{name}.pid"))
        info = _read_proc_status(pid)
        if info is None:
            procs[name] = {"pid": pid, "alive": False}
            continue
        procs[name] = {"pid": pid, **info}
        total_rss += int(info.get("rss_kb") or 0)
        total_swap += int(info.get("swap_kb") or 0)
    sample = {
        "time": now_local.isoformat(timespec="seconds"),
        "time_utc": now_utc.isoformat(timespec="seconds"),
        "procs": procs,
        "total_rss_kb": total_rss,
        "total_swap_kb": total_swap,
    }
    old = read_doc(base) or {}
    samples = old.get("samples")
    if not isinstance(samples, list):
        samples = []
    samples.append(sample)
    samples = samples[-max(1, int(max_samples)):]
    peaks = old.get("peaks") if isinstance(old.get("peaks"), dict) else {}
    for name, info in procs.items():
        if not isinstance(info, dict) or not info.get("alive"):
            continue
        prev = peaks.get(name) if isinstance(peaks.get(name), dict) else {}
        rss = int(info.get("rss_kb") or 0)
        swap = int(info.get("swap_kb") or 0)
        peaks[name] = {
            "rss_kb": max(int(prev.get("rss_kb") or 0), rss),
            "swap_kb": max(int(prev.get("swap_kb") or 0), swap),
            "at": sample["time"],
        }
    peaks["total_rss_kb"] = max(int(peaks.get("total_rss_kb") or 0), total_rss)
    peaks["total_swap_kb"] = max(int(peaks.get("total_swap_kb") or 0), total_swap)
    doc = {
        "updated": sample["time"],
        "interval_s": int(interval),
        "targets": list(TARGETS),
        "latest": sample,
        "samples": samples,
        "peaks": peaks,
    }
    tmp = f"{path}.tmp"
    try:
        os.makedirs(runtime, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        print(f"[resource_sampler] 写 {path} 失败: {exc}", file=sys.stderr)
    return doc


def _mb(kb: int | float | None) -> str:
    try:
        return f"{float(kb or 0) / 1024:.0f}MB"
    except (TypeError, ValueError):
        return "?MB"


def peaks_summary(doc: dict | None = None,
                  base_dir: str | None = None) -> str:
    """把资源峰值翻译成一行人话（供 watchdog 写日志/重启原因）；无数据返回 ""。"""
    doc = doc if isinstance(doc, dict) else read_doc(base_dir)
    if not doc:
        return ""
    peaks = doc.get("peaks") if isinstance(doc.get("peaks"), dict) else {}
    if not peaks:
        return ""
    parts: list[str] = []
    for name in TARGETS:
        item = peaks.get(name)
        if isinstance(item, dict):
            parts.append(f"{name} RSS峰值 {_mb(item.get('rss_kb'))}"
                         f"/swap {_mb(item.get('swap_kb'))}")
    if parts:
        parts.append(f"合计 RSS峰值 {_mb(peaks.get('total_rss_kb'))}")
    updated = doc.get("updated") or (doc.get("latest") or {}).get("time") or "?"
    return "资源峰值（采样至 %s）：%s" % (updated, "；".join(parts))


def _summary_line(doc: dict) -> str:
    latest = (doc or {}).get("latest") or {}
    parts = []
    for name, info in (latest.get("procs") or {}).items():
        if info.get("alive"):
            parts.append(f"{name}(pid={info.get('pid')}) RSS={_mb(info.get('rss_kb'))}"
                         f" swap={_mb(info.get('swap_kb'))} threads={info.get('threads')}")
        else:
            parts.append(f"{name}=未运行")
    return (f"[resource_sampler] {latest.get('time')} "
            f"total RSS={_mb(latest.get('total_rss_kb'))} | " + "；".join(parts))


def _project_logger():
    """项目 logger（可选）：让采样行进 watchdog.log；不可用时返回 None。"""
    try:
        if BASE_DIR not in sys.path:
            sys.path.insert(0, BASE_DIR)
        from logger import get_logger
        return get_logger("resource_sampler")
    except Exception:  # noqa: BLE001  # 独立运行/无依赖时降级为 print
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="monitor/chartapi 资源采样器（RSS/swap/线程）")
    ap.add_argument("--once", action="store_true", help="采样一次后退出（打印摘要）")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                    help=f"循环采样间隔秒（默认 {DEFAULT_INTERVAL}）")
    ap.add_argument("--samples", type=int, default=DEFAULT_MAX_SAMPLES,
                    help=f"保留最近 N 条样本（默认 {DEFAULT_MAX_SAMPLES}）")
    ap.add_argument("--base-dir", default=None, help="项目目录（默认自动探测）")
    args = ap.parse_args(argv)
    base = args.base_dir or BASE_DIR
    if args.once:
        print(_summary_line(sample_once(base, interval=args.interval,
                                        max_samples=args.samples)))
        return 0
    stop = {"flag": False}

    def _on_signal(_signum, _frame):  # 优雅退出（供 inner_ctl/watchdog 收尸）
        stop["flag"] = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _on_signal)
    log = _project_logger()
    print(f"[resource_sampler] 循环采样启动：interval={args.interval}s，"
          f"输出 {resource_path(base)}")
    while not stop["flag"]:
        try:
            doc = sample_once(base, interval=args.interval,
                              max_samples=args.samples)
            latest = doc.get("latest") or {}
            if log is not None:
                log.info("资源采样: total RSS=%s swap=%s",
                         _mb(latest.get("total_rss_kb")),
                         _mb(latest.get("total_swap_kb")))
        except Exception as exc:  # noqa: BLE001  # 采样失败绝不能退出循环
            print(f"[resource_sampler] 采样异常（继续）: {exc}", file=sys.stderr)
        for _ in range(max(1, int(args.interval))):
            if stop["flag"]:
                break
            time.sleep(1)
    print("[resource_sampler] 收到退出信号，结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
