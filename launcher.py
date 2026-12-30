"""行情检测 —— 一键启动器。

把菜单逻辑放在 Python 里，.bat 只保留一行纯 ASCII 调用，
以规避 Windows 批处理对编码（需 GBK）和换行符（需 CRLF）的敏感性。

运行：双击 行情检测.bat，或 python launcher.py
"""
from __future__ import annotations

import contextlib
import os
import subprocess
import sys

from process_ctl import clear_screen, resolve_venv_dir  # L6：与 cli 共用清屏实现

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = os.environ.get("PANEL_PORT", "8512")
PANEL_URL = f"http://127.0.0.1:{PORT}"

CREATE_NEW_CONSOLE = 0x00000010

# 2026-10-04（静默启动）：动作要求「退出启动器而非返回菜单」时用这个退出码，
# `行情检测.bat` 据此跳过末尾的 `pause`，让承载窗口真正关闭。
EXIT_AFTER_SILENT = 10


class ExitLauncher(Exception):
    """要求**退出启动器**而非返回菜单（菜单 `[3]` 静默启动后用）。

    为什么必须退出：用户明确要求「启动完成后自动关闭启动窗口」，而承载本
    启动器的 cmd 窗口**只有在本进程退出后**才会关闭 —— 返回菜单等于窗口留着。
    """


def find_venv() -> str | None:
    """解析 venv 目录。

    审计 S3-3（2026-09-16）：原实现自己维护一份候选列表（项目 .venv → 上级 .venv），
    与 `process_ctl._preferred_python()` 各写一套 → 三个入口（bat / 本启动器 /
    面板按钮）可能拉到不同解释器。现收敛到 `process_ctl.resolve_venv_dir()`
    这**唯一**一处，本函数只做转发保留旧接口。
    """
    return resolve_venv_dir(BASE)


VENV = find_venv()
PY = os.path.join(VENV, "Scripts", "python.exe") if VENV else sys.executable
PIP = os.path.join(VENV, "Scripts", "pip.exe") if VENV else "pip"
STREAMLIT = os.path.join(VENV, "Scripts", "streamlit.exe") if VENV else "streamlit"


def run_here(args: list[str]) -> None:
    """在当前窗口运行（阻塞，可用 Ctrl+C 停止）。"""
    try:
        subprocess.run(args, cwd=BASE, check=False)
    except KeyboardInterrupt:
        print("\n已停止。")


def run_new_window(args: list[str]) -> None:
    """新开一个窗口运行（不阻塞）。"""
    try:
        subprocess.Popen(args, cwd=BASE, creationflags=CREATE_NEW_CONSOLE)
    except OSError as exc:
        print(f"[错误] 无法启动: {exc}")


def require_venv() -> bool:
    if VENV:
        return True
    print()
    print("[提示] 未找到虚拟环境 .venv，请先选择 [6] 安装依赖")
    print(f"  已查找: {os.path.join(BASE, '.venv')} 与 "
          f"{os.path.join(os.path.dirname(BASE), '.venv')}")
    input("\n按回车返回菜单...")
    return False


def pause() -> None:
    with contextlib.suppress(EOFError, KeyboardInterrupt):
        input("\n按回车返回菜单...")


def show_menu() -> None:
    clear_screen()
    print("=" * 58)
    print("              行情检测")
    print("=" * 58)
    print()
    print("  [1] 启动实时监控             WebSocket 订阅 + 推送")
    print("  [2] 启动可视化面板           专用轻窗口（不调用默认浏览器）")
    print("  [3] 监控 + 面板 一起启动     静默：只留面板窗口 + 托盘，启动窗口自动关")
    print("  [4] 历史回放自检             main.py --scan")
    print("  [5] 工程自检                 verify.py")
    print("  [6] 安装 / 更新依赖")
    print("  [7] 设置监控品种 / K线级别   增删启停 + 12 种周期")
    print("  [8] 编辑配置 .env")
    print("  [9] 只启动图表服务 chartapi   lightweight 图表后端（[2]/[3] 会自动带起）")
    print("  [M] 记忆工具                 查约束 / 校验记忆事实")
    print("  [0] 退出")
    print()
    print(f"  面板地址 {PANEL_URL}")
    host, port = _chartapi_addr()
    print(f"  图表地址 http://{host}:{port}/   （不可达时面板会回退 Plotly 渲染）")
    print(f"  虚拟环境 {VENV or '未找到'}")
    print("=" * 58)
    print()


