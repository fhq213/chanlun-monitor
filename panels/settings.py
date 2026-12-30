"""⚙ 设置 Tab（T3-1，从 web.py 侧栏「缠论画图」「背驰灵敏度」+ lookback 抽出）。

内容：图表说明（K线深度/计算口径/实时）+ 缠论画图叠加层 + 图表配色
+ 背驰灵敏度阈值 + 数据源/关于。

注：「图表K线数量」滑块已于 2026-09-14 下线（被缩放自动加载取代），
此处改为一段口径说明，让用户知道深度与信号是解耦的。
叠加层与配色写入 session_state（ov_show/ov_amp_pct/ov_height_px/ov_theme），
供 📊 实时监控 Tab 的图表渲染读取。
"""
from __future__ import annotations

import streamlit as st

import config
import storage


def render() -> None:
    """⚙ 设置 Tab 入口。"""
    _render_system_switches()
    st.markdown("---")
    _render_chart_settings()
    st.markdown("---")
    _render_sensitivity()
    st.markdown("---")
    _render_about()


def _render_system_switches() -> None:
    """🧭 技术分析体系（方案 §12，P5）：三列卡片，每列含体系总开关 + 图上显示 + 元素级。

    体系总开关 SYS_<NAME>_ENABLED：控制「计算 + 信号判定 + 告警推送」，写 .env，
    重启监控进程（python main.py）后生效（与现有背驰灵敏度/片区参数一致）。
    图上显示 CHART_SHOW_<NAME>：纯渲染层，写 session_state，改后立即生效。
    ⚠️ 关键区分：CHART_SHOW_* 关掉只裁剪渲染，计算与告警照常；
    只有 SYS_*_ENABLED 才真正停用该体系。
    """
    st.markdown("### 🧭 技术分析体系")
    st.caption(
        "三套体系独立配置：**启用** = 计算 + 信号 + 告警（写 `.env`，重启监控进程生效）；"
        "**图上显示** = 纯渲染层（立即生效，关掉不动计算/告警）。"
    )
    col_cl, col_seg = st.columns(2)

    # ---- A. 缠论体系 ----
    with col_cl:
        st.markdown("**🀄 缠论体系**")
        st.caption("分型 / 笔 / 笔中枢 / 背驰段 / 买卖点")
        _cl_en = st.toggle(
            "启用该体系", value=bool(config.SYS_CHANLUN_ENABLED),
            key="sys_chanlun_en",
            help="关闭 = 引擎不跑缠论计算、不产生笔级信号、不推告警。"
                 "⚠️ 段体系依赖笔结构，关闭缠论会级联停用段体系。",
        )
        _cl_show = st.toggle(
            "图上显示", value=bool(config.CHART_SHOW_CHANLUN),
            key="chart_show_chanlun",
            help="纯渲染层：关掉只裁剪缠论元素，计算与告警照常。",
        )
        with st.expander("元素级开关", expanded=False):
            _ov_fx = st.checkbox("顶底分型", value=config.CHART_SHOW_FX, key="ov_fx")
            _ov_bi = st.checkbox("笔", value=config.CHART_SHOW_BI, key="ov_bi")
            _ov_bi_num = st.checkbox("笔序号", value=config.CHART_SHOW_BI_NUM,
                                     key="ov_bi_num")
            _ov_zs = st.checkbox("中枢", value=config.CHART_SHOW_ZS, key="ov_zs")
            _ov_sig = st.checkbox("背驰与买卖点", value=config.CHART_SHOW_SIGNALS,
                                  key="ov_signals")
        st.session_state["ov_show"] = {
            "fx": _ov_fx, "bi": _ov_bi, "bi_num": _ov_bi_num,
            "zs": _ov_zs, "signals": _ov_sig,
        }
        if _cl_en != bool(config.SYS_CHANLUN_ENABLED):
            st.caption("⚠️ 与已保存值不同，保存并重启监控进程后生效。")
        if st.button("💾 保存缠论体系", key="save_sys_chanlun",
                     use_container_width=True):
            config.set_env_value("SYS_CHANLUN_ENABLED", "1" if _cl_en else "0")
            config.set_env_value("CHART_SHOW_CHANLUN", "1" if _cl_show else "0")
            storage.log_audit("save_sys_chanlun", target="SYS_CHANLUN_ENABLED",
                              new_value=str(int(_cl_en)), source="panel")
            st.success(f"已写入 .env：SYS_CHANLUN_ENABLED={int(_cl_en)}")
            st.caption("重启监控进程（python main.py）后生效。")

    # ---- C. 段体系 ----
    with col_seg:
        st.markdown("**📐 段体系**")
        st.caption("线段 / 段中枢 / 段趋势背驰 / 段盘整背驰 / 段买卖点标记")
        _cl_disabled = not _cl_en
        if _cl_disabled:
            st.warning("⚠️ 段体系依赖缠论笔结构，缠论体系已停用 → 段体系级联停用。")
        _sg_en = st.toggle(
            "启用该体系", value=bool(config.SYS_SEGMENT_ENABLED),
            key="sys_segment_en", disabled=_cl_disabled,
            help="关闭 = 引擎不跑段计算、不产生段级信号。默认保守关闭（零侵入现有笔级信号）。",
        )
        _sg_show = st.toggle(
            "图上显示", value=bool(config.CHART_SHOW_SEGMENT),
            key="chart_show_segment", disabled=_cl_disabled or not _sg_en,
            help="纯渲染层：关掉只裁剪段元素，计算照常（若体系已启用）。",
        )
        with st.expander("元素级开关", expanded=False):
            _ov_seg = st.checkbox("线段", value=config.CHART_SHOW_SEG,
                                  key="ov_seg", disabled=not _sg_show)
            _ov_seg_zs = st.checkbox("段中枢", value=config.CHART_SHOW_SEG_ZS,
                                     key="ov_seg_zs", disabled=not _sg_show)
            _ov_seg_td = st.checkbox("段趋势背驰", value=config.CHART_SHOW_SEG_TREND_DIV,
                                     key="ov_seg_trend_div", disabled=not _sg_show)
            _ov_seg_cd = st.checkbox("段盘整背驰", value=config.CHART_SHOW_SEG_CONS_DIV,
                                     key="ov_seg_cons_div", disabled=not _sg_show)
            _ov_seg_bp = st.checkbox("段买卖点标记", value=config.CHART_SHOW_SEG_BP,
                                    key="ov_seg_bp", disabled=not _sg_show,
                                    help="段一/二/三买在K线下方、段一/二/三卖在上方，空心标记。")
            _ov_seg_win = st.checkbox("段背驰窗口区间带",
                                      value=config.CHART_SHOW_SEG_WIN,
                                      key="ov_seg_win", disabled=not _sg_show,
                                      help="背驰段是**窗口**（持续态）、一买/一卖才是点。"
                                           "窗口按政策不推送，图上区间带是它唯一的可见出口。")
        # 段体系元素级开关写进 ov_show（chart.py 的 _show 字典会读取）
        st.session_state.setdefault("ov_show", {}).update({
            "seg": _ov_seg, "seg_zs": _ov_seg_zs,
            "seg_trend_div": _ov_seg_td, "seg_cons_div": _ov_seg_cd,
            "seg_bp": _ov_seg_bp, "seg_win": _ov_seg_win,
        })
        if _sg_en != bool(config.SYS_SEGMENT_ENABLED):
            st.caption("⚠️ 与已保存值不同，保存并重启监控进程后生效。")
        if st.button("💾 保存段体系", key="save_sys_segment",
                     use_container_width=True, disabled=_cl_disabled):
            config.set_env_value("SYS_SEGMENT_ENABLED", "1" if _sg_en else "0")
            config.set_env_value("CHART_SHOW_SEGMENT", "1" if _sg_show else "0")
            config.set_env_value("CHART_SHOW_SEG", "1" if _ov_seg else "0")
            config.set_env_value("CHART_SHOW_SEG_ZS", "1" if _ov_seg_zs else "0")
            config.set_env_value("CHART_SHOW_SEG_TREND_DIV", "1" if _ov_seg_td else "0")
            config.set_env_value("CHART_SHOW_SEG_CONS_DIV", "1" if _ov_seg_cd else "0")
            config.set_env_value("CHART_SHOW_SEG_BP", "1" if _ov_seg_bp else "0")
            config.set_env_value("CHART_SHOW_SEG_WIN", "1" if _ov_seg_win else "0")
            storage.log_audit("save_sys_segment", target="SYS_SEGMENT_ENABLED",
                              new_value=str(int(_sg_en)), source="panel")
            st.success(f"已写入 .env：SYS_SEGMENT_ENABLED={int(_sg_en)}")
            st.caption("重启监控进程（python main.py）后生效。")


