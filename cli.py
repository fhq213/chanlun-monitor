"""命令行面板：与 Streamlit 可视化面板（web.py）功能对齐的交互式 CLI。

目标：在无浏览器 / 纯终端环境下，提供与 UI 面板等价的能力，功能覆盖完整。

用法：
  python cli.py                 进入交互式主菜单
  python cli.py status          直接查看监控状态
  python cli.py signals         直接查看历史信号
  python cli.py alerts          直接查看/编辑预警设置
  python cli.py push            信息推送管理
  python cli.py monitor         监控设置（品种增删启停 + K线级别）—— 同 monitors/settings
  python cli.py test-msg        发送 Telegram 测试消息
  python cli.py scan            历史回放自检（等价 main.py --scan）

数据层复用 storage / price_alert / alert / data_feed / chanlun_engine，
与面板读写的同一份 SQLite（data/monitor.db），状态完全一致。
"""
from __future__ import annotations

import getpass
import sys

import config
import storage
from logger import get_logger, setup_logging
from process_ctl import clear_screen  # L6：与 launcher 共用清屏实现

# P2-1：预警设置打印 / 凭据脱敏 / 整数解析收敛到 settings_view 唯一实现（与 bgctl 共用）
from settings_view import (
    print_alert_settings as _print_alert_settings,
)
from settings_view import (
    secret as _secret,
)
from settings_view import (
    to_int as _to_int,
)

setup_logging(config.LOG_DIR, config.LOG_LEVEL)
logger = get_logger("cli")

# 信号中文名：P3（2026-09-10 匹配度报告）收敛为 chanlun_engine 单一来源，
# 不再手写字面量 dict（历史上 5 个文件各维护一份，加类型必漏改）。
from chanlun_engine import SIGNAL_LEVEL_CN as _LEVEL_CN
from chanlun_engine import SIGNAL_TYPE_CN as _TYPE_CN

_WS_CN = {
    "connected": "✅ 已连接", "subscribed": "✅ 已订阅",
    "reconnecting": "🔄 重连中", "disconnected": "⚠️ 已断开",
    "error": "❌ 异常", "reconnect_exhausted": "🚫 重连耗尽",
    "starting": "🟡 启动中",
}


# P2-1：`_to_int` / `_secret` 已收敛到 settings_view（上方 import），此处不再重复定义。


def _divider(title: str = "") -> None:
    print("\n" + "=" * 60)
    if title:
        print(f"  {title}")
        print("=" * 60)


def _confirm(prompt: str, default: bool = False) -> bool:
    """y/n 确认。"""
    suffix = " [Y/n]: " if default else " [y/N]: "
    ans = input(prompt + suffix).strip().lower()
    if not ans:
        return default
    return ans in ("y", "yes")


def _ask_int(prompt: str, default: int, tries: int = 3) -> int:
    """整数输入守卫（R3）：留空沿用 default；非法输入重问，最多 tries 次后回落 default。"""
    for _ in range(tries):
        raw = input(f"{prompt}（当前 {default}，直接回车沿用）: ").strip()
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            print(f"  ⚠️ 无法解析为整数：{raw!r}，请重新输入")
    print(f"  ⚠️ 连续 {tries} 次输入非法，沿用当前值 {default}")
    return default


def _ask_float(prompt: str, default: float | None, tries: int = 3) -> float | None:
    """浮点输入守卫（R3）：留空沿用当前值；非法输入重问后回落 default。"""
    for _ in range(tries):
        cur = "-" if default is None else default
        raw = input(f"{prompt}（当前 {cur}，直接回车沿用）: ").strip()
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            print(f"  ⚠️ 无法解析为数字：{raw!r}，请重新输入")
    print(f"  ⚠️ 连续 {tries} 次输入非法，沿用当前值 {default}")
    return default


def _set_env(key: str, value: str) -> bool:
    """改写 .env 中某个 KEY=value 行（不存在则追加），返回是否成功。

    委托 config.set_env_value（面板「背驰灵敏度」控件复用同一实现，
    保证 CLI 与面板行为一致）。这不会影响已运行进程（需重启 python main.py 才生效）。
    """
    return config.set_env_value(key, value)