def action_monitor() -> None:
    if not require_venv():
        return
    print("\n正在启动实时监控，按 Ctrl+C 停止...\n")
    # P2-4：统一走 process_ctl，不再在启动器里另写一份 Popen
    from process_ctl import launch_monitor

    launch_monitor(base_dir=BASE, wait=True, python=PY)
    pause()


def _chartapi_addr() -> tuple[str, int]:
    """图表服务的 (host, port) —— 单一来源 `config.CHARTAPI_URL`。"""
    from process_ctl import chartapi_addr

    return chartapi_addr()


def _ensure_chartapi(silent: bool = False) -> None:
    """**面板的依赖**：启动面板前先把图表服务拉起（已在跑则跳过）。

    为什么放在这里（2026-09-26 用户反馈）：面板默认用 lightweight 渲染，
    但菜单里没有图表服务这一项 —— 忘了启动就一直**静默降级**成 Plotly
    （`panels/monitor.py` 只打一行小字提示）。既然面板依赖它，就该由面板的启动动作带起来。

    silent（2026-10-04 用户拍板 Q3 "一起静默，保持一致性"）：为 True 时用
    `console=False` 拉起 —— 无控制台窗口，日志落 `logs/chartapi_stdout.log`。
    从面板启动的路径都传 True；缺省 False 保持既有调用方的原行为。
    """
    from process_ctl import launch_chartapi, port_responding

    host, port = _chartapi_addr()
    if port_responding(host, port):
        print(f"图表服务已在运行：http://{host}:{port}/")
        return
    print(f"正在启动图表服务：http://{host}:{port}/")
    if launch_chartapi(base_dir=BASE, python=PY, console=not silent):
        return
    if silent:
        print("⚠️ 图表服务未能拉起（详见 logs/chartapi_stdout.log）。"
              "面板仍可使用，但会回退 Plotly 渲染。")
    else:
        print("⚠️ 图表服务未能拉起（详见新开控制台窗口的报错）。"
              "面板仍可使用，但会回退 Plotly 渲染。")


def action_chartapi() -> None:
    if not require_venv():
        return
    host, port = _chartapi_addr()
    print(f"\n正在启动图表服务: http://{host}:{port}/\n")
    from process_ctl import launch_chartapi, port_responding

    launched = launch_chartapi(base_dir=BASE, python=PY)
    if not launched and not port_responding(host, port):
        print("图表服务未拉起，请查看新开控制台窗口中的报错信息（窗口已保留，不会闪退）。")
    pause()


def action_panel() -> None:
    if not require_venv():
        return
    print(f"\n正在启动可视化面板: {PANEL_URL}\n")
    from panel_window import open_panel
    from process_ctl import launch_panel, port_responding

    # 面板依赖图表服务 → 先确保它在跑（缺了会静默降级成 Plotly）
    # 2026-10-04（Q3）：从面板起步的服务统一**静默**（无控制台窗口），
    # 面板本身另有 Edge 应用窗口，故其服务进程也不必占一个黑窗。
    _ensure_chartapi(silent=True)
    # 2026-09-26：Streamlit 侧已 headless=true（不再唤起默认浏览器），
    # 窗口统一交给 panel_window —— 专用应用模式窗口 + 独立 profile，单实例复用。
    launched = launch_panel(port=int(PORT), base_dir=BASE, python=PY,
                            console=False)
    if not launched and not port_responding("127.0.0.1", int(PORT)):
        # launch_panel 已就「端口被占 / 拉起失败」打印过原因，这里给后续指引。
        # 2026-10-04：面板进程已改静默启动，报错不再留在控制台，改看日志文件。
        print(f"面板进程未拉起且 {PORT} 端口未监听。"
              "请查看 logs/panel_stdout.log 中的报错；"
              "若为端口被占，先结束旧的 python.exe 再试。")
        pause()
        return
    print("面板进程就绪，正在拉起专用轻窗口…")
    ok, msg = open_panel(PANEL_URL, base_dir=BASE,
                         timeout=40.0 if launched else 5.0)
    print(("✅ " if ok else "⚠️ ") + msg)
    pause()