def _render_chart_settings() -> None:
    """叠加层 + 高度 + 配色（纯显示层，不影响信号判定）。

    2026-09-18 重构：原扁平复选框组已迁移到 _render_system_switches() 按体系分组，
    本节只保留「图表通用设置」（高度/配色/笔幅度阈值）与口径说明。
    """
    st.markdown("### 📐 图表设置")
    # 「图表K线数量」滑块已于 2026-09-14 下线：历史深度改由**向左缩放自动加载**
    # （上限 CHART_MAX_LOAD_BARS），不再需要手动填数量。
    st.caption(
        f"🗜 **K线深度 = 缩放自动加载**：向左拖动/缩放图表即自动补更早历史"
        f"（每次 +{config.CHART_LOAD_STEP_BARS} 根，上限 {config.CHART_MAX_LOAD_BARS} 根），"
        f"到顶提示「已是最早历史」。\n\n"
        f"🧮 **计算口径固定为最后 {config.CHART_COMPUTE_BARS} 根**（CHART_COMPUTE_BARS）："
        f"缩放与加载深度**不改变任何信号**，与监控进程推送口径一致；"
        f"更老历史只作视觉背景。\n\n"
        f"🔴 **实时**：面板默认每 10 秒自拉最新 {config.CHART_LIVE_BARS} 根K线"
        f"（间隔可在「📊 实时监控」Tab 调整），未收盘那根画成半透明 LIVE 蜡烛 + "
        f"最新价横线，无需手动刷新、也不依赖监控进程是否在跑。"
    )

    st.markdown("**图表通用设置**")
    st.caption("元素级开关（分型/笔/中枢/信号/片区/段）已迁移到上方「🧭 技术分析体系」卡片，"
               "按体系分组管理。本节只保留与体系无关的通用渲染参数。")
    _ov_amp = st.slider(
        "笔幅度阈值 %", 0.0, 5.0, float(config.CHART_BI_MIN_AMP_PCT), 0.1,
        key="ov_amp",
        help="0 = 不额外过滤（完全按 czsc 规则）；调大可隐藏窄幅震荡里的短笔。"
             "百分数，相对笔的中位价。",
    )
    # P2-6 图表高度分档（build_figure 的 height 参数）
    _ov_height = st.radio(
        "图表高度", options=[520, 680, 860], index=1, horizontal=True,
        key="ov_height",
        format_func=lambda h: {520: "紧凑", 680: "标准", 860: "大屏"}[h],
    )
    # 需求三：图表底色日/夜切换（独立于 Streamlit 全局主题，只影响图表）
    st.radio(
        "图表配色", options=["跟随主题", "日间", "夜间"], index=0,
        horizontal=True, key="ov_theme",
        help="日间=白底、夜间=黑底；中枢边框/填充随背景自动调整对比度",
    )
    # 存进 session_state 供 📊 实时监控 Tab 的图表渲染取用
    # ⚠️ ov_show 的元素级开关已由 _render_system_switches() 接管，此处只写通用参数
    st.session_state["ov_amp_pct"] = _ov_amp
    st.session_state["ov_height_px"] = _ov_height


