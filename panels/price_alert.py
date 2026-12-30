"""🎯 价格预警 Tab（T3-1，从 web.py 侧栏「价格预警设置」expander 抽出）。

预警时间窗 / 触发方式 / 品种 / 买卖点开关 / 推送渠道，由监控进程心跳轮询触发。
控件 key 与原侧栏完全一致，迁移到主区 Tab 不影响 session_state 兼容。
例外：「额外预警品种」已从逗号文本框换成带逐键联想的多选框，控件类型变了就必须
换新 key（同 key 复用成另一种控件类型，Streamlit 会报 SessionState 类型冲突）。
"""
from __future__ import annotations

import streamlit as st

import config
import settings_cmd
import storage
from panels import common


def render() -> None:
    """🎯 价格预警 Tab 入口。"""
    st.markdown("预警时间窗 / 触发方式 / 品种 / 推送渠道，由监控进程心跳轮询触发。")
    alert_cfg = storage.get_alert_settings()

    alert_enabled = st.checkbox("启用预警", value=bool(alert_cfg.get("enabled", 1)),
                                key="alert_enabled")

    # ---- 触发方式 ----
    st.markdown("**触发方式**")
    _mode = alert_cfg.get("trigger_mode", "price")
    trigger_mode = st.radio(
        "预警触发条件",
        options=["price", "divergence", "both"],
        index=["price", "divergence", "both"].index(_mode)
        if _mode in ("price", "divergence", "both") else 0,
        key="alert_trigger_mode",
        format_func=lambda m: {
            "price": "价格预警（上破/下破）",
            "divergence": "进入背驰段",
            "both": "两者都触发",
        }[m],
        help="价格：价格穿越阈值；背驰：缠论引擎判定进入背驰段（含一买/一卖、片区背离）。"
             "2026-09-15 起本项对**收盘实时推送与心跳巡检两条链路统一生效**（此前实时链路不看它）。",
    )
    _render_scope_summary(alert_cfg, trigger_mode)

    # ---- 买卖点触发（独立开关，可与价格/背驰并行）----
    # 2026-09-21 方向一/三：默认值由 .env DEFAULT_SYSTEM 决定（segment/bi/all），
    # 面板手动改动永远优先。
    # ⚠️ 当前实现是**逐项平铺开关**，尚未做「按系统分组」容器 —— 文案必须如实描述，
    # 否则用户无法判断哪些通道真的开着（2026-09-21 代码审查报告：文案超前于实现）。
    st.markdown(
        "**买卖点触发**（逐项开关，勾选态即生效）。默认值由 `.env DEFAULT_SYSTEM` 决定："
        "新装默认仅开段体系，已有存库设置不受影响。"
    )
    if st.button("⚡ 一键开启全部预警（背驰段/一买/一卖/三买/三卖/片区背离/片区取消/多周期共振）",
                 key="alert_enable_all", use_container_width=True):
        from chanlun_engine import ALL_ALERT_CHANNELS  # noqa: PLC0415

        # 全开必须连触发方式一起开，否则背驰/片区仍被静音；
        # 通道列以 chanlun_engine.ALL_ALERT_CHANNELS 为唯一清单。
        patch = {"enabled": True, "trigger_mode": "both",
                 **dict.fromkeys(ALL_ALERT_CHANNELS, True)}
        try:
            settings_cmd.submit(patch, source="panel")
        except settings_cmd.SettingsCommandError as exc:
            st.error(f"保存失败：{exc}")
            st.stop()
        st.success(f"{len(ALL_ALERT_CHANNELS)} 类预警已全部开启，"
                   "触发方式同时改为「两者都触发」；各通道仍可在下方单独关闭。")
        st.rerun()
    buy1_alert = st.checkbox(
        "一买（第一类买点）触发预警",
        value=bool(alert_cfg.get("buy1_alert", 0)), key="alert_buy1_alert",
        help="当缠论引擎判定出现「一买」（向下离开中枢创新低 + 力度背驰）时推送预警。"
             "独立于上方触发方式，可与价格/背驰同时启用；仅对监控进程已建引擎的品种生效。",
    )
    sell1_alert = st.checkbox(
        "一卖（第一类卖点）触发预警",
        value=bool(alert_cfg.get("sell1_alert", 0)), key="alert_sell1_alert",
        help="当缠论引擎判定出现「一卖」（向上离开中枢创新高 + 力度背驰，"
             "即顶背驰段内力度递减）时推送预警。独立开关，与一买/价格/背驰并行。",
    )
    div_alert = st.checkbox(
        "进入背驰段触发预警",
        value=bool(alert_cfg.get("div_alert", 1)), key="alert_div_alert",
        help="顶/底背驰段成立时推送。默认开（维持旧行为）；关闭后仅入库不推送。",
    )
    buy3_alert = st.checkbox(
        "三买（第三类买点）触发预警",
        value=bool(alert_cfg.get("buy3_alert", 1)), key="alert_buy3_alert",
        help="三买成立时推送。默认开（维持旧行为）。",
    )
    sell3_alert = st.checkbox(
        "三卖（第三类卖点）触发预警",
        value=bool(alert_cfg.get("sell3_alert", 1)), key="alert_sell3_alert",
        help="三卖成立时推送。默认开（维持旧行为）。",
    )
    # 二买/二卖（2026-10-07 补）：此前**没有开关** —— `SIGNAL_ALERT_COL` 故意不映射,
    # 代码里写死「无映射列＝始终推送」，用户只能一直收、无法关闭。
    # 用户反馈「关了笔系统仍收到笔级推送」后补上，与一买/三买同权。
    buy2_alert = st.checkbox(
        "二买（第二类买点）触发预警",
        value=bool(alert_cfg.get("buy2_alert", 0)), key="alert_buy2_alert",
        help="二买成立时推送：一买候选后首次回调不创新低。"
             "默认关（与其它笔级通道一致，需显式打开）。",
    )
    sell2_alert = st.checkbox(
        "二卖（第二类卖点）触发预警",
        value=bool(alert_cfg.get("sell2_alert", 0)), key="alert_sell2_alert",
        help="二卖成立时推送：一卖候选后首次反抽不创新高。"
             "默认关（与其它笔级通道一致，需显式打开）。",
    )
    # 段体系背驰（2026-09-18，全栈审查 P1-1）：段背驰此前没有告警链路，接上后
    # 必须有独立开关，否则用户无法在不关掉笔级背驰的前提下只关段背驰。
    seg_div_alert = st.checkbox(
        "段体系背驰触发预警（线段级别，需 SYS_SEGMENT_ENABLED=1）",
        value=bool(alert_cfg.get("seg_div_alert", 1)), key="alert_seg_div_alert",
        help="线段级别（而非笔级别）的顶/底背驰触发时推送。"
             "默认开；关闭后仅入库不推送。段体系总开关为 .env 的 SYS_SEGMENT_ENABLED。",
    )
    # 段级六买卖点（2026-09-19）：段一买 ≡ 段底背驰、段一卖 ≡ 段顶背驰（同一事件，
    # 由 main._FAMILY_TWINS 做孪生去重，不会因两路都开而重复推送）。
    seg_bp_alert = st.checkbox(
        "段级买卖点触发预警（段一/二/三买 + 段一/二/三卖，需 SYS_SEGMENT_ENABLED=1）",
        value=bool(alert_cfg.get("seg_bp_alert", 1)), key="alert_seg_bp_alert",
        help="线段级别的三类买卖点触发时推送：段一买=段底背驰（离开段创新低且力度衰竭）、"
             "段二买=一买后首次回调不创新低、段三买=离开段中枢后回试不破 ZG；"
             "卖点镜像。默认开；关闭后仅入库不推送。"
             "严格口径可调 .env：SEG_BP1_REQUIRE_TREND（只认趋势背驰）、"
             "SEG_BP2_REQUIRE_DIV（二类要求候选力度衰竭）。",
    )
    # ---- 预警品种 ----
    st.markdown("**预警品种**（可包含未监控的标的）")
    _cur_syms = [s.strip().upper() for s in str(
        alert_cfg.get("symbols", "") or config.DEFAULT_ALERT_SYMBOLS).split(",")
        if s.strip()]
    _pk_opts, _pk_labels = common.picker_options(extra=_cur_syms)
    _picked = common.render_symbol_picker(
        "额外预警品种", options=_pk_opts, labels=_pk_labels, values=_cur_syms,
        key="alert_symbols_pick", placeholder="敲代码或中文即可联想（可多选）",
        accept_new=True,
        help="下拉里直接敲即按子串联想全部含该片段的品种（支持中文名如「比特币」），"
             "点选即可加入；也可以手输不在列表里的代码。"
             "这里填的是**额外**品种；`ALERT_SCOPE=auto`（默认）会自动并入"
             "「🖥 运维 → 🪙 监控交易对」里启用的标的，两边都空则回退默认品种。"
             "价格触发对范围内全部品种用 REST 拉价判定；背驰/买卖点/片区只对已建引擎的标的判定。",
    )
    symbols_txt = ",".join(s.strip().upper() for s in _picked if s.strip())

    # ---- 时间窗 ----
    st.markdown("**生效时间窗**")
    time_window = st.checkbox(
        "限定每日生效区间", value=bool(alert_cfg.get("time_window", 0)),
        key="alert_time_window",
    )
    # 始终渲染、用 disabled 控制（而非 if/else 增删控件）：切换 checkbox 时若控件
    # 增删，React reconcile 会抛 removeChild NotFoundError（2026-09-09 实测）。
    c1, c2 = st.columns(2)
    start_hour = c1.text_input(
        "起始", value=alert_cfg.get("start_hour", "08:00"), key="alert_start_hour",
        disabled=not time_window, help="HH:MM，本地时间",
    )
    end_hour = c2.text_input(
        "结束", value=alert_cfg.get("end_hour", "22:00"), key="alert_end_hour",
        disabled=not time_window, help="HH:MM，本地时间；可跨午夜",
    )
    tz_offset = st.number_input(
        "时区（相对 UTC 小时）", value=int(alert_cfg.get("tz_offset", 8)),
        key="alert_tz_offset", min_value=-12, max_value=14, step=1,
        disabled=not time_window, help="默认 +8（北京时间）",
    )

    # ---- 价格阈值（仅 price/both 模式生效）----
    st.markdown("**价格阈值**（留空表示不触发该项）")
    _price_enabled = trigger_mode in ("price", "both")
    above_default = alert_cfg.get("price_above")
    below_default = alert_cfg.get("price_below")
    price_above = st.number_input(
        "价格上破预警（≥ 此价触发）",
        value=float(above_default) if above_default else 0.0,
        key="alert_price_above", format="%.4f", disabled=not _price_enabled,
    )
    price_below = st.number_input(
        "价格下破预警（≤ 此价触发）",
        value=float(below_default) if below_default else 0.0,
        key="alert_price_below", format="%.4f", disabled=not _price_enabled,
    )

    # ---- 推送渠道 ----
    st.markdown("**推送渠道**")
    push_method = st.radio(
        "推送方式", options=["telegram", "webhook"],
        index=0 if (alert_cfg.get("tg_token") or config.TELEGRAM_BOT_TOKEN) else 1,
        key="alert_push_method",
        format_func=lambda m: "Telegram Bot" if m == "telegram" else "Webhook",
    )
    # 两组控件始终渲染、用 disabled 表达当前渠道（而非 if/else 增删，避免 removeChild）
    _is_tg = push_method == "telegram"
    tg_token = st.text_input(
        "Bot Token",
        value=alert_cfg.get("tg_token", "") or config.TELEGRAM_BOT_TOKEN,
        key="alert_tg_token", type="password", disabled=not _is_tg,
        placeholder="123456789:AAHxxx（留空则用 .env 配置）",
    )
    tg_chat_id = st.text_input(
        "Chat ID",
        value=alert_cfg.get("tg_chat_id", "") or config.TELEGRAM_CHAT_ID,
        key="alert_tg_chat_id", disabled=not _is_tg,
        placeholder="留空则用 .env 配置",
    )
    _wtype = alert_cfg.get("webhook_type", "generic")
    webhook_url = st.text_input(
        "Webhook URL", value=alert_cfg.get("webhook_url", ""),
        key="alert_webhook_url", disabled=_is_tg,
        placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...",
    )
    webhook_type = st.selectbox(
        "渠道类型", options=["generic", "wecom", "dingtalk", "feishu"],
        index=["generic", "wecom", "dingtalk", "feishu"].index(_wtype)
        if _wtype in ("generic", "wecom", "dingtalk", "feishu") else 0,
        key="alert_webhook_type", disabled=_is_tg,
    )
    _dt_on = bool(config.DINGTALK_WEBHOOK_URL)
    st.caption(
        "钉钉通道：🟢 已启用（预警与 Telegram 并行推送，正文一致）" if _dt_on
        else "钉钉通道：⚪ 未启用（.env 填 DINGTALK_WEBHOOK_URL 后重启面板/监控生效；"
             "安全设置选「加签」再填 DINGTALK_SECRET）"
    )

    # ---- 内容模板 ----
    content_tpl = st.text_area(
        "预警内容模板",
        value=alert_cfg.get("content_tpl", "")
        or "{symbol} {interval}\n当前价 {price}\n类型 {type}\n{message}",
        key="alert_content_tpl", height=100,
        help="可用占位符：{symbol} {interval} {price} {time} {type} {message}",
    )
    if st.button("💾 保存预警设置", key="save_alert_settings",
                 use_container_width=True):
        # 防呆：非空 Bot Token 必须含冒号（bot_id:secret），否则是截断/粘贴不完整的值
        if push_method == "telegram" and not storage.is_valid_bot_token(tg_token):
            st.error(
                "Bot Token 格式非法：应为 `<bot_id>:<secret>`（含冒号）。"
                "留空则使用 .env 配置的完整 token，请勿粘贴被截断的值。"
            )
        else:
            patch = {
                "enabled": alert_enabled, "trigger_mode": trigger_mode,
                "buy1_alert": buy1_alert, "sell1_alert": sell1_alert,
                "div_alert": div_alert, "buy3_alert": buy3_alert,
                "sell3_alert": sell3_alert,
                "buy2_alert": buy2_alert, "sell2_alert": sell2_alert,
                "seg_div_alert": seg_div_alert,
                "seg_bp_alert": seg_bp_alert,
                "symbols": symbols_txt,
                "time_window": time_window, "start_hour": start_hour,
                "end_hour": end_hour,
                "tz_offset": int(tz_offset),
                "price_above": price_above if price_above > 0 else None,
                "price_below": price_below if price_below > 0 else None,
                "tg_token": tg_token if push_method == "telegram" else "",
                "tg_chat_id": tg_chat_id if push_method == "telegram" else "",
                "webhook_url": webhook_url if push_method == "webhook" else "",
                "webhook_type": webhook_type if push_method == "webhook" else "generic",
                "content_tpl": content_tpl,
            }
            try:
                settings_cmd.submit(patch, source="panel")
            except settings_cmd.SettingsCommandError as exc:
                st.error(f"保存失败：{exc}")
            else:
                storage.log_audit(
                    "save_alert_settings",
                    target=f"enabled={alert_enabled},mode={trigger_mode}",
                    new_value=f"symbols={symbols_txt}", source="panel",
                )
                st.success("预警设置已保存")