def action_both() -> None:
    """[3] 监控 + 面板一起启动 —— **静默版**（2026-10-04 用户拍板）。

    与 `一键启动.bat` 走**同一条路径**（`start_all.py`），故只有一份实现：
    四进程全部无控制台窗口 → 启动完派生独立托盘 → 本启动器退出，
    承载它的 cmd 窗口随之关闭，前台只留面板窗口。

    为什么委托 `start_all` 而不是在这里重写一遍：审计 S3-3 的教训 ——
    "一起启动"与"单独启动"各写一份 Popen，会在分离标志与日志轮转上悄悄漂移。
    这里直接复用同一条链路，drift 面为零。
    """
    if not require_venv():
        return
    import start_all

    # start_all 的 BASE 在导入时取 config.BASE_DIR；显式对齐，避免两处基准目录不一致
    start_all.BASE = BASE
    start_all.main([])              # 拉起四进程 + 开面板窗口 + 派生托盘
    raise ExitLauncher()            # 退出菜单 → cmd 窗口关闭（用户明确要求）


def action_scan() -> None:
    if not require_venv():
        return
    run_here([PY, "main.py", "--scan"])
    pause()


def action_verify() -> None:
    if not require_venv():
        return
    run_here([PY, "verify.py"])
    pause()


def action_install() -> None:
    print()
    if not VENV:
        print("正在创建虚拟环境 .venv ...")
        r = subprocess.run([sys.executable, "-m", "venv",
                            os.path.join(BASE, ".venv")], cwd=BASE)
        if r.returncode != 0:
            print("[错误] 创建虚拟环境失败，请确认已安装 Python 3.10+ 并加入 PATH")
            pause()
            return
        print("创建完成。")

    print("正在安装依赖，首次安装需要几分钟，请稍候...\n")
    venv = find_venv() or VENV
    pip = os.path.join(venv, "Scripts", "pip.exe")
    # 审计 S1-2（2026-09-16）：requirements.txt / -core.txt / -panel.txt 已移入
    # docs/legacy/（DEPRECATED 且未固定哈希）。改用锁文件，与 CI/Docker 一致，
    # 保证可复现。panel.lock 含 core 的传递闭包，装它即可同时满足监控与面板。
    #
    # 2026-09-29 迁移修正：图表服务（scripts/run_chartapi.py → chartapi.app:app）
    # 依赖 fastapi，而 fastapi **只在 requirements-chartapi.lock** 里
    # （panel.lock 不含）。此前只装 panel.lock 会导致目标机启动图表服务时报
    # ModuleNotFoundError: fastapi，面板静默回退 Plotly（与 Docker 镜像装两份锁不一致）。
    # 现与 Dockerfile 对齐：面板锁 + 图表锁一并安装。
    run_here([pip, "install", "-r", "requirements-panel.lock",
              "-r", "requirements-chartapi.lock"])
    pause()


def action_edit_env() -> None:
    env = os.path.join(BASE, ".env")
    if not os.path.exists(env):
        example = os.path.join(BASE, ".env.example")
        if not os.path.exists(example):
            print("[错误] 未找到 .env.example，无法生成 .env")
            pause()
            return
        try:
            with open(example, encoding="utf-8") as f:
                content = f.read()
            with open(env, "w", encoding="utf-8") as f:
                f.write(content)
            print("已从 .env.example 创建 .env")
        except OSError as exc:
            print(f"[错误] 无法创建 .env（权限/占用等）: {exc}")
            pause()
            return
    try:
        if os.name == "nt":
            os.startfile(env)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["notepad", env])
    except OSError as exc:
        print(f"[错误] 无法打开: {exc}")
        pause()


