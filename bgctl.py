"""bgctl —— 无界面（headless）控制台：监控进程的启停 / 状态 / 配置 / 开机自启托管。

## 为什么需要它

本项目**本来就有**无需界面的监控进程（`python main.py`：WebSocket 订阅 + 缠论判定 +
推送，全程不依赖 Streamlit）。也就是说「不开 UI 也能监控预警」这个能力**已经存在**，
缺的是把它当**后台服务**来用的三件事：

1. **命令行的停止/重启入口** —— 原先只有面板 `panels/ops.py` 会写 `monitor.stop` 标记，
   纯后台场景下只能 Ctrl+C 或 `taskkill`；后者会让 `monitor_health` 残留
   `ws_status='connected'` 的脏状态（面板显示「已失联但 WS 已连接」的自相矛盾态）。
2. **非交互配置** —— `cli.py` 的 `alerts` / `push` / `monitors` 都是问答式交互，
   无法写进脚本或计划任务。
3. **开机自启与失败托管** —— 项目只有 Linux 的 systemd 部署说明，Windows 侧没有注册入口。

## 设计原则：只组合，不重造

| 能力 | 复用的既有实现 |
|---|---|
| 状态诊断 | `storage.get_monitor_health()` + `proc_watchdog.diagnose()` |
| 优雅停止 | `storage.request_monitor_stop()`（监控进程自己检测并清理） |
| 后台启动 | `process_ctl.request_monitor_via_supervisor()` 优先交 inner_ctl supervisor；无 supervisor 时退回 `process_ctl.launch_monitor()`（task-11 第三控制面收口） |
| 预警配置 | `storage.get_alert_settings()` / `save_alert_settings()` |
| 监控标的 | `storage.list/upsert/remove_monitor_symbol()` |
| 崩溃守护 | `proc_watchdog.py`（既有看门狗，本文件只负责把它注册成计划任务） |

⚠️ `save_alert_settings()` 是**全量 UPSERT**（未传的字段会被重置为默认值），
所以 `set` 必须「读当前值 → 改指定项 → 整体写回」，不能只传改动项。

## 用法

    python bgctl.py status                 # 进程/心跳/WS/各标的状态
    python bgctl.py alerts                 # 打印全部预警与推送设置（只读，不交互）
    python bgctl.py set div_alert=1 price_above=70000
    python bgctl.py symbols                # 列出监控交易对
    python bgctl.py add BTCUSDT 15m        # 新增监控（热加载，无需重启进程）
    python bgctl.py del SOXLUSDT
    python bgctl.py start | stop | restart
    python bgctl.py logs 50                # 看最近 50 行日志
    python bgctl.py service install        # 注册开机自启 + 失败自动重启（Windows 计划任务）
    python bgctl.py service status|uninstall|show
"""
from __future__ import annotations

import argparse
import contextlib
import os
import subprocess
import sys
import time
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config  # noqa: E402
import process_ctl  # noqa: E402
import storage  # noqa: E402
from logger import get_logger  # noqa: E402
from proc_watchdog import diagnose, is_pid_alive  # noqa: E402

# P2-1：打印/脱敏/整数解析收敛到 settings_view（与 cli 共用同一实现）
from settings_view import print_alert_settings as _print_alert_settings  # noqa: E402
from settings_view import secret as _secret  # noqa: E402
from settings_view import to_int as _to_int  # noqa: E402

log = get_logger("bgctl")

# 计划任务路径（放在自定义文件夹下，便于在「任务计划程序」里找到并手工清理）
TASK_MONITOR = r"\chanlun-monitor\monitor"
TASK_WATCHDOG = r"\chanlun-monitor\watchdog"

