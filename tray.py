"""系统托盘常驻 —— 一键启动的收尾组件（2026-10-04）。

职责
----
1. **状态灯**：绿=四进程全活 / 黄=部分停 / 红=有崩溃 / 灰=全停；
2. **崩溃告警**：进程异常退出 → 图标变色 + Windows 气泡。气泡按名去重，且
   一次只弹**一条**（4 个进程同时挂时不至于弹 4 个窗口）；
3. **窗口最小化到托盘**：把面板窗口 `SW_HIDE`（**只藏窗口，不动 Streamlit 服务**），
   并轮询拦截「点了最小化按钮」→ 自动转隐藏；
4. **恢复**：左键/双击图标 → 恢复面板窗口并前置（右键菜单里也有显式项）。

为什么必须是**独立进程**
------------------------
控制器窗口（cmd）在启动完成后要自动关闭，故托盘不能寄居其中 —— 否则 cmd 必须
一直开着来承载它。独立进程的代价是**拿不到启动时的 `Popen` 句柄**，所以状态一律
**从磁盘/端口自证**：`runtime/<name>.pid`（由 `process_ctl` 落盘）+ TCP 端口探针。

Windows 点击语义（实测 pystray 0.19.5 `_win32.py::_on_notify`，非凭记忆）
--------------------------------------------------------------------------
  * `WM_LBUTTONUP` → `self()` = **触发 default 菜单项**。注意是**单击**即触发，
    该后端**根本没有** `WM_LBUTTONDBLCLK` 处理；
  * `WM_RBUTTONUP` → 弹出右键菜单。

  ⇒ 「default 项」**必须是幂等的"显示面板窗口"**，绝不能用"切换"语义：
    双击会触发两次，切换型会切回原位、看起来像"点了没反应"。
    **隐藏动作因此只放在右键菜单里**（显式选择，无误触风险）。

行为约束
--------
* **不碰默认浏览器**打开面板：面板一律走 `panel_window.open_panel`（专用轻窗口），
  与项目既有口径一致；只有"图表服务首页"这种纯调试页才用系统浏览器。
* **可降级**：`pystray` 缺失或非 Windows 时 `run_tray()` 返回 False，调用方打印
  提示后继续 —— 托盘是增强项，绝不能把启动流程搞挂。
* **不复制业务逻辑**：进程启停一律调用 `process_ctl`，窗口操作一律调用
  `panel_window`，本模块只做"看状态 / 通知 / 转发动作"。
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass, field

import config
import process_ctl
from logger import get_logger

logger = get_logger("tray")

COLOR_OK = (63, 116, 85)        # #3F7455 柔绿 —— 全部存活
COLOR_WARN = (138, 102, 41)     # #8A6629 柔黄 —— 部分未运行
COLOR_BAD = (158, 70, 56)       # #9E4638 柔砖红 —— 有进程崩溃
COLOR_IDLE = (110, 110, 110)    # #6E6E6E 灰 —— 未启动 / 已全停

ICON_SIZE = 64
POLL_SECS = 1.0                 # 轮询间隔：兼作最小化拦截的响应粒度
PANEL_PORT = int(os.environ.get("CHANLUN_PANEL_PORT", "8512"))


@dataclass(frozen=True)
class Target:
    """一个被监管的进程。"""

    name: str                        # 中文显示名
    pid_name: str                    # runtime/<pid_name>.pid
    marker: str                      # 命令行标记（防 pid 复用误判）
    log_name: str                    # logs/ 下文件名，崩溃时指路
    host: str = ""
    port: int = 0                    # 有端口则端口探针优先（服务类）


def targets() -> list[Target]:
    """监管清单（唯一来源）。端口取自 `process_ctl.chartapi_addr()`，不另立常量。"""
    host, port = process_ctl.chartapi_addr()
    return [
        Target("监控", "monitor", "main.py", "monitor_stdout.log"),
        Target("图表服务", "chartapi", "run_chartapi", "chartapi_stdout.log",
               host, port),
        Target("面板", "panel_svc", "streamlit", "panel_stdout.log",
               "127.0.0.1", PANEL_PORT),
        Target("看门狗", "watchdog", "proc_watchdog", "watchdog.log"),
    ]


def _alive(t: Target, base_dir: str) -> bool:
    """存活判定：服务类先看端口（最可信），否则读 pid 文件 + 命令行校验。

    🔴 2026-10-05 加固：pid 文件**可能指向已死 pid** —— `launch_*` 在 `Popen` 之后
    立刻落 pid，而子进程若因单实例锁被占而当场 `sys.exit(1)`，这个 pid 就死了
    （实测 `runtime/monitor.pid` 指向已死的 5848，真监控仍在跑）。此时若只看 pid 文件，
    托盘会**误报「监控未运行」**。⇒ pid 文件不活时，再按命令行标记兜底扫一遍。
    """
    if t.port and process_ctl.port_responding(t.host, t.port, timeout=0.4):
        return True
    pid = process_ctl.read_pid(t.pid_name, base_dir)
    if process_ctl.pid_alive(pid, t.marker):
        return True
    return bool(process_ctl.find_pids_by_marker(t.marker, base_dir))


def make_icon(color: tuple[int, int, int], size: int = ICON_SIZE):
    """用 Pillow 现画一个实心圆点图标（不引外部资源）。None = Pillow 不可用。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # noqa: BLE001 - Pillow 缺失属可降级情况
        return None
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m = max(2, size // 10)
    d.ellipse((m, m, size - m, size - m), fill=(*color, 255))
    return img


@dataclass
class TrayState:
    """托盘运行时状态（全部可自证，不持有 Popen）。"""

    base_dir: str = ""
    panel_url: str = ""
    chart_url: str = ""
    auto_hide: bool = True
    icon: object = None
    stop_flag: threading.Event = field(default_factory=threading.Event)
    reported_dead: set[str] = field(default_factory=set)
    win_state: str = "none"
    _last_key: str = ""

    def rows(self) -> list[tuple[Target, bool]]:
        return [(t, _alive(t, self.base_dir)) for t in targets()]

    def status(self) -> tuple[str, tuple[int, int, int], str]:
        """返回 (状态键, 颜色, 标题行)。"""
        rows = self.rows()
        total = len(rows)
        if total == 0:
            return "idle", COLOR_IDLE, "缠论监测 · 未启动任何进程"
        alive = sum(1 for _, a in rows if a)
        if alive == total:
            return "ok", COLOR_OK, f"缠论监测 · 全部正常（{alive}/{total}）"
        if alive == 0:
            return "bad", COLOR_BAD, f"缠论监测 · 全部停止（0/{total}）"
        return "warn", COLOR_WARN, f"缠论监测 · 部分运行（{alive}/{total}）"

    def tooltip(self) -> str:
        _, _, head = self.status()
        lines = [head]
        for t, a in self.rows():
            lines.append(f"{'✔' if a else '✘'} {t.name}")
        if self.panel_url:
            note = "（窗口已隐藏，左键图标可恢复）" if self.win_state in (
                "hidden", "minimized") else ""
            lines.append(f"面板 {self.panel_url}{note}")
        if self.chart_url:
            lines.append(f"图表 {self.chart_url}")
        return "\n".join(lines)


# ------------------------------------------------------------------ 动作实现
def _panel_window():  # 延迟导入：非 Windows/无窗口时也不影响托盘启动
    import panel_window

    return panel_window


def _hide_panel(state: TrayState) -> None:
    ok, msg = _panel_window().hide_window(state.base_dir)
    logger.info("托盘·隐藏面板窗口: %s", msg)
    if not ok and state.icon is not None:
        _notify(state.icon, msg, title="无法隐藏面板窗口")


def _show_panel(state: TrayState) -> None:
    """显示面板窗口；**窗口已被关闭时自动重新拉起**。

    为什么要兜底（2026-10-04 用户报障「后台一直报错」）：左键托盘＝default 项
    「显示面板窗口」，而用户把面板窗口一关（× ⇒ 该进程退出、pid 变 DEAD）后，
    单纯"取消隐藏"只会返回「未找到面板窗口句柄」并**每点一次弹一次错误气泡** ——
    用户看到的就是"项目后台坏了、一直报错"。

    正确语义是"把面板窗口弄出来"：
      * 窗口还在（可能被隐藏/最小化）→ 显示并前置；
      * 窗口已不存在 → **重新拉起**（`open_panel` 自己会处理陈旧 pid）。
    """
    pw = _panel_window()
    ok, msg = pw.show_window(state.base_dir)
    if ok:
        logger.info("托盘·恢复面板窗口: %s", msg)
        return
    logger.info("托盘·面板窗口不可用（%s），改为重新拉起", msg)
    _open_panel(state)


def _open_panel(state: TrayState) -> None:
    """打开/前置面板窗口（复用单实例复用逻辑，绝不唤起默认浏览器）。"""
    try:
        ok, msg = _panel_window().open_panel(state.panel_url,
                                             base_dir=state.base_dir,
                                             timeout=15.0)
        if not ok and state.icon is not None:
            _notify(state.icon, str(msg).replace("\n", " "),
                    title="打开面板失败")
    except Exception as exc:  # noqa: BLE001
        logger.warning("托盘·打开面板失败: %s", exc)
        if state.icon is not None:
            _notify(state.icon, str(exc), title="打开面板失败")


def _open_chart(state: TrayState) -> None:
    """打开图表服务首页（纯调试页，允许用系统浏览器；与面板轻窗口区分）。"""
    try:
        webbrowser.open(state.chart_url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("托盘·打开图表页失败: %s", exc)


def _open_logs(state: TrayState) -> None:
    path = os.path.join(state.base_dir, "logs")
    try:
        if os.name == "nt":
            os.startfile(path)  # type: ignore[attr-defined]  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as exc:  # noqa: BLE001
        logger.warning("托盘·打开日志目录失败: %s", exc)


def _stop_all(state: TrayState, *, notify: bool = True) -> None:
    """逆序停止全部被监管进程 **＋ 面板轻窗口**。

    ⚠️ **顺序不可颠倒**：必须先停看门狗，否则它会在我们停监控的瞬间把监控
    重新拉起来，表现为"停了又活"。
    """
    order = ["看门狗", "面板", "图表服务", "监控"]
    stopped: list[str] = []
    for name in order:
        t = next((x for x in targets() if x.name == name), None)
        if t is None:
            continue
        if process_ctl.stop_pid(t.pid_name, state.base_dir, marker=t.marker):
            stopped.append(name)
    # 面板**轻窗口**（WebView 外壳）不在 `targets()` 里（它没有端口、不算"服务"），
    # 但同属项目进程 ⇒ 一并关闭，否则 streamlit 一停它就只剩一个报错白窗。
    with contextlib.suppress(Exception):
        ok, _msg = _panel_window().close_panel(state.base_dir)
        if ok:
            stopped.append("面板窗口")
    logger.info("托盘·停止全部：已停 %s", "、".join(stopped) or "（无存活进程）")
    if notify and state.icon is not None:
        _notify(state.icon, "、".join(stopped) if stopped
                else "没有正在运行的进程", title="已停止进程")


def _quit(state: TrayState) -> None:
    """退出托盘 **并停止全部项目进程**（🔴 2026-10-05 用户口径变更）。

    ⚠️ **旧行为**：只退托盘自身、**不停服务**（原注释：「停止是独立动作，避免误杀」）。
    **为什么改**：用户实测——单独「退出托盘」后四个服务仍在后台跑，`data/monitor.lock`
    仍被旧监控持有 ⇒ 之后双击 `一键启动.bat` 会因锁被占而**拒绝启动**
    （表现为「重启了但代码指纹一直没变，始终跑旧代码」）。
    ⇒ 现改为：**先 `_stop_all`（含面板窗口）停光，再退出托盘**，让「退出」成为
    「整套系统下班」的单一动作。

    ⚠️ `notify=False`：退出过程中弹气泡没有意义（图标马上消失）。
    """
    logger.info("托盘·退出（先停止全部项目进程）")
    with contextlib.suppress(Exception):
        _stop_all(state, notify=False)
    state.stop_flag.set()
    try:
        if state.icon is not None:
            state.icon.stop()
    except Exception:  # noqa: BLE001
        pass


def _notify(icon, message: str, title: str = "缠论监测") -> None:
    try:
        icon.notify(message, title)
    except Exception as exc:  # noqa: BLE001 - 部分平台不支持气泡
        logger.debug("气泡通知失败: %s", exc)


# ------------------------------------------------------------------ 菜单 / 同步
def _build_menu(state: TrayState):
    import pystray

    m = pystray.Menu
    it = pystray.MenuItem
    return m(
        # ⚠️ 状态行**绝不能**加 default=True：pystray `Menu.__call__` 取的是
        #    **第一个** default 项，而本项 action=None（经 `_assert_action` 变成
        #    no-op lambda）。若它抢到 default，左键/双击会**静默无反应** ——
        #    "点了没动静"且不报错，极难排查（2026-10-04 读 pystray 源码发现）。
        it(lambda item: state.tooltip(), None, enabled=False),
        m.SEPARATOR,
        it("打开面板", lambda: _open_panel(state), enabled=bool(state.panel_url)),
        it("打开图表页", lambda: _open_chart(state), enabled=bool(state.chart_url)),
        it("打开日志目录", lambda: _open_logs(state)),
        m.SEPARATOR,
        # ⚠️ default 项必须**幂等**：Windows 后端单击即触发（双击=触发两次），
        #    故这里放"显示"而不放"切换"。
        it("显示面板窗口", lambda: _show_panel(state), default=True),
        it("隐藏面板窗口（最小化到托盘）", lambda: _hide_panel(state)),
        it("刷新状态", lambda: _sync_icon(state.icon, state, force=True)),
        it("停止全部进程", lambda: _stop_all(state)),
        m.SEPARATOR,
        # ⚠️ 2026-10-05 起本项**会先停掉全部项目进程再退出**（用户口径变更）——
        #    文案必须写明后果，避免用户以为"只是关掉托盘图标"。
        it("退出托盘（并停止全部进程）", lambda: _quit(state)),
    )


def _sync_icon(icon, state: TrayState, force: bool = False) -> None:
    """刷新图标颜色/tooltip，并在**状态变化**时弹一条合并的崩溃气泡。"""
    if icon is None:
        return
    key, color, _ = state.status()
    if force or key != state._last_key:
        state._last_key = key
        img = make_icon(color)
        if img is not None:
            try:
                icon.icon = img
            except Exception as exc:  # noqa: BLE001
                logger.debug("设置托盘图标失败: %s", exc)
    with contextlib.suppress(Exception):    # 部分平台不支持 tooltip
        icon.title = state.tooltip()

    # 崩溃气泡：按名去重，合并成一条；复活后允许下次再报
    rows = state.rows()
    dead = {t.name for t, a in rows if not a}
    alive = {t.name for t, a in rows if a}
    newly = dead - state.reported_dead
    state.reported_dead -= alive
    if newly:
        state.reported_dead |= newly
        detail = [f"{t.name}（logs/{t.log_name}）"
                  for t, a in rows if t.name in newly]
        _notify(icon, "已停止运行：" + "、".join(detail))


def _watch_loop(state: TrayState) -> None:
    """后台轮询：刷新状态 + 拦截最小化。守护线程，任何异常都不允许它死掉。"""
    while not state.stop_flag.wait(POLL_SECS):
        try:
            if state.auto_hide:
                try:
                    st = _panel_window().window_state(state.base_dir)
                except Exception:  # noqa: BLE001
                    st = "none"
                state.win_state = st
                if st == "minimized":
                    # Q1（2026-10-04 用户拍板）：点最小化按钮 = 进托盘
                    _hide_panel(state)
                    state.win_state = "hidden"
            _sync_icon(state.icon, state)
        except Exception as exc:  # noqa: BLE001 - 守护线程绝不能死
            logger.debug("托盘轮询异常: %s", exc)


def run_tray(base_dir: str, panel_url: str = "", chart_url: str = "",
             block: bool = True, auto_hide: bool = True) -> bool:
    """启动托盘。成功 True；不可用返回 False（调用方须降级继续）。"""
    if os.name != "nt":
        logger.info("托盘仅支持 Windows，当前平台跳过")
        return False
    try:
        import pystray
    except Exception as exc:  # noqa: BLE001
        logger.warning("pystray 不可用，跳过托盘: %s", exc)
        return False

    state = TrayState(base_dir=base_dir, panel_url=panel_url,
                      chart_url=chart_url, auto_hide=auto_hide)
    try:
        state.win_state = _panel_window().window_state(base_dir)
    except Exception:  # noqa: BLE001
        state.win_state = "none"

    try:
        icon = pystray.Icon(
            "chanlun_monitor",
            icon=make_icon(COLOR_WARN),
            title=state.tooltip(),
            menu=_build_menu(state),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("创建托盘图标失败，跳过托盘: %s", exc)
        return False
    state.icon = icon

    # 首轮同步：把当前已死进程标记为"已报"，避免启动瞬间弹一串气泡
    # （启动失败的信息由 start_all.py 的启动窗口直接打印，更明确）。
    state.reported_dead = {t.name for t, a in state.rows() if not a}
    _sync_icon(icon, state, force=True)

    import threading as _th

    _th.Thread(target=_watch_loop, args=(state,),
               daemon=True, name="tray-watch").start()
    logger.info("托盘已启动：%s", state.tooltip().splitlines()[0])

    if not block:
        _th.Thread(target=icon.run, daemon=True, name="tray-run").start()
        return True
    try:
        icon.run()
    except KeyboardInterrupt:
        pass
    finally:
        state.stop_flag.set()
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="缠论监测 · 系统托盘常驻")
    ap.add_argument("--base", default=None, help="项目根目录（默认 config.BASE_DIR）")
    ap.add_argument("--panel-url", default="", help="面板地址（悬停/打开用）")
    ap.add_argument("--chart-url", default="", help="图表服务地址")
    ap.add_argument("--no-auto-hide", action="store_true",
                    help="不拦截最小化按钮（只保留菜单手动隐藏）")
    args = ap.parse_args(argv)

    base = args.base or config.BASE_DIR
    try:
        from logger import setup_logging
        setup_logging(log_dir=os.path.join(base, "logs"), filename="tray.log")
    except Exception as exc:  # noqa: BLE001 - 日志初始化失败不该拦住托盘
        print(f"[warn] 托盘日志初始化失败: {exc}")

    host = os.environ.get("CHANLUN_PANEL_HOST", "").strip() or "127.0.0.1"
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    panel_url = args.panel_url or f"http://{host}:{PANEL_PORT}/"
    chost, cport = process_ctl.chartapi_addr()
    chart_url = args.chart_url or f"http://{chost}:{cport}/"

    ok = run_tray(base, panel_url, chart_url, block=True,
                  auto_hide=not args.no_auto_hide)
    if not ok:
        print("[提示] 托盘不可用（缺 pystray 或非 Windows）。")
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
