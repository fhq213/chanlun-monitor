"""🖥 运维 Tab（T3-1，从 web.py 侧栏「监控交易对」+「后台运行监测」抽出）。

内容：监控进程状态与控制（启动/停止/重启/看门狗/测试）+ 监控交易对管理
（增删改启停/周期）+ 操作审计日志（I8/S5 新增，追溯设置变更与进程启停）。
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import pandas as pd
import streamlit as st

import config
import storage
import theme
from panels import actions, common
from panels.data import load_symbol_infos
from proc_watchdog import MonitorState
from web_utils import esc


def render() -> None:
    """🖥 运维 Tab 入口。"""
    sub_proc, sub_syms, sub_audit = st.tabs(
        ["🖥 后台运行监测", "🪙 监控交易对", "📜 操作审计"], key="ops_subtabs")
    with sub_proc:
        _render_process_control()
    with sub_syms:
        _render_monitor_symbols()
    with sub_audit:
        _render_audit_log()


_MONITOR_SOURCES = ("main.py", "chanlun_engine.py",
                    "data_feed.py", "price_alert.py", "alert.py", "notifier.py",
                    "storage.py", "config.py", "chart.py")


def _git_head_ts() -> float | None:
    """最近一次提交时间（epoch 秒）；无 git / 超时 / 不是仓库一律返回 None。"""
    import subprocess

    try:
        out = subprocess.run(["git", "log", "-1", "--format=%ct"],
                             cwd=config.BASE_DIR, capture_output=True,
                             text=True, timeout=5)
    except Exception:  # noqa: BLE001  # 面板绝不能因为环境没 git 就报错
        return None
    if out.returncode == 0 and out.stdout.strip().isdigit():
        return float(out.stdout.strip())
    return None


def _mtime_head_ts() -> tuple[float, str]:
    """监控进程会用到的源码里最新的 mtime（不含 panels/：那属于面板进程）。"""
    latest, name = 0.0, ""
    for f in _MONITOR_SOURCES:
        path = os.path.join(config.BASE_DIR, f)
        if os.path.exists(path) and os.path.getmtime(path) > latest:
            latest, name = os.path.getmtime(path), f
    return (latest, f"{name} 的最后修改" if latest else "未知")


@st.cache_data(ttl=30, show_spinner=False)
def _last_code_change_ts() -> tuple[float, str]:
    """源码最近变更时间（epoch 秒）+ 依据来源：优先 git 提交，取不到退回文件 mtime。"""
    ts = _git_head_ts()
    if ts:
        return ts, "最近一次提交"
    return _mtime_head_ts()


def _code_staleness_hint(snap: dict, alive: bool) -> None:
    """进程跑的是不是旧代码——改了 main.py/引擎却不重启，是最容易误判"改动没生效"的坑。"""
    if not alive or not snap.get("started_at"):
        return
    try:
        started = datetime.strptime(snap["started_at"], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return
    code_ts, src = _last_code_change_ts()
    if not code_ts:
        return
    started_ts = started.replace(tzinfo=timezone.utc).timestamp()
    if started_ts >= code_ts:
        return
    stale_min = int((code_ts - started_ts) // 60)
    st.warning(
        f"⚠️ 运行中的监控进程（PID {snap.get('pid')}）启动于 "
        f"{snap['started_at']} UTC，**早于{src}**（约 {stale_min} 分钟前）"
        f"—— 代码改动尚未生效（推送判据、监控列表热加载、信号计算都还是旧逻辑），"
        f"请点下方「🔄 重启监控进程」。")


def _engine_lock_hint() -> None:
    """P0-2 兜底开关被拉下时要看得见——否则运维以为自己关的是个无害的日志开关。"""
    if getattr(config, "ENGINE_LOCK", True):
        return
    st.warning(
        "⚠️ **引擎结构锁已关闭**（`ENGINE_LOCK=0`）：现在跑的是加锁前的旧行为 —— "
        "WebSocket 线程改写K线/笔/中枢与心跳线程读同一批结构**不再互斥**，"
        "可能偶发地用旧结构判信号（漏报且不可复现）。"
        "该开关只用于死锁应急，排查完成后请改回 `ENGINE_LOCK=1` 并重启监控进程。")


# ---------------------------------------------------------------- 后台运行监测
def _render_process_control() -> None:
    snap = common.monitor_snapshot()
    state = snap["state"]
    alive = state in common.ALIVE_STATES

    if state is MonitorState.NEVER_STARTED:
        st.caption("监控进程尚未启动或未写入健康状态。")
    else:
        status_txt = {
            MonitorState.RUNNING: "🟢 运行中",
            MonitorState.NETWORK_ISSUE: "🟡 运行中（WS 异常，重连中）",
            MonitorState.STOPPED: "⏹ 已停止",
            MonitorState.LOST_DEAD_PID: "🔴 已失联（进程已退出）",
            MonitorState.LOST_HUNG: "🔴 已失联（疑似卡死）",
            MonitorState.STALE_DATA: "⚪ 未启动（历史残留数据）",
        }.get(state, "❓ 未知")
        ws = snap["ws"]
        if alive:
            ws_display = common.ws_label(ws)
        elif state is MonitorState.STALE_DATA:
            ws_display = "—（历史残留，非当前进程）"
        else:
            # 进程已失联：DB 里的 ws_status 只是死进程的残留值，
            # 绝不能再显示「✅ 已连接」误导排查（2026-09-09 实测踩坑）。
            ws_display = ("⏹ 已停止" if ws == "stopped"
                          else "❓ 未知（进程失联，此为残留状态）")
        age = snap["age"]
        age_txt = f"{int(age)}s" if age is not None else "—"
        if (not alive and state is not MonitorState.STOPPED
                and state is not MonitorState.STALE_DATA and age is not None):
            age_txt += "（超时）"
        st.markdown(
            f"**进程状态**：{status_txt}\n\n"
            f"**WS 连接**：{ws_display}\n\n"
            f"**心跳年龄**：{age_txt}"
        )
        if snap.get("error_flag"):
            st.error(f"异常：{snap['error_message'][:80]}")
        if snap.get("pid") is not None:
            st.caption(f"PID {snap['pid']} · 启动 {snap['started_at']}")
        if state is MonitorState.STOPPED:
            st.caption("监控进程此前被正常退出（手动停止 / 关机）。")
        elif state is MonitorState.STALE_DATA:
            st.caption(snap["detail"])
        elif state in (MonitorState.LOST_DEAD_PID, MonitorState.LOST_HUNG):
            st.caption(snap["detail"])
            st.caption("心跳超时：进程可能已崩溃或被强制结束，"
                       "详情见 logs/monitor.log 末尾。")

    _code_staleness_hint(snap, alive)
    _engine_lock_hint()

    # ---- 进程控制按钮（P2-2 停止/重启 + P0-3 单实例软检查）----
    # 2026-09-18（全栈审查 P1-9）三处改动：
    #   ① 启动不再无条件报成功 —— 改用 process_ctl 的真实返回值
    #      （单实例锁占用 / 解释器缺失时界面此前会谎报"已拉起"）；
    #   ② 停止加**二次确认** —— 一键停掉正在推送的监控，代价过高；
    #   ③ 重启改后台线程 —— 原实现在脚本线程 sleep 轮询最长 20s，整页冻结。
    c_start, c_stop = st.columns(2)
    with c_start:
        if st.button("▶ 启动", key="btn_start_monitor", use_container_width=True,
                     disabled=alive, help="监控进程已在运行时灰显"):
            ok, desc = actions.launch_monitor_process()
            (st.success if ok else st.error)(desc)
    with c_stop:
        if st.button("⏹ 停止", key="btn_stop_monitor", use_container_width=True,
                     disabled=not alive, help="发送停止信号，监控进程优雅退出"):
            st.session_state["_confirm_stop_monitor"] = True
        if st.session_state.get("_confirm_stop_monitor"):
            st.warning("确认停止监控进程？停止后所有预警将不再推送。")
            _cy, _cn = st.columns(2)
            with _cy:
                if st.button("✅ 确认停止", key="btn_stop_confirm",
                             use_container_width=True):
                    st.session_state.pop("_confirm_stop_monitor", None)
                    storage.request_monitor_stop()
                    storage.log_audit("stop_monitor", target="main.py",
                                      source="panel")
                    ok, desc = actions.push_status_message("⏹ 监控已手动结束")
                    st.success("已发送停止信号，进程将在数秒内退出。")
                    st.caption("已推送「监控已手动结束」" if ok
                               else f"推送「监控已手动结束」失败：{desc}")
            with _cn:
                if st.button("↩ 取消", key="btn_stop_cancel",
                             use_container_width=True):
                    st.session_state.pop("_confirm_stop_monitor", None)
                    st.rerun()

    # 重启：后台线程完成「发停止信号 → 等旧进程退出 → 拉起」，页面立即可用
    if st.button("🔄 重启监控进程", key="btn_restart_monitor",
                 use_container_width=True, disabled=actions.restart_running()):
        actions.restart_monitor_async()
        st.rerun()
    if actions.restart_running():
        st.info("重启中：已发送停止信号，正在等待旧进程退出后自动拉起。"
                "页面可正常操作，稍后点「立即刷新」查看结果。")
    else:
        _rs = actions.restart_status()
        if _rs is not None:
            (st.success if _rs["ok"] else st.error)(_rs["msg"])

    # ---- 测试按键 + 看门狗 ----
    c_test, c_wd = st.columns(2)
    with c_test:
        if st.button("📤 测试运行状态", key="btn_test_running",
                     use_container_width=True,
                     help="系统正常运行时向 Telegram 推送「系统正常运行」；"
                          "已断连则直接在界面提示「系统已停止监控」"):
            if alive:
                ok, desc = actions.push_status_message("✅ 系统正常运行")
                if ok:
                    st.success("已推送「系统正常运行」")
                else:
                    st.error(f"推送失败：{desc}")
            else:
                st.warning("系统已停止监控")
    with c_wd:
        if st.button("🐕 启动看门狗", key="btn_start_watchdog",
                     use_container_width=True,
                     help="常驻守护监控进程：失联时自动重启并推送告警（见 proc_watchdog.py）"):
            ok, desc = actions.launch_watchdog()
            (st.success if ok else st.error)(desc)


def _sync_hint() -> str:
    """改动生效方式的统一措辞（热加载开/关两种）。"""
    if int(config.MONITOR_SYNC_SECONDS) > 0:
        return f"约 {config.MONITOR_SYNC_SECONDS} 秒内自动生效，无需重启"
    return "需重启监控进程生效（热加载已由 MONITOR_SYNC_SECONDS<=0 关闭）"


def _monitor_live_state() -> dict[str, dict]:
    """symbol → 监控进程**实际**在跑的引擎状态行（engine_status 由心跳每轮落库）。

    用来区分「表里配了」与「进程真的在跑」：只看配置表会让用户以为加了就生效。
    新鲜度阈值取 3 个心跳周期（心跳里会 save_status），超过即视为未在跑。
    """
    out: dict[str, dict] = {}
    try:
        rows = storage.query_status()
    except Exception:  # noqa: BLE001  # 库不可读时退回"未知"，不影响面板其余部分
        return out
    now = storage.utcnow_naive()
    fresh_sec = max(120, 3 * int(config.HEARTBEAT_SECONDS))
    for r in rows:
        age: float | None = None
        upd = r.get("updated_at")
        if upd:
            try:
                age = (now - datetime.strptime(
                    str(upd), "%Y-%m-%d %H:%M:%S")).total_seconds()
            except ValueError:
                age = None
        r["_age"] = age
        r["_fresh"] = age is not None and age <= fresh_sec
        cur = out.get(r["symbol"])
        # 同标的可能残留旧周期行：优先取"仍在刷新"的那条
        if cur is None or (r["_fresh"] and not cur["_fresh"]):
            out[r["symbol"]] = r
    return out


def _known_symbols() -> set[str] | None:
    """当前检索域的可交易代码集合；拿不到可信列表时返回 None（跳过存在性校验）。

    返回 None 的两种情形都必须放行：列表拉取失败会退化到只剩当前标的，
    此时若照常校验会把所有合法新增都判成"不存在"，在离线/代理受限环境里等于锁死面板。
    """
    try:
        infos = load_symbol_infos()
    except Exception:  # noqa: BLE001
        return None
    if len(infos) <= 1:
        return None
    return {i.symbol for i in infos}


_BADGE_CSS = ("display:inline-block;padding:1px 8px;border-radius:10px;"
              "font-size:12px;border:1px solid {color};color:{color}")


def _status_badge(interval: str, enabled: bool,
                  live: dict | None, dark: bool = False) -> str:
    """一行的运行态徽章：配置是一回事，进程真在跑才是另一回事。

    dark=True 走徽章暗色变体（亮底那套在深卡底上对比不足）。
    """
    ok, warn, idle = theme.badge_colors(dark)
    if not enabled:
        color, text = idle, "⚪ 已停用（不会订阅）"
    elif live is None:
        color = warn
        text = f"⏳ 待生效 · {_sync_hint()}"
    elif live.get("interval") != interval:
        color = warn
        text = f"🔄 周期切换中 · 进程仍在 {esc(str(live.get('interval')))}"
    elif not live.get("_fresh"):
        age = live.get("_age")
        color = theme.up_down(dark)[0]
        text = ("⚠️ 未在运行 · 状态已 "
                + (f"{int(age // 60)} 分钟未更新" if age is not None else "过期")
                + "，请看「后台运行监测」")
    else:
        color = ok
        bits = [f"🟢 监控中 · 最后K线 {esc(str(live.get('last_bar_dt') or '-'))}"]
        price = live.get("price")
        if isinstance(price, (int, float)):
            bits.append(f"价 {price:.6g}")
        bars = live.get("bars")
        if isinstance(bars, int):
            bits.append(f"{bars} 根")
        text = " · ".join(bits)
    return f'<span style="{_BADGE_CSS.format(color=color)}">{text}</span>'


def _plan_slot_change(sym: str, old: str, new: str, existing: list[str]):
    """三槽位表格里，一个周期槽的值从 old 变到 new 时应执行的动作。

    纯函数（不碰 storage/st），返回 (action, detail)：
      none / remove(old) / add(new) / rename(old,new) / dup(new) / cap(new)
    """
    if new == old:
        return ("none", None)
    if new == "":
        return ("remove", old)
    others = [c for c in existing if c != old]
    if new in others:
        return ("dup", new)
    if old == "":
        cap = int(getattr(config, "MAX_INTERVALS_PER_SYMBOL", 3))
        if cap > 0 and len(existing) >= cap:
            return ("cap", new)
        return ("add", new)
    return ("rename", (old, new))


def _monitor_symbol_badge(master_en: bool, iv_rows: list[dict],
                          live: dict | None, dark: bool = False) -> str:
    """多周期品种的运行态徽章（多周期版 _status_badge：不再按单周期比对「切换中」）。"""
    ok, warn, idle = theme.badge_colors(dark)
    if not master_en:
        return (f'<span style="{_BADGE_CSS.format(color=idle)}">'
                "⚪ 已停用（不会订阅）</span>")
    enabled = [r for r in iv_rows if r.get("enabled")]
    if not enabled:
        return (f'<span style="{_BADGE_CSS.format(color=warn)}">'
                "⏳ 无启用周期 · 待配置</span>")
    if live is None:
        return (f'<span style="{_BADGE_CSS.format(color=warn)}">'
                f"⏳ 待生效 · {_sync_hint()}</span>")
    if not live.get("_fresh"):
        age = live.get("_age")
        text = ("⚠️ 未在运行 · 状态已 "
                + (f"{int(age // 60)} 分钟未更新" if age is not None else "过期")
                + "，请看「后台运行监测」")
        return f'<span style="{_BADGE_CSS.format(color=theme.up_down(dark)[0])}">{text}</span>'
    bits = [f"🟢 监控中 · {len(enabled)} 个周期"
            f"（{esc(str(live.get('interval') or '-'))} 最近更新）"]
    p = live.get("price")
    if isinstance(p, (int, float)):
        bits.append(f"价 {p:.6g}")
    return (f'<span style="{_BADGE_CSS.format(color=ok)}">'
            + " · ".join(bits) + "</span>")


# ---------------------------------------------------------------- 监控交易对
def _apply_slot_diff(sym: str, old_slots: list[str],
                     new_slots: list[str]) -> tuple[list[str], list[str]]:
    """把三槽的「草稿值」相对「原始值」的差异一次性落到 storage（**不推送**）。

    返回 (成功动作文案, 失败动作文案)。逐槽对齐、用**动态当前集合**做 dup/cap
    校验，复用 `_plan_slot_change` 的判定；rename 走 `rename_monitor_interval`
    原地改名以保持槽位顺序（避免又出现「第一栏改 30m 跑到第三栏」）。
    """
    ok: list[str] = []
    err: list[str] = []
    cur = [s for s in old_slots if s]          # 当前已配置周期（随操作动态更新）
    for i in range(3):
        old = old_slots[i] if i < len(old_slots) else ""
        new = new_slots[i] if i < len(new_slots) else ""
        act, det = _plan_slot_change(sym, old, new, cur)
        if act == "none":
            continue
        if act == "remove":
            storage.remove_monitor_interval(sym, det)
            if det in cur:
                cur.remove(det)
            ok.append(f"移除周期 {det}")
        elif act == "dup":
            err.append(f"{sym} 周期 {det} 重复，未提交")
        elif act == "cap":
            err.append(f"{sym} 超过每品种周期上限，{det} 未提交")
        elif act == "add":
            if storage.upsert_monitor_interval(sym, det, enabled=True):
                cur.append(det)
                ok.append(f"新增周期 {det}")
            else:
                err.append(f"{sym} 新增周期 {det} 失败")
        elif act == "rename":
            o, n = det
            if storage.rename_monitor_interval(sym, o, n):
                cur = [n if c == o else c for c in cur]
                ok.append(f"周期 {o} → {n}")
            else:
                err.append(f"{sym} 周期 {o} → {n} 失败")
    return ok, err


def _clear_monitor_draft(ss, mon_syms) -> None:
    """提交/放弃后清空草稿：删编辑框的 widget key（下次渲染用 storage 原始值重建）
    并清空增删/批量 pending。

    关键：widget key（selectbox/toggle）承载草稿值；不删的话，提交（尤其部分失败）
    之后 session_state 里的旧草稿值会继续盖过 storage 的新值，导致面板永远显示
    "未提交"或与实际配置不一致。
    """
    for r in mon_syms:
        sym = r["symbol"]
        ss.pop(f"mon_toggle_{sym}", None)
        for i in range(3):
            ss.pop(f"mon_iv_{sym}_{i}", None)
            ss.pop(f"mon_en_{sym}_{i}", None)
    ss["mon_add_pending"] = {}
    ss["mon_del_pending"] = set()
    ss["mon_bulk_pending"] = None


def _render_monitor_symbols() -> None:
    """多交易对监控：最多 MAX_MONITOR_SYMBOLS（默认 10）个，各自独立启停 + 独立周期。

    持久化在 monitor_symbols 表；监控进程按 `MONITOR_SYNC_SECONDS` 轮询该表并自动
    增删引擎、按周期重组 WebSocket 订阅，**面板改完不用重启进程**。
    上限有三处把关：这里（禁用按钮 + 提示）、存储层 upsert（硬闸门）、监控进程
    读取时再截断一次（防手工改库绕过）。
    """
    _mon_syms = storage.list_monitor_symbols()
    _mon_set = {r["symbol"] for r in _mon_syms}
    live = _monitor_live_state()
    _dark = bool(common.theme_colors().get("dark"))
    cap = int(config.MAX_MONITOR_SYMBOLS)
    full = cap > 0 and len(_mon_syms) >= cap

    # 一次性提交反馈：确认提交后 st.rerun() 会清掉当轮的 success/error，
    # 所以把结果暂存到 session_state，在这里展示一次后即清除（跨 rerun 可见）。
    _fb = st.session_state.pop("mon_last_feedback", None)
    if _fb:
        if _fb.get("err"):
            st.error("部分修改未提交：\n" + "\n".join(f"· {e}" for e in _fb["err"]))
        if _fb.get("ok"):
            st.success(f"已提交 {len(_fb['ok'])} 项修改：\n"
                       + "\n".join(f"· {x}" for x in _fb["ok"]))

    _hint = _sync_hint()
    st.markdown(
        f"同时监控 **最多 {cap} 个**交易对，每个可独立启用/停用，"
        f"并配置**最多 {config.MAX_INTERVALS_PER_SYMBOL} 个K线周期**（多周期共振）。"
        f"下方编辑**先暂存为草稿**，点「✅ 确认提交」才一次性写入并推送；"
        f"「↩ 放弃修改」可撤销所有未提交的改动。"
    )
    st.progress(min(1.0, len(_mon_syms) / cap) if cap > 0 else 1.0,
                text=f"已用 {len(_mon_syms)}/{cap}"
                     + ("（已达上限，添加按钮已禁用）" if full else ""))

    # ---- 草稿状态（前端本地暂存，不落库、不推送）---------------------------
    _ss = st.session_state
    _ss.setdefault("mon_add_pending", {})     # sym -> interval（待添加）
    _ss.setdefault("mon_del_pending", set())  # set[sym]（待删除）

    # 添加交易对：上限/重复/存在性校验 + 可指定K线周期；**提交只进草稿**
    with st.form("add_monitor_symbol", clear_on_submit=True):
        _c1, _c2, _c3 = st.columns([3, 2, 2])
        _opts, _labels = common.picker_options()
        with _c1:
            _picked = common.render_symbol_picker(
                "添加交易对", options=[common.PICKER_UNSET, *_opts],
                labels=_labels, value=common.PICKER_UNSET,
                key="monitor_new_symbol_pick",
                placeholder="敲代码或中文即可联想", accept_new=True,
                help="下拉里直接敲即按子串联想全部含该片段的品种（支持中文名如「比特币」）；"
                     "也可以手输不在列表里的代码。自动转大写。")
            _new = (_picked or "").strip().upper()
            if _new == common.PICKER_UNSET:
                _new = ""
        with _c2:
            _new_iv = st.selectbox(
                "周期", options=list(config.SUPPORTED_INTERVALS),
                index=list(config.SUPPORTED_INTERVALS).index(config.INTERVAL)
                if config.INTERVAL in config.SUPPORTED_INTERVALS else 0,
                key="monitor_new_interval",
            )
        with _c3:
            st.markdown("** **" if full else f"剩余名额 **{max(0, cap - len(_mon_syms))}**")
        _submitted = st.form_submit_button(
            "➕ 加入暂存", use_container_width=True, disabled=full,
            help="已达上限，先移除一个交易对" if full else "先加入草稿，确认后统一写入")
        if _submitted:
            if not _new:
                st.warning("请输入交易对")
            elif _new in _mon_set:
                st.warning(f"{_new} 已在监控列表")
            elif _new in _ss["mon_add_pending"]:
                st.warning(f"{_new} 已在待添加草稿里")
            elif full:
                st.error(f"已达上限 {cap} 个，无法再添加。请先移除一个交易对。")
            else:
                _known = _known_symbols()
                if _known is not None and _new not in _known:
                    st.error(
                        f"{_new} 不在当前检索域（{config.universe_label()}）的可交易列表里，"
                        "无法监控。请检查代码拼写，或先在 `.env` 调整 "
                        "SYMBOL_UNIVERSE / MARKET_TYPE 后重启面板。")
                else:
                    _ss["mon_add_pending"][_new] = _new_iv
                    st.rerun()

    # 当前列表：每行 品种总开关 + 周期1/2/3 三槽 + 运行态 + 移除
    # 编辑框返回值即草稿（Streamlit 用 session_state[key] 承载，首次用原始值初始化），
    # 这里**只渲染、不落库、不推送**；差异在下方统一「确认/取消」处理。
    if not _mon_syms and not _ss["mon_add_pending"]:
        st.caption(f"监控表为空，监控进程会回退到默认标的 {config.SYMBOL}"
                   "（加一个再停用不算「全停」——只有表里一行都没有时才回退）。")
    _opts = [""] + list(config.SUPPORTED_INTERVALS)
    _drafts: dict[str, dict] = {}

    # ---- 待添加品种（草稿）----
    for _sym, _iv in list(_ss["mon_add_pending"].items()):
        _c1, _c2, _c6 = st.columns([1.5, 3.9, 0.6])
        with _c1:
            # 2026-09-18（P2-6）：品种代码允许手输（accept_new=True），必须转义后再
            # 进 markdown —— 与 signals.py / common.py 的既有口径保持一致。
            st.markdown(f"**{esc(_sym)}**")
        with _c2:
            st.caption(f"🆕 待添加 @ {_iv}（确认后生效）")
        with _c6:
            if st.button("↩", key=f"mon_unadd_{_sym}", help=f"撤销添加 {_sym}"):
                _ss["mon_add_pending"].pop(_sym, None)
                st.rerun()

    # ---- 现有品种 ----
    for r in _mon_syms:
        sym = r["symbol"]
        orig_en = bool(r["enabled"])
        iv_rows = storage.list_monitor_intervals(sym)
        slots: list = list(iv_rows[:3])
        slots += [None] * (3 - len(slots))
        orig_slots = [s["interval"] if s else "" for s in slots]
        orig_ens = [bool(s["enabled"]) if s else False for s in slots]

        if sym in _ss["mon_del_pending"]:
            _drafts[sym] = {"del": True, "orig_en": orig_en,
                            "orig_slots": orig_slots, "orig_ens": orig_ens}
            _c1, _c2, _c6 = st.columns([1.5, 3.9, 0.6])
            with _c1:
                st.markdown(f"~~{esc(sym)}~~")
            with _c2:
                _ivs_txt = "、".join(s for s in orig_slots if s) or "—"
                st.caption(f"⏳ 待删除（周期 {_ivs_txt}，确认后生效）")
            with _c6:
                if st.button("↩", key=f"mon_undel_{sym}",
                             help=f"撤销删除 {sym}"):
                    _ss["mon_del_pending"].discard(sym)
                    st.rerun()
            continue

        c1, c2, c3, c4, c5, c6 = st.columns([1.5, 1, 1, 1, 2.8, 0.6])
        with c1:
            _tog = st.toggle(
                f"{sym}", value=orig_en, key=f"mon_toggle_{sym}",
                help=f"{'已启用' if orig_en else '已停用'}（草稿，确认后生效）",
            )
        _ivs: list[str] = []
        _ens: list[bool] = []
        for _i, (_c, _slot) in enumerate(zip((c2, c3, c4), slots, strict=True)):
            _cur = _slot["interval"] if _slot else ""
            _cur_en = bool(_slot["enabled"]) if _slot else False
            with _c:
                _sel = st.selectbox(
                    f"周期{_i + 1}", options=_opts,
                    index=_opts.index(_cur) if _cur in _opts else 0,
                    key=f"mon_iv_{sym}_{_i}",
                    label_visibility="collapsed",
                    help=f"{sym} 周期{_i + 1}（空=未配置，草稿）",
                )
                _en_tog = st.toggle(
                    f"启停{_i + 1}", value=_cur_en, key=f"mon_en_{sym}_{_i}",
                    disabled=not _sel, label_visibility="collapsed",
                    help=f"{sym} 周期{_i + 1} 启用/停用（草稿）",
                )
            _ivs.append(_sel)
            _ens.append(bool(_en_tog))
        with c5:
            st.markdown(_monitor_symbol_badge(orig_en, iv_rows, live.get(sym),
                                              _dark),
                        unsafe_allow_html=True)
        with c6:
            if st.button("🗑", key=f"mon_del_{sym}",
                         help=f"标记删除 {sym}（确认后生效）"):
                _ss["mon_del_pending"].add(sym)
                st.rerun()
        _drafts[sym] = {"del": False, "en": bool(_tog), "orig_en": orig_en,
                        "slots": _ivs, "ens": _ens,
                        "orig_slots": orig_slots, "orig_ens": orig_ens}

    # 批量周期操作：也走草稿（点按钮只存意图，确认时统一执行）
    # 2026-09-16：原「全局统一周期」调用 set_all_monitor_symbols_interval 会把每个
    # 品种收敛成单周期；现改非破坏性的批量增/减一个周期，且纳入统一确认。
    _ss.setdefault("mon_bulk_pending", None)  # {"op","iv"} | None
    _gc1, _gc2, _gc3 = st.columns([3, 2, 2])
    with _gc1:
        _g_iv = st.selectbox(
            "批量周期", options=list(config.SUPPORTED_INTERVALS),
            key="monitor_global_interval", disabled=not _mon_syms,
            help="对全部监控品种批量添加/移除该周期（其它已配周期不受影响，草稿）",
        )
    with _gc2:
        _do_add = st.button("➕ 全部品种添加", key="btn_bulk_add_iv",
                            use_container_width=True, disabled=not _mon_syms)
    with _gc3:
        _do_del = st.button("➖ 全部品种移除", key="btn_bulk_del_iv",
                            use_container_width=True, disabled=not _mon_syms)
    if _do_add or _do_del:
        _ss["mon_bulk_pending"] = {"op": "add" if _do_add else "remove", "iv": _g_iv}
        st.rerun()

    # ---- 未确认修改检测（周期槽 / 启停 / 总开关 / 增删品种 / 批量）----
    _dirty_msgs: list[str] = []
    for sym, d in _drafts.items():
        if d["del"]:
            _dirty_msgs.append(f"{sym}（删除）")
            continue
        if d["en"] != d["orig_en"]:
            _dirty_msgs.append(f"{sym} 总开关")
        if d["slots"] != d["orig_slots"]:
            _dirty_msgs.append(f"{sym} 周期")
        elif d["ens"] != d["orig_ens"]:
            _dirty_msgs.append(f"{sym} 周期启停")
    if _ss["mon_add_pending"]:
        _dirty_msgs.append("新增品种：" + "、".join(_ss["mon_add_pending"]))
    if _ss["mon_bulk_pending"]:
        _b = _ss["mon_bulk_pending"]
        _dirty_msgs.append(f"批量{'添加' if _b['op'] == 'add' else '移除'} {_b['iv']}")
    _is_dirty = bool(_dirty_msgs)

    # ---- 确认 / 取消 ----
    if _is_dirty:
        st.warning("⚠️ 有未提交的修改（确认后才写入并推送）：\n"
                   + "\n".join(f"· {m}" for m in _dirty_msgs))
    _bc1, _bc2, _bc3 = st.columns([1, 1, 3])
    with _bc1:
        _do_commit = st.button("✅ 确认提交", type="primary",
                               key="mon_commit_btn",
                               use_container_width=True, disabled=not _is_dirty)
    with _bc2:
        _do_cancel = st.button("↩ 放弃修改", key="mon_cancel_btn",
                               use_container_width=True, disabled=not _is_dirty)
    with _bc3:
        if not _is_dirty:
            st.caption("所有修改均已生效，无待提交的草稿。")

    if _do_commit:
        _ok: list[str] = []
        _err: list[str] = []
        # 1) 批量周期
        if _ss["mon_bulk_pending"]:
            _b = _ss["mon_bulk_pending"]
            _res = storage.bulk_monitor_interval(_b["iv"], op=_b["op"])
            if _res.get("error"):
                _err.append(f"批量操作失败：{_res['error']}")
            else:
                _n = len(_res.get("changed", []))
                if _n:
                    _ok.append(f"批量{'添加' if _b['op'] == 'add' else '移除'} "
                               f"{_b['iv']}（{_n} 个品种）")
                if _res.get("over_cap"):
                    _err.append(f"{len(_res['over_cap'])} 个品种达周期上限被跳过")
        # 2) 品种增删
        for sym in list(_ss["mon_del_pending"]):
            storage.remove_monitor_symbol(sym)
            _ok.append(f"移除 {sym}")
        for sym, iv in list(_ss["mon_add_pending"].items()):
            if storage.upsert_monitor_symbol(sym, iv, enabled=True):
                _ok.append(f"新增 {sym} @ {iv}")
            else:
                _err.append(f"新增 {sym} 失败（可能已达品种上限）")
        # 3) 每品种：总开关 + 周期槽 + 启停
        for sym, d in _drafts.items():
            if d["del"]:
                continue   # 删除已在上面统一处理
            if d["en"] != d["orig_en"]:
                storage.set_monitor_symbol_enabled(sym, d["en"])
                _ok.append(f"{sym} 已{'启用' if d['en'] else '停用'}")
            _ok2, _err2 = _apply_slot_diff(sym, d["orig_slots"], d["slots"])
            _ok += _ok2
            _err += _err2
            # 启停状态（仅对最终仍保留、且状态有变的周期生效）
            for i in range(3):
                iv = d["slots"][i]
                if iv and d["ens"][i] != d["orig_ens"][i]:
                    storage.set_monitor_interval_enabled(sym, iv, d["ens"][i])
                    _ok.append(f"{sym} 周期 {iv} 已{'启用' if d['ens'][i] else '停用'}")
        # 4) 统一推送（一次性，含完整变更清单）
        if _ok:
            try:
                actions.push_monitor_config("；".join(_ok))
            except Exception as exc:  # noqa: BLE001
                _err.append(f"推送失败：{exc}")
        # 5) 反馈跨 rerun 保留一次（st.rerun 会清掉当轮 success/error，
        #    故把结果存入 session_state，下次渲染开头展示）
        _clear_monitor_draft(_ss, _mon_syms)
        st.session_state["mon_last_feedback"] = {"ok": _ok, "err": _err}
        st.rerun()

    if _do_cancel:
        _clear_monitor_draft(_ss, _mon_syms)
        st.rerun()

    _enabled_cnt = sum(1 for r in _mon_syms if r["enabled"])
    _running = sum(1 for r in _mon_syms
                   if r["enabled"] and (live.get(r["symbol"]) or {}).get("_fresh"))
    st.caption(f"当前 {len(_mon_syms)}/{cap} 个（启用 {_enabled_cnt} 个 · "
               f"进程实际在跑 {_running} 个）· 改动{_sync_hint()}")
    _scope = (getattr(config, "ALERT_SCOPE", "auto") or "auto").strip().lower()
    st.caption(
        "推送范围：" + (
            "本表启用的标的会自动计入「🎯 价格预警 → 预警品种」的范围"
            "（`ALERT_SCOPE=auto`，默认）；停用或移除后自动退出该范围。"
            if _scope != "strict" else
            "`ALERT_SCOPE=strict`：推送范围只认「🎯 价格预警 → 预警品种」里手填的品种，"
            "本表不会自动带入——监控中但没填进那一栏的标的将不推送。"
        )
    )


# ---------------------------------------------------------------- 操作审计
def _render_audit_log() -> None:
    """I8/S5：操作审计日志（设置变更 / 进程启停 / 凭据修改，敏感值已掩码）。"""
    rows = storage.query_audit(limit=200)
    if not rows:
        st.info("暂无审计记录。修改预警/推送设置或启停监控进程后会在此留痕。")
        return
    df = pd.DataFrame(rows)
    show = [c for c in ("ts", "action", "target", "old_value", "new_value",
                        "actor", "source") if c in df.columns]
    df = df[show].rename(columns={
        "ts": "时间", "action": "操作", "target": "对象",
        "old_value": "旧值", "new_value": "新值",
        "actor": "操作者", "source": "来源",
    })
    st.caption(f"最近 {len(df)} 条审计记录（敏感凭据已掩码为 <masked len=N>）")
    st.dataframe(df, width="stretch", hide_index=True, height=420,
                 key="ops_audit_table")