def _render_sensitivity() -> None:
    """背驰灵敏度：面积比阈值（写 .env，重启监控进程生效）。"""
    st.markdown("### 🎚 背驰灵敏度")
    st.markdown(
        "背驰段面积比阈值：**离开段力度 / 进入段力度 低于此值**进入背驰段；"
        "回到此值及以上则脱离背驰段。")
    _ratio = st.slider(
        "面积比阈值（越小越严格）", 0.3, 1.0, float(config.DIV_AREA_RATIO),
        0.05, key="div_area_ratio",
        help="默认 1.0（标准缠论口径：离开段力度只要弱于进入段即判背驰段）。"
             "调到 0.8~0.9 信号更少更准，调到 1.0 最宽松。"
             "趋势前提（已确认中枢 ≥ 2）由 TREND_MIN_ZS_COUNT 控制。"
             "点击「保存」写 .env，重启监控进程（python main.py）后生效。",
    )
    if abs(_ratio - config.DIV_AREA_RATIO) > 1e-9:
        st.caption("⚠️ 与已保存值不同，保存并重启监控进程后生效。")
    st.caption(f"当前生效值（监控进程）：{config.DIV_AREA_RATIO:.2f}")
    # 「保存」按钮：把阈值写进 .env，消除「滑块调了但实际丢进内存」的假控件。
    c1, c2 = st.columns(2)
    with c1:
        if st.button("💾 保存", key="save_sensitivity", use_container_width=True):
            config.set_env_value("DIV_AREA_RATIO", f"{_ratio}")
            storage.log_audit("save_sensitivity", target="DIV_AREA_RATIO",
                              new_value=f"{_ratio:.2f}", source="panel")
            st.success(f"已写入 .env：DIV_AREA_RATIO={_ratio:.2f}")
            st.caption("已保存，重启监控进程（python main.py）后生效。")
    with c2:
        if st.button("↺ 还原默认", key="reset_sensitivity",
                     use_container_width=True):
            config.set_env_value("DIV_AREA_RATIO", "1.0")
            storage.log_audit("reset_sensitivity", target="DIV_AREA_RATIO",
                              new_value="1.0", source="panel")
            st.success("已还原为默认 1.00，重启监控进程后生效。")