# ================================================================ 查看：状态
def cmd_status() -> None:
    """查看监控进程状态 + WS 连接 + 引擎状态（对应面板「后台运行监测」+ 头部指标）。"""
    _divider("后台运行监测")
    health = storage.get_monitor_health()
    if health is None:
        print("监控进程尚未启动或未写入健康状态。")
    else:
        ws = health.get("ws_status", "") or "unknown"
        # P1-4（2026-09-17 审计修复）：存活性判定此前是 CLI 自算
        # （`age <= config.MONITOR_STALE_SECONDS`，900s），而面板与 bgctl 走
        # `proc_watchdog.diagnose()`（ALIVE_STALE_SECONDS=30s）——三入口口径差
        # 15 分钟，进程死后 CLI 最长 15 分钟仍显示「🟢 运行中」。
        # 更糟的是旧代码解析心跳异常时 `age = 0` → 判为「运行中」，而 diagnose
        # 对同一情形判 LOST_DEAD_PID。这里统一改为调用 diagnose。
        from proc_watchdog import MonitorState, diagnose

        state, reason = diagnose(health)
        alive = state in (MonitorState.RUNNING, MonitorState.NETWORK_ISSUE)
        hb_raw = health.get("last_heartbeat")
        age = None
        if hb_raw:
            from datetime import datetime
            try:
                age = int((storage.utcnow_naive() - datetime.strptime(
                    hb_raw, "%Y-%m-%d %H:%M:%S")).total_seconds())
            except Exception:  # noqa: BLE001
                age = None
        print(f"  进程状态 : {'🟢 运行中' if alive else '🔴 已失联'}"
              f"  ({state.value})  PID {health.get('pid')}")
        print(f"  WS 连接  : {_WS_CN.get(ws, ws)}")
        print(f"  心跳年龄 : {f'{age}s' if age is not None else '未知'}"
              + ("" if alive else f"（{reason}）"))
        if health.get("error_flag"):
            print(f"  异常信息 : {health.get('error_message', '')[:80]}")
        print(f"  诊断说明 : {reason}")
        print(f"  启动时间 : {health.get('started_at')}")

    _divider("引擎状态（最近一次心跳落库）")
    rows = storage.query_status()
    if not rows:
        print("暂无引擎状态记录。可先运行 python main.py 启动监控。")
    for r in rows:
        print(f"  {r['symbol']} @ {r['interval']} | K线 {r['bars']} | "
              f"笔 {r['bi_count']} | 有效中枢 {r['valid_zs_count']} | "
              f"价 {r['price']:.4f} | 最后K线 {r['last_bar_dt']}")

    _divider("监控交易对")
    _lines = _monitor_lines()
    if not _lines:
        print(f"  尚未配置监控交易对，监控进程回退到 {config.SYMBOL}。")
    for _ln in _lines:
        print(f"  {_ln}")
    _n_sym = len(storage.list_monitor_symbols())
    _n_en_sym = len(storage.get_enabled_monitor_symbols())
    _n_pair = len(storage.get_enabled_interval_targets())
    print(f"  共 {_n_sym}/{config.MAX_MONITOR_SYMBOLS} 个品种（启用 {_n_en_sym} 个）"
          f"；生效监控组合 {_n_pair} 个")


# ================================================================ 查看：信号
def cmd_signals(symbol: str | None = None, limit: int = 30) -> None:
    """查看历史信号（对应面板「历史信号」tab）。"""
    _divider(f"历史信号（最近 {limit} 条）")
    rows = storage.query_signals(symbol=symbol, limit=limit)
    if not rows:
        print("暂无信号记录。可运行 python main.py --scan 回放生成，或启动实时监控等待信号。")
        return
    for r in rows:
        t = r["div_type"]
        type_cn = _TYPE_CN.get(t, t)
        level_cn = _LEVEL_CN.get(r.get("div_level", ""), r.get("div_level", ""))
        push = "已推送" if r.get("pushed") else "未推送"
        print(
            f"  {r['bar_dt']} | {type_cn:5s} | {level_cn:5s} | "
            f"价 {r['price']:.4f} | 中枢 {r.get('zs_zd')}~{r.get('zs_zg')} | "
            f"面积比 {r.get('ratio')} | {push} | {r.get('source')}"
        )


