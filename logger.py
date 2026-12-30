"""日志模块：控制台 + 滚动文件。

V1 提示词要求用 print()，长期后台运行时无法追溯问题，这里改为 logging。

P2-2 修订：
- 支持按进程分文件（monitor / panel / watchdog），避免多个进程写同一个
  monitor.log 时 RotatingFileHandler 并发轮转（Windows 上会 PermissionError
  或丢日志）。
- 新增 SIGNAL(25) 级别：业务通知（★ 背驰段预警已发送 等）原用 WARNING，与
  「推送失败 / WS 断连」同级，真正的异常被淹没。SIGNAL 介于 INFO 与 WARNING
  之间：默认 INFO 阈值下可见，但「只看 WARNING 以上」时不再干扰排障。

⚠️ 凭据脱敏（2026-09-15 实测教训）：python-telegram-bot 底层 httpx 在 **INFO** 级就会打印
`HTTP Request: POST https://api.telegram.org/bot<token>/sendMessage`，一处第三方日志就把
bot token 写进了 monitor.log 近百次 —— 只在我们自己的 `logger.error("%s", exc)` 前脱敏
是不够的。因此：① 脱敏做成挂在 **handler** 上的 `CredentialScrubFilter`，任何来源的记录
都过一遍；② 网络库（httpx / httpcore / telegram / urllib3 / websocket）日志级别抬到 WARNING。
"""
from __future__ import annotations

import contextlib
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

import config

_FORMAT = "%(asctime)s | %(levelname)-7s | %(name)-14s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# 业务通知级别：高于 INFO、低于 WARNING
SIGNAL_LEVEL = 25
logging.addLevelName(SIGNAL_LEVEL, "SIGNAL")


def _signal(self, message, *args, **kwargs):
    if self.isEnabledFor(SIGNAL_LEVEL):
        self._log(SIGNAL_LEVEL, message, args, **kwargs)


if not hasattr(logging.Logger, "signal"):
    logging.Logger.signal = _signal  # type: ignore[attr-defined]

_configured = False

# 网络库的 INFO 日志会原样打印请求 URL —— 而 Telegram bot token 就在
# `https://api.telegram.org/bot<token>/sendMessage` 这个路径里（实测 httpx 一条
# INFO 就把凭据写进日志上百次）。抬到 WARNING 少打噪声；真正的兜底是下面的过滤器。
_NOISY_LOGGERS = ("httpx", "httpcore", "telegram", "urllib3", "websocket",
                  "h11", "charset_normalizer")

# 只有可能含凭据的记录才过正则，避免每条日志都白烧 CPU
_CREDENTIAL_HINTS = ("http://", "https://", "://", "access_token", "api_key",
                     "apikey", "token=", "key=", "signature=", "password=",
                     "/bot", "secret")


class CredentialScrubFilter(logging.Filter):
    """**所有** logger 的最后一道闸：把记录里可能带凭据的 URL/参数就地抹掉。

    挂在 handler 上而不是各个 logger 上——第三方库（httpx / python-telegram-bot /
    requests）不受我们代码控制，只脱敏自己那几处 `logger.error("%s", exc)` 并不够。
    实际脱敏口径统一在 `config.scrub_urls`（覆盖整段 URL、requests 常见的
    "只有路径+query" 形态、Telegram 路径里的 bot token、裸 `xxx=值` 参数对）。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001  # 连格式化都失败就不改，别把日志弄丢
            return True
        if not any(h in text for h in _CREDENTIAL_HINTS):
            return True
        record.msg = config.scrub_urls(text)
        record.args = None
        return True


def reset_logging() -> None:
    """移除全部已安装 handler（切换日志目录 / 测试隔离用）。"""
    global _configured
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
        with contextlib.suppress(Exception):
            h.close()
    _configured = False


def setup_logging(
    log_dir: str = "logs",
    level: str = "INFO",
    filename: str = "monitor.log",
    force: bool = False,
) -> None:
    """初始化全局日志配置（幂等）。

    filename: 日志文件名。同一份代码的不同进程应传不同名：
        main.py → monitor.log；web.py → panel.log；proc_watchdog.py → watchdog.log
    force:    True 时先清掉已有 handler 再重建（测试切到临时日志目录时用）。
    """
    global _configured
    if _configured and not force:
        return
    if force:
        reset_logging()

    # 2026-11-20 日志审计：测试必须与生产日志隔离。
    # pytest 会 import 大量模块，其中 cli.py 等**在 import 期**就调用
    # setup_logging(config.LOG_DIR)，而 config.LOG_DIR 会被 .env 覆盖成 "logs"
    # ⇒ 测试日志（含故意制造的 WARNING）混进生产 monitor.log。
    # 这里加一个**优先级最高**的目录覆盖：只要设了 CHANLUN_LOG_DIR 就用它，
    # 不看调用方传什么。生产环境不设该变量 ⇒ 行为完全不变。
    _override = os.getenv("CHANLUN_LOG_DIR")
    if _override:
        log_dir = _override

    os.makedirs(log_dir, exist_ok=True)
    fmt = logging.Formatter(_FORMAT, datefmt=_DATE_FORMAT)
    scrub = CredentialScrubFilter()      # 挂在 handler 上，任何来源的记录都要过一遍

    root = logging.getLogger()
    root.setLevel(getattr(logging, str(level).upper(), logging.INFO))

    # 后台服务化（2026-09-16）：用 pythonw.exe 无窗口常驻时 `sys.stdout` 为 None，
    # 直接把它塞给 StreamHandler 会让**每一条**日志在 emit 阶段抛异常
    # （logging 会吞掉，但白付代价且可能污染 stderr）。故无控制台时只保留文件 handler。
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(fmt)
        console.addFilter(scrub)
        root.addHandler(console)

    file_handler = RotatingFileHandler(
        os.path.join(log_dir, filename),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(scrub)
    root.addHandler(file_handler)

    # 网络库 INFO 会打印完整请求 URL（Telegram 的 token 就在里面），既降噪也兜底
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, root.level))

    _configured = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
