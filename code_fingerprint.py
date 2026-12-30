"""代码指纹 —— 检测「改了代码但进程没重启」（2026-09-28）。

════════════════════════════════════════════════════════════════════════
## 为什么需要（真实事故）

2026-09-28：监控进程从 **09-25 10:42 连续跑了 3 天 11 小时**，期间代码改了 **1112 行**
（含笔引擎由 czsc 换成自研 `refined`），**但没有任何提示**。直到 21:57 重启，行为才改变。

表现：**图上早就有这个三买（面板/图表服务白天已重启过），推送却直到晚上才来** ——
因为「图」和「推送」各自跑在不同时刻启动的进程上。
排查这个现象花了很多时间，而它本可以由一行告警直接指出来。

## 设计原则

- **纯读**：只 `os.stat` 关键文件的 mtime，不写任何东西。
- **失败静默**：任何异常都吞掉（告警本身绝不能拖垮监控进程）。
- **只报一次**：同一批过期文件只在首次发现时告警，避免每轮心跳刷屏。

## 用法

```python
fp = code_fingerprint.fingerprint()          # 启动时打一行日志
t0 = time.time()
...
stale = code_fingerprint.stale_files(t0)     # 心跳时比对
if stale: logger.warning("代码已更新但进程未重启：%s", stale)
```
"""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

# 影响判定结果的关键源文件（显式清单 + 自研笔通配）。
# 只列「改了会让判定/推送结果不同」的，不含探针脚本与测试。
_CRITICAL_EXACT: tuple[str, ...] = (
    "main.py",
    "config.py",
    "chanlun_engine.py",
    "data_feed.py",
    "storage.py",
    "engine_factory.py",
    "intervals.py",
    "segment.py",
    "segment_zs.py",
    "segment_points.py",
    "segment_divergence.py",
    # 2026-11-12 验收整改：多源路由/适配器、图表服务、手机部署脚本也影响线上行为
    "multi_source.py",
    "alert.py",
    "perfection.py",
    "trend_type.py",
    "proc_watchdog.py",
    "process_ctl.py",
    "mobile/inner_ctl.sh",
    "scripts/run_chartapi.py",
)
_CRITICAL_GLOB: tuple[str, ...] = (
    "bi_*.py",                 # bi_include / bi_fx / bi_build / bi_pipeline / bi_zs
    "exchange_adapters/*.py",  # Gate/Bitget/KuCoin/HTX 适配器
    "chartapi/*.py",           # 手机页/图表数据服务
    "mobile/dshgo/*.py",       # 部署/模式管理脚本（.py 部分）
)

ROOT = Path(__file__).resolve().parent


def critical_paths(root: Path | None = None) -> list[Path]:
    """关键文件列表（存在才收；缺文件不算错，便于删除/改名期间仍可运行）。"""
    base = Path(root) if root is not None else ROOT
    out: list[Path] = []
    for name in _CRITICAL_EXACT:
        p = base / name
        if p.is_file():
            out.append(p)
    for pattern in _CRITICAL_GLOB:
        out.extend(sorted(base.glob(pattern)))
    # 去重（通配可能与显式清单重叠）并保持稳定顺序
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        k = str(p)
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def fingerprint(root: Path | None = None) -> str:
    """关键文件的指纹 = sha1(排序后的 "文件名:mtime_ns")[:12]。

    用途：一眼比对"进程加载的版本"与"磁盘上的版本"是否同一份。
    任何异常都返回 "unknown"（调用方只需展示，不必处理失败）。
    """
    try:
        items = []
        for p in critical_paths(root):
            try:
                items.append(f"{p.name}:{p.stat().st_mtime_ns}")
            except OSError:
                continue
        items.sort()
        if not items:
            return "unknown"
        return hashlib.sha1("|".join(items).encode("utf-8")).hexdigest()[:12]
    except Exception:      # noqa: BLE001
        return "unknown"


def latest_mtime(root: Path | None = None) -> float:
    """关键文件中最晚的 mtime（0.0 = 取不到）。"""
    try:
        return max((_mtime(p) for p in critical_paths(root)), default=0.0)
    except Exception:      # noqa: BLE001
        return 0.0


def describe(root: Path | None = None) -> str:
    """一行摘要：`<指纹> | 关键文件 N 个 | 最晚修改 YYYY-mm-dd HH:MM:SS`。"""
    try:
        paths = critical_paths(root)
        latest = latest_mtime(root)
        ts = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest))
              if latest > 0 else "未知")
        return f"{fingerprint(root)} | 关键文件 {len(paths)} 个 | 最晚修改 {ts}"
    except Exception:      # noqa: BLE001
        return "unknown"


def stale_files(since: float, root: Path | None = None,
                slack: float = 2.0) -> list[tuple[str, float]]:
    """找出 **mtime 晚于 `since`** 的关键文件 ⇒ 磁盘代码比本进程新。

    参数
    ----
    since : 进程启动时刻（`time.time()`）
    slack : 容差秒数（默认 2s）。启动瞬间可能有文件正在被写，
            或文件系统 mtime 精度导致"启动同类秒"误判 —— 留一点余地。

    返回 `[(文件名, mtime), ...]`（按 mtime 升序）；无异常、无过期则 `[]`。
    """
    out: list[tuple[str, float]] = []
    try:
        cutoff = float(since) + max(0.0, float(slack))
        for p in critical_paths(root):
            m = _mtime(p)
            if m > cutoff:
                out.append((p.name, m))
        out.sort(key=lambda x: x[1])
    except Exception:      # noqa: BLE001
        return []
    return out
