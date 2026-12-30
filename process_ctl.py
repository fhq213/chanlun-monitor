"""监控进程 / 看门狗进程的启动封装（P2-4 去重）。

原先这份逻辑在三个地方各写了一遍：
  - web.py:84            _launch_monitor_process()
  - proc_watchdog.py:204 restart_monitor()
  - launcher.py:98,114   run_here / run_new_window
三份实现在「日志文件路径、分离标志、工作目录」上已经开始漂移。统一收敛到这里。
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time

import config
from logger import get_logger

logger = get_logger("process_ctl")


def clear_screen() -> None:
    """清屏（跨平台）。

    L6（2026-09-10 Review）：原先 `os.system("cls" if os.name == "nt" else "clear")`
    这一行在 cli.py 与 launcher.py 各写了一遍，且 cli.py 还要在函数内临时
    `import os`。收敛到此处统一维护（参数为固定字面量，无注入面）。
    """
    os.system("cls" if os.name == "nt" else "clear")


def _detached_flags(console: bool = False) -> int:
    if os.name == "nt":
        if console:
            return subprocess.CREATE_NEW_CONSOLE
        return subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return 0


def windowless_python(python: str | None = None) -> str:
    """把解释器换成**同目录的 `pythonw.exe`**（GUI 子系统，永不分配控制台）。

    🔴 为什么必须换（2026-10-04 用户报障「窗口更多了」的根因，受控实验实测）：
    项目 venv 是 **uv 建的**，`.venv\\Scripts\\python.exe` 是**跳板**：它自己无控制台，
    但会**再派生一个真实解释器子进程**，而这一步**丢掉了 `DETACHED_PROCESS`**
    ⇒ 真正干活的进程**拿到控制台**。实测三种派生方式的 conhost 计数：

    | 派生方式（均带 DETACHED_PROCESS） | 进程树 | conhost |
    |---|---|---|
    | `.venv\\Scripts\\python.exe`（跳板） | python → python | **1** ❌ |
    | `.venv\\Scripts\\pythonw.exe`      | pythonw → pythonw | **0** ✅ |
    | uv 真实解释器（直连）               | python | 0 ✅ |

    所以"静默启动"的每个进程其实各开一个窗口（监控+图表+面板+看门狗+托盘＝5 个），
    且它们附着在长驻服务上、**永不自动关闭**。

    `pythonw.exe` 是 GUI 子系统 ⇒ 无论跳板怎么再派生都不会有控制台；
    且 uv 的跳板是**按名映射**的（pythonw 跳板 → 真实 pythonw），故同样可用。
    ⚠️ 必须**保持 stdout/stderr 重定向到日志文件** —— pythonw 无控制台，
      不重定向就彻底看不到崩溃信息。
    """
    if os.name != "nt":
        return python or _preferred_python()
    base = python or _preferred_python()
    d, name = os.path.split(base)
    if name.lower() != "python.exe":
        return base                      # 已是 pythonw / 自定义解释器，原样返回
    cand = os.path.join(d, "pythonw.exe")
    return cand if os.path.exists(cand) else base


def _venv_roots(base_dir: str | None = None) -> list[str]:
    """venv 候选目录，**唯一**一份顺序定义（审计 S3-3，2026-09-16）。

    此前三个入口各写一套：`行情检测.bat`（项目 .venv → 上级 .venv）、
    `launcher.find_venv()`（同前两者）、`_preferred_python()`（项目 .venv →
    上级 .venv → 受管）。顺序大体一致但漏项不同，同一台机器从不同入口可能
    拉到**不同解释器**，表现为「菜单里能跑、面板里 ImportError」。
    现统一到此处，launcher 直接调用。
    """
    base = base_dir or getattr(config, "BASE_DIR", None) or os.path.dirname(
        os.path.abspath(__file__)
    )
    return [
        os.path.join(base, ".venv"),                      # 1. 项目内（规范环境）
        os.path.join(os.path.dirname(base), ".venv"),     # 2. 上级（历史遗留兜底）
    ]


def _managed_python_candidates() -> list[str]:
    """受管运行时的 Python 路径（最后兜底）。"""
    home = os.path.expanduser("~")
    managed = os.path.join(home, ".workbuddy", "binaries", "python", "envs", "default")
    return [
        os.path.join(managed, "Scripts", "python.exe"),   # Windows
        os.path.join(managed, "bin", "python"),           # POSIX
    ]


def resolve_venv_dir(base_dir: str | None = None) -> str | None:
    """解析该用哪个 venv **目录**；找不到返回 None（调用方退回 sys.executable）。

    这是全项目唯一的 venv 解析入口，launcher / bat / 面板按钮都以它为准。
    """
    for root in _venv_roots(base_dir):
        if os.path.exists(os.path.join(root, "Scripts", "python.exe")) \
                or os.path.exists(os.path.join(root, "bin", "python")):
            return root
    return None


def _preferred_python() -> str:
    """返回用于拉起子进程的 Python 解释器路径。

    优先级：`CHANLUN_PYTHON` 环境变量 > 项目 .venv > 上级 .venv >
    受管 venv > 当前解释器（候选顺序统一见 `_venv_roots`）。
    背景（2026-09-09 排查）：面板/看门狗可能由旧 `.venv` 启动，若直接沿用
    `sys.executable` 会把监控进程也拉进旧环境，导致依赖版本不一致、排查困难。

    可移植性（2026-09-15）：**禁止把 `~/.workbuddy` 受管运行时排在项目 .venv
    之前** —— 换机后若目标机恰好装了同款受管运行时会被优先选中，而它并没有
    本项目依赖，于是面板能起、监控子进程直接 ImportError。
    """
    env = os.environ.get("CHANLUN_PYTHON", "").strip()
    if env and os.path.exists(env):
        return env

    venv = resolve_venv_dir()
    if venv:
        for rel in (("Scripts", "python.exe"), ("bin", "python")):
            cand = os.path.join(venv, *rel)
            if os.path.exists(cand):
                return cand

    for cand in _managed_python_candidates():
        if os.path.exists(cand):
            return cand
    return sys.executable


# 审计 S2-4（2026-09-16）：子进程 stdout 的重定向用的是**裸追加** `open(log, "ab")`，
# 绕过了 logger 的 RotatingFileHandler（5MB×3）→ monitor_stdout.log / watchdog.log
# 长期运行会无限增长，是纯粹的磁盘慢性病。
# 这里做「开前轮转」：文件超限就先滚动（path → path.1 → path.2，覆盖最旧），
# 子进程随后写到新文件。与 logger 的轮转互不干扰（不改 logger 的 handler 配置）。
_STDOUT_MAX_BYTES = 5 * 1024 * 1024
_STDOUT_BACKUPS = 2


def _rotate_if_needed(path: str, max_bytes: int = _STDOUT_MAX_BYTES,
                      backups: int = _STDOUT_BACKUPS) -> None:
    """打开前检查体积，超限则滚动备份。轮转失败只告警，绝不阻断启动。"""
    try:
        if not os.path.exists(path) or os.path.getsize(path) < max_bytes:
            return
        for i in range(backups, 0, -1):
            src = path if i == 1 else f"{path}.{i - 1}"
            dst = f"{path}.{i}"
            if os.path.exists(src):
                os.replace(src, dst)   # Windows 上被占用会抛 OSError → 下面吞掉
        logger.info("日志已轮转：%s（超过 %.1f MB）", os.path.basename(path),
                    max_bytes / 1048576)
    except OSError as exc:
        logger.warning("日志轮转失败（继续追加，不影响启动）: %s", exc)


# ============================================================================
# 运行态 pid 文件（2026-10-04 托盘化）
# ----------------------------------------------------------------------------
# 为什么需要：一键启动后控制器窗口自动关闭，托盘改由**独立进程**常驻。独立进程
# 拿不到启动时的 `Popen` 句柄，只能**从磁盘自证**——各 launch 成功后在
# `runtime/<name>.pid` 落盘，托盘读回 + `psutil` 校验命令行，判断谁还活着。
#
# 为什么不直接按进程名找：机器上可能有别的 python.exe（IDE / 其它脚本），
# 按名字匹配会误判。pid + 命令行标记（工作目录或脚本名）才是唯一可靠的指纹
# ——与 `panel_window._proc_alive` 同一口径。
#
# ⚠️ `runtime/panel_window.pid` 由 `panel_window.py` 自己维护（窗口进程），
#    与这里的 `<name>.pid`（服务进程）是两回事，别混用。
# ============================================================================
RUNTIME_DIRNAME = "runtime"


def runtime_dir(base_dir: str | None = None) -> str:
    """运行态文件目录（pid 文件；与 panel_window 共用同一个 runtime/）。"""
    return os.path.join(base_dir or config.BASE_DIR, RUNTIME_DIRNAME)


def pid_path(name: str, base_dir: str | None = None) -> str:
    return os.path.join(runtime_dir(base_dir), f"{name}.pid")


def write_pid(name: str, pid: int, base_dir: str | None = None) -> None:
    """记录进程 pid。写失败只告警——绝不影响进程本身已成功启动的事实。"""
    try:
        os.makedirs(runtime_dir(base_dir), exist_ok=True)
        with open(pid_path(name, base_dir), "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except OSError as exc:
        logger.warning("写入 pid 文件失败（%s，仅影响托盘状态显示）: %s", name, exc)


def read_pid(name: str, base_dir: str | None = None) -> int:
    """读回 pid；缺失/损坏一律返回 0（调用方按「未知/不活」处理）。"""
    try:
        with open(pid_path(name, base_dir), encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def clear_pid(name: str, base_dir: str | None = None) -> None:
    """删除 pid 文件（停止进程后调用，避免留下指向已死 pid 的陈旧记录）。"""
    with contextlib.suppress(OSError):
        os.remove(pid_path(name, base_dir))


def pid_alive(pid: int, marker: str | None = None) -> bool:
    """pid 是否存活；给了 marker 还要求命令行含该标记（防 pid 复用误判）。

    与 `panel_window._proc_alive` 同一口径（该处是既有私有实现，此处为公共版，
    供托盘等新代码复用，**不改动 panel_window 以免碰其既有测试**）。
    """
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:
        psutil = None  # type: ignore[assignment]
    if psutil is not None:
        try:
            p = psutil.Process(pid)
            if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                return False
            if not marker:
                return True
            low = marker.lower()
            return any(low in (a or "").lower() for a in p.cmdline())
        except Exception:  # noqa: BLE001  # NoSuchProcess / AccessDenied 都算不活
            return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = wintypes.DWORD()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def find_pids_by_marker(marker: str, base_dir: str | None = None) -> list[int]:
    """按命令行标记找出**本项目**的同类进程（pid 文件不可信时的兜底）。

    🔴 为什么必须有（2026-10-05 实测踩坑）：`launch_*` 在 `Popen` 之后**立刻**
    落 pid（`_record_pid`），而子进程可能因**单实例锁被占**而马上 `sys.exit(1)`
    ⇒ pid 文件指向一个**已死 pid** ⇒ `stop_pid` 判「不活」直接返回 False
    ⇒ 托盘「停止全部进程」**停不掉真实进程**（实测 `runtime/monitor.pid` 指向死 pid
    968/5848，真监控 5316 仍在跑，用户反复"重启"却一直是旧代码）。

    匹配口径（三重收窄，防误杀）：
      · 进程名以 `python` 开头；
      · 命令行里**某个参数的 basename**（去 `.py`）等于 marker —— **不用子串匹配**，
        否则会把"把 `main.py` 写进 `-c` 脚本正文"的诊断进程一起杀掉；
      · **归属本项目**：工作目录 == `base_dir`，或可执行文件位于 `base_dir` /
        项目 venv 目录之下。

    ⚠️ 后一条为什么要「或」：本项目用 `pythonw.exe` 起服务，而**跳板的工作目录是
    `%TEMP%`**（实测跳板 cwd=`C:\\Users\\...\\AppData\\Local\\Temp`、真实解释器 cwd=项目根），
    且跳板的 exe 在**项目 venv**（本机是 junction 到 `G:\\Mig\\venvs\\...`）里、不在
    `base_dir` 之下 ⇒ 只按「cwd==base」过滤会把**跳板漏掉**，留下半个进程。
    故并入「exe 落在 base 或项目 venv 之下」这一支。

    ⚠️ 返回**全部**匹配项：跳板 + 真实解释器命令行相同、成对存在 ⇒ 必须一起停。
    """
    if not marker:
        return []
    m = marker.strip().lower()
    if m.endswith(".py"):
        m = m[:-3]
    base = os.path.realpath(base_dir or config.BASE_DIR)
    sep = os.sep
    me = os.getpid()
    _roots = [os.path.realpath(r) for r in _venv_roots(base_dir)]
    out: list[int] = []
    try:
        import psutil
    except ImportError:      # 无 psutil 时降级为"没有兜底"（旧行为）
        return out
    for p in psutil.process_iter(["pid", "name", "cmdline", "cwd", "exe"]):
        try:
            if p.info["pid"] == me:
                continue
            if not (p.info["name"] or "").lower().startswith("python"):
                continue
            cwd = p.info.get("cwd")
            exe = p.info.get("exe") or ""
            _exe_rp = os.path.realpath(exe) if exe else ""
            owned = bool(cwd) and os.path.realpath(cwd) == base
            if not owned and _exe_rp:
                owned = (_exe_rp.startswith(base + sep)
                         or any(_exe_rp.startswith(r + sep) for r in _roots if r))
            if not owned:
                continue
            for a in (p.info["cmdline"] or []):
                b = os.path.basename(str(a).rstrip("/\\")).lower()
                if not b or b.startswith("-"):
                    continue
                stem = b[:-3] if b.endswith(".py") else b
                if stem == m or stem.endswith("_" + m):
                    out.append(int(p.info["pid"]))
                    break
        except Exception:    # noqa: BLE001  AccessDenied / 进程已退出
            continue
    return sorted(out)


def _terminate(pid: int, timeout: float = 5.0) -> bool:
    """终止单个 pid：先 terminate，超时再 kill。成功返回 True（失败只告警）。"""
    try:
        import psutil

        p = psutil.Process(pid)
        p.terminate()
        try:
            p.wait(timeout=timeout)
        except Exception:    # noqa: BLE001 - psutil.TimeoutExpired / 权限
            p.kill()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("终止 pid=%s 失败: %s", pid, exc)
        return False


def stop_pid(name: str, base_dir: str | None = None,
             timeout: float = 5.0, marker: str | None = None) -> bool:
    """按 pid 文件终止进程：先 terminate，超时再 kill，最后清 pid 文件。

    ⚠️ 调用顺序由调用方保证：必须先停**看门狗**，否则它会在我们停监控时
    把监控重新拉起（托盘 `_stop_all` 用的就是这个顺序）。

    🔴 2026-10-05 加固：pid 文件**可能指向已死 pid**（启动失败但已落 pid，见
    `find_pids_by_marker` 的说明）。故目标 = `pid 文件所指（若活）` **∪**
    `按 marker 兜底扫出的全部同名进程` —— 任一来源失效都不会漏杀。
    """
    targets: list[int] = []
    pid = read_pid(name, base_dir)
    if pid_alive(pid, marker):
        targets.append(pid)
    for p in find_pids_by_marker(marker or "", base_dir):
        if p not in targets:
            targets.append(p)
    if not targets:
        clear_pid(name, base_dir)
        return False
    ok = False
    for p in targets:
        ok = _terminate(p, timeout) or ok
    clear_pid(name, base_dir)
    return ok


# ---------------------------------------------------------------------------
# P0-1（2026-11-12 验收修复）：`Popen` 之后**立刻**落 pid 是错的。
# 子进程可能因单实例锁被占而马上 `sys.exit(1)`（main.py:874），而 supervisor
# 的 `pid_of()` 只信 pid 文件 ⇒ 看到死 pid 就判"监控不在了" ⇒ 重复拉起。
# 2026-11-12 18:08–18:18 实测：1 次真实终止被放大成 3 次拉起 + 2 次锁冲突，
# 其中 1 次是假死判。
#
# 现在 `launch_monitor` 落盘前先观察 `MONITOR_PID_VERIFY_SECONDS` 秒：
#   · 已退出 → **不写** pid（并只在 pid 文件确实指向这个死 pid 时清掉）；
#   · 仍存活 → 再用 psutil 校验 cmdline（marker）后落盘。
# 其余 `launch_*` 保持原行为（不额外拖慢一键启动的串行启动时间）。
# ---------------------------------------------------------------------------
MONITOR_PID_VERIFY_SECONDS = 2.0


def _child_alive_after(proc, seconds: float) -> bool | None:
    """观察子进程 `seconds` 秒：True=仍存活；False=已退出；None=无法判断（替身对象）。

    项目大量用**假对象**驱动真实逻辑，它们不一定有 `.poll()`；对这些替身退回
    旧行为（由 `_record_pid` 直接落盘），绝不因为"没法校验"而阻断启动流程。
    """
    poll = getattr(proc, "poll", None)
    if not callable(poll):
        return None
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        try:
            rc = poll()
        except Exception:  # noqa: BLE001
            return None
        if rc is not None:
            logger.warning("子进程 pid=%s 在观察期内已退出（退出码=%s）",
                           getattr(proc, "pid", "?"), rc)
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.1)


def _record_pid(name: str, proc, base: str, *,
                verify_seconds: float = 0.0,
                marker: str | None = None) -> bool:
    """记录子进程 pid（**容错**写入 + 可选存活校验）。

    项目大量用**假对象**驱动真实逻辑（见 `tests/test_process_ctl.py` 的
    `FakePopen`、各处 monkeypatch 替身），它们不一定有 `.pid`。直接写
    `proc.pid` 会把这些替身打爆 —— 2026-10-04 实测一次性打挂 6 个用例。
    故一律 `getattr` 兜底：拿不到 pid 就**静默跳过**落盘（托盘会退化为
    "该进程状态未知"，但启动流程本身绝不受影响）。

    2026-11-12（P0-1）：新增 `verify_seconds` / `marker`。给了 `verify_seconds`
    时先观察子进程是否仍存活，已退出就放弃落盘；存活但 `marker` 不匹配
    （psutil 可用时）也放弃。返回 True = pid 已落盘或无需落盘；False = 子进程
    启动后立即退出（调用方应视为**启动失败**，而不是"已发起"）。
    """
    pid = getattr(proc, "pid", 0)
    if not pid:
        return True
    verdict = (_child_alive_after(proc, verify_seconds)
               if verify_seconds > 0 else None)
    if verdict is False:
        # ⚠️ 只在 pid 文件确实是**这个死 pid** 时才删：若文件里是另一个存活监控
        # 的 pid（重复启动时新子进程因锁冲突退出），删掉会把活进程变成"黑户"，
        # supervisor 反而会再拉一份 —— 这正是 P0-1 的放大器。
        try:
            if read_pid(name, base) == int(pid):
                clear_pid(name, base)
        except (TypeError, ValueError):
            clear_pid(name, base)
        logger.warning("%s 子进程 pid=%s 启动后立即退出，已放弃写 pid 文件",
                       name, pid)
        return False
    if verdict is True and marker and not pid_alive(int(pid), marker):
        logger.warning("%s 子进程 pid=%s 存活但 cmdline 不含 %r，放弃写 pid 文件",
                       name, pid, marker)
        return False
    write_pid(name, pid, base)
    return True


# ============================================================================
# 第三控制面收口（task-11，2026-11-13）
# ----------------------------------------------------------------------------
# 面板「启动/重启监控」、`bgctl start`、`start_all` 等都经过本模块的
# `launch_monitor()`。手机/服务化环境已由 inner_ctl supervisor 统一托管；这些入口
# 再直接 Popen 一份 monitor，就是验收报告里的"第三控制面"：抢锁失败、覆盖 pid
# 文件、与 supervisor 互相拉起（2026-11-12 的 18:08 抖动链条）。
#
# 现在 `launch_monitor()` 的**分离启动分支**优先走"写 runtime/restart.request
# 由 supervisor 执行"（与 proc_watchdog 用同一条通道）。只有确认**没有** supervisor
# （Windows / cron / 手工 nohup / supervisor 已死）才退回直接 spawn（旧行为，兼容）。
# `CHANLUN_CTL_DIRECT=1` 可强制旧行为（排障 / 对照实验用）。
# ============================================================================
RESTART_REQUEST_NAME = "restart.request"
SUPERVISOR_PID_NAME = "supervisor.pid"
# request_monitor_via_supervisor() 的返回状态
CTL_NO_SUPERVISOR = "no-supervisor"
CTL_REQUESTED = "requested"
CTL_FAILED = "failed"


def _read_pid_file(path: str) -> int:
    """读任意 pid 文件；缺失/损坏返回 0。"""
    try:
        with open(path, encoding="utf-8") as f:
            return int((f.read() or "").strip())
    except (OSError, ValueError):
        return 0


def _pid_cmdline(pid: int) -> str:
    """读取进程命令行（psutil 优先，Linux /proc 兜底）；失败返回空串。"""
    try:
        import psutil
        return " ".join(psutil.Process(int(pid)).cmdline())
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


def find_supervisor_pid(base_dir: str | None = None) -> int:
    """找 inner_ctl supervisor 的 pid；找不到返回 0（task-11 第三控制面收口）。

    判据 = pid 存活且命令行含 `inner_ctl.sh`。先信 `runtime/supervisor.pid`
    （校验后），再用 Linux `/proc` 扫描兜底（应用 `SIGKILL`/手删文件时留陈旧值）。
    """
    base = base_dir or config.BASE_DIR
    runtime = runtime_dir(base)
    pid = _read_pid_file(os.path.join(runtime, SUPERVISOR_PID_NAME))
    if pid and pid_alive(pid) and "inner_ctl.sh" in _pid_cmdline(pid):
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
            candidate = int(entry)
            if candidate == me:
                continue
            cmd = _pid_cmdline(candidate)
            if (cmd and "inner_ctl.sh" in cmd and " start" in cmd
                    and pid_alive(candidate)):
                return candidate
    return 0


def _ctl_direct_enabled() -> bool:
    """CHANLUN_CTL_DIRECT=1 → 强制旧的"直接 spawn"行为（排障/对照用）。"""
    return os.environ.get("CHANLUN_CTL_DIRECT", "").strip().lower() in (
        "1", "true", "yes", "on")


def request_monitor_via_supervisor(reason: str = "",
                                   base_dir: str | None = None) -> tuple[str, str]:
    """请求 inner_ctl supervisor 启动/重启监控（第三控制面收口的唯一通道）。

    返回 `(status, detail)`：
      · `"requested"`   — 已写 `runtime/restart.request`（原子替换），supervisor
                          会在 ≤5s 的一次巡检里只补缺失进程（幂等、可合并）；
      · `"no-supervisor"` — 没找到 supervisor（或 CHANLUN_CTL_DIRECT=1），调用方
                          应退回旧的直接 spawn；
      · `"failed"`      — 找到了 supervisor 但写请求失败 → **不要**回退直接 spawn
                          （否则又变双控制面），应报错让人工处理。
    """
    if _ctl_direct_enabled():
        return CTL_NO_SUPERVISOR, "CHANLUN_CTL_DIRECT=1 强制直连"
    base = base_dir or config.BASE_DIR
    supervisor_pid = find_supervisor_pid(base)
    if not supervisor_pid:
        return CTL_NO_SUPERVISOR, "未发现 inner_ctl supervisor"
    payload = {
        "time_utc": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        "requested_by": "process_ctl",
        "pid": os.getpid(),
        "supervisor_pid": int(supervisor_pid),
        "reason": str(reason or "process_ctl 请求启动/重启监控"),
    }
    path = os.path.join(runtime_dir(base), RESTART_REQUEST_NAME)
    tmp = f"{path}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        logger.error("写重启请求失败（%s）: %s", path, exc)
        return CTL_FAILED, f"写 {path} 失败: {exc}"
    logger.info("已请求 inner_ctl supervisor(pid=%s) 启动/重启监控：%s",
                supervisor_pid, reason)
    return CTL_REQUESTED, f"已请求 inner_ctl supervisor(pid={supervisor_pid}) 启动/重启监控"


def start_monitor_via_supervisor(reason: str = "",
                                 base_dir: str | None = None) -> tuple[bool, str]:
    """便捷封装：True=已交 supervisor；False=无 supervisor/失败（detail 说明）。

    供 `bgctl start` / `start_all` 这类需要给用户一句明确提示的入口使用。
    `launch_monitor()` 内部也会走同一条通道（覆盖面板按钮等旧调用方）。
    """
    status, detail = request_monitor_via_supervisor(reason, base_dir)
    return status == CTL_REQUESTED, detail


def launch_monitor(
    base_dir: str | None = None,
    log_path: str | None = None,
    wait: bool = False,
    python: str | None = None,
    console: bool = False,
    return_proc: bool = False,
) -> bool | subprocess.Popen:
    """以分离进程启动监控（main.py）。返回是否成功发起。

    wait=True 时改为前台阻塞执行（启动器菜单用）；
    console=True 时新开一个控制台窗口（Windows）。

    return_proc=True（2026-10-04 一键启动）时返回 `Popen` 对象，供 `start_all.py`
    / `tray.py` 后续停止该进程；默认 False 仍返回 bool，**旧调用方行为完全不变**。

    ⚠️ 2026-11-12（P0-1）：分离启动分支现在会先观察 `MONITOR_PID_VERIFY_SECONDS`
    秒并校验 cmdline，**确认子进程活着才落 pid 文件**；若子进程因单实例锁被占等
    原因秒退，返回 False（旧实现返回 True + 写了一个死 pid，是重启抖动的放大器）。

    ⚠️ 2026-11-13（task-11 第三控制面收口）：**分离启动分支**先尝试把请求交给
    inner_ctl supervisor（写 runtime/restart.request，单一控制面）：
      · 找到 supervisor → 返回 True（不再 Popen 一份 monitor；`return_proc=True`
        的调用方只会拿到 True 而非 Popen，需按"已交付 supervisor"处理）；
      · 找到但写请求失败 → 返回 False（**不会**回退直连，避免双控制面）；
      · 没有 supervisor（Windows / cron / 手工 nohup / supervisor 已死）→ 退回
        旧的直接 spawn 行为（**完全兼容**）。
    `wait=True`（启动器前台上跑）与 `CHANLUN_CTL_DIRECT=1` 不走收口。
    """
    base = base_dir or config.BASE_DIR
    log = log_path or os.path.join(base, "logs", "monitor_stdout.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    argv = [python or _preferred_python(), "main.py"]
    try:
        if wait:
            subprocess.run(argv, cwd=base, check=False,
                           encoding="utf-8", errors="replace")
            return True
        # task-11：第三控制面收口 —— 有 supervisor 就只写请求，不再自己 spawn
        ctl_status, ctl_detail = request_monitor_via_supervisor(
            reason="process_ctl.launch_monitor", base_dir=base)
        if ctl_status == CTL_REQUESTED:
            logger.info("launch_monitor 已交付 inner_ctl supervisor（%s），不再直接 spawn",
                        ctl_detail)
            return True
        if ctl_status == CTL_FAILED:
            logger.error("launch_monitor 请求 supervisor 失败（%s）→ 放弃本次启动"
                         "（不回退直连，避免双控制面）", ctl_detail)
            return False
        logger.info("未发现 inner_ctl supervisor（%s），退回直接拉起监控（兼容路径）",
                    ctl_detail)
        if not console:
            # 无窗口分支必须换成 pythonw：否则 uv 跳板派生的真实解释器会拿到控制台
            argv[0] = windowless_python(argv[0])
        _rotate_if_needed(log)          # 审计 S2-4：裸追加前先轮转，防无限增长
        with open(log, "ab") as logf:
            proc = subprocess.Popen(
                argv, cwd=base, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=_detached_flags(console),
            )
        # P0-1：先观察 2s + cmdline 校验，确认子进程真的活着才落 pid。
        # 子进程因单实例锁被占/配置错误秒退时，本函数返回 False（不再谎报成功）。
        if not _record_pid("monitor", proc, base,
                           verify_seconds=MONITOR_PID_VERIFY_SECONDS,
                           marker="main.py"):
            logger.error(
                "监控进程 pid=%s 启动后立即退出（多为单实例锁被占用或启动即崩），"
                "本次不落 pid、不视为启动成功", getattr(proc, "pid", "?"))
            return False
        logger.info("已发起监控进程启动：%s", argv)
        return proc if return_proc else True
    except Exception as exc:  # noqa: BLE001
        logger.error("启动监控进程失败: %s", exc)
        return False


def launch_watchdog(
    base_dir: str | None = None,
    log_path: str | None = None,
    python: str | None = None,
    console: bool = False,
    return_proc: bool = False,
) -> bool | subprocess.Popen:
    """以分离进程启动看门狗（proc_watchdog.py）。

    console / return_proc 语义同 `launch_monitor`（2026-10-04 一键启动新增，
    默认值保持原行为：DETACHED 无窗口 + 返回 bool）。

    P1-10（2026-11-12 验收）：stdout 默认落 `logs/watchdog_stdout.log`，
    **不再**写 `logs/watchdog.log` —— 后者是 logger 的 RotatingFileHandler
    目标，两处写同一文件导致同一行日志出现两遍（实测 42% 重复），
    且 `_rotate_if_needed` 与 RotatingFileHandler 会争抢改名同一文件。
    """
    base = base_dir or config.BASE_DIR
    log = log_path or os.path.join(base, "logs", "watchdog_stdout.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    argv = [python or _preferred_python(), "proc_watchdog.py"]
    try:
        if not console:
            argv[0] = windowless_python(argv[0])   # 无窗口分支须用 pythonw
        _rotate_if_needed(log)          # 审计 S2-4：同上
        with open(log, "ab") as logf:
            proc = subprocess.Popen(
                argv, cwd=base, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=_detached_flags(console),
            )
        _record_pid("watchdog", proc, base)   # 供托盘独立自证（2026-10-04）
        logger.info("已发起看门狗启动：%s", argv)
        return proc if return_proc else True
    except Exception as exc:  # noqa: BLE001
        logger.error("启动看门狗失败: %s", exc)
        return False


def port_responding(addr: str, port: int, timeout: float = 1.0) -> bool:
    """探测 addr:port 是否已有服务在监听（TCP 可连通即视为在用）。

    供面板启动前的端口预检与启动后的结果确认共用。
    """
    import socket

    try:
        with socket.create_connection((addr, port), timeout=timeout):
            return True
    except OSError:
        return False


def launch_panel(port: int = 8512, base_dir: str | None = None,
                 python: str | None = None,
                 host: str | None = None,
                 console: bool = True,
                 return_proc: bool = False) -> bool | subprocess.Popen:
    """以分离进程启动 Streamlit 面板。

    ⚠️ 安全（2026-09-10 Review S1）：监听地址**默认只绑定 127.0.0.1**。
    原实现硬编码 `--server.address 0.0.0.0`，而 Streamlit 自身**不带任何鉴权**，
    面板内又可修改 Telegram Bot Token / Chat ID、启停监控进程 —— 绑 0.0.0.0 等于
    把「推送凭证 + 进程控制」暴露给同网段（甚至端口映射后的公网）任何人。

    确需局域网/远程访问时，显式传 `host="0.0.0.0"`，并**同时**做好下面任一层防护：
      ① 前置反向代理 + Basic Auth；② SSH 隧道；③ 防火墙仅放行可信 IP。
    可用环境变量 `CHANLUN_PANEL_HOST` 覆盖默认值（便于容器部署）。

    启动可靠性（2026-09-16「面板无法启动」排查后加固，两点）：
      ① **端口预检**：旧面板实例未被察觉地占着端口时，再次启动会出现
         「控制台闪退 / 浏览器连到旧死会话」的"无法启动"观感。现在先探测
         addr:port，已有服务在监听就**跳过重复启动**并提示（返回 False）。
      ② **失败可见**：streamlit 启动即崩时，新控制台窗口会一闪而过、报错
         根本看不到。改为经 `cmd /c … & pause` 包装——异常退出后窗口保留，
         报错留在屏幕上可读。

    console / return_proc（2026-10-04 一键启动新增，**默认值 = 原行为**）：
      - `console=True`（默认）→ 维持 `cmd /k` 新控制台，崩溃报错留在屏幕上。
        启动器菜单 `[2]/[3]` 走的就是这条路径，**行为逐字不变**。
      - `console=False` → 改走 DETACHED 无窗口模式，stdout/stderr 落
        `logs/panel_stdout.log`（先轮转），崩溃可见性由 `tray.py` 的
        托盘变色 + 气泡告警接管。
      - `return_proc=True` → 返回 `Popen` 供 start_all/tray 停止该进程。
    """
    base = base_dir or config.BASE_DIR
    # 默认回环；显式入参 > 环境变量 > 127.0.0.1
    addr = (host or os.environ.get("CHANLUN_PANEL_HOST", "").strip()
            or "127.0.0.1")
    if addr not in ("127.0.0.1", "localhost", "::1"):
        logger.warning(
            "★ 面板将监听 %s（非回环地址）。Streamlit 无内置鉴权，"
            "请确保已配置反向代理认证 / SSH 隧道 / 防火墙白名单，"
            "否则 Telegram Token 与进程控制接口将对网络内所有人开放。", addr,
        )
    if port_responding(addr, port):
        print(f"[提示] {addr}:{port} 已有面板在监听（旧实例可能仍在运行），"
              "本次跳过重复启动。若页面异常，请先关闭旧的面板控制台窗口"
              "（或在任务管理器结束对应 python.exe）后重试。")
        logger.info("面板端口 %s:%s 已被占用，跳过重复启动", addr, port)
        return False
    argv = [
        python or _preferred_python(), "-m", "streamlit", "run", "web.py",
        "--server.port", str(port),
        "--server.address", addr,
    ]
    try:
        # ⚠️ 引号只能加**一次**，而且必须让 cmd 看到普通引号而不是 \" 。
        # 之前的写法是「手工给解释器路径套引号」+「交给 Popen 的列表参数」，
        # list2cmdline 会把内层引号再转义一次，实际进 CreateProcess 的命令行变成：
        #     cmd /k chcp 65001 1>nul && \"C:\...\python.exe\" -m streamlit ...
        # cmd **不认** \" 这种转义，于是把 \"C:\...\python.exe\" 整体当成程序名去找，
        # 报「'\"C:\Users\...\python量化\...\.venv\Scripts\python.exe\"' 不是内部或外部
        # 命令」——这就是 2026-09-17「面板无法启动」的直接原因（路径含中文/空格必现）。
        # 正确组合：① argv 里放原始路径；② 用 list2cmdline 生成一次且仅一次正确引号的
        # 内层命令；③ 整条命令行以**单个字符串**交给 Popen（字符串直接进 CreateProcess，
        # 不会被二次转义）。
        # 保留原有两个意图：`chcp 65001` 让中文报错在控制台可读；`cmd /k` 让"启动即崩"
        # 时窗口不闪退、错误留在屏幕上。上面的端口预检负责挡住重复启动。
        #
        # 2026-09-18（P2-26）：`cmd /k` 是 Windows 专属，POSIX 上把整串当程序名
        # → FileNotFoundError，容器/WSL 里面板按钮直接不可用。按平台分流。
        proc = None
        if os.name == "nt" and console:
            cmdline = f'cmd /k chcp 65001 1>nul && {subprocess.list2cmdline(argv)}'
            proc = subprocess.Popen(cmdline, cwd=base,
                                    creationflags=_detached_flags(console=True))
        elif os.name == "nt":
            # 2026-10-04：一键启动的无窗口分支，日志落盘（与监控同一套轮转）。
            argv[0] = windowless_python(argv[0])   # 必须 pythonw，防跳板开控制台
            log = os.path.join(base, "logs", "panel_stdout.log")
            os.makedirs(os.path.dirname(log), exist_ok=True)
            _rotate_if_needed(log)
            with open(log, "ab") as logf:
                proc = subprocess.Popen(
                    argv, cwd=base, stdout=logf, stderr=subprocess.STDOUT,
                    creationflags=_detached_flags(False),
                )
        else:
            # POSIX（Linux / Docker / 手机 proot Ubuntu，2026-11-07 手机迁移）：
            # 旧实现 stdout=DEVNULL —— 面板启动即崩时**一个字节都留不下**，
            # 只能在容器里 docker logs（最外层）猜。改为与 Windows 无窗口分支
            # 一致的落盘 + 轮转，手机上 `chanlun.sh logs panel` 直接能看。
            log = os.path.join(base, "logs", "panel_stdout.log")
            os.makedirs(os.path.dirname(log), exist_ok=True)
            _rotate_if_needed(log)
            with open(log, "ab") as logf:
                proc = subprocess.Popen(argv, cwd=base,
                                        stdout=logf,
                                        stderr=subprocess.STDOUT,
                                        start_new_session=True)
        logger.info("已发起面板启动：%s (console=%s)", argv, console)
        if proc is not None:
            _record_pid("panel_svc", proc, base)   # 供托盘独立自证（2026-10-04）
        return proc if return_proc else True
    except Exception as exc:  # noqa: BLE001
        logger.error("启动面板失败: %s", exc)
        print(f"[错误] 面板进程启动失败: {exc}")
        return False


def chartapi_addr() -> tuple[str, int]:
    """从 `config.CHARTAPI_URL` 解析出图表服务的 (host, port)。

    **端口只认这一个来源** —— 面板是按 `CHARTAPI_URL` 去找服务的，
    这里若另写一个常量，改了 `.env` 就会出现"起在 A 端口、面板找 B 端口"的错位。
    """
    from urllib.parse import urlparse

    u = urlparse(str(getattr(config, "CHARTAPI_URL", "http://127.0.0.1:8765")))
    return (u.hostname or "127.0.0.1", int(u.port or 8765))


def launch_chartapi(base_dir: str | None = None,
                    python: str | None = None,
                    port: int | None = None,
                    console: bool = True,
                    return_proc: bool = False) -> bool | subprocess.Popen:
    """以分离进程启动**图表服务** chartapi（档2 的 lightweight 图表后端）。

    为什么需要它（2026-09-26 用户反馈）：面板菜单里只有"监控/面板"，**没有图表服务**，
    于是 chartapi 只能手动开控制台跑 —— 忘了启动就一直静默降级成 Plotly 渲染
    （`panels/monitor.py` 只打一行小字提示，很容易忽略）。

    与 `launch_panel` 同款可靠性设计：
      ① **端口预检**：已有服务在监听就跳过重复启动并提示（避免多开抢端口）；
      ② **失败可见**：`cmd /k … ` 包装，启动即崩时窗口不闪退、报错留在屏幕上。
    ⚠️ 生命周期归**用户控制台**（不在这里做守护）：可见、可关、不会产生孤儿进程。

    console / return_proc（2026-10-04 一键启动新增，**默认值 = 原行为**）：
      语义与 `launch_panel` 完全一致；`console=False` 时落 `logs/chartapi_stdout.log`。
    """
    base = base_dir or config.BASE_DIR
    host, default_port = chartapi_addr()
    port = int(port or default_port)
    if port_responding(host, port):
        print(f"[提示] {host}:{port} 已有图表服务在监听，本次跳过重复启动。")
        logger.info("图表服务端口 %s:%s 已被占用，跳过重复启动", host, port)
        return False
    argv = [python or _preferred_python(), "-u",
            os.path.join("scripts", "run_chartapi.py")]
    env = {**os.environ, "CHARTAPI_HOST": host, "CHARTAPI_PORT": str(port)}
    try:
        # ⚠️ 与 `launch_panel` 同一套引号处理：argv 放原始路径 → list2cmdline 生成
        #    一次正确引号 → 整串交给 Popen（否则含中文/空格的路径会被 cmd 认成程序名）。
        proc = None
        if os.name == "nt" and console:
            cmdline = f'cmd /k chcp 65001 1>nul && {subprocess.list2cmdline(argv)}'
            proc = subprocess.Popen(cmdline, cwd=base, env=env,
                                    creationflags=_detached_flags(console=True))
        elif os.name == "nt":
            # 2026-10-04：一键启动的无窗口分支，日志落盘（与监控同一套轮转）。
            argv[0] = windowless_python(argv[0])   # 必须 pythonw，防跳板开控制台
            log = os.path.join(base, "logs", "chartapi_stdout.log")
            os.makedirs(os.path.dirname(log), exist_ok=True)
            _rotate_if_needed(log)
            with open(log, "ab") as logf:
                proc = subprocess.Popen(
                    argv, cwd=base, env=env, stdout=logf,
                    stderr=subprocess.STDOUT,
                    creationflags=_detached_flags(False),
                )
        else:
            proc = subprocess.Popen(argv, cwd=base, env=env,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.STDOUT,
                                    start_new_session=True)
        if proc is not None:
            _record_pid("chartapi", proc, base)   # 供托盘独立自证（2026-10-04）
        logger.info("已发起图表服务启动：%s (port=%s, console=%s)",
                    argv, port, console)
        print(f"[提示] 图表服务正在启动 → http://{host}:{port}/")
        return proc if return_proc else True
    except Exception as exc:  # noqa: BLE001
        logger.error("启动图表服务失败: %s", exc)
        print(f"[错误] 图表服务启动失败: {exc}")
        return False