# save_alert_settings / get_alert_settings 的字段集合（读-改-写必须整体传回）
_ALERT_FIELDS = (
    "webhook_url", "webhook_type", "content_tpl", "enabled",
    "price_above", "price_below", "time_window", "start_hour", "end_hour",
    "tz_offset", "trigger_mode", "buy1_alert", "sell1_alert", "div_alert",
    "buy2_alert", "sell2_alert", "buy3_alert", "sell3_alert",
    "seg_div_alert", "seg_bp_alert",
    "symbols", "tg_token", "tg_chat_id",
)
_BOOL_FIELDS = {"enabled", "time_window", "buy1_alert", "sell1_alert", "div_alert",
                "buy2_alert", "sell2_alert", "buy3_alert", "sell3_alert",
                "seg_div_alert", "seg_bp_alert"}
_FLOAT_OR_NONE = {"price_above", "price_below"}
_INT_FIELDS = {"tz_offset"}
_ENUM_FIELDS = {
    "trigger_mode": ("price", "divergence", "both"),
    "webhook_type": ("generic", "wecom", "dingtalk", "feishu"),
}
_TRUE = {"1", "true", "yes", "on", "y", "t"}
_FALSE = {"0", "false", "no", "off", "n", "f", ""}

# 展示层面需要脱敏的字段（**只在展示/审计里掩码，库里仍按原样保存** —— 那是设计如此，
# README 也建议优先用 .env 而不是落库）。
_SENSITIVE_FIELDS = {"tg_token", "tg_chat_id", "webhook_url", "bot_token", "chat_id"}


# P2-1：`_to_int` / `_secret` 已收敛到 settings_view（上方 import），此处不再重复定义。


def _show(field: str, value: object) -> str:
    """按字段决定展示原文还是掩码。"""
    if field in _SENSITIVE_FIELDS:
        return _secret(value)
    return repr(value)


def _parse_bool(raw: str, field: str) -> bool:
    s = raw.strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise ValueError(f"{field} 需要布尔值（1/0、true/false、yes/no），得到 {raw!r}")


def _coerce(field: str, raw: str):
    """把命令行字符串转成字段应有的类型。"""
    if field in _BOOL_FIELDS:
        return _parse_bool(raw, field)
    if field in _FLOAT_OR_NONE:
        s = raw.strip()
        return None if s == "" else float(s)
    if field in _INT_FIELDS:
        return int(raw)
    if field in _ENUM_FIELDS:
        s = raw.strip().lower()
        allowed = _ENUM_FIELDS[field]
        if s not in allowed:
            raise ValueError(f"{field} 只能是 {'/'.join(allowed)}，得到 {raw!r}")
        return s
    return raw


# ============================================================ 状态
def cmd_status(_a) -> int:
    health = storage.get_monitor_health()
    state, reason = diagnose(health)
    pid = (health or {}).get("pid")
    alive = bool(_to_int(pid)) and is_pid_alive(_to_int(pid))  # type: ignore[arg-type]

    print("=" * 62)
    print("监控进程状态")
    print("=" * 62)
    print(f"  状态      : {state.value}")
    print(f"  说明      : {reason}")
    print(f"  PID       : {pid}（进程存活: {'是' if alive else '否'}）")
    if health:
        print(f"  启动于    : {health.get('started_at') or '-'}")
        print(f"  最后心跳  : {health.get('last_heartbeat') or '-'}")
        print(f"  WS        : {health.get('ws_status') or '-'} {health.get('ws_detail') or ''}".rstrip())
    print(f"  数据库    : {config.DB_PATH}")
    print(f"  日志目录  : {config.LOG_DIR}")

    rows = storage.query_status()
    if rows:
        print("-" * 62)
        print(f"  {'交易对':<14}{'周期':<7}{'K线':>6}{'笔':>5}{'中枢':>5}{'最新价':>12}  最后K线")
        for r in rows:
            print(f"  {str(r.get('symbol', '')):<14}{str(r.get('interval', '')):<7}"
                  f"{int(r.get('bars') or 0):>6}{int(r.get('bi_count') or 0):>5}"
                  f"{int(r.get('valid_zs_count') or 0):>5}"
                  f"{float(r.get('price') or 0):>12.4f}  {r.get('last_bar_dt') or '-'}")
    else:
        print("-" * 62)
        print("  （尚无运行态记录：进程可能没跑过，或刚启动还没到第一次心跳落库）")
    return 0


