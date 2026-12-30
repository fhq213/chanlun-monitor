"""单一启动入口（2026-10-04）：一次拉起监控 + 图表服务 + 面板 + 看门狗。

解决的问题
----------
原先一次完整启动要开 **3 个命令行窗口**（启动器菜单 + chartapi + 面板），
用户反馈臃肿。本脚本把流程收敛成：

    双击「一键启动.bat」→ 打印启动结果 → 窗口自动关闭 → 托盘常驻

行为不变性
----------
* 四个进程全部复用 `process_ctl` 的既有 launch 函数，**argv / 端口 / 绑定地址
  / 日志轮转一字未改**；
* 只额外传 `console=False`（无窗口 + 日志落盘）与 `return_proc=True`（拿句柄），
  两者都是新增的**带默认值**关键字参数 —— 启动器菜单路径完全不受影响；
* task-11（2026-11-13）：监控进程改为**优先请求 inner_ctl supervisor** 启动
  （写 runtime/restart.request，单一控制面）；仅当确认没有 supervisor
  （Windows / cron / 手工 nohup）时才退回旧的直接 spawn —— 见 `launch_all()`。
* 崩溃可见性没有丢：交由 `tray.py` 的托盘变色 + 气泡告警接管。

退出语义（2026-10-04 修正）
--------------------------
🔴 **本进程启动完必须退出**，否则承载它的 cmd 窗口关不掉（这是前一版"窗口关不掉"
的根因：托盘 `icon.run()` 阻塞寄生在此进程里）。现在改为：

  1. 拉起四进程 → 等端口 → 开面板窗口；
  2. 以 `DETACHED_PROCESS | CREATE_NO_WINDOW` **派生独立的 `tray.py` 进程**；
  3. 打印结果 → 本进程返回 → `一键启动.bat` 不 pause → **cmd 窗口随之关闭**。

托盘独立后不再持有 `Popen` 句柄，状态改由 `runtime/*.pid` + 端口探针自证。
`--no-tray` 时只跳过第 2 步（子进程本就是 DETACHED，不受父进程退出影响）。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

import config
import process_ctl

BASE = config.BASE_DIR

# 面板端口：与 `process_ctl.launch_panel` 默认值同源，避免两处漂移
PANEL_PORT = int(os.environ.get("CHANLUN_PANEL_PORT", "8512"))


def _panel_url(port: int = PANEL_PORT) -> str:
    host = os.environ.get("CHANLUN_PANEL_HOST", "").strip() or "127.0.0.1"
    if host in ("0.0.0.0", ""):
        host = "127.0.0.1"
    return f"http://{host}:{port}/"


def _chart_url() -> str:
    return str(getattr(config, "CHARTAPI_URL", "http://127.0.0.1:8765")).rstrip("/") + "/"


def _banner(text: str) -> None:
    print("")
    print("=" * 66)
    print(text)
    print("=" * 66)


def launch_all(dry_run: bool = False) -> tuple[dict[str, subprocess.Popen | None], list[str]]:
    """按序拉起四个进程。返回 (显示名→Popen, 未启动成功的显示名)。"""
    chart_host, chart_port = process_ctl.chartapi_addr()
    plan = [
        ("监控",     "main.py",                    None),
        ("图表服务", "scripts/run_chartapi.py",    f"{chart_host}:{chart_port}"),
        ("面板",     "streamlit run web.py",       f"127.0.0.1:{PANEL_PORT}"),
        ("看门狗",   "proc_watchdog.py",           None),
    ]

    _banner("启动计划" + ("（dry-run：不会真正拉起）" if dry_run else ""))
    for name, what, endpoint in plan:
        print(f"  · {name:<6} {what}" + (f"   → {endpoint}" if endpoint else ""))

    if dry_run:
        print("\n[dry-run] 以上仅为计划，未启动任何进程。")
        return {}, [n for n, _, _ in plan]

    print("")
    procs: dict[str, subprocess.Popen | None] = {}
    failed: list[str] = []

    # 1) 监控（task-11 第三控制面收口）：
    #    优先把"启动/重启监控"交给 inner_ctl supervisor —— 它已是手机/服务化环境的
    #    唯一托管者，本脚本再 Popen 一份只会造成双控制面（抢锁、覆盖 pid、
    #    与 supervisor 互相拉起）。只有确认没有 supervisor（Windows / cron /
    #    手工 nohup）时才退回直接 spawn 的旧行为（完全兼容）。
    ctl_status, ctl_detail = process_ctl.request_monitor_via_supervisor(
        reason="start_all.launch_all", base_dir=BASE)
    if ctl_status == process_ctl.CTL_REQUESTED:
        procs["监控"] = None
        print(f"  ✔ 监控  {ctl_detail}（单一控制面，不再直接 spawn）")
    elif ctl_status == process_ctl.CTL_FAILED:
        procs["监控"] = None
        failed.append("监控")
        print(f"  ✘ 监控  请求 supervisor 启动失败：{ctl_detail}")
    else:
        p = process_ctl.launch_monitor(base_dir=BASE, console=False,
                                       return_proc=True)
        _record(procs, failed, "监控", p)

    # 2) 图表服务（端口预检在函数内部，重复启动会自动跳过）
    p = process_ctl.launch_chartapi(base_dir=BASE, console=False, return_proc=True)
    # 端口已被占用时返回 False，但那意味着**服务已在跑**（可能是旧实例），
    # 不算失败 —— 托盘只用端口探针兜底，故此处不记入 failed。
    procs["图表服务"] = p if isinstance(p, subprocess.Popen) else None
    ok_chart = isinstance(p, subprocess.Popen) or process_ctl.port_responding(
        chart_host, chart_port)
    print(f"  {'✔' if ok_chart else '✘'} 图表服务")

    # 3) 面板
    p = process_ctl.launch_panel(port=PANEL_PORT, base_dir=BASE,
                                 console=False, return_proc=True)
    _record(procs, failed, "面板", p)

    # 4) 看门狗
    p = process_ctl.launch_watchdog(base_dir=BASE, console=False, return_proc=True)
    _record(procs, failed, "看门狗", p)

    return procs, failed


def _record(procs: dict, failed: list, name: str, p) -> None:
    if isinstance(p, subprocess.Popen):
        procs[name] = p
        print(f"  ✔ {name}  (pid={p.pid})")
    else:
        procs[name] = None
        failed.append(name)
        print(f"  ✘ {name}  启动失败或被跳过（详见 logs/）")


def wait_ports(timeout: float = 45.0) -> None:
    """等面板与图表服务端口就绪（给启动后的即时反馈）。"""
    chart_host, chart_port = process_ctl.chartapi_addr()
    targets = [("面板", "127.0.0.1", PANEL_PORT),
               ("图表服务", chart_host, chart_port)]
    for name, host, port in targets:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if process_ctl.port_responding(host, port):
                print(f"  ✔ {name} 已就绪  http://{host}:{port}/")
                break
            time.sleep(1.0)
        else:
            print(f"  … {name} 端口 {host}:{port} 尚未就绪（继续启动，不阻塞）")


def open_browser(url: str) -> None:
    """用项目既有的轻窗口方式打开面板（`panel_window.open_panel`）。"""
    try:
        import panel_window
        ok, msg = panel_window.open_panel(url, base_dir=BASE)
        print(("  ✔ " if ok else "  ⚠ ") + msg.replace("\n", " "))
        if not ok:
            print(f"  请手动用浏览器打开：{url}")
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 打开面板窗口失败：{exc}")
        print(f"  请手动用浏览器打开：{url}")


def spawn_tray(auto_hide: bool = True) -> bool:
    """派生**独立的**托盘进程（无控制台），使承载本脚本的 cmd 窗口能关闭。

    用 `DETACHED_PROCESS | CREATE_NO_WINDOW`：托盘不再依附任何控制台，
    本进程退出后它照常存活 —— 这正是"启动窗口自动关闭"能成立的前提。
    """
    argv = [process_ctl.windowless_python(sys.executable),
            os.path.join(BASE, "tray.py"),
            "--base", BASE, "--panel-url", _panel_url(),
            "--chart-url", _chart_url()]
    if not auto_hide:
        argv.append("--no-auto-hide")
    flags = 0
    if os.name == "nt":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW)
    try:
        subprocess.Popen(argv, cwd=BASE, creationflags=flags,
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         close_fds=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  ⚠ 托盘进程派生失败：{exc}")
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="一键启动：监控 + 图表服务 + 面板 + 看门狗，随后托盘常驻")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印启动计划，不真正拉起任何进程")
    ap.add_argument("--no-tray", action="store_true",
                    help="不启动托盘，打印完直接退出（子进程仍后台运行）")
    ap.add_argument("--no-browser", action="store_true",
                    help="不自动打开面板窗口")
    ap.add_argument("--no-auto-hide", action="store_true",
                    help="托盘不拦截最小化按钮（只能从菜单手动隐藏）")
    args = ap.parse_args(argv)

    procs, failed = launch_all(dry_run=args.dry_run)
    if args.dry_run:
        return 0

    wait_ports()
    url = _panel_url()
    if not args.no_browser:
        open_browser(url)

    _banner("启动结果")
    print(f"  面板：{url}")
    print(f"  图表：{_chart_url()}")
    if failed:
        print(f"  ⚠ 未成功启动：{', '.join(failed)}（详见 logs/ 目录）")

    if args.no_tray:
        print("\n[--no-tray] 未启动托盘；本窗口即将关闭，四个进程继续后台运行。")
        print("  日志目录：" + os.path.join(BASE, "logs"))
        return 0

    # ---- 派生独立托盘进程，然后本进程退出（cmd 窗口随之关闭）----
    _banner("托盘")
    if spawn_tray(auto_hide=not args.no_auto_hide):
        print("  ✔ 托盘已启动，请在**系统托盘**（右下角）找到缠论图标：")
        print("     · 颜色 = 健康状态（绿=全活 / 黄=部分停 / 红=有崩溃）")
        print("     · 左键/双击 = 恢复面板窗口")
        print("     · 右键 = 隐藏窗口 / 停止全部 / 打开日志 / 退出托盘")
        print("     · 进程崩溃 → 图标变红 + 气泡告警（指向对应日志）")
    else:
        print("  托盘未启动；四个进程仍在后台运行，可用面板「运维」Tab 管理。")
    print("\n本窗口即将自动关闭。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断。")
        sys.exit(130)
