"""面板专用轻窗口 —— 取代「唤起系统默认浏览器」的启动方式。

背景（2026-09-26）
------------------
改造前：`.streamlit/config.toml` 里 `headless = false`，Streamlit 起来后会自己
调用**系统默认浏览器**打开面板。默认浏览器通常装了一堆扩展、开着同步、带历史
与后台联网，冷启动要好几秒、常驻几百 MB，而且每点一次「启动面板」就再多一个
标签页 —— 这就是"一启动就拖慢整体性能"的来源。

改造后：
  1. Streamlit 侧改为 `headless = true`（**彻底不碰浏览器**，谁来启动都一样）；
  2. 由本模块拉起**一个专用的应用模式窗口**：Chromium 内核的 `--app=<url>`
     模式，无标签栏 / 地址栏 / 书签栏，配合项目内**独立 profile**（不继承
     扩展、历史、登录态、同步）与一整套瘦身参数（关后台联网、组件更新、
     崩溃上报、扩展、翻译、媒体路由等）；
  3. **单实例复用**：窗口进程还活着就只把它提到前台，不再开第二个窗口；
  4. 拉不起来时**只打印地址**，绝不退回默认浏览器（用户明确要求）。

一句话：还是 Chromium 内核（机器本来就装了 Edge / Chrome，零新增依赖），
但砍掉了"完整浏览器"这层外壳与后台开销，冷启动与常驻占用都降一个量级。

载体选择：按「最轻、最快」优先探测 —— Windows 上 Edge 是系统预置且常带
Startup Boost 常驻进程，冷启动最快，故排第一；其次 Chrome；再其次 Brave /
Chromium / 环境变量指定。

可用环境变量覆盖：
  CHANLUN_PANEL_WINDOW_EXE    直接指定浏览器 exe（跳过探测）
  CHANLUN_PANEL_WINDOW_SIZE   "宽,高"，默认 1440,900
  CHANLUN_PANEL_WINDOW_GPU    0 = 加 --disable-gpu（更省电省内存，图表走软渲染）
"""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from urllib.parse import urlparse

from logger import get_logger

logger = get_logger("panel_window")

PROFILE_DIRNAME = os.path.join("runtime", "panel_window")
PID_FILENAME = "panel_window.pid"
DEFAULT_SIZE = (1440, 900)

# （显示名, 候选绝对路径）—— 按「最轻最快」排序，Edge 优先（系统预置 + 常驻加速）
_CANDIDATES: list[tuple[str, tuple[str, ...]]] = [
    ("Edge", (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    )),
    ("Chrome", (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    )),
    ("Brave", (
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
    )),
]

# PATH 兜底（Linux / 自定义安装位）
_WHICH_NAMES = ("msedge", "microsoft-edge", "chrome", "google-chrome",
                "chromium", "chromium-browser", "brave-browser")


def find_browser() -> tuple[str, str] | None:
    """探测可用的 Chromium 内核浏览器，返回 (显示名, exe 路径)；没有则 None。"""
    override = os.environ.get("CHANLUN_PANEL_WINDOW_EXE", "").strip().strip('"')
    if override and os.path.exists(override):
        return ("自定义", override)
    for name, paths in _CANDIDATES:
        for path in paths:
            if os.path.exists(path):
                return (name, path)
    for name in _WHICH_NAMES:
        found = shutil.which(name)
        if found:
            return (name, found)
    return None


def _size() -> tuple[int, int]:
    raw = os.environ.get("CHANLUN_PANEL_WINDOW_SIZE", "").strip()
    if raw:
        try:
            w, h = raw.replace("*", ",").replace("x", ",").split(",")[:2]
            return (int(w), int(h))
        except ValueError:
            logger.warning("CHANLUN_PANEL_WINDOW_SIZE 解析失败，回落默认: %s", raw)
    return DEFAULT_SIZE


