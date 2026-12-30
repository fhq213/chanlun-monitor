"""启动 chartapi 服务（档2）。

用法（在项目根目录）：
    .venv/Scripts/python.exe scripts/run_chartapi.py
    # 换端口：CHARTAPI_PORT=8800 .venv/Scripts/python.exe scripts/run_chartapi.py

浏览器打开 http://127.0.0.1:<port>/ 即可看到图表。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 让脚本能 import 项目根下的 config / data_feed / chartapi
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import logging  # noqa: E402
from logging.handlers import RotatingFileHandler  # noqa: E402

import uvicorn  # noqa: E402

from chartapi import __version__  # noqa: E402  项目版本统一（如 1.3.0-r20）

_LOG_DIR = ROOT / "logs"
_LOG_MAX_BYTES = 2 * 1024 * 1024   # chartapi 自身日志：2MB 轮转 × 2 份


def _setup_logging() -> None:
    """chartapi 自己的业务日志（预热/刷新/失败）落到 logs/chartapi.log 并按大小轮转。

    验收 P1-10：此前 chartapi 的 logger 没有任何 handler（INFO 全部静默），
    排障只能看 uvicorn access log；且 stdout 由 inner_ctl 管、运行中不轮转。
    这里只接管 `logging` 根 logger；uvicorn 自己的日志仍走 stdout。
    注意：inner_ctl 把 stdout 重定向到 chartapi_stdout.log —— 为避免同一行写两份，
    不注册控制台 handler（`logger.py` 的 setup_logging 会带一个，故不直接复用）。
    """
    root = logging.getLogger()
    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return
    root.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)-14s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            str(_LOG_DIR / "chartapi.log"),
            maxBytes=_LOG_MAX_BYTES, backupCount=2, encoding="utf-8")
        handler.setFormatter(fmt)
        root.addHandler(handler)
    except Exception as exc:  # noqa: BLE001  日志不可用也不该阻断服务
        print(f"[chartapi] 日志文件不可用（仅 stdout）: {exc}")
        logging.basicConfig(level=logging.INFO)

HOST = os.getenv("CHARTAPI_HOST", "127.0.0.1")
PORT = int(os.getenv("CHARTAPI_PORT", "8765"))


def main() -> None:
    _setup_logging()
    warm = (os.getenv("CHARTAPI_WARM", "1").strip().lower()
            not in ("0", "false", "off", "no"))
    print(f"[chartapi] http://{HOST}:{PORT}/  v{__version__}  (Ctrl+C 退出)")
    print(f"[chartapi] 预热: {'开（启动后后台预热监控组合）' if warm else '关（CHARTAPI_WARM=0）'}")
    if (os.getenv("CHARTAPI_TOKEN") or "").strip():
        print("[chartapi] 鉴权: 开（/api/* 需 X-Chanlun-Token，/api/health 豁免）")
    elif (os.getenv("CHARTAPI_WRITE_TOKEN") or "").strip():
        print("[chartapi] 鉴权: 仅写接口启用 CHARTAPI_WRITE_TOKEN")
    uvicorn.run("chartapi.app:app", host=HOST, port=PORT, reload=False,
                access_log=False)  # 验收整改：access log 占 chartapi_stdout 绝大多数（每 5s 轮询一次）


if __name__ == "__main__":
    main()