# ================================================================ 配置：预警
def cmd_alerts() -> None:
    """查看/编辑价格预警设置（对应面板「价格预警设置」）。"""
    s = storage.get_alert_settings()
    _divider("价格预警设置（当前）")
    _print_alert_settings(s)

    if not _confirm("\n是否修改预警设置？", default=False):
        return

    enabled = _confirm("启用预警", default=bool(s.get("enabled", 1)))
    mode = input(
        f"触发方式 [price/divergence/both]（当前 {s.get('trigger_mode', 'price')}）: "
    ).strip().lower() or s.get("trigger_mode", "price")
    if mode not in ("price", "divergence", "both"):
        mode = "price"
    buy1 = _confirm("一买（第一类买点）触发", default=bool(s.get("buy1_alert", 0)))
    sell1 = _confirm("一卖（第一类卖点）触发", default=bool(s.get("sell1_alert", 0)))
    div_a = _confirm("进入背驰段触发", default=bool(s.get("div_alert", 1)))
    buy3 = _confirm("三买（第三类买点）触发", default=bool(s.get("buy3_alert", 1)))
    sell3 = _confirm("三卖（第三类卖点）触发", default=bool(s.get("sell3_alert", 1)))
    # 2026-10-07 补列：二买/二卖此前无开关（始终推送），与面板/bgctl 同步补齐
    buy2 = _confirm("二买（第二类买点）触发", default=bool(s.get("buy2_alert", 0)))
    sell2 = _confirm("二卖（第二类卖点）触发", default=bool(s.get("sell2_alert", 0)))

    symbols = input(
        f"监控品种（逗号分隔，当前 {s.get('symbols') or ', '.join(storage.default_alert_symbols())}）: "
    ).strip() or s.get("symbols", "")

    tw = _confirm("限定每日生效区间", default=bool(s.get("time_window", 0)))
    start_hour = s.get("start_hour", "08:00") or "08:00"
    end_hour = s.get("end_hour", "22:00") or "22:00"
    tz = int(s.get("tz_offset", 8) or 8)
    if tw:
        start_hour = input(f"起始 HH:MM（当前 {start_hour}）: ").strip() or start_hour
        end_hour = input(f"结束 HH:MM（当前 {end_hour}）: ").strip() or end_hour
        tz = _ask_int("时区相对 UTC 小时", tz)

    above = below = None
    if mode in ("price", "both"):
        above = _ask_float("价格上破预警价（≥ 此价触发）", s.get("price_above"))
        below = _ask_float("价格下破预警价（≤ 此价触发）", s.get("price_below"))

    push_method = input(
        f"推送方式 [telegram/webhook]（当前 {'telegram' if (s.get('tg_token') or config.TELEGRAM_BOT_TOKEN) else 'webhook'}）: "
    ).strip().lower() or "telegram"
    # R1：切换渠道时**保留**另一渠道已存的配置（旧实现用空串覆盖，会静默清空凭据）
    tg_token = s.get("tg_token", "") or ""
    tg_chat_id = s.get("tg_chat_id", "") or ""
    webhook_url = s.get("webhook_url", "") or ""
    webhook_type = s.get("webhook_type", "generic") or "generic"
    if push_method == "telegram":
        # 2026-09-18（P1-8）：Token 用 getpass 录入，避免明文回显并残留在终端滚动缓冲
        tg_token = getpass.getpass(
            f"Bot Token（不回显；留空沿用 {'已存值' if tg_token else '.env'}）: "
        ).strip() or tg_token
        tg_chat_id = input(
            f"Chat ID（留空沿用 {tg_chat_id or config.TELEGRAM_CHAT_ID}）: "
        ).strip() or tg_chat_id
    else:
        webhook_url = input(
            f"Webhook URL（留空沿用 {'已存值' if webhook_url else '未配置'}）: "
        ).strip() or webhook_url
        webhook_type = input(
            f"渠道类型 [generic/wecom/dingtalk/feishu]（当前 {webhook_type}）: "
        ).strip() or webhook_type

    if push_method == "telegram" and tg_token and not storage.is_valid_bot_token(tg_token):
        print("❌ Bot Token 格式非法（应含冒号，形如 <id>:<secret>），已放弃本次保存。")
        return

    # R87：局部更新；写路径收口为命令文件，由 monitor 唯一写入 DB。
    import settings_cmd
    try:
        settings_cmd.submit({
            "enabled": enabled, "trigger_mode": mode, "buy1_alert": buy1,
            "sell1_alert": sell1, "div_alert": div_a, "buy3_alert": buy3,
            "sell3_alert": sell3,
            "buy2_alert": buy2, "sell2_alert": sell2,
            "symbols": symbols,
            "time_window": tw, "start_hour": start_hour, "end_hour": end_hour,
            "tz_offset": tz,
            "price_above": above, "price_below": below,
            "tg_token": tg_token, "tg_chat_id": tg_chat_id,
            "webhook_url": webhook_url, "webhook_type": webhook_type,
            "content_tpl": s.get("content_tpl", ""),
        }, source="cli")
    except settings_cmd.SettingsCommandError as exc:
        print(f"❌ 预警设置未保存：{exc}")
        return
    print("✅ 预警设置已保存")
    _push_config_change(
        f"价格预警设置更新：启用={enabled}，触发方式={mode}，"
        + f"一买={buy1} 一卖={sell1} 背驰段={div_a} 三买={buy3} 三卖={sell3}，"
        + f"品种={symbols or '默认'}")