def _render_about() -> None:
    """数据源 / 存储 / 关于。"""
    st.markdown("### ℹ️ 数据源与关于")
    # 版本明细（2026-10-05）：顶部栏徽标只够放一行，完整口径放这里
    #   · `R 号`＝哪一批改动（人工维护，同步 CHANGELOG.md）
    #   · `指纹`＝进程里跑的到底是不是这份代码（自动）—— 两者不可互相替代
    try:
        import version_info as vi

        ver_line = (f"- **版本**：**{vi.revision_label()}**"
                    f"（{vi.REVISION_TITLE}）\n"
                    f"  - 代码指纹 `{vi.code_fingerprint_str()}` · "
                    f"关键文件最晚修改 {vi.latest_mtime_str()} · "
                    f"编号锚点 {vi.REVISION_ANCHOR}（每次改动 +1，逐条见 `CHANGELOG.md`）\n")
    except Exception:  # noqa: BLE001  展示项，绝不能拖垮设置页
        ver_line = "- **版本**：读取 `version_info` 失败\n"
    st.markdown(
        ver_line +
        f"- **数据源**：{config.rest_base()}（{config.universe_label()}）\n"
        f"- **标的快照**：`{config.SYMBOL_SNAPSHOT}`"
        f"（列表缓存 {config.SYMBOL_LIST_TTL_SECONDS // 3600} 小时）\n"
        f"- **数据提供器**：{config.DATA_PROVIDER}\n"
        f"- **数据库**：`{config.DB_PATH}`（schema v{storage.SCHEMA_VERSION}）\n"
        f"- **当前代理**：{config.mask_url(config.HTTP_PROXY) if config.HTTP_PROXY else '（无，直连）'}\n"
        f"- **TLS 校验**：{'⚠️ 已关闭（调试）' if config.WS_SKIP_TLS_VERIFY else '✅ 开启'}"
    )
    st.caption(
        "行情检测面板 · 与监控进程通过 SQLite 解耦（面板只读、监控只写）。\n\n"
        "本面板仅作信号提示，**不构成投资建议**。"
    )