# ============================================================ 配置
# P2-1：`_print_alert_settings` 已收敛到 settings_view.print_alert_settings（上方 import）。


def cmd_alerts(_a) -> int:
    _print_alert_settings(storage.get_alert_settings())
    return 0


def cmd_set(a) -> int:
    """非交互修改预警设置：`set key=value [key=value ...]`。"""
    cur = storage.get_alert_settings()
    changed: list[str] = []
    for item in a.pairs:
        if "=" not in item:
            print(f"[错误] 需要 KEY=VALUE 形式，得到 {item!r}")
            return 2
        key, raw = item.split("=", 1)
        key = key.strip()
        if key not in _ALERT_FIELDS:
            print(f"[错误] 未知字段 {key!r}")
            print(f"        可用字段: {', '.join(_ALERT_FIELDS)}")
            return 2
        try:
            val = _coerce(key, raw)
        except (ValueError, TypeError) as exc:
            print(f"[错误] {exc}")
            return 2
        old = cur.get(key)
        if old != val:
            # ⚠️ 掩码后再展示/审计：否则 `set tg_token=...` 会把凭据打到终端并写进 audit_log
            changed.append(f"{key}: {_show(key, old)} → {_show(key, val)}")
        cur[key] = val

    if not changed:
        print("无变化，未写入。")
        return 0

    # 写路径收口：只落命令文件，由 monitor 统一 merge 写入（不直接写 monitor.db）。
    import settings_cmd
    try:
        settings_cmd.submit({k: cur[k] for k in _ALERT_FIELDS}, source="bgctl")
    except settings_cmd.SettingsCommandError as exc:
        print(f"[错误] 预警设置未保存：{exc}")
        return 2
    # 审计轨迹（与面板改设置时同源，可在面板「运维」页追溯）；
    # 传入的已是掩码后的描述，凭据不会落到 audit_log。
    storage.log_audit("cli_set_alert", "alert_settings",
                      old_value="; ".join(changed), new_value="(见 old)", source="bgctl")
    print("已更新预警设置：")
    for line in changed:
        print(f"  {line}")
    print("\n监控进程会按新配置在下一次判定时生效（热加载间隔见 MONITOR_SYNC_SECONDS）。")
    return 0


# ============================================================ 监控标的
def cmd_symbols(_a) -> int:
    rows = storage.describe_monitor_config()
    print("=" * 62)
    print(f"监控交易对（上限 {config.MAX_MONITOR_SYMBOLS} 个品种 · "
          f"每品种 ≤ {config.MAX_INTERVALS_PER_SYMBOL} 个周期）")
    print("=" * 62)
    if not rows:
        print("  （空）")
        return 0
    for r in rows:
        flag = "启用" if r["enabled"] else "停用"
        ivs = "、".join(iv + ("(停)" if iv in r["disabled_intervals"] else "")
                       for iv in r["intervals"]) or "（未配置周期）"
        print(f"  {r['symbol']:<14}{ivs:<24}{flag}")
    print(f"  生效监控组合：{len(storage.get_enabled_interval_targets())} 个")
    return 0


def cmd_add(a) -> int:
    ok = storage.upsert_monitor_symbol(a.symbol, a.interval, enabled=True)
    if not ok:
        print(f"[失败] 未能写入 {a.symbol}（非法代码或超出上限 {config.MAX_MONITOR_SYMBOLS}）")
        return 1
    storage.log_audit("cli_add_monitor", a.symbol,
                      new_value=f"interval={a.interval}", source="bgctl")
    print(f"已新增监控：{a.symbol.upper()} @ {a.interval}")
    print(f"（监控进程会在 {config.MONITOR_SYNC_SECONDS}s 内热加载，无需重启）"
          if config.MONITOR_SYNC_SECONDS > 0 else "（热加载已关闭，需重启监控进程生效）")
    return 0


