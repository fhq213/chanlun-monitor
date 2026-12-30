"""预警设置写路径：调用方只落命令文件，由 monitor 进程统一应用。

背景：监控/图表/面板/量化多进程都写 monitor.db，预警设置此前由 chartapi、
Streamlit 面板、CLI、bgctl 各自 `save_alert_settings()` 直写，存在读-改-写
竞争（全量 UPSERT 容易把别的进程刚改的通道/凭据清回默认）。现在改成：

    chartapi / panel / CLI / bgctl  ->  data/settings_cmd/<id>.req.json
    monitor 的 settings-cmd 线程    ->  storage.merge_alert_settings()（唯一写入者）
                                      -> <id>.res.json

命令文件与结果文件放在 monitor.db 同目录下的 settings_cmd/，目录 0700、文件
0600；请求里可能带 webhook/tg 凭据，应用后立即删除请求与结果。
纯标准库；调用方等待结果（默认 10 秒），monitor 未运行时明确失败而非静默丢设置。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import config

log = logging.getLogger("settings_cmd")

_REQ_SUFFIX = ".req.json"
_RES_SUFFIX = ".res.json"
CALL_TIMEOUT = 10.0
POLL_SECONDS = 0.5


class SettingsCommandError(RuntimeError):
    """命令未能在超时内由 monitor 成功应用。"""


def command_dir() -> Path:
    db = Path(getattr(config, "DB_PATH", "") or "data/monitor.db")
    return db.parent / "settings_cmd"


def _ensure_dir() -> Path:
    d = command_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
            fh.flush()
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def submit(patch: dict[str, Any], *, source: str = "",
           timeout: float = CALL_TIMEOUT) -> dict[str, Any]:
    """提交局部设置 patch，等待 monitor 应用结果。

    返回 {"ok": True, "id": ..., ...}；超时 / 应用失败抛 SettingsCommandError。
    """
    if not isinstance(patch, dict):
        raise SettingsCommandError("patch 必须是对象")
    d = _ensure_dir()
    rid = f"{time.time_ns()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    req = d / f"{rid}{_REQ_SUFFIX}"
    res = d / f"{rid}{_RES_SUFFIX}"
    _write_json(req, {
        "id": rid, "ts": time.time(), "source": source,
        "patch": dict(patch),
    })
    deadline = time.monotonic() + max(0.2, float(timeout))
    data: dict[str, Any] | None = None
    try:
        while time.monotonic() < deadline:
            if res.exists():
                try:
                    data = json.loads(res.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    data = None
                if isinstance(data, dict):
                    break
            time.sleep(0.05)
        if not isinstance(data, dict):
            raise SettingsCommandError(
                f"monitor 未在 {timeout:g}s 内应用设置命令（监控进程是否在运行？）")
        if not data.get("ok"):
            raise SettingsCommandError(str(data.get("error") or "monitor 拒绝应用设置"))
        return data
    finally:
        for p in (req, res):
            try:
                p.unlink()
            except OSError:
                pass


def process_pending(limit: int = 100) -> int:
    """monitor 侧：依次应用待处理命令（幂等；结果只返回摘要，不回传凭据）。"""
    import storage  # 避免 chartapi/CLI 在 import 时拉起 storage 连接

    d = command_dir()
    if not d.exists():
        return 0
    try:
        files = sorted(
            (p for p in d.iterdir() if p.name.endswith(_REQ_SUFFIX)),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError:
        return 0
    processed = 0
    for req in files[:max(1, int(limit))]:
        rid = req.name[:-len(_REQ_SUFFIX)]
        res = d / f"{rid}{_RES_SUFFIX}"
        if res.exists():
            try:
                req.unlink()
            except OSError:
                pass
            continue
        try:
            raw = json.loads(req.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("patch"), dict):
                raise ValueError("请求格式非法")
            updated = storage.merge_alert_settings(**raw["patch"])
            _write_json(res, {
                "ok": True, "id": rid, "ts": time.time(),
                "updated_at": updated.get("updated_at") if isinstance(updated, dict) else None,
            })
            log.info("应用预警设置命令 %s（来源 %s，字段 %s）", rid[:18],
                     raw.get("source") or "-", sorted(raw["patch"]))
        except Exception as exc:  # noqa: BLE001 - 单条坏命令不拖垮 monitor
            log.warning("应用预警设置命令失败 %s: %s: %s", rid[:18],
                        type(exc).__name__, exc)
            try:
                _write_json(res, {
                    "ok": False, "id": rid, "ts": time.time(),
                    "error": f"{type(exc).__name__}: {exc}",
                })
            except Exception:  # noqa: BLE001
                pass
        try:
            req.unlink()
        except OSError:
            pass
        processed += 1
    return processed


def cleanup_stale(max_age: float = 3600.0) -> int:
    """清理崩溃调用方留下的老请求/结果文件。"""
    d = command_dir()
    if not d.exists():
        return 0
    cutoff = time.time() - max_age
    removed = 0
    try:
        for p in d.iterdir():
            if not (p.name.endswith(_REQ_SUFFIX) or p.name.endswith(_RES_SUFFIX)
                    or p.name.endswith(".tmp")):
                continue
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def applier_loop(stop_event: threading.Event | None = None,
                 interval: float | None = None) -> None:
    """monitor 长驻线程入口：轮询命令文件并应用。"""
    stop = stop_event or threading.Event()
    wait_s = POLL_SECONDS if interval is None else max(0.02, float(interval))
    try:
        wait_s = max(0.02, float(os.environ.get("CHANLUN_SETTINGS_CMD_POLL", wait_s)))
    except ValueError:
        pass
    last_cleanup = 0.0
    last_error = ""
    while not stop.is_set():
        try:
            process_pending()
            if time.time() - last_cleanup >= 300:
                last_cleanup = time.time()
                cleanup_stale()
            last_error = ""
        except Exception as exc:  # noqa: BLE001 - watcher 不能退出
            msg = f"{type(exc).__name__}: {exc}"
            if msg != last_error:
                last_error = msg
                log.warning("设置命令轮询异常（继续重试）: %s", msg)
        stop.wait(wait_s)
