"""监控进程看门狗（进程存活检测 + 失联诊断 + 自动重启 + 告警）。

为什么需要它
------------
监控进程（main.py）通过 monitor_health 表持续写入 last_heartbeat（由独立的
liveness_loop 每 LIVENESS_PING_SECONDS 刷新），面板据此在顶部状态条显示 🟢/🔴。
但「状态条变红」只是被动展示——真正失联（崩溃 / 死锁 / OOM / 被误杀）时，
需要有一个**独立进程**来主动发现并拉起，否则只能人工重启。

本模块即这样一个轻量 supervisor：独立于监控进程与面板，常驻运行，
轮询 monitor_health，按诊断结论决定「观察 / 杀掉卡死进程并重启 / 告警」。

------------------------------------------------------------------
适用运行环境
------------------------------------------------------------------
- Python: 3.10+（项目受管 venv 为 3.13）。
- 平台: Windows / Linux / macOS（pid 存活检测与杀进程均做了跨平台实现。仅"读取进程
  命令行"走 psutil，而 psutil 是本项目**已声明的核心依赖**（requirements-core.in /
  pyproject.toml），非可选——故命令行识别不可用时不是"缺依赖"，而是权限/进程已退出）。
- 必须与监控进程共享同一份 data/monitor.db（SQLite），即运行在「同一台机器、同一项目目录」。
- 告警依赖（可选，缺失则降级为仅记日志、绝不中断看门狗）:
  - Telegram: python-telegram-bot（读 config.TELEGRAM_BOT_TOKEN / CHAT_ID / HTTP_PROXY）
  - Webhook : requests（读环境变量 WATCHDOG_WEBHOOK_URL / WATCHDOG_WEBHOOK_TYPE）
- 做「检测 + 重启」不需要联网；联网仅用于把告警发出去。

------------------------------------------------------------------
调用方式
------------------------------------------------------------------
1) 常驻监督（推荐，自带无限循环）:
       python proc_watchdog.py
   （默认每 15s 轮询一次，失联即杀卡死进程/重启并告警）

2) 后台运行（脱离终端）:
       nohup python proc_watchdog.py >> logs/watchdog_stdout.log 2>&1 &
   （stdout 用独立文件：logs/watchdog.log 是 logging 的 RotatingFileHandler 目标，
    两者写同一文件会让每行日志重复一遍。）
   Windows: 用「任务计划程序」触发器「登录时」启动 `python proc_watchdog.py`；
            或在面板「后台运行监测」里点「🐕 启动看门狗」。

3) 单次检查（适合 systemd OnFailure / cron，不常驻）:
       python proc_watchdog.py --once
   （只检查一次：若失联则重启，随后退出，由外部调度器决定下次时机）

4) 常用参数:
       --interval N     轮询间隔秒数（默认 15）
       --stale N        心跳超过 N 秒判定失联（默认取 config.ALIVE_STALE_SECONDS=30）
       --boot-grace N   重启后宽限 N 秒，期间视为存活、不再判定失联（默认 150；
                        2026-11-12 从 60 调高：7 组合冷启动实测 34s，弱网会 >60s，
                        旧值会把"还在初始化"误判成卡死再杀一次）
       --max-restarts N 窗口内最大重启次数（默认 5）
       --window N       重启次数统计窗口秒数（默认 600）
       --no-autostart   从不自动拉起未启动的监控（仅告警）
       --once           单次模式

重启决策（P0-1，2026-11-12 验收修复）:
    检测到异常时**不再自己 spawn monitor**——只写 `runtime/restart.request`，
    由 inner_ctl supervisor（唯一控制面）执行拉起；本模块保留告警与重启次数保护。
    若确认运行环境里没有 inner_ctl supervisor（Windows / cron / 手工 nohup），
    才退回旧的"直接拉起"行为，保证向后兼容。

资源/退出观测（task-11，2026-11-13）:
    常驻模式下另起一个守护线程，每 60s 采样 monitor/chartapi 的 RSS/VmSwap/线程数
    → `runtime/resource.json`（滚动最近 120 条 + 峰值）；发现 monitor 死亡时把
    `runtime/monitor.exit`、`monitor.exit.history.jsonl` 最近一条与资源峰值一起写进
    watchdog.log，便于区分 143（优雅终止）、137（SIGKILL/OOM）与真实崩溃。

注意: 看门狗本身也应被守护（systemd / 任务计划 / nohup），它只负责守护监控进程，
不负责守护自己。
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from enum import Enum

import config
import env_clock
import storage
from logger import get_logger, setup_logging

logger = get_logger("watchdog")

# -------------------------------------------------------------- 运行态文件（P0 修复）
# P0-1（2026-11-12 验收）：重启决策只允许一个控制面。本模块检测到异常时**不再**
# 直接 spawn monitor，而是写 restart.request 交给 inner_ctl supervisor 执行
# （supervisor 每 5s 醒来检查一次，只补缺失进程）。仅当确认不存在 supervisor
# （如 Windows / cron / 直接 `python proc_watchdog.py` 的环境）才退回旧行为。
_RUNTIME_DIR = os.path.join(config.BASE_DIR, "runtime")
RESTART_REQUEST_PATH = os.path.join(_RUNTIME_DIR, "restart.request")
MONITOR_EXIT_PATH = os.path.join(_RUNTIME_DIR, "monitor.exit")
MONITOR_EXIT_HISTORY_PATH = os.path.join(_RUNTIME_DIR, "monitor.exit.history.jsonl")
SUPERVISOR_PID_PATH = os.path.join(_RUNTIME_DIR, "supervisor.pid")
INNER_CTL_PATH = os.path.join(config.BASE_DIR, "mobile", "inner_ctl.sh")

# -------------------------------------------------------------- 资源采样（task-11）
# 2026-11-13：新增 monitor/chartapi 的 RSS/swap/线程数采样（60s 一次 →
# runtime/resource.json）。由看门狗起一个**守护线程**跑，不新增第 5 个受管进程、
# 不改 ctl.sh 命令语义；看门狗被 stop 时采样随进程结束（文件保留最后样本）。
# 退出记录缺失（SIGKILL/OOM 推断 137）时，把最近资源峰值一并写日志 → 便于判断 OOM。
RESOURCE_SAMPLER_PATH = os.path.join(config.BASE_DIR, "scripts", "resource_sampler.py")
RESOURCE_SAMPLE_INTERVAL = max(
    10, int(os.environ.get("CHANLUN_RESOURCE_INTERVAL", "60") or 60))
_RESOURCE_SAMPLER = None   # None=未加载；False=加载失败；module=已加载


# -------------------------------------------------------------- pid 存活检测（跨平台，无 psutil）
def is_pid_alive(pid: int) -> bool:
    """跨平台判断进程是否存活（不依赖 psutil）。

    - Unix: 用 os.kill(pid, 0)（不发信号只做存在性/权限探测）。
    - Windows: 用 kernel32 OpenProcess + GetExitCodeProcess（STILL_ACTIVE=259 为存活）。
    """
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # 进程存在但无权限发信号，仍视为存活
        return True


def _windows_pid_alive(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_INFORMATION = 0x0400
    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return exit_code.value == 259  # STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(handle)


# -------------------------------------------------------------- 杀进程（跨平台）
def pid_cmdline(pid: int) -> str:
    """读取进程的命令行（跨平台）。psutil 不可用 / 进程已退出 / 权限不足时返回空串。

    2026-09-18（全栈审查 P1-6）：PID 会被操作系统**复用**，`monitor_health` 表里
    记录的 pid 可能已经属于一个完全无关的进程。而看门狗用的是 `taskkill /T`
    ——会杀掉**整棵进程树**，误杀代价极高（可能连带干掉编辑器、面板或其它 Python
    工具）。故杀之前必须先确认"这个 pid 确实是我们的 main.py"。

    2026-11-12（P0-1 修复）：psutil 失败时补 Linux `/proc/<pid>/cmdline` 兜底 ——
    判断 inner_ctl supervisor 是否存在也要靠它（supervisor 是 bash，不是 python）。
    """
    try:
        import psutil  # 可选依赖，与 metrics.py 同款惰性导入
        return " ".join(psutil.Process(pid).cmdline())
    except Exception:  # noqa: BLE001
        pass
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
                raw = f.read()
            return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        except (OSError, TypeError, ValueError):
            return ""
    return ""


def pid_is_monitor(pid: int) -> bool:
    """pid 是否确实是本项目的监控进程（命令行含 main.py）。

    无法确认时返回 False —— **宁可不杀也不误杀**：真卡死的进程最终会走到
    LOST_DEAD_PID 分支（心跳继续超时 → 由重启接管），不会永久卡住。
    """
    cmd = pid_cmdline(pid)
    return bool(cmd) and "main.py" in cmd


def kill_pid(pid: int, force: bool = False) -> bool:
    """终止指定进程。force=False 走优雅终止（WM_CLOSE / SIGTERM），
    force=True 强制（taskkill /F / SIGKILL）。返回是否**确认终止成功**。

    说明：优雅终止给进程机会做清理（如释放 data/monitor.lock 文件锁）；
    卡死进程往往不吃优雅信号，需随后补一次 force。

    2026-09-18（全栈审查 P1-6）：此前 Windows 分支 `check=False` 后**无条件
    return True** —— 权限不足 / 进程僵死时也报"已强制结束"，看门狗随即重启、
    bgctl 误报成功。现改为判定 taskkill 返回码，并把 stderr 写入日志。
    """
    if not is_pid_alive(pid):
        return True
    try:
        if os.name == "nt":
            cmd = ["taskkill", "/PID", str(pid), "/T"]
            if force:
                cmd.insert(1, "/F")
            proc = subprocess.run(
                cmd, capture_output=True, text=True, check=False,
                errors="replace",
            )
            if proc.returncode != 0:
                logger.warning(
                    "终止进程 %s 未成功（taskkill rc=%s）: %s", pid,
                    proc.returncode,
                    (proc.stderr or proc.stdout or "").strip()[:200])
                return False
            return True
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("终止进程 %s 失败: %s", pid, exc)
        return False


# -------------------------------------------------------------- 重启决策（单一控制面）
def _read_pid_text(path: str) -> int:
    """读 pid 文件；缺失/损坏一律返回 0。"""
    try:
        with open(path, encoding="utf-8") as f:
            return int((f.read() or "").strip())
    except (OSError, ValueError):
        return 0


def _pid_alive_not_zombie(pid: int) -> bool:
    """存活且不是僵尸。`os.kill(pid,0)` 对僵尸也返回成功，必须排除。"""
    if not is_pid_alive(pid):
        return False
    try:
        import psutil
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:  # noqa: BLE001  psutil 缺失 / 进程刚退出
        pass
    if os.path.isdir("/proc"):
        try:
            with open(f"/proc/{int(pid)}/stat", "rb") as f:
                stat = f.read().decode("utf-8", "replace")
            # 格式: pid (comm) state ...；comm 里可能有空格/括号，取最后一个 ')' 之后
            state = stat.rsplit(")", 1)[-1].split()[0]
            return state != "Z"
        except (OSError, IndexError, TypeError, ValueError):
            return False
    return True


def find_supervisor_pid() -> int:
    """找 inner_ctl supervisor 的 pid；找不到返回 0。

    判据 = pid 存活 + 命令行含 `inner_ctl.sh`（且是 start 流程）。不能只看
    `runtime/supervisor.pid`：SIGKILL / 手删会把文件留成陈旧值；也不能只看
    cmdline 不看文件，因为"上层 wrapper 通过 setsid bash -c 起 supervisor"
    的 pid 文件由外层写，两边顺序并不严格。故先信文件（校验后），再用 /proc
    扫描兜底。
    """
    pid = _read_pid_text(SUPERVISOR_PID_PATH)
    if pid and _pid_alive_not_zombie(pid):
        cmd = pid_cmdline(pid)
        if "inner_ctl.sh" in cmd:
            return pid
    if os.path.isdir("/proc"):
        try:
            entries = os.listdir("/proc")
        except OSError:
            entries = []
        me = os.getpid()
        for entry in sorted(entries):
            if not entry.isdigit():
                continue
            p = int(entry)
            if p == me:
                continue
            cmd = pid_cmdline(p)
            if (cmd and "inner_ctl.sh" in cmd and " start" in cmd
                    and _pid_alive_not_zombie(p)):
                return p
    return 0


def request_supervisor_restart(reason: str, supervisor_pid: int = 0) -> bool:
    """写 `runtime/restart.request`（JSON 单行，原子替换），请求 supervisor 拉起监控。

    这是"单一重启决策"的请求通道：本模块**不 spawn**，只表达意图；supervisor
    消费后只补缺失进程并可合并多次请求。写失败返回 False（调用方只告警）。
    """
    payload = {
        "time_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "requested_by": "proc_watchdog",
        "watchdog_pid": os.getpid(),
        "supervisor_pid": int(supervisor_pid or 0),
        "reason": str(reason),
    }
    tmp = f"{RESTART_REQUEST_PATH}.tmp"
    try:
        os.makedirs(os.path.dirname(RESTART_REQUEST_PATH), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, RESTART_REQUEST_PATH)
    except OSError as exc:
        logger.error("写重启请求失败（%s）: %s", RESTART_REQUEST_PATH, exc)
        return False
    logger.warning("已写重启请求 %s（由 inner_ctl supervisor pid=%s 统一执行）",
                   RESTART_REQUEST_PATH, supervisor_pid or "?")
    return True


def read_monitor_exit() -> dict | None:
    """读 `runtime/monitor.exit`（main.py 退出时落库的 JSON）；缺失/损坏返回 None。"""
    try:
        with open(MONITOR_EXIT_PATH, encoding="utf-8") as f:
            raw = f.read()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {"raw": raw.strip()[:400]}
    return data if isinstance(data, dict) else {"raw": raw.strip()[:400]}


def describe_monitor_exit(record: dict | None, expected_pid=None) -> str:
    """把退出记录翻译成一句人类可读的死因（含 137/143 区分）。纯函数，可单测。

    · 有记录且 pid 匹配 → 按 code/signal 报"正常/143 SIGTERM/130 SIGINT/退出码 N"；
    · 有记录但 pid 不匹配 → 记录属于旧进程，当前实例没有退出证据；
    · 无记录 → **推断 SIGKILL(137)**（被强杀/OOM/系统回收时 main.py 没有机会落库）。
    """
    if not record:
        return ("无 runtime/monitor.exit 记录 → 推断 SIGKILL(137) / OOM / 被系统强杀"
                "（main.py 未获得执行清理的机会）")
    rec_pid = record.get("pid")
    if expected_pid and rec_pid is not None:
        try:
            if int(rec_pid) != int(expected_pid):
                return (f"退出记录属于旧进程 pid={rec_pid}（当前心跳 pid={expected_pid}）"
                        f"→ 当前实例无退出生效记录，推断 SIGKILL(137)/未落盘")
        except (TypeError, ValueError):
            pass
    code = record.get("code")
    sig = record.get("signal") or ""
    reason = record.get("reason") or record.get("raw") or "?"
    when = record.get("time") or record.get("time_utc") or "?"
    if code == 0:
        kind = "正常退出(code=0)"
    elif code == 143 or sig == "SIGTERM":
        kind = "SIGTERM(143，被外部优雅终止)"
    elif code == 130 or sig == "SIGINT":
        kind = "SIGINT(130，终端中断)"
    elif code is None:
        kind = "未知退出码（记录不完整）"
    else:
        kind = f"退出码 {code}"
    return f"{kind}；reason={reason}；time={when}"


# -------------------------------------------------------------- 资源采样 / 退出历史（task-11）
def _load_resource_sampler():
    """动态加载 `scripts/resource_sampler.py`（共用一份实现，失败不影响看门狗）。"""
    global _RESOURCE_SAMPLER
    if _RESOURCE_SAMPLER is not None:
        return _RESOURCE_SAMPLER or None
    try:
        spec = importlib.util.spec_from_file_location(
            "_chanlun_resource_sampler", RESOURCE_SAMPLER_PATH)
        if spec is None or spec.loader is None:
            raise ImportError(f"无法加载 {RESOURCE_SAMPLER_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _RESOURCE_SAMPLER = module
    except Exception as exc:  # noqa: BLE001  # 采样是增强观测，绝不能拖垮看门狗
        logger.warning("资源采样器加载失败（不影响看门狗）: %s", exc)
        _RESOURCE_SAMPLER = False
    return _RESOURCE_SAMPLER or None


def sample_resources_once() -> dict | None:
    """采样一次 monitor/chartapi 的 RSS/swap/线程（写 runtime/resource.json）。"""
    module = _load_resource_sampler()
    if module is None:
        return None
    try:
        return module.sample_once(base_dir=config.BASE_DIR)
    except Exception as exc:  # noqa: BLE001
        logger.debug("资源采样失败（忽略）: %s", exc)
        return None


def resource_peaks_summary() -> str:
    """最近资源峰值一行人话；无采样数据返回 ""。"""
    module = _load_resource_sampler()
    if module is None:
        return ""
    try:
        return module.peaks_summary(base_dir=config.BASE_DIR)
    except Exception as exc:  # noqa: BLE001
        logger.debug("资源峰值读取失败（忽略）: %s", exc)
        return ""


def _resource_sampler_loop(interval: int = RESOURCE_SAMPLE_INTERVAL) -> None:
    """守护线程：每 interval 秒采样一次（异常绝不退出循环）。"""
    logger.info("资源采样线程启动：monitor/chartapi RSS/swap/线程，每 %ds → runtime/resource.json",
                interval)
    while True:
        sample_resources_once()
        time.sleep(max(5, int(interval)))


def read_exit_history_last() -> dict | None:
    """读 `runtime/monitor.exit.history.jsonl` 的最后一条（task-11）。"""
    try:
        with open(MONITOR_EXIT_HISTORY_PATH, encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
    except OSError:
        return None
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def describe_exit_history_last() -> str:
    """历史最近一次退出原因（当前 monitor.exit 缺失时给排障补一条线索）。"""
    record = read_exit_history_last()
    if not record:
        return ""
    return "历史最近一次退出: " + describe_monitor_exit(record, None)


# -------------------------------------------------------------- 诊断
class MonitorState(Enum):
    """监控进程健康状态枚举。"""

    NEVER_STARTED = "never_started"   # 健康表无记录，监控从未启动
    RUNNING = "running"               # 心跳新鲜，正常
    STOPPED = "stopped"               # 用户优雅停止（ws_status='stopped'）
    NETWORK_ISSUE = "network_issue"   # 进程存活但 WS 断开/重连中（main.py 自行重连，看门狗只观察）
    LOST_DEAD_PID = "lost_dead_pid"   # 心跳超时且 pid 已死 → 崩溃 / OOM / 被杀
    LOST_HUNG = "lost_hung"           # 心跳超时但 pid 仍存活 → 死锁 / 资源耗尽卡死
    STALE_DATA = "stale_data"         # 心跳异常古老 → 历史残留/测试污染，跳过不重启


# WS 处于「连接层异常」但进程本身可能还活着的状态集合
_NETWORK_BAD_STATES = {
    "disconnected", "reconnecting", "error", "reconnect_exhausted",
}


def _age_seconds(raw: str | None, now: datetime) -> float | None:
    """把 `'%Y-%m-%d %H:%M:%S'` 心跳串折算成秒龄；缺失/格式异常返回 None。"""
    if not raw:
        return None
    try:
        dt = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None
    return max(0.0, (now - dt).total_seconds())


def diagnose(health: dict | None, now: datetime | None = None,
             stale_seconds: int | None = None,
             round_row: dict | None = None) -> tuple[MonitorState, str]:
    """根据 monitor_health 一行诊断监控进程状态与原因（纯函数，可单测）。

    参数:
        health: storage.get_monitor_health() 返回值（或 None）。
        now:    当前时间（默认 storage.utcnow_naive()），可注入便于测试。
        stale_seconds: 心跳超时阈值（默认 config.ALIVE_STALE_SECONDS）。
        round_row: storage.get_heartbeat_round() 返回值（key='main_hb'），可为 None。
                   2026-09-28（审查 P0-2）：`last_heartbeat` 由 liveness_loop 每 10s
                   刷新，只证明**进程**活着；对账心跳线程是否还在跑必须看这一行。
                   为 None（旧版本从未写过）时退回旧判据，避免升级瞬间误判。
    返回:
        (MonitorState, 人类可读原因)
    """
    if stale_seconds is None:
        stale_seconds = config.ALIVE_STALE_SECONDS

    if not health:
        return MonitorState.NEVER_STARTED, "monitor_health 无记录，监控进程从未启动或尚未写入"

    ws = (health.get("ws_status") or "").strip()
    if ws == "stopped":
        return MonitorState.STOPPED, "监控进程已被优雅停止（monitor.stop 标记）"

    now = now or storage.utcnow_naive()
    hb_raw = health.get("last_heartbeat")
    if not hb_raw:
        return MonitorState.LOST_DEAD_PID, "健康记录缺少 last_heartbeat"
    try:
        hb = datetime.strptime(hb_raw, "%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return MonitorState.LOST_DEAD_PID, f"last_heartbeat 格式异常: {hb_raw!r}"
    age = (now - hb).total_seconds()
    if age < 0:
        age = 0  # 时钟回拨，按新鲜处理

    # 历史残留保护：心跳异常古老（默认 > 7 天）说明是测试污染/陈旧记录，
    # 不是「刚崩溃的进程」。看门狗若据此重启，会反复误报（2026-09-09 实测：
    # 生产库残留 pid=9999999/55555 + 心跳 2000-01-01，触发连环假重启）。
    if age > config.STALE_HEARTBEAT_MAX_SECONDS:
        return MonitorState.STALE_DATA, (
            f"健康记录为历史残留（心跳 {int(age)}s ≈ {int(age / 86400)} 天前），"
            "疑似测试污染或陈旧数据，看门狗跳过、不重启"
        )

    pid = health.get("pid")

    if age <= stale_seconds:
        # 2026-09-28（全栈审查 P0-2）：last_heartbeat 由 liveness_loop 每 10s 刷新，
        # 所以"心跳新鲜"只说明**进程还活着**，不说明**对账心跳线程还活着**。
        # 心跳线程若已死/卡死，旧判据会一直返回 RUNNING，面板还显示"存活 + connected"。
        # 轮次标记（key='main_hb'）只由 heartbeat_loop 在**轮末**写，才是那个信号。
        if round_row:
            round_pid = round_row.get("pid")
            r_age = _age_seconds(round_row.get("last_heartbeat"), now)
            round_stale = config.HEARTBEAT_SECONDS * 2 + 120    # 2 个周期 + 2 分钟余量
            # 🔴 2026-09-29 修复（连环误杀，实测）：心跳行必须属于**当前进程**才算数。
            # 上一个进程遗留的 `main_hb` 行，在新进程跑完首轮对账心跳（启动后
            # HEARTBEAT_SECONDS，默认 300s）之前一直存在，而重启宽限只有 60s
            #（2026-11-12 已调为 150s，见 --boot-grace）。
            # 若只看时间差，刚启动的实例会被判 LOST_HUNG → 看门狗每 ~2 分钟杀一次，
            # 监控**永远起不来**（实测 14:55~15:00 连杀 4 次）。
            # 归属不同 ⇒ 视为「本轮尚未产生对账心跳」，按启动中处理。
            same_proc = (not round_pid) or (not pid) or (round_pid == pid)
            if not same_proc:
                return MonitorState.RUNNING, (
                    f"对账心跳行属上一个进程（pid={round_pid}，当前 pid={pid}）⇒ "
                    "本进程首轮心跳尚未完成，按「启动中」处理、不判定为卡死"
                )
            if r_age is not None and r_age > round_stale:
                if pid and is_pid_alive(pid):
                    return MonitorState.LOST_HUNG, (
                        f"liveness 仍在刷新（{int(age)}s 前），但**对账心跳已 "
                        f"{int(r_age)}s 未完成**（阈值 {round_stale}s）→ "
                        "心跳线程已停止推进，进程本身仍存活"
                    )
                return MonitorState.LOST_DEAD_PID, (
                    f"对账心跳已 {int(r_age)}s 未完成且 pid={pid} 不存在 → 进程已退出"
                )
        if ws in _NETWORK_BAD_STATES:
            return MonitorState.NETWORK_ISSUE, (
                f"进程存活（心跳 {int(age)}s 前），但 WS 状态={ws}，"
                "网络层异常；main.py 自带重连，看门狗仅观察")
        return MonitorState.RUNNING, f"心跳新鲜（{int(age)}s 前），WS={ws or 'unknown'}"

    # ---- 心跳超时：区分「进程已死」与「进程卡死」 ----
    if pid and is_pid_alive(pid):
        return MonitorState.LOST_HUNG, (
            f"心跳已 {int(age)}s 未刷新，但 pid={pid} 仍存活 → 疑似死锁 / "
            "资源耗尽（CPU 或内存占满）导致心跳线程无法推进")
    return MonitorState.LOST_DEAD_PID, (
        f"心跳已 {int(age)}s 未刷新且 pid={pid} 已不存在 → 进程崩溃 / "
        "被 OOM 杀死 / 被外部终止")


# -------------------------------------------------------------- 重启 / 告警
def restart_monitor() -> bool:
    """**兼容兜底**：以分离进程直接启动监控（旧行为，仅在没有 supervisor 时使用）。

    P0-1（2026-11-12 验收）：正常路径不再调用本函数 —— 看门狗只写
    `runtime/restart.request`，由 inner_ctl supervisor 统一拉起（单一控制面）。
    本函数保留给 Windows / cron / 手工 `nohup python proc_watchdog.py` 这类
    没有 inner_ctl supervisor 的环境，保持向后兼容。
    返回是否成功「发起」启动（不代表已正常运行，需等下次轮询确认）。

    main.py 自身带单实例锁（data/monitor.lock），因此即便存在残留锁，
    只要对应进程已死（OS 释放锁），新进程即可正常获取。
    """
    # P2-4：与 web.py / launcher.py 收敛到同一份实现
    # 注意：tests/test_watchdog.py 会 monkeypatch 本函数，保持同名同签名。
    from process_ctl import launch_monitor

    return launch_monitor()


def _send_watchdog_alert(text: str) -> None:
    """发送看门狗告警：Telegram（send_test_message 一次性新建实例）+ 可选 Webhook。
    任意环节失败仅记日志，绝不中断看门狗主循环。

    复用 send_test_message 而非 get_alert() 缓存单例：后者底层 httpx.AsyncClient
    绑定到上一次 asyncio.run 的已关闭事件循环，看门狗第二次告警起会抛
    「Event loop is closed」导致失联告警静默失败（2026-09-09 日志实测复现）。
    """
    # Telegram（自动读取 config 的 token / chat_id / proxy；未配置则降级为日志）
    try:
        from alert import send_test_message

        ok, _desc = send_test_message(f"🐕 <b>缠论监控看门狗</b>\n\n{text}")
        if not ok:
            logger.info("[看门狗告警-仅日志] %s", text.replace("\n", " | "))
    except Exception as exc:  # noqa: BLE001
        logger.error("看门狗 Telegram 告警失败: %s", exc)

    # Webhook（可选，WATCHDOG_WEBHOOK_URL 配置才发）
    url = (os.getenv("WATCHDOG_WEBHOOK_URL") or "").strip()
    if url:
        try:
            from notifier import send_webhook

            wtype = (os.getenv("WATCHDOG_WEBHOOK_TYPE") or "generic").strip()
            send_webhook(url, text, webhook_type=wtype, title="缠论监控看门狗")
        except Exception as exc:  # noqa: BLE001
            logger.error("看门狗 Webhook 告警失败: %s", exc)


# -------------------------------------------------------------- 看门狗主体
class Watchdog:
    def __init__(self, interval: int = 15, stale_seconds: int | None = None,
                 boot_grace: int = 150, max_restarts: int = 5, window: int = 600,
                 autostart: bool = True):
        self.interval = interval
        self.stale_seconds = stale_seconds or config.ALIVE_STALE_SECONDS
        self.boot_grace = boot_grace
        self.max_restarts = max_restarts
        self.window = window
        self.autostart = autostart
        # 重启次数窗口（时间戳列表，用于防重启风暴）
        self._restart_times: list[float] = []
        self._last_restart_at = 0.0
        # 告警节流时间戳（动态属性 _alert_<key>）
        self._network_alert_every = 600  # 网络异常信息告警最小间隔 10 分钟

    # ---- 告警（带节流） ----
    def alert(self, text: str, throttle_key: str | None = None,
              throttle_secs: int = 0) -> None:
        now = time.time()
        if throttle_key and throttle_secs:
            last = getattr(self, f"_alert_{throttle_key}", 0.0)
            if now - last < throttle_secs:
                logger.info("[告警节流] %s", text.replace("\n", " | "))
                return
            setattr(self, f"_alert_{throttle_key}", now)
        _send_watchdog_alert(text)

    # ---- 重启风暴保护 ----
    def _can_restart(self) -> bool:
        now = time.time()
        self._restart_times = [t for t in self._restart_times if now - t < self.window]
        return len(self._restart_times) < self.max_restarts

    def _do_restart(self, reason: str) -> bool:
        """请求重启监控 —— 优先走 supervisor 单一控制面（P0-1，2026-11-12 验收修复）。

        · 找到 inner_ctl supervisor：只写 `runtime/restart.request`，**不 spawn**；
          supervisor 每 5s 巡检一次、只补缺失进程，多次请求天然合并。
        · 找不到 supervisor（Windows / cron / 手工 nohup / supervisor 已死）：
          退回旧的直接拉起，保证非手机环境行为不变（supervisor 恢复后自动收敛）。
        无论哪条路都保留 `_can_restart` 重启次数保护与告警节流。
        """
        if not self._can_restart():
            self.alert(
                f"⚠️ 监控进程重启次数过多（≥{self.max_restarts} 次 / {self.window}s），"
                "暂停自动重启，请人工排查！",
                throttle_key="storm", throttle_secs=3600,
            )
            return False
        supervisor_pid = find_supervisor_pid()
        if supervisor_pid:
            ok = request_supervisor_restart(reason, supervisor_pid)
            if ok:
                self._restart_times.append(time.time())
                self._last_restart_at = time.time()
                self.alert(
                    f"🔄 已请求 supervisor 重启监控进程（单一控制面）\n"
                    f"supervisor pid={supervisor_pid}\n原因：{reason}",
                    throttle_key="restart", throttle_secs=60,
                )
            else:
                self.alert("❌ 写重启请求失败（runtime 目录权限？），请人工检查",
                           throttle_key="restart_fail", throttle_secs=300)
            return ok
        has_inner_ctl = os.path.exists(INNER_CTL_PATH)
        if has_inner_ctl:
            logger.error(
                "未发现 inner_ctl supervisor 进程（%s 存在）→ 为免监控长期停摆，"
                "本次退回直接拉起；建议尽快 `chanlun start` 恢复 supervisor 托管",
                INNER_CTL_PATH)
        logger.warning(
            "无 inner_ctl supervisor，退回直接拉起监控（兼容路径）；原因：%s", reason)
        ok = restart_monitor()
        if ok:
            self._restart_times.append(time.time())
            self._last_restart_at = time.time()
            self.alert(f"🔄 监控进程已自动重启（无 supervisor，直接拉起）\n"
                       f"原因：{reason}",
                       throttle_key="restart", throttle_secs=60)
        else:
            self.alert("❌ 尝试重启监控进程失败，请检查日志",
                       throttle_key="restart_fail", throttle_secs=300)
        return ok

    def _log_monitor_exit(self, pid=None) -> str:
        """读 `runtime/monitor.exit` 并把死因写日志（区分 137/143）；返回摘要。

        task-11：无当前记录时补一条 history 最近死因；并附带资源峰值
        （monitor/chartapi RSS/swap），便于判断 137 是否是 OOM 而非外部 kill。
        """
        record = read_monitor_exit()
        summary = describe_monitor_exit(record, pid)
        if record is None:
            history = describe_exit_history_last()
            if history:
                summary = f"{summary}；{history}"
        peaks = resource_peaks_summary()
        if peaks:
            summary = f"{summary}；{peaks}"
        logger.warning("监控进程退出记录: %s", summary)
        return summary

    # ---- 单次检查 ----
    def check_once(self) -> MonitorState:
        # R81：环境挂起检测（wall − monotonic 推进差）。
        # 整机被安卓挂起时看门狗自己也被冻住，恢复后必须第一时间知道"断了多久"，
        # 否则只会看到「心跳过期」并草率重启，缺口原因永远查不清。
        try:
            _gap = env_clock.detect_suspend("watchdog")
            _thr = int(getattr(config, "WATCHDOG_SUSPEND_SECONDS", 120) or 0)
            if _thr > 0 and _gap >= _thr:
                logger.warning(
                    "★ 检测到环境挂起 %.0f 秒（%.1f 分钟）：整个容器曾被冻结"
                    "（安卓休眠/内存回收），期间无任何日志与信号",
                    _gap, _gap / 60.0)
                env_clock.record_suspend_event(_gap, "watchdog")
                env_clock.write_resume_mark(_gap, "watchdog")
                _mins = _gap / 60.0
                self.alert(
                    "⏸ 监控环境曾挂起 %.0f 分钟（安卓休眠/内存回收）\n"
                    "期间无信号；已通知监控进程强制对账补齐缺口" % _mins,
                    throttle_key="suspend", throttle_secs=300)
                # 挂起后监控进程通常仍活着，交给它自己的强制对账处理；
                # 本轮不判失联，避免刚醒来就被连环重启。
                return MonitorState.RUNNING
        except Exception as exc:  # noqa: BLE001  检测失败绝不影响守护
            logger.debug("挂起检测失败（忽略）: %s", exc)

        # P2-22：先写看门狗自身心跳（key='watchdog'）。看门狗是「最后一道防线」，
        # 若它静默死掉，面板只会显示监控进程正常、无人察觉守护已消失。写失败绝不影响
        # 守护主逻辑（测试里 storage 可能被替身，故容错）。
        try:
            storage.touch_watchdog_heartbeat(os.getpid())
        except Exception:  # noqa: BLE001
            logger.debug("写看门狗心跳失败（忽略）", exc_info=True)
        health = storage.get_monitor_health()
        try:
            round_row = storage.get_heartbeat_round()
        except Exception:  # noqa: BLE001  老库/替身 storage 没有该函数时退回单信号判据
            round_row = None
        state, detail = diagnose(health, stale_seconds=self.stale_seconds,
                                 round_row=round_row)
        logger.info("诊断结果: %s — %s", state.value, detail)

        # 重启宽限期内：刚拉起，给监控进程时间写心跳，不重复判定为失联
        if self._last_restart_at and (time.time() - self._last_restart_at) < self.boot_grace:
            logger.info("重启宽限期内（%ds），跳过本次失联判定", self.boot_grace)
            return MonitorState.RUNNING

        if state is MonitorState.RUNNING:
            return state
        if state is MonitorState.STOPPED:
            return state  # 用户优雅停止，不重启
        if state is MonitorState.STALE_DATA:
            return state  # 历史残留/测试污染，不重启（避免连环误报）
        if state is MonitorState.NEVER_STARTED:
            if self.autostart:
                self._do_restart("监控进程从未启动（看门狗 auto_start）")
            else:
                self.alert("⚠️ 监控进程未启动（auto_start=False，未自动拉起）",
                           throttle_key="never", throttle_secs=600)
            return state
        if state is MonitorState.NETWORK_ISSUE:
            # 进程存活，网络问题由 main.py 自行重连；仅做低频信息告警
            self.alert("🌐 监控进程网络异常（WS 断开/重连中），main.py 正在自动重连",
                       throttle_key="net", throttle_secs=self._network_alert_every)
            return state
        if state is MonitorState.LOST_HUNG:
            # 先杀掉卡死进程（释放单实例锁），再重启
            pid = (health or {}).get("pid")
            if pid:
                # 2026-09-18（P1-6）：先做进程身份校验。`taskkill /T` 会杀整棵进程树，
                # 而 pid 可能被 OS 复用给无关进程 —— 误杀的代价远大于"这次没杀成"。
                if not pid_is_monitor(pid):
                    logger.error(
                        "★ 拒绝终止 pid=%s：命令行不含 main.py（疑似 PID 复用，"
                        "或 psutil 不可用导致无法确认）。已跳过杀进程，仅告警", pid)
                    self.alert(
                        f"⚠️ 监控心跳超时，但 pid={pid} 无法确认为监控进程"
                        "（疑似 PID 复用），已**跳过自动终止**以免误杀进程树，请人工确认",
                        throttle_key="unsafe_pid", throttle_secs=600)
                    return state
                logger.warning("杀掉疑似卡死进程 pid=%s", pid)
                if not kill_pid(pid, force=False):
                    logger.warning("优雅终止 pid=%s 未成功，3s 后强制", pid)
                time.sleep(3)
                if is_pid_alive(pid):
                    kill_pid(pid, force=True)
                time.sleep(1)
                if not is_pid_alive(pid):
                    # P0-2：优雅信号下 main.py 会落 monitor.exit（code=143）。
                    # 这里读一次，把"是我们杀的、它怎么退的"写进日志。
                    self._log_monitor_exit(pid)
            self._do_restart(f"进程卡死（心跳超时且 pid 存活）: {detail}")
            return state
        if state is MonitorState.LOST_DEAD_PID:
            # P0-2（2026-11-12 验收）：先读 main.py 落库的退出原因再重启，
            # 让"被外部杀掉"从三选一猜测变成 <1 分钟可定位。
            dead_pid = (health or {}).get("pid")
            exit_summary = self._log_monitor_exit(dead_pid)
            self._do_restart(f"进程已退出: {detail} | {exit_summary}")
            return state
        return state

    # ---- 常驻循环 ----
    def run_forever(self) -> None:
        logger.info(
            "看门狗启动：轮询间隔=%ds，失联阈值=%ds，重启宽限=%ds，"
            "最大重启=%d/%ds",
            self.interval, self.stale_seconds, self.boot_grace,
            self.max_restarts, self.window,
        )
        # task-11：资源采样后台线程（monitor/chartapi RSS/swap/线程 → resource.json）
        with contextlib.suppress(Exception):
            threading.Thread(target=_resource_sampler_loop, name="resource-sampler",
                             daemon=True).start()
        self.alert("🐕 监控进程看门狗已启动", throttle_key="boot", throttle_secs=0)
        try:
            while True:
                try:
                    self.check_once()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("看门狗检查异常: %s", exc)
                time.sleep(self.interval)
        except KeyboardInterrupt:
            logger.info("看门狗收到中断，退出")


# -------------------------------------------------------------- CLI
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="缠论监控进程看门狗")
    parser.add_argument("--interval", type=int, default=15, help="轮询间隔秒数")
    parser.add_argument("--stale", type=int, default=None,
                        help="心跳超时阈值秒数（默认 config.ALIVE_STALE_SECONDS）")
    parser.add_argument("--boot-grace", type=int, default=150,
                        help="重启后宽限秒数，期间视为存活（默认 150）")
    parser.add_argument("--max-restarts", type=int, default=5,
                        help="窗口内最大重启次数")
    parser.add_argument("--window", type=int, default=600,
                        help="重启次数统计窗口秒数")
    parser.add_argument("--no-autostart", action="store_true",
                        help="不自动拉起未启动的监控（仅告警）")
    parser.add_argument("--once", action="store_true",
                        help="单次检查后退出（适合 cron / systemd OnFailure）")
    args = parser.parse_args(argv)
    # P0-5：看门狗此前从不调用 setup_logging，作为最后一道防线却没有任何
    # 现场记录（重启原因 / 杀进程记录全丢）。
    setup_logging(config.LOG_DIR, config.LOG_LEVEL, filename="watchdog.log")

    wd = Watchdog(
        interval=args.interval, stale_seconds=args.stale,
        boot_grace=args.boot_grace, max_restarts=args.max_restarts,
        window=args.window, autostart=not args.no_autostart,
    )
    if args.once:
        # task-11：--once 模式也顺手采一次资源（供 cron 观测/排障），失败不影响检查
        with contextlib.suppress(Exception):
            sample_resources_once()
        wd.check_once()
        return 0
    wd.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
