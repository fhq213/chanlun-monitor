"""操作辅助（T3-1，从 web.py 抽出）：推送状态消息 / 监控配置推送 / 启动进程。

这些是「动作」类函数（点击按钮触发），与渲染解耦，供多个 Tab 共用：
  - ops.py（运维）：启动/停止/重启监控、启动看门狗
  - price_alert.py / ops.py：配置变更后推送
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime

import config
import storage
from alert import push_notice_sync, send_test_message
from logger import get_logger

logger = get_logger("panels.actions")

# 项目根目录（panels/ 的上一级），供 process_ctl 启动子进程用
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def push_status_message(text: str) -> tuple[bool, str]:
    """向「信息推送」配置的 Telegram Bot 同步推送一条状态消息。

    返回 (是否成功, 描述)。token/chat_id 未单独配置时自动回退到 .env 默认 Bot。
    """
    cfg = storage.get_push_settings()
    return send_test_message(
        text,
        token=cfg.get("bot_token") or None,
        chat_id=cfg.get("chat_id") or None,
        proxy=config.TELEGRAM_PROXY or None,
    )


def monitor_config_summary() -> str:
    """当前监控配置摘要（品种 + **全部周期** + 启停），用于推送与展示。

    2026-09-16 修复：旧实现读 `monitor_symbols.interval`（v7 兼容层的单周期
    占位列），三周期配置下每个品种只显示 1 个周期（报障原样）。
    现改读 `describe_monitor_config()`（monitor_intervals ⋈ monitor_symbols），
    输出如 `• ETHUSDT @ 1h、15m、1m`。
    """
    rows = storage.describe_monitor_config()
    if not rows:
        return f"{config.SYMBOL} @ {config.INTERVAL}（默认，未在表中配置）"
    lines = []
    for r in rows:
        ivs = list(r["intervals"])
        if ivs:
            ivs_txt = "、".join(
                iv + ("(停)" if iv in r["disabled_intervals"] else "")
                for iv in ivs)
        else:
            ivs_txt = "（未配置周期）"
        flag = "" if r["enabled"] else "（已停用）"
        lines.append(f"• {r['symbol']} @ {ivs_txt}{flag}")
    return "\n".join(lines)


def push_monitor_config(action: str) -> None:
    """把「监控配置已更新」推送到 Telegram + 钉钉（含最新品种/周期清单）。

    2026-09-11 升级：旧实现只走 Telegram（send_test_message）；现统一走
    push_notice_sync 双通道，且首行【配置变更】标注触发源（改进一格式规范）。
    面板在 Streamlit 脚本线程调用（非事件循环线程），同步发送安全。
    """
    body = (f"变更内容：{action}\n"
            f"当前监控配置：\n{monitor_config_summary()}\n"
            f"操作时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    try:
        ok, desc = push_notice_sync("配置变更", body)
        if not ok:
            logger.warning("推送监控配置失败: %s", desc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("推送监控配置异常: %s", exc)


def launch_monitor_process() -> tuple[bool, str]:
    """以分离进程启动监控（不随面板关闭而退出）。P2-4：统一走 process_ctl。

    返回 `(是否成功, 给用户的说明)`。

    2026-09-18（全栈审查 P1-9）：原来**丢弃** `process_ctl.launch_monitor` 的
    返回值，调用方无条件 `st.success("已拉起监控进程")` —— 单实例锁被旧进程占用
    / 解释器缺失时启动实际失败，界面却报成功，用户以为在跑实则没跑。
    """
    from process_ctl import launch_monitor

    ok = launch_monitor(base_dir=BASE_DIR)
    storage.log_audit("start_monitor", target="main.py", source="panel",
                      new_value="成功" if ok else "失败")
    return ok, ("监控进程已发起启动，稍后点「立即刷新」查看状态。" if ok else
                "启动失败：可能是旧进程仍占用单实例锁、或解释器不可用。"
                "详见 logs/monitor_stdout.log 与 logs/monitor.log")


# ------------------------------------------------------------ 重启（异步）
# 2026-09-18（全栈审查 P1-9）：重启原在 Streamlit 脚本线程里 `sleep(0.5)×40`
# 轮询旧进程退出，最长 20 秒**整页无响应**（其它功能区也一起卡住）。
# 改为后台线程执行「发停止信号 → 等退出 → 拉起」，页面立即恢复可操作，
# 结果存在模块级状态里，由后续 rerun 读取展示。
#
# 为什么用模块级 dict 而不是 session_state：后台线程写 session_state 在
# Streamlit 里不是线程安全的，而这里只需要一个"最新一次重启的结果"，
# 模块级变量足够（面板是单进程，多会话共享也无害——它描述的是进程级事实）。
_RESTART_STATE: dict = {"running": False, "result": None}


def restart_monitor_async(timeout: float = 20.0) -> None:
    """后台重启监控进程，立即返回（不阻塞页面）。"""
    if _RESTART_STATE["running"]:
        return
    _RESTART_STATE["running"] = True
    _RESTART_STATE["result"] = None

    def _worker() -> None:
        try:
            storage.request_monitor_stop()
            storage.log_audit("restart_monitor", target="main.py",
                              source="panel")
            if not _wait_monitor_stopped(timeout):
                _RESTART_STATE.update(
                    running=False,
                    result={"ok": False,
                            "msg": f"旧进程在 {int(timeout)}s 内未退出，已放弃重启"
                                   "（请到任务管理器确认是否有残留 python 进程）"})
                return
            ok, desc = launch_monitor_process()
            _RESTART_STATE.update(running=False,
                                  result={"ok": ok, "msg": desc})
        except Exception as exc:  # noqa: BLE001
            logger.error("重启监控进程异常: %s", exc)
            _RESTART_STATE.update(running=False,
                                  result={"ok": False, "msg": f"重启异常：{exc}"})

    threading.Thread(target=_worker, daemon=True,
                     name="restart-monitor").start()


def _wait_monitor_stopped(timeout: float) -> bool:
    """轮询 monitor_health，判断旧进程是否已退出（供重启使用）。

    判据与运维页一致：心跳超过 MONITOR_STALE_SECONDS 未刷新，或 ws_status 已置
    stopped；heartbeat 解析异常时不算退出（避免误判成"已停"就立刻拉起新进程，
    那会撞上单实例锁）。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        h = storage.get_monitor_health()
        if not h:
            return True
        if h.get("ws_status") == "stopped":
            return True
        lb = h.get("last_heartbeat")
        if lb:
            try:
                dt = datetime.strptime(lb, "%Y-%m-%d %H:%M:%S")
                age = (storage.utcnow_naive() - dt).total_seconds()
                if age > config.MONITOR_STALE_SECONDS:
                    return True
            except (ValueError, TypeError):
                pass
        time.sleep(0.5)
    return False


def restart_status() -> dict | None:
    """取出并**消费**最近一次重启的结果（展示一次即清），没有则 None。"""
    res = _RESTART_STATE.get("result")
    if res is not None:
        _RESTART_STATE["result"] = None
    return res


def restart_running() -> bool:
    """重启是否仍在进行中。"""
    return bool(_RESTART_STATE.get("running"))


def launch_watchdog() -> tuple[bool, str]:
    """以分离进程启动看门狗（proc_watchdog.py，常驻守护监控进程）。

    返回 `(是否成功, 给用户的说明)`（2026-09-18 P1-9，原因同 launch_monitor_process）。
    """
    from process_ctl import launch_watchdog

    ok = launch_watchdog(base_dir=BASE_DIR)
    storage.log_audit("start_watchdog", target="proc_watchdog.py",
                      source="panel", new_value="成功" if ok else "失败")
    return ok, ("看门狗已发起启动。" if ok else
                "看门狗启动失败：详见 logs/watchdog.log")