def _push_config_change(action: str) -> None:
    """配置变更双通道通知（2026-09-11 生命周期推送）。失败只打印，不影响操作。"""
    try:
        from alert import push_notice_sync
        body = f"变更内容：{action}\n操作端：命令行 CLI"
        ok, desc = push_notice_sync("配置变更", body)
        if not ok:
            print(f"（配置变更通知未全部送达：{desc}）")
    except Exception as exc:  # noqa: BLE001
        print(f"（配置变更通知异常：{exc}）")


# P2-1：`_print_alert_settings` 已收敛到 settings_view.print_alert_settings（上方 import）。


# ================================================================ 配置：信息推送
def cmd_push() -> None:
    """信息推送管理（对应面板「信息推送」栏）。"""
    p = storage.get_push_settings()
    _divider("信息推送")
    print(f"  推送状态 : {'🟢 已开启' if p.get('enabled') else '⚪ 已关闭'}")
    print(f"  Bot      : {_secret(p.get('bot_token'))}")
    print(f"  Chat ID  : {_secret(p.get('chat_id'))}")

    if _confirm("\n切换推送开关？", default=False):
        new_state = not bool(p.get("enabled", 1))
        storage.save_push_settings(
            bot_token=p.get("bot_token", ""), chat_id=p.get("chat_id", ""),
            enabled=new_state,
        )
        print(f"✅ 推送已{'开启' if new_state else '关闭'}")

    if _confirm("修改 Bot Token / Chat ID？", default=False):
        token = getpass.getpass("Bot Token（不回显；留空用 .env）: ").strip()
        chat = input(f"Chat ID（留空用 .env，当前 {p.get('chat_id') or config.TELEGRAM_CHAT_ID}）: ").strip()
        if token and not storage.is_valid_bot_token(token):
            print("❌ Bot Token 格式非法，已放弃保存。")
        else:
            storage.save_push_settings(
                bot_token=token, chat_id=chat, enabled=bool(p.get("enabled", 1)),
            )
            print("✅ API 配置已保存")

    if _confirm("\n发送 Telegram 测试消息？", default=False):
        from alert import send_test_message
        ok, desc = send_test_message(
            "设置成功", token=None, chat_id=None, proxy=config.HTTP_PROXY or None,
        )
        print(("✅ " if ok else "❌ ") + desc)


# ================================================================ 配置：监控交易对
def _print_interval_help() -> None:
    print("  可选周期（币安 interval）:")
    print("    1m 3m 5m 15m 30m   （分钟级）")
    print("    1h 2h 4h 6h        （小时级）")
    print("    1d 1w 1M           （日/周/月级）")