def cmd_del(a) -> int:
    storage.remove_monitor_symbol(a.symbol)
    storage.log_audit("cli_del_monitor", a.symbol, source="bgctl")
    print(f"已移除监控：{a.symbol.upper()}")
    return 0


def cmd_enable(a) -> int:
    storage.set_monitor_symbol_enabled(a.symbol, a.enabled)
    storage.log_audit("cli_toggle_monitor", a.symbol,
                      new_value=f"enabled={a.enabled}", source="bgctl")
    print(f"{a.symbol.upper()} → {'启用' if a.enabled else '停用'}")
    return 0


# ============================================================ 进程控制
def cmd_start(_a) -> int:
    health = storage.get_monitor_health()
    pid_i = _to_int((health or {}).get("pid"))
    if pid_i and is_pid_alive(pid_i):
        print(f"监控进程已在运行（pid={pid_i}），未重复启动。")
        return 0
    # task-11 第三控制面收口：先请求 inner_ctl supervisor（单一控制面），
    # 只有确认没有 supervisor 时才退回旧的直接 spawn。
    ctl_status, ctl_detail = process_ctl.request_monitor_via_supervisor(
        reason="bgctl start", base_dir=config.BASE_DIR)
    if ctl_status == process_ctl.CTL_REQUESTED:
        print(f"{ctl_detail}（supervisor 会在 ≤5s 的一次巡检里补起缺失进程）。")
        print("用 `python bgctl.py status` 确认心跳落库。")
        return 0
    if ctl_status == process_ctl.CTL_FAILED:
        print(f"[失败] {ctl_detail}（不回退直连，避免双控制面）")
        return 1
    if process_ctl.launch_monitor(base_dir=config.BASE_DIR):
        print("已发起后台监控进程（分离模式，stdout → logs/monitor_stdout.log）。")
        print("用 `python bgctl.py status` 确认心跳落库。")
        return 0
    print("[失败] 启动监控进程失败，请看 logs/ 下的日志。")
    return 1


def cmd_stop(a) -> int:
    health = storage.get_monitor_health()
    pid_i = _to_int((health or {}).get("pid"))
    if not pid_i or not is_pid_alive(pid_i):
        storage.clear_monitor_stop()
        print("监控进程未在运行（已清理可能残留的停止标记）。")
        return 0

    storage.request_monitor_stop()
    print(f"已写入停止标记，等待 pid={pid_i} 优雅退出"
          "（清理锁 + 落库 stopped + 推送结束通知）…")
    deadline = time.time() + a.timeout
    while time.time() < deadline:
        if not is_pid_alive(pid_i):
            print("监控进程已优雅退出。")
            return 0
        time.sleep(0.5)

    print(f"[超时] {a.timeout}s 内未退出。")
    if a.force:
        from proc_watchdog import kill_pid
        if kill_pid(pid_i, force=True):
            storage.clear_monitor_stop()
            print(f"已强制结束 pid={pid_i}。⚠️ 强杀不走优雅清理，monitor_health 可能残留"
                  f"「已失联但 WS 已连接」，下次启动会自动清理。")
            return 0
        print("[失败] 强制结束失败。")
        return 1
    print("可用 `--force` 强制结束（会残留脏状态，需下次启动时清理）。")
    return 1


def cmd_restart(a) -> int:
    # P1-3（2026-09-17 审计修复）：旧实现丢弃 cmd_stop 的返回值，停止超时/失败
    # （返回 1）后仍无条件 cmd_start。此时旧进程往往还持有单实例锁 → 新进程在
    # main.py 的单实例锁检查处直接 sys.exit(1)，旧进程随后才退出，结果是
    # **监控彻底停摆而命令行看起来"重启成功"**。停止不成功就别启动。
    rc = cmd_stop(a)
    if rc != 0:
        print("[失败] 停止未完成，已放弃启动（避免双实例互相顶掉、或锁未释放）。"
              "确认无残留进程后可加 --force 强制重启。")
        return rc
    time.sleep(1.0)
    return cmd_start(a)