def action_monitor_settings() -> None:
    """设置监控品种与K线级别（复用 cli.cmd_monitors，零代码重复）。"""
    if not require_venv():
        return
    try:
        from cli import cmd_monitors  # 复用 cli 已实现的设置逻辑
    except ImportError as exc:
        print(f"[错误] 无法加载设置模块: {exc}")
        pause()
        return
    try:
        cmd_monitors()
    except Exception as exc:  # noqa: BLE001
        print(f"[错误] 设置失败: {exc}")
    pause()


def _run_script(rel: str, *extra: str) -> None:
    """在项目目录下运行 `scripts/` 内的脚本。

    强制 `PYTHONIOENCODING=utf-8`：脚本输出大量中文（校验报告 / 检索结果），
    若落到 Windows 默认代码页会乱码甚至 UnicodeEncodeError。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        subprocess.run([PY, rel, *extra], cwd=BASE, check=False, env=env)
    except KeyboardInterrupt:
        print("\n已停止。")


def action_memory_tool() -> None:
    """记忆工具（2026-10-01）—— 分层记忆的两件配套工具。

    · **查约束**：一条命令搜穿四层（常驻记忆 / 细则层 / 日志 / 文档）。
      "本来就有记录、但想不起来在哪"时用它，避免重复验证已有结论。
    · **事实校验**：查记忆里的行号 / 常量名 / schema 版本是否仍与代码一致。
      过时值比体积危险得多（记忆是"注入即信"）。改完迁移或重命名后跑一次。

    另：事实校验已挂进测试集（`tests/test_memory_facts.py`），
    跑全量测试会自动校验，**不需要记得手动跑**；此菜单是随时手动查的入口。
    """
    if not require_venv():
        return
    while True:
        clear_screen()
        print("=" * 58)
        print("              记忆工具")
        print("=" * 58)
        print()
        print("  [1] 查约束       按关键词搜 记忆/细则/日志/文档（四层加权排序）")
        print("  [2] 事实校验     查记忆里的引用是否与代码一致（硬失败=必须改）")
        print("  [0] 返回")
        print()
        print("=" * 58)
        print()
        try:
            choice = input("请输入编号后回车: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return

        if choice == "0":
            return
        if choice == "1":
            try:
                raw = input("\n关键词（多个用空格分隔；空=取消）: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                continue
            if not raw:
                continue
            _run_script(os.path.join("scripts", "memory_query.py"), *raw.split())
            pause()
        elif choice == "2":
            print()
            _run_script(os.path.join("scripts", "memory_audit.py"))
            pause()
        else:
            print("无效输入，请重新选择")


ACTIONS = {
    "1": action_monitor,
    "2": action_panel,
    "3": action_both,
    "4": action_scan,
    "5": action_verify,
    "6": action_install,
    "7": action_monitor_settings,
    "8": action_edit_env,
    "9": action_chartapi,
    "m": action_memory_tool,
}


def _resolve_action(choice: str):
    """把菜单输入解析为动作函数（找不到返回 None）。

    `[M]` 用字母键（数字 0–9 已被占满），故统一按小写查表 ⇒ 大小写均可。
    抽成独立函数是为了**可测**：菜单"显示了什么"与"按了有没有反应"必须一致。
    """
    return ACTIONS.get(choice) or ACTIONS.get(choice.lower())


def main() -> int:
    """菜单主循环。返回进程退出码（0=正常；`EXIT_AFTER_SILENT`=静默启动后关窗）。"""
    while True:
        show_menu()
        try:
            choice = input("请输入编号后回车: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice == "0":
            return 0
        action = _resolve_action(choice)
        if action is None:
            print("无效输入，请重新选择")
            continue
        try:
            action()
        except ExitLauncher:
            # [3] 静默启动完成：退出启动器 → cmd 窗口关闭（用户明确要求的效果）
            return EXIT_AFTER_SILENT
        except KeyboardInterrupt:
            print("\n已取消。")
        except Exception as exc:  # noqa: BLE001
            # R3：子命令里的普通异常（输入非法、文件占用等）不应崩掉整个启动器菜单
            print(f"[错误] {type(exc).__name__}: {exc}")
            pause()


if __name__ == "__main__":
    sys.exit(main())