def _pick_interval(prompt: str = "K线周期", current: str = "1h") -> str | None:
    """让用户从 12 个周期里选一个；直接回车沿用 current，输入非法则返回 None。"""
    raw = input(f"{prompt}（当前 {current}，直接回车沿用，可选 "
                f"{'/'.join(config.SUPPORTED_INTERVALS)}）: ").strip().lower()
    if not raw:
        return current
    if raw not in config.SUPPORTED_INTERVALS:
        print(f"❌ 无效周期「{raw}」，可选：{', '.join(config.SUPPORTED_INTERVALS)}")
        return None
    return raw


def _monitor_lines(numbered: bool = False) -> list[str]:
    """监控配置的展示行（品种 + **全部周期** + 启停）。

    2026-09-16：改读 describe_monitor_config()——旧实现读 monitor_symbols.interval
    （v7 兼容层单周期占位列），三周期配置下每个品种只显示 1 个周期。
    """
    lines = []
    for i, r in enumerate(storage.describe_monitor_config(), 1):
        ivs = "、".join(iv + ("(停)" if iv in r["disabled_intervals"] else "")
                       for iv in r["intervals"]) or "（未配置周期）"
        prefix = f"[{i}] " if numbered else ""
        lines.append(f"{prefix}{r['symbol']} @ {ivs}  "
                     f"[{'启用' if r['enabled'] else '停用'}]")
    return lines


def cmd_monitors() -> None:
    """监控交易对管理（对应面板「监控交易对」栏）。"""
    while True:
        monitors = storage.list_monitor_symbols()
        _divider(f"监控交易对（{len(monitors)}/{config.MAX_MONITOR_SYMBOLS} 品种 · "
                 f"{len(storage.get_enabled_interval_targets())} 个监控组合）")
        if not monitors:
            print(f"  尚未配置，监控进程回退到 {config.SYMBOL}。")
        for _ln in _monitor_lines(numbered=True):
            print(f"  {_ln}")

        print("\n  a) 添加交易对    t) 切换启停    d) 移除")
        print("  b) 批量为全部品种添加/移除一个周期")
        print("  i) 设置默认K线周期（.env INTERVAL，不改动已配周期）")
        print("  0) 返回")
        choice = input("\n请选择: ").strip().lower()

        if choice == "0":
            return
        if choice == "a":
            sym = input("交易对（如 ETHUSDT，自动大写）: ").strip().upper()
            if not sym:
                print("未输入。")
                continue
            existing = {m["symbol"] for m in monitors}
            if sym in existing:
                print(f"{sym} 已在监控列表。")
            elif len(monitors) >= config.MAX_MONITOR_SYMBOLS:
                print(f"❌ 已达上限 {config.MAX_MONITOR_SYMBOLS} 个，无法再添加。")
            else:
                # 新增品种以默认周期起步（单周期），随后可用 [b] 或面板加周期形成多周期共振。
                # 2026-09-16 更正：Phase 0 后监控进程按 (symbol, interval) 组合订阅，
                # 旧注释「始终以全局 INTERVAL 订阅、单品种周期会被忽略」已不成立。
                storage.upsert_monitor_symbol(sym, config.INTERVAL, enabled=True)
                print(f"✅ 已添加 {sym} @ {config.INTERVAL}（监控进程热加载生效）")
                _push_config_change(f"新增监控品种 {sym} @ {config.INTERVAL}")
        elif choice == "t":
            idx = input("输入序号: ").strip()
            if idx.isdigit() and 1 <= int(idx) <= len(monitors):
                m = monitors[int(idx) - 1]
                new = not bool(m["enabled"])
                storage.set_monitor_symbol_enabled(m["symbol"], new)
                print(f"✅ {m['symbol']} 已{'启用' if new else '停用'}（需重启监控进程生效）")
                _push_config_change(f"{m['symbol']} 已{'启用' if new else '停用'}")
            else:
                print("序号无效。")
        elif choice == "b":
            iv = _pick_interval("批量周期", config.INTERVAL)
            if iv is None:
                continue
            print("  1) 为全部品种添加该周期    2) 从全部品种移除该周期")
            _op_raw = input("请选择 [1/2]: ").strip()
            if _op_raw not in ("1", "2"):
                print("无效选择。")
                continue
            _op = "add" if _op_raw == "1" else "remove"
            _res = storage.bulk_monitor_interval(iv, op=_op)
            if _res.get("error"):
                print(f"❌ 批量操作失败：{_res['error']}")
                continue
            _n = len(_res["changed"])
            _extra = ""
            if _res["over_cap"]:
                _extra += f"，{len(_res['over_cap'])} 个品种已达周期上限被跳过"
            if _res["skipped"]:
                _extra += f"，{len(_res['skipped'])} 个品种无需变更"
            print(f"✅ 已{'添加' if _op == 'add' else '移除'}周期 {iv}"
                  f"（{_n} 个品种）{_extra}")
            _push_config_change(
                f"批量{'添加' if _op == 'add' else '移除'}周期 {iv}（{_n} 个品种）")
        elif choice == "i":
            iv = _pick_interval("默认K线周期（.env INTERVAL）", config.INTERVAL)
            if iv is None:
                continue
            _set_env("INTERVAL", iv)
            print(f"✅ 默认K线周期已改为 {iv}（仅影响新建品种的起步周期，"
                  "已配品种的周期不变；需重启面板/监控进程生效）")
            _push_config_change(f"默认K线周期改为 {iv}")
        elif choice == "d":
            idx = input("输入序号: ").strip()
            if idx.isdigit() and 1 <= int(idx) <= len(monitors):
                m = monitors[int(idx) - 1]
                if _confirm(f"确认移除 {m['symbol']}？", default=False):
                    storage.remove_monitor_symbol(m["symbol"])
                    print(f"✅ 已移除 {m['symbol']}")
                    _push_config_change(f"移除监控品种 {m['symbol']}")
            else:
                print("序号无效。")