# ============================================================ 日志
def cmd_logs(a) -> int:
    # 安全（2026-09-18，全栈审查 P1-5）：`a.file` 来自命令行，直接拼进路径会形成
    # 路径穿越 —— `bgctl logs 100 --file ../../.env` 能把含 Bot Token 的 .env 原样
    # 打到终端/脚本日志。故先 realpath 归一，再断言仍在 LOG_DIR 之内。
    base = os.path.realpath(config.LOG_DIR)
    path = os.path.realpath(os.path.join(base, a.file))
    if os.path.commonpath([base, path]) != base:
        print(f"[错误] 日志文件必须位于 {base} 之内：{a.file!r}")
        return 1
    if not os.path.exists(path):
        print(f"[错误] 日志不存在: {path}")
        return 1
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    for line in lines[-a.lines:]:
        print(line.rstrip())
    print(f"\n（{path}，共 {len(lines)} 行，显示最后 {min(a.lines, len(lines))} 行）")
    return 0


# ============================================================ 计划任务托管
def _interpreter(windowless: bool) -> str:
    py = process_ctl._preferred_python()
    if windowless and os.name == "nt":
        cand = os.path.join(os.path.dirname(py), "pythonw.exe")
        if os.path.exists(cand):
            return cand
    return py


def _task_xml(name: str, script: str, windowless: bool, user: str) -> str:
    """生成计划任务 XML。

    为什么用 XML 而不是 schtasks 命令行参数：只有 XML 能配
      · RestartOnFailure（失败自动重启，本方案的核心诉求）
      · ExecutionTimeLimit=PT0S（不因"运行超时"被杀，常驻必需）
      · WorkingDirectory（虽然 config 已做 cwd 归一化，这里再显式设置更稳）
    另外用 pythonw.exe 可做到**完全无窗口**（控制台程序用 python.exe 会闪一个黑窗）。
    """
    py = _interpreter(windowless)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>chanlun-monitor 后台服务（{escape(script)}，无界面常驻）</Description>
    <URI>{escape(name)}</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(py)}</Command>
      <Arguments>{escape(script)}</Arguments>
      <WorkingDirectory>{escape(config.BASE_DIR)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(args: list[str], dry: bool) -> int:
    if dry:
        print("  [dry-run] schtasks " + " ".join(args))
        return 0
    proc = subprocess.run(["schtasks", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False)
    out = (proc.stdout or "") + (proc.stderr or "")
    if out.strip():
        print("  " + out.strip().replace("\n", "\n  "))
    return proc.returncode


def _register(name: str, script: str, windowless: bool, dry: bool) -> int:
    user = os.environ.get("USERNAME") or ""
    user_fq = f"{os.environ.get('USERDOMAIN', '')}\\{user}" if user else ""
    xml = _task_xml(name, script, windowless, user_fq or user)
    if dry:
        # dry-run 不落盘、不改系统，只报告将执行什么
        print(f"  [dry-run] 将写入任务 {name}（Windows={not windowless}）：")
        print(f"            Command = {_interpreter(windowless)}")
        print(f"            Args    = {script}")
        return 0
    os.makedirs(config.LOG_DIR, exist_ok=True)
    tmp = os.path.join(config.LOG_DIR, "_task_tmp.xml")
    # schtasks 读 XML 时按 UTF-16 处理最稳
    with open(tmp, "w", encoding="utf-16") as f:
        f.write(xml)
    try:
        return _schtasks(["/Create", "/TN", name, "/XML", tmp, "/F"], False)
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp)


def cmd_service(a) -> int:
    if os.name != "nt":
        print("[错误] 本子命令只实现 Windows 计划任务；Linux 用 systemd（见 README 部署段）。")
        return 2

    if a.action == "show":
        print(_task_xml(TASK_MONITOR, os.path.join(config.BASE_DIR, "main.py"),
                        True, f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"))
        return 0

    if a.action == "status":
        for name in (TASK_MONITOR, TASK_WATCHDOG):
            print(f"--- {name}")
            _schtasks(["/Query", "/TN", name, "/V", "/FO", "LIST"], False)
        return 0

    if a.action == "install":
        print("注册开机自启（登录时触发）+ 失败自动重启（每 1 分钟，最多 999 次）")
        print(f"  监控进程 : pythonw main.py     → {TASK_MONITOR}")
        print(f"  看门狗   : pythonw proc_watchdog.py → {TASK_WATCHDOG}")
        print("  （看门狗负责在监控进程崩溃/假死时把它拉起来，复用既有实现）")
        rc1 = _register(TASK_MONITOR, os.path.join(config.BASE_DIR, "main.py"),
                        True, a.dry_run)
        rc2 = _register(TASK_WATCHDOG, os.path.join(config.BASE_DIR, "proc_watchdog.py"),
                        True, a.dry_run)
        if a.dry_run:
            print("\n（dry-run：未改动系统。去掉 --dry-run 即真正注册）")
            return 0
        if rc1 == 0 and rc2 == 0:
            print("\n[完成] 已注册。可立即手动跑一次验证：schtasks /Run /TN "
                  f"{TASK_MONITOR}")
            print("注销：python bgctl.py service uninstall")
            return 0
        print("\n[部分失败] 请检查上面的 schtasks 输出（常见原因：路径含中文/权限不足）。")
        return 1

    if a.action == "uninstall":
        rc = 0
        for name in (TASK_MONITOR, TASK_WATCHDOG):
            print(f"--- 注销 {name}")
            rc |= _schtasks(["/Delete", "/TN", name, "/F"], False)
        return 0 if rc == 0 else 1

    print(f"[错误] 未知动作 {a.action}")
    return 2


# ============================================================ CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bgctl", description="chanlun-monitor 无界面控制台",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="查看监控进程状态").set_defaults(fn=cmd_status)
    sub.add_parser("alerts", help="打印预警设置（只读）").set_defaults(fn=cmd_alerts)

    s = sub.add_parser("set", help="非交互修改预警设置，如 set div_alert=1")
    s.add_argument("pairs", nargs="+", metavar="KEY=VALUE")
    s.set_defaults(fn=cmd_set)

    sub.add_parser("symbols", help="列出监控交易对").set_defaults(fn=cmd_symbols)

    s = sub.add_parser("add", help="新增监控交易对")
    s.add_argument("symbol")
    s.add_argument("interval", nargs="?", default=config.INTERVAL)
    s.set_defaults(fn=cmd_add)

    s = sub.add_parser("del", help="移除监控交易对")
    s.add_argument("symbol")
    s.set_defaults(fn=cmd_del)

    s = sub.add_parser("enable", help="启用/停用某个监控交易对")
    s.add_argument("symbol")
    s.add_argument("state", choices=["on", "off"])
    s.set_defaults(fn=cmd_enable, enabled=True)

    sub.add_parser("start", help="后台启动监控进程").set_defaults(fn=cmd_start)

    s = sub.add_parser("stop", help="优雅停止监控进程")
    s.add_argument("--timeout", type=float, default=30.0, help="等待优雅退出的秒数")
    s.add_argument("--force", action="store_true", help="超时后强制结束（会残留脏状态）")
    s.set_defaults(fn=cmd_stop)

    s = sub.add_parser("restart", help="先停止再启动")
    s.add_argument("--timeout", type=float, default=30.0)
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_restart)

    s = sub.add_parser("logs", help="查看日志尾部")
    s.add_argument("lines", nargs="?", type=int, default=40)
    s.add_argument("--file", default="monitor.log")
    s.set_defaults(fn=cmd_logs)

    s = sub.add_parser("service", help="开机自启 / 失败托管（Windows 计划任务）")
    s.add_argument("action", choices=["install", "uninstall", "status", "show"])
    s.add_argument("--dry-run", action="store_true", help="只打印将执行的命令，不改系统")
    s.set_defaults(fn=cmd_service)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "enable":
        args.enabled = args.state == "on"
    storage.init_db()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