def _render_scope_summary(alert_cfg: dict, trigger_mode: str) -> None:
    """「当前到底会推什么」的一眼看板：品种范围来自哪里、哪几类被触发方式静音。

    统一闸门（2026-09-15）之后，`trigger_mode` 与「预警品种」对**收盘实时链路和心跳
    巡检链路同时生效**——以前实时链路绕过这两栏，出现"设了不生效 / 没设却照推"。
    所以这里必须把被静音的类别显式说出来，否则用户只能靠猜。
    """
    import price_alert  # noqa: PLC0415

    try:
        gate = price_alert.describe_gate(alert_cfg)
    except Exception as exc:  # noqa: BLE001  # 摘要只是说明性信息，失败不该挡住整页
        st.caption(f"（生效范围摘要暂不可用：{type(exc).__name__}: {exc}）")
        return

    price_dot = "✅" if gate["price_on"] else "🔇"
    div_dot = "✅" if gate["divergence_on"] else "🔇"
    st.caption(
        f"生效范围：价格类 {price_dot} ｜ 背驰·买卖点·片区类 {div_dot} ｜ "
        f"品种 {len(gate['symbols'])} 个（{gate['source']}，"
        f"范围模式 {gate['scope']}）"
        + ("" if gate["enabled"] else " ｜ ⚠️ 预警总开关已关闭，一条都不会推")
    )

    channels_on = any(alert_cfg.get(k, 1) for k in (
        "div_alert", "buy1_alert", "sell1_alert", "buy2_alert", "sell2_alert",
        "buy3_alert", "sell3_alert",
        "seg_div_alert", "seg_bp_alert"))
    if not gate["divergence_on"] and channels_on:
        st.warning(
            "触发方式＝仅价格 → 背驰段/一买一卖/片区背离**都不会推**"
            "（信号仍会入库，面板看得见）。要让它们推送，把触发方式改成"
            "「进入背驰段」或「两者都触发」，或点上方「⚡ 一键开启全部预警」。",
        )
    if not gate["price_on"] and (alert_cfg.get("price_above")
                                 or alert_cfg.get("price_below")):
        st.info("已填价格阈值，但触发方式不含价格 → 价格预警当前不会触发。")