# ================================================================ 配置：背驰灵敏度
def cmd_sensitivity() -> None:
    """背驰灵敏度（对应面板「背驰灵敏度」）。"""
    _divider("背驰灵敏度")
    print(f"  当前背驰段面积比阈值 DIV_AREA_RATIO = {config.DIV_AREA_RATIO:.2f}")
    print("  说明：背驰段状态机阈值——离开段力度/进入段力度（同向MACD面积比）：")
    print("        ratio <  阈值 → 进入/保持背驰段；ratio >= 阈值 → 脱离背驰段。")
    print("        越小越严格、信号越少越准；趋势前提（中枢数）由 TREND_MIN_ZS_COUNT 控制。")
    print("  建议区间 0.6~1.0；需在 .env 修改后重启监控进程生效。")
    if _confirm("\n是否在 .env 中修改该值？", default=False):
        val = input("新阈值（0.3~1.0）: ").strip()
        try:
            v = float(val)
            if not 0.3 <= v <= 1.0:
                print("❌ 阈值须在 0.3~1.0 之间。")
                return
        except ValueError:
            print("❌ 无效数值。")
            return
        _set_env("DIV_AREA_RATIO", f"{v}")
        print(f"✅ 已写入 DIV_AREA_RATIO={v}，重启监控进程（python main.py）后生效。")
        _push_config_change(f"背驰面积比阈值 DIV_AREA_RATIO → {v}")


# ================================================================ 数据源/配置
def cmd_config() -> None:
    """查看数据源与关键配置（对应面板底部 caption + 配置项速查）。"""
    _divider("数据源与关键配置")
    print(f"  市场类型  : {config.MARKET_TYPE}")
    print(f"  检索域    : {config.universe_label()}")
    print(f"  REST      : {config.rest_base()}")
    print(f"  WS        : {config.ws_base()}")
    # 2026-09-18：代理可能带 user:pass@ 凭据，必须过 mask_url 再打印
    print(f"  代理      : {config.mask_url(config.HTTP_PROXY) if config.HTTP_PROXY else '无'}")
    print(f"  数据库    : {config.DB_PATH}")
    print(f"  标的快照  : {config.SYMBOL_SNAPSHOT}")
    print(f"  默认币对  : {config.SYMBOL}（面板默认 {config.DEFAULT_SYMBOL}）")
    print(f"  全局周期  : {config.INTERVAL}")
    print(f"  力度阈值  : DIV_AREA_RATIO={config.DIV_AREA_RATIO}"
          f"（趋势前提 TREND_MIN_ZS_COUNT={config.TREND_MIN_ZS_COUNT}）")
    print(f"  Telegram  : token={_secret(config.TELEGRAM_BOT_TOKEN)} "
          f"chat_id={_secret(config.TELEGRAM_CHAT_ID)}")

    _divider("监控品种与K线周期（monitor_intervals 表）")
    _lines = _monitor_lines()
    if not _lines:
        print(f"  尚未配置，监控进程回退到 {config.SYMBOL} @ {config.INTERVAL}。")
    for _ln in _lines:
        print(f"  {_ln}")
    print(f"  生效监控组合：{len(storage.get_enabled_interval_targets())} 个")
    print("  修改：python cli.py monitor（或菜单 [5]）")