def build_argv(exe: str, url: str, profile_dir: str,
               size: tuple[int, int] | None = None) -> list[str]:
    """拼出应用模式窗口的命令行（列表形式，不经 shell，中文/空格路径安全）。"""
    w, h = size or _size()
    argv = [
        exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={w},{h}",
        # —— 界面语种：Streamlit 的 index.html 是 lang="en"，不指定会弹「翻译此页?」条 ——
        "--lang=zh-CN",
        # —— 首次运行 / 默认浏览器相关：不抢默认浏览器、不弹欢迎页 ——
        "--no-first-run",
        "--no-default-browser-check",
        # —— 砍掉扩展与同步：这是默认浏览器"臃肿"的主要来源 ——
        "--disable-extensions",
        "--disable-plugins",
        "--disable-sync",
        "--disable-default-apps",
        # —— 砍掉后台网络与上报：组件更新、域名可靠性、指标、崩溃转储 ——
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-domain-reliability",
        "--disable-client-side-phishing-detection",
        "--disable-breakpad",
        "--no-pings",
        "--metrics-recording-only",
        "--safebrowsing-disable-auto-update",
        # —— 面板要持续刷新，禁止把页面/渲染进程降频到后台 ——
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        # —— 用不上的浏览器功能，直接不开 ——
        "--disable-features=Translate,OptimizationHints,MediaRouter,"
        "DialMediaRouteProvider,CalculateNativeWinOcclusion,"
        "AutofillServerCommunication,InterestFeedContentSuggestions,"
        "AcceptCHFrame,PrivacySandboxSettings4",
    ]
    if os.environ.get("CHANLUN_PANEL_WINDOW_GPU", "").strip() == "0":
        argv.append("--disable-gpu")
    return argv


# ------------------------------------------------------------------ 单实例复用
def runtime_dir(base_dir: str | None = None) -> str:
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "runtime")


def _pid_path(base_dir: str) -> str:
    return os.path.join(runtime_dir(base_dir), PID_FILENAME)


def _read_pid(base_dir: str) -> int:
    try:
        with open(_pid_path(base_dir), encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def _write_pid(base_dir: str, pid: int) -> None:
    try:
        with open(_pid_path(base_dir), "w", encoding="utf-8") as f:
            f.write(str(pid))
    except OSError as exc:
        logger.warning("写入窗口 pid 失败（不影响启动，仅失去单实例复用）: %s", exc)


def _proc_alive(pid: int, marker: str = "") -> bool:
    """进程是否存活；给了 marker 时还要求命令行含该标记（防 pid 复用误判）。"""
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
        return _win_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _win_alive(pid: int) -> bool:
    """无 psutil 时的 Windows 兜底：OpenProcess + GetExitCodeProcess。"""
    import ctypes
    from ctypes import wintypes

    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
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


# 同一 pid 下的"非主窗口"——按**窗口类名**排除，而不是靠标题长度猜。
# 🔴 2026-10-04 实测教训：Chromium 应用窗口的主类名是 `Chrome_WidgetWin_1`，
#    而 IME 辅助窗口的标题 `MSCTFIME UI` / `Default IME`（11 字符）**比面板标题
#    `行情检测面板`（7 字符）更长** ⇒ 「标题最长」的启发式会选中 IME 窗口，
#    导致 `SW_RESTORE` 打在辅助窗口上、**面板永远恢复不出来**（用户实测报障）。
_MAIN_WINDOW_CLASSES = ("Chrome_WidgetWin_1",)
_HELPER_WINDOW_CLASSES = frozenset({
    "IME", "MSCTFIME UI", "Default IME",
    "Chrome_WidgetWin_0", "Chrome_SystemMessageWindow",
    "Base_PowerMessageWindow", "Intermediate D3D Window",
    "SysShadow", "tooltips_class32", "Windows.UI.Core.CoreWindow",
})


def _pick_hwnd(cands: list[tuple[int, str, str]]) -> int:
    """从 `[(hwnd, class, title), ...]` 里挑出**主窗口**。纯函数，便于单测。

    优先级：① 主窗口类（`Chrome_WidgetWin_1`）→ ② 有标题的 → ③ 任意；
    同级内取标题最长者（同一 pid 可能有多个同主类窗口，如弹出窗）。
    """
    if not cands:
        return 0
    main = [c for c in cands if c[1] in _MAIN_WINDOW_CLASSES]
    titled = [c for c in cands if c[2].strip()]
    pool = main or titled or cands
    return max(pool, key=lambda c: len(c[2].strip()))[0]


def _find_hwnd(pid: int, visible_only: bool = True) -> int:
    """找该 pid 的**主窗口**句柄（Windows）。找不到返回 0。

    2026-10-04（托盘化）从 `_focus_window` 抽出**唯一一份**枚举实现：
      * `visible_only=False` 是隐藏窗口所必需 —— `SW_HIDE` 之后 `IsWindowVisible`
        为假，若仍按"可见"筛选就再也找不回窗口。
      * ⚠️ `EnumWindows` 本身会枚举**隐藏窗口**，"可见性"只是附加过滤。
      * 选窗判据见 `_pick_hwnd`（**按窗口类名**，不再按标题长度猜 —— 那个启发式
        会被 IME 辅助窗口骗到，是 2026-10-04 用户报障的直接原因）。
    """
    if os.name != "nt" or pid <= 0:
        return 0
    import ctypes
    from ctypes import wintypes

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND,
                                             wintypes.LPARAM)
        cands: list[tuple[int, str, str]] = []

        def _cb(hwnd, _lparam):
            pid_out = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_out))
            if pid_out.value != pid:
                return True
            if visible_only and not user32.IsWindowVisible(hwnd):
                return True
            buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buf, 256)
            cls = buf.value
            if cls in _HELPER_WINDOW_CLASSES:
                return True
            n = int(user32.GetWindowTextLengthW(hwnd))
            tb = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, tb, n + 1)
            cands.append((int(hwnd), cls, tb.value))
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
        return _pick_hwnd(cands)
    except Exception:  # noqa: BLE001
        return 0