# ================================================================ 测试消息
def cmd_test_msg() -> None:
    """发送 Telegram 测试消息。"""
    from alert import send_test_message
    text = input("消息内容（默认「设置成功」）: ").strip() or "设置成功"
    ok, desc = send_test_message(text, proxy=config.HTTP_PROXY or None)
    print(("✅ " if ok else "❌ ") + desc)


# ================================================================ 回放自检
def cmd_scan(limit: int | None = None) -> None:
    """历史回放自检（等价 python main.py --scan）。"""
    import main
    config.validate_config()
    main.run_scan(limit or config.HISTORY_LIMIT)


# ================================================================ 主菜单
def show_main_menu() -> None:
    clear_screen()
    print("=" * 58)
    print("           行情检测 —— 命令行面板")
    print("=" * 58)
    print("  [1] 查看监控状态 / WS 连接 / 引擎状态")
    print("  [2] 查看历史信号")
    print("  [3] 价格预警设置（触发方式/一买/品种/时间窗/阈值/推送）")
    print("  [4] 信息推送管理（开关/Token/Chat ID/测试消息）")
    print("  [5] 监控设置（品种增删启停 + K线级别，上限 5）")
    print("  [6] 背驰灵敏度（力度衰减阈值）")
    print("  [7] 数据源与关键配置")
    print("  [8] 发送 Telegram 测试消息")
    print("  [9] 历史回放自检（等价 main.py --scan）")
    print("  [0] 退出")
    print("=" * 58)


_ACTIONS = {
    "1": cmd_status,
    "2": lambda: cmd_signals(),
    "3": cmd_alerts,
    "4": cmd_push,
    "5": cmd_monitors,
    "6": cmd_sensitivity,
    "7": cmd_config,
    "8": cmd_test_msg,
    "9": lambda: cmd_scan(),
}


def main() -> None:
    storage.init_db()
    # 支持子命令直接调用（无需进菜单）
    if len(sys.argv) > 1:
        sub = sys.argv[1]
        direct = {
            "status": cmd_status,
            "signals": lambda: cmd_signals(limit=50),
            "alerts": cmd_alerts,
            "push": cmd_push,
            "monitors": cmd_monitors,
            "monitor": cmd_monitors,      # 别名
            "settings": cmd_monitors,     # 别名（监控品种 + K线级别）
            "config": cmd_config,
            "test-msg": cmd_test_msg,
            # 2026-09-18（P2-13）：脏参数（非数字）不再抛栈回溯，按「未指定」处理
            "scan": lambda: cmd_scan(_to_int(sys.argv[2])
                                     if len(sys.argv) > 2 else None),
            "sensitivity": cmd_sensitivity,
        }
        if sub in ("-h", "--help", "help"):
            print(__doc__)
            print("子命令: " + ", ".join(direct))
            return
        fn = direct.get(sub)
        if fn is None:
            print(f"未知子命令: {sub}")
            print("可用: " + ", ".join(direct))
            sys.exit(1)
        fn()
        return

    while True:
        show_main_menu()
        try:
            choice = input("请输入编号后回车: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice == "0":
            return
        action = _ACTIONS.get(choice)
        if action is None:
            print("无效输入，请重新选择")
            continue
        try:
            action()
        except KeyboardInterrupt:
            print("\n已取消。")
        input("\n按回车返回菜单...")


if __name__ == "__main__":
    main()