def _show_window(hwnd: int, cmd: int) -> bool:
    """执行 ShowWindow（cmd 取 Win32 的 SW_* 常量）。"""
    if os.name != "nt" or not hwnd:
        return False
    import ctypes

    try:
        ctypes.WinDLL("user32", use_last_error=True).ShowWindow(int(hwnd), int(cmd))
        return True
    except Exception:  # noqa: BLE001
        return False


def _focus_window(pid: int) -> bool:
    """把该 pid 的**主窗口**提到前台；若被"最小化到托盘"隐藏过则先显示出来。

    用 `visible_only=False`：窗口可能已被 `SW_HIDE`，按"可见"筛选会找不到
    ⇒ 表现为「点了『打开面板』、提示成功、但什么都没出现」（2026-10-04 实测）。
    """
    hwnd = _find_hwnd(pid, visible_only=False)
    if not hwnd:
        return False
    import ctypes

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow(hwnd, 1)              # SW_SHOWNORMAL（隐藏/最小化均有效）
        if not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, 5)          # SW_SHOW 兜底
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------- 窗口可见性控制（2026-10-04 托盘）
def _window_hwnd(base_dir: str) -> tuple[int, int]:
    """返回 (pid, hwnd)；窗口不在时 hwnd=0。"""
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    pid = _read_pid(base)
    if not _proc_alive(pid, os.path.join(base, PROFILE_DIRNAME)):
        return (pid, 0)
    hwnd = _find_hwnd(pid, visible_only=True) or _find_hwnd(pid, visible_only=False)
    return (pid, hwnd)


def window_state(base_dir: str | None = None) -> str:
    """面板窗口当前状态：'none' | 'hidden' | 'minimized' | 'visible'。

    供托盘决定菜单文案（隐藏/显示）与轮询判定"是否被最小化"。
    """
    if os.name != "nt":
        return "none"
    pid, hwnd = _window_hwnd(base_dir or "")
    if not hwnd:
        # 进程在但找不到窗口 → 视为已隐藏（SW_HIDE 后若枚举也失败，不应误报"可见"）
        return "hidden" if _proc_alive(pid, "") and pid > 0 else "none"
    import ctypes

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if not user32.IsWindowVisible(hwnd):
            return "hidden"
        if user32.IsIconic(hwnd):
            return "minimized"
        return "visible"
    except Exception:  # noqa: BLE001
        return "none"


def hide_window(base_dir: str | None = None) -> tuple[bool, str]:
    """把面板窗口隐藏到托盘。**只动窗口，不动 Streamlit 服务。**"""
    if os.name != "nt":
        return False, "窗口隐藏仅支持 Windows"
    pid, hwnd = _window_hwnd(base_dir or "")
    if pid <= 0:
        return False, "面板窗口未在运行"
    if not hwnd:
        return False, "未找到面板窗口句柄（可能已被关闭）"
    if not _show_window(hwnd, 0):          # SW_HIDE
        return False, "隐藏面板窗口失败"
    logger.info("面板窗口已隐藏到托盘 (pid=%s)", pid)
    return True, "面板窗口已隐藏到托盘"


def _is_visible(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    import ctypes

    try:
        return bool(ctypes.WinDLL("user32", use_last_error=True)
                    .IsWindowVisible(int(hwnd)))
    except Exception:  # noqa: BLE001
        return False


def show_window(base_dir: str | None = None) -> tuple[bool, str]:
    """恢复面板窗口并前置（托盘左键/双击、菜单调用）。

    🔴 2026-10-04 实测：被 `SW_HIDE` 过的 Chromium 窗口往往**同时**满足
    `IsWindowVisible=0` 且 `IsIconic=1`，只用 `SW_RESTORE` 不保证显示出来。
    故这里走「`SW_SHOWNORMAL`（对隐藏与最小化都有效）→ 校验可见性 →
    `SW_SHOW` 兜底」，最后才 `SetForegroundWindow`。
    """
    if os.name != "nt":
        return False, "窗口恢复仅支持 Windows"
    pid, hwnd = _window_hwnd(base_dir or "")
    if pid <= 0:
        return False, "面板窗口未在运行"
    if not hwnd:
        return False, "未找到面板窗口句柄（可能已被关闭）"
    import ctypes

    _show_window(hwnd, 1)                      # SW_SHOWNORMAL
    if not _is_visible(hwnd):
        _show_window(hwnd, 5)                  # SW_SHOW 兜底
    if not _is_visible(hwnd):
        logger.warning("面板窗口恢复后仍不可见 (hwnd=%s)", hwnd)
        return False, "面板窗口未能显示（请重试或从日志检查）"
    with contextlib.suppress(Exception):  # 前置失败不算错（窗口已显示）
        ctypes.WinDLL("user32", use_last_error=True).SetForegroundWindow(hwnd)
    logger.info("面板窗口已恢复 (pid=%s, hwnd=%s)", pid, hwnd)
    return True, "面板窗口已恢复"


# ---------------------------------------------------------------------- 主入口
def open_panel(url: str, base_dir: str | None = None, timeout: float = 40.0,
               wait: bool = True) -> tuple[bool, str]:
    """用专用轻窗口打开面板。返回 (是否成功, 给用户的中文提示)。

    timeout：等待面板端口就绪的秒数；端口本来就在监听则不等待。
    """
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    os.makedirs(runtime_dir(base), exist_ok=True)
    profile_dir = os.path.join(base, PROFILE_DIRNAME)
    os.makedirs(profile_dir, exist_ok=True)

    pid = _read_pid(base)
    if _proc_alive(pid, profile_dir):
        _focus_window(pid)
        return True, "面板窗口已在运行，已切到前台（未重复开窗口）"

    found = find_browser()
    if found is None:
        return False, (
            f"未找到可用的轻窗口载体（Edge / Chrome / Brave / Chromium 都没装）。\n"
            f"  面板地址：{url}\n"
            f"  可自行用任意浏览器打开，或通过环境变量 "
            f"CHANLUN_PANEL_WINDOW_EXE 指定一个 exe 后重试。")

    if wait and not _wait_ready(url, timeout):
        return False, (
            f"面板端口 {_host_port(url)} 在 {timeout:g}s 内未就绪，未打开窗口。\n"
            f"  请查看面板控制台窗口的报错；就绪后可手动访问：{url}")

    name, exe = found
    argv = build_argv(exe, url, profile_dir)
    try:
        proc = subprocess.Popen(argv, cwd=base,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                close_fds=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("轻窗口拉起失败: %s", exc)
        return False, f"轻窗口拉起失败：{exc}\n  可手动访问：{url}"

    _write_pid(base, proc.pid)
    logger.info("已拉起面板轻窗口（%s, pid=%s）: %s", name, proc.pid, url)
    return True, f"已用专用轻窗口（{name}）打开面板：{url}"


def close_panel(base_dir: str | None = None) -> tuple[bool, str]:
    """关掉已拉起的轻窗口（面板进程本身不受影响）。"""
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    profile_dir = os.path.join(base, PROFILE_DIRNAME)
    pid = _read_pid(base)
    if not _proc_alive(pid, profile_dir):
        return False, "轻窗口未在运行（无需关闭）"
    try:
        import psutil
        psutil.Process(pid).terminate()
    except Exception as exc:  # noqa: BLE001  # 无 psutil 或无权终止
        return False, f"关闭轻窗口失败：{exc}（可手动关闭该窗口）"
    return True, f"已关闭面板轻窗口（pid={pid}）"


def _host_port(url: str) -> str:
    p = urlparse(url)
    return f"{p.hostname or '127.0.0.1'}:{p.port or 80}"


def _wait_ready(url: str, timeout: float) -> bool:
    """轮询面板端口直到可连通（复用 process_ctl 的探测实现，口径唯一）。"""
    import socket

    p = urlparse(url)
    host = p.hostname or "127.0.0.1"
    port = p.port or 80
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.5)
    return False
