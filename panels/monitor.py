"""📊 实时监控 Tab（T3-1，从 web.py _render 主体抽出）。

内容（2026-09-16 柔和重设计后顺序）：自动刷新控件 → 头部指标（5 KPI）→
新鲜度说明 → 信号卡片 → K线图表 + 图例 → 数据源健康（折叠，异常自动展开）。
历史信号表与笔/中枢明细在 📈 历史信号 Tab（history.py）。

自动刷新用 st.fragment 局部重跑（保留滚动位置与控件状态）。fragment 的 run_every
需绑定当前「自动刷新/刷新间隔」开关——因模块级装饰器只在 import 时求值一次，
这里把 fragment 定义在 render() 内部，每次 rerun 用最新设置重新创建。

2026-09-14「计算与视图解耦」：
  - 引擎恒定吃K线仓**最后 CHART_COMPUTE_BARS 根**（以「现在」为锚）；
  - K线仓可随缩放加载到 CHART_MAX_LOAD_BARS 根，但只作视觉背景，不改任何信号；
  - 实时源独立于K线仓：每次只拉最新 CHART_LIVE_BARS 根，画半透明 live 蜡烛 +
    最新价横线，只画不入引擎。
"""
from __future__ import annotations

import urllib.error
import urllib.request

import streamlit as st
import streamlit.components.v1 as components

import config
import storage
import theme
from chart import PLOTLY_CONFIG, build_figure
from intervals import interval_seconds
from panels import chart_bridge, common, data, signals


def render() -> None:
    """📊 实时监控 Tab 入口。"""
    # ---- 抬头（**必须留在 fragment 之外**）----
    # 切换标的/周期一定会触发整页 rerun，抬头放在父作用域就必然重绘；放进下面的
    # 数据区 fragment 里则受"fragment 只替换自己那批元素"的局部补丁支配，实测会
    # 出现数据区/图表跟着换标的、唯独这一行还停在旧标的（2026-09-15 用户报障）。
    # 文案 2026-09-15 由「缠论背驰监测」改为「行情检测」。
    st.subheader(f"{st.session_state['symbol']} · {st.session_state['interval']} 行情检测")

    # ---- 自动刷新控件（仅作用于本 Tab 的数据区）----
    c_ar, c_iv, c_btn = st.columns([1, 1, 1])
    with c_ar:
        auto_refresh = st.checkbox("自动刷新", key="auto_refresh",
                                   help="数据区定时局部刷新，保留滚动位置")
    with c_iv:
        # refresh_secs 已由 state.init_session_state 预置，故不传 value=
        # （否则触发「default value 与 Session State 冲突」告警）
        refresh_secs = int(st.number_input("刷新间隔（秒）", 5, 3600,
                                           step=5, key="refresh_secs"))
    with c_btn:
        manual_refresh = st.button("🔄 立即刷新", key="btn_manual_refresh",
                                   use_container_width=True,
                                   help="清空K线缓存并重拉最新结构")
        st.write("")  # 占位对齐

    # ---- 数据区 fragment：按当前自动刷新设置重新创建 ----
    # 档2（2026-09-25，P4）：**轻量后端下关闭面板定时刷新** —— 图表由 chartapi 前端经
    # WebSocket 自行实时更新；面板再定时 rerun 只会白白重建 iframe（视图会跳、白卡）。
    # 此时「自动刷新」开关只对 KPI/信号卡生效（用户交互仍会局部重跑）。
    _lw_chart = str(getattr(config, "CHART_BACKEND", "plotly")).lower() == "lightweight"
    _run_every = None if _lw_chart else (int(refresh_secs) if auto_refresh else None)

    @st.fragment(run_every=_run_every)
    def _refreshable_body():
        if manual_refresh:
            # C3：手动刷新清空共享只读K线缓存与K线仓，强制重拉最新结构
            # S2-5（2026-09-16）：实时价/实时K线改用 process 级 TTL 缓存后，
            # 清入口是 invalidate_live_cache()（原 st.cache_data 的 .clear() 已不存在）。
            # P1-2：连引擎缓存一起清，确保「立即刷新」= 彻底重建而非复用。
            data.get_shared_bars.clear()
            data.invalidate_live_cache()
            data.reset_bar_store()
            data.invalidate_panel_engine_cache()
        _render_monitor_content()

    _refreshable_body()


def _render_monitor_content() -> None:
    """实时监控数据区：指标 + 信号 + 图表（fragment 内定时重跑）。"""
    symbol = st.session_state["symbol"]
    interval = st.session_state["interval"]
    refresh_secs = int(st.session_state.get("refresh_secs", 10))
    c = common.theme_colors()

    # ---- K线仓（视图口径；可能已加载到上万根）----
    try:
        store = data.get_bar_store(symbol, interval)
    except Exception as exc:  # noqa: BLE001
        common.render_data_error(symbol, interval, exc)
        return

    # ---- 引擎（计算口径：恒为最后 CHART_COMPUTE_BARS 根）----
    # P1-2（2026-09-16）：按 K 线指纹缓存——bars 未变（无新收盘K线）时复用上一引擎，
    # 省 CZSC 全量重建；语义仍等价 C3（缓存放 session_state，每会话独立、不跨会话污染）。
    # 缩放/加载深度**不影响**这里的输入。
    try:
        engine = data.build_panel_engine_cached(symbol, interval,
                                                data.compute_bars(store))
    except Exception as exc:  # noqa: BLE001
        common.render_data_error(symbol, interval, exc)
        return

    # 2026-09-18（P1-3）：走 15s 缓存，避免每次 rerun 重查 300 行
    sig_rows = data.query_signals_cached(symbol, interval, 300)
    # 2026-09-21：段级历史买卖点改为**面板侧回放计算**——signals 表只有监控
    # 进程实时落库的信号（4h 等周期从未收盘产出过 → 图上零标记，但引擎能算出
    # 完整历史）。回放结果与 DB 信号合并：DB 里的 seg_* 行剔除（回放版完整且
    # 含重锚修正），非段级（笔/片区）行保留。
    with st.spinner("正在回放计算段级历史买卖点…（首次约 5-20 秒，之后缓存）"):
        hist_pts = data.seg_point_history_cached(
            symbol, interval, data.compute_bars(store),
            # 2026-09-29 移除 UI 开关（该开关在 lightweight 后端下不生效，形同假控件）；
            # 口径改由 config.CHART_KEEP_BROKEN_POINTS 单一真相源控制（默认 True =
            # ever-broken：曾被打穿的一律永久 ×），与 chartapi 保持同源。
            keep_broken=bool(getattr(config, "CHART_KEEP_BROKEN_POINTS", True)))
    # ⚠️ 仅当回放**确实产出结果**时才用回放替代 DB：段系统关闭时
    # `data.seg_point_history_cached` 返回空列表（panels/data.py:274 的早退），
    # 若无条件剔除 DB 的 seg_ 行，历史上已确认入库的段买卖点会从图上整体消失
    # ——"关闭图层"不该变成"擦掉历史"（2026-09-21 代码审查报告 P2）。
    if hist_pts:
        sig_rows = [r for r in sig_rows
                    if not str(r.get("div_type", "")).startswith("seg_")]
        sig_rows = list(sig_rows) + list(hist_pts)
    status_rows = storage.query_status(symbol, interval)
    status = status_rows[0] if status_rows else {}
    result = engine.check_divergence()

    # ---- 实时源（P1：只拉最新几根，含未收盘那根；不依赖监控进程）----
    live_bars = data.fetch_live_bars(symbol, interval, ttl=refresh_secs)
    forming = None
    if live_bars:
        _last = live_bars[-1]
        if not _last["closed"] and engine.last_dt and _last["dt"] > engine.last_dt:
            forming = _last          # 未收盘 → 画半透明 live 蜡烛
        live_px = _last["close"]
    else:
        live_px = None
    if live_px is None:
        # 实时源失败 → 回落到旧的轻量最新价接口（仍不阻塞渲染）
        live_px = data.fetch_live_price(symbol, interval, ttl=refresh_secs)

    # ---- 实时指示（数据相关，留在 fragment 内；抬头见 render() 父作用域）----
    now_utc = storage.utcnow_naive()
    period = interval_seconds(interval)
    if period and engine.last_dt:
        lag_bars = (now_utc - engine.last_dt).total_seconds() / period
        fresh = "实时" if lag_bars < 1.5 else f"滞后约 {lag_bars:.1f} 根"
    else:
        fresh = "未知"
    _live_tag = " · 🔴 LIVE" if forming else ""

    disp_price = live_px if live_px is not None else engine.current_price
    st.session_state["_cur_price"] = disp_price
    delta = live_px - engine.current_price if live_px is not None else None

    # ---- 头部指标（5 列，重排后置顶：第一眼先看数，再看图）----
    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("最新价", f"{disp_price:,.4f}",
                delta=f"{delta:+,.4f}" if delta is not None else None)
    col2.metric("笔 / 有效中枢",
                f"{len(engine.bi_list)} / {len(engine.valid_zs_list)}")
    col3.metric("累计信号", len(sig_rows))
    col4.metric("最后K线", str(engine.last_dt))
    col5.metric("监控进程", "运行中" if status else "未检测到",
                status.get("updated_at", ""))

    # ---- 新鲜度说明（跟在 KPI 之后，一行带过）----
    st.caption(
        f"🕓 最后更新：{now_utc.strftime('%Y-%m-%d %H:%M:%S')} (UTC) · "
        f"📡 数据新鲜度：{fresh}（最后K线 {engine.last_dt}，周期 {interval}）"
        f"{_live_tag}"
    )
    # ---- 暂定信号的撤销率（v14，2026-09-26）----
    # 这是评估段买卖点**触发档位**（`SEG_BP_TRIGGER`）的唯一量化依据：
    # `segment_formed`（段成型即报）比现状提前 8~11 根，但实测点量 +48%、
    # 新增点里 78% 的锚定段最终消失 ⇒ 必须看真实撤销率才知道值不值。
    _tr = int(status.get("tent_raised") or 0)
    if _tr:
        _trt = int(status.get("tent_retracted") or 0)
        _tc = int(status.get("tent_confirmed") or 0)
        st.caption(
            f"🔔 暂定信号（自监控进程启动以来）：报出 **{_tr}** · "
            f"撤销 **{_trt}**（{_trt / _tr:.0%}）· 确认 **{_tc}** · "
            f"当前触发档位 `SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}`"
        )

    # ---- 信号卡片 ----
    _render_signal_cards(engine, result, c)

    # ---- 图表（Plotly）----
    _render_chart(engine, sig_rows, symbol, interval, store, forming,
                  disp_price, c)

    # ---- 数据源健康（折叠收纳，异常自动展开；在数据采集后渲染才有意义）----
    common.data_source_status_bar()


def _render_signal_cards(engine, result: dict, c: dict) -> None:
    """背驰段 / 买点 / 卖点信号卡片（M2：操作建议统一从 signals 模块取）。"""
    _dark = c["dark"]
    _up, _down = theme.up_down(_dark)
    _buy_style, _sell_style = signals.signal_styles(_dark)
    if result["has_divergence"]:
        level_cn = "趋势背驰" if result["div_level"] == "trend" else "盘整背驰"
        type_cn = "顶背驰段" if result["div_type"] == "top" else "底背驰段"
        accent = _up if result["div_type"] == "top" else _down
        action = ("谨慎追高，警惕回落" if result["div_type"] == "top"
                  else "关注反弹机会，等待买点确认")
        signals.signal_card(
            "背驰段", f"{type_cn} · {level_cn}",
            result["message"], hint=action,
            accent=accent,
            bg=c["div_top_bg"] if result["div_type"] == "top" else c["div_bot_bg"],
            text_color=c["card_text"], dark=_dark,
        )
    else:
        st.info(f"当前无背驰信号 — {result['message']}")

    buy = engine.check_buy_point()
    if buy.has_signal:
        st_ = _buy_style.get(buy.buy_type)
        if st_:
            signals.signal_card(
                "买点", st_["label"], buy.message,
                hint=signals.BUY_ACTIONS.get(buy.buy_type, ""),
                confidence=buy.confidence,
                accent=st_["color"], bg=c["buy_bg"] or st_["bg"],
                text_color=c["card_text"], dark=_dark,
            )

    sell = engine.check_sell_point()
    if sell.has_signal:
        st_ = _sell_style.get(sell.sell_type)
        if st_:
            signals.signal_card(
                "卖点", st_["label"], sell.message,
                hint=signals.SELL_ACTIONS.get(sell.sell_type, ""),
                confidence=sell.confidence,
                accent=st_["color"], bg=c["buy_bg"] or st_["bg"],
                text_color=c["card_text"], dark=_dark,
            )


def _chartapi_alive(base: str, timeout: float = 1.0) -> bool:
    """探测 chartapi 是否可达（面板侧，1s 超时）。不可达时调用方回退 Plotly。"""
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=timeout) as r:
            return int(getattr(r, "status", 200)) == 200
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return False


def _render_lw_chart(symbol: str, interval: str) -> bool:
    """轻量后端：把 chartapi 前端以 iframe 嵌入。**返回 False = 服务不可达**。

    要点：
    - 放在数据区 fragment **之内**，但该 fragment 在轻量后端下已关掉 `run_every`
      （见 `render()`）→ 面板不再定时 rerun → iframe 不被重建 → 视图得以保持。
    - URL 只随 symbol/interval 变化；用户主动切换时重载属预期。
    - 地址须在**浏览器**侧可达（同机 127.0.0.1；跨机请把 CHARTAPI_URL 设为主机内网 IP）。
    """
    base = str(getattr(config, "CHARTAPI_URL", "http://127.0.0.1:8765")).rstrip("/")
    if not _chartapi_alive(base):
        return False
    url = f"{base}/?symbol={symbol}&interval={interval}"
    height = int(getattr(config, "CHART_EMBED_HEIGHT", 780))
    st.caption(
        "图表后端：**Lightweight Charts**（chartapi）· 缩放/平移由前端自理、"
        f"实时经 WebSocket · 地址 `{base}`（回滚：`CHART_BACKEND=plotly`）"
    )
    components.iframe(url, height=height)
    return True


def _render_chart(engine, sig_rows, symbol, interval, store, forming,
                  disp_price, c: dict) -> None:
    """K线图表 + 图表桥（Y 自适应 / 自动加载 / 视窗保持）+ 图例说明。"""
    # 档2（P4/P6）：默认 lightweight = 内嵌 chartapi 前端；**服务不可达时自动回退 Plotly**
    # （所以把它设为默认是安全的：忘记启动 chartapi 也不会变成空白图）。
    if str(getattr(config, "CHART_BACKEND", "lightweight")).lower() == "lightweight":
        if _render_lw_chart(symbol, interval):
            return
        st.warning(
            "⚠️ 图表服务 chartapi 不可达（"
            + str(getattr(config, "CHARTAPI_URL", "http://127.0.0.1:8765"))
            + "），已自动回退 Plotly 渲染。启动服务：`python scripts/run_chartapi.py`"
        )
    # 发送窗口：本次发给浏览器的尾部子集（初始 2500 根，向左翻时逐步扩大）。
    # 之所以用"固定窗口"而不是"按可视区间裁剪"：视图已完全交给前端，
    # Python 不知道用户视窗；而 figure 里一旦写入 xaxis.range 就会与
    # uirevision 打架（见 chart_bridge 模块 docstring 的「属性跳变」说明）。
    _window = data.window_bars(store)

    # 图表交互桥：渲染 JS 并处理回传（need_more / Y 轴模式 / 视图恢复兜底）。
    # 必须在 build_figure 之前调用——need_more 要先扩大窗口/补数据。
    # 注意：普通缩放/平移**不经过这里**（前端自理），所以不会引发 rerun。
    chart_bridge.handle_events(symbol, interval, store,
                               render_start=_window[0].dt if _window else None)
    chart_bridge.render_controls(engine)

    # 末端虚线段预判信号（不入库）：实时叠加到图上（空心标记=暂定、会重绘）。
    # 仅「当下模式」开启时评估；confirmed 信号已落库由 sig_rows 提供，不在此重复。
    if bool(getattr(config, "SEG_TENTATIVE_ENABLED", False)):
        sig_rows = list(sig_rows or [])
        _segs_live = getattr(engine, "seg_list", []) or []
        for _chk in (engine.check_segment_buy_point,
                     engine.check_segment_sell_point):
            try:
                _r = _chk()
            except Exception:
                continue
            if (_r is not None and getattr(_r, "has_signal", False)
                    and getattr(_r, "provisional", False)):
                _idx = getattr(_r, "seg_idx", -1)
                _seg_ = _segs_live[_idx] if 0 <= _idx < len(_segs_live) else None
                _end_dt = getattr(_seg_, "end_dt", None) if _seg_ is not None else None
                _row = {
                    "bar_dt": str(_end_dt or getattr(_r, "seg_start_dt", "")),
                    "price": getattr(_r, "signal_price", None),
                    "div_type": getattr(_r, "point_type", ""),
                    # 暂定(provisional)标记：图上与已确认信号区分
                    # （更小尺寸 + 半透明 + 文案后缀「(预判)」），见 chart._add_signal_markers
                    "provisional": True,
                }
                # 落点口径 `config.seg_mark_field()`（**单一来源**，与
                # `panels.data._replay_seg_point_history` 及 `chartapi` 两条通道**同一口径**）：
                #   "vertex"/"price" → `end_dt`（同向极值笔终点 = 顶/底分型）
                #   "end"            → `end_fx_dt`（末笔终点分型）
                # `bar_dt`（= `end_dt`）**仍照发** —— 既有去重/审计都依赖它。
                _mk = (getattr(_seg_, config.seg_mark_field(), None)
                       if _seg_ is not None else None)
                if _mk is not None:
                    _row["mark_dt"] = str(_mk)
                sig_rows.append(_row)

    # 本次渲染是否**需要回写** x 区间：常态返回 None（figure 里不出现 range 属性），
    # 用户的缩放/平移由前端 uirevision 保持 —— 这是"缩放不卡、视图不丢"的关键。
    _bars_all = store["bars"]
    _data_start = _bars_all[0].dt
    _data_end = _bars_all[-1].dt
    if forming and forming["dt"] > _data_end:
        _data_end = forming["dt"]        # LIVE 蜡烛也算数据末端，否则会被裁在视窗外
    view = chart_bridge.resolve_view(_data_start, _data_end, interval)

    # ---- 段背驰**窗口**区间带（2026-09-22 窗口/点分层）----
    # 窗口＝持续态（进入→保持→力度追平离开），用区间带表达；点（一买/一卖）用标记。
    # 窗口按政策**不推送**，所以这张带子是它唯一的可见出口。
    # 两路数据：历史窗口来自 signals 表的 seg_win_* 行；**当前窗口**取引擎快照
    # （否则「正在进行的窗口」在图上会缺失）。
    _snap = None
    _get_snap = getattr(engine, "seg_window", None)
    if callable(_get_snap):
        try:
            _snap = _get_snap()
        except Exception:  # noqa: BLE001
            _snap = None
    _wins = data.seg_window_bands(sig_rows, live_window=_snap)

    # Y 轴：auto 模式交给前端逐帧跟随（见 chart_bridge.autoY），Python 不写 range；
    # 仅 locked 模式把锁定的区间写进 layout（保证跨刷新记忆）。
    _ymode = st.session_state.get("y_adaptive_mode", chart_bridge.Y_MODE_AUTO)
    _y_range = (st.session_state.get("y_adaptive")
                if _ymode == chart_bridge.Y_MODE_LOCKED else None)

    fig = build_figure(
        engine,
        bars=_window,                # 只发送窗口内的K线（≤ 已加载总量）
        x_range=view,                # 常态为 None → figure 里不含 xaxis.range
        live_bar=forming,            # 未收盘那根：半透明 live 蜡烛
        live_price=None if forming is None else disp_price,
        signals=sig_rows,
        title=f"{symbol} {interval} · K线 / 笔 / 中枢 / 片区背离 / MACD",
        show=st.session_state.get("ov_show"),
        bi_min_amp_pct=st.session_state.get("ov_amp_pct"),
        template=c["chart_template"],
        height=st.session_state.get("ov_height_px"),
        y_range=_y_range,
        ui_rev=int(st.session_state.get("y_adapt_rev", 0)),
        windows=_wins,               # 段背驰窗口区间带（窗口＝持续态）
    )
    # 关键：图表 key 必须固定（不能含 symbol/interval）。否则切换交易对/周期会让
    # key 变化 → Streamlit 卸载旧图表容器，而 Plotly 已自行清空该容器 DOM 子节点，
    # React 再执行 removeChild 抛 NotFoundError 整页崩溃（auto-refresh 下高频复现）。
    # 固定 key 后复用同一容器、调用 Plotly.react 原地更新，避开该冲突。
    st.plotly_chart(fig, width="stretch", key="chanlun_plotly_chart",
                    config=PLOTLY_CONFIG)
    # 图例（2026-09-16 精简：映射一条不少，去掉重复解释；色名与 theme.py 柔和色板一致）
    # 2026-09-18（P2-17）：这段近 300 字常驻压在图下，把真正要看的图表顶到折叠线
    # 以下。折叠起来，只留一行最常用的速记；需要时再展开看完整映射。
    st.caption("红涨绿跌 · 买卖点在K线上下方 · 双击图表/「⚡」=Y轴自适应 · 向左缩放加载更早历史")
    with st.expander("图例说明（点击查看完整映射）", expanded=False):
        st.caption(
            "图例：红/绿K线=涨/跌 · 黄/蓝框=上涨/下跌中枢（半透明不遮K线）· "
            "紫虚线=中枢 ZG/ZD 延伸 · "
            "红/绿细线=笔（可开「笔序号」标编号）· ▼/▲=顶/底背驰段 · "
            "买点在K线下方（沙金圆=一买 · 雾青菱=二买 · 雾紫星=三买），"
            "卖点在K线上方（灰玫圆=一卖 · 灰品红菱=二卖 · 雾靛星=三卖）· "
            "段级买卖点（开「段体系·段买卖点标记」后显示，空心带点大标记，笔级为纯描边环："
            "雾蓝=段买在下 · 暗玫=段卖在上）· "
            "**线段双模式**：实线=固化线段（67课分型确认、锁定不变）；"
            "点状虚线=末端预判段（仅最后一段，端点随行情滚动、会重绘），"
            "其极值→最新价的短虚线=最后一笔（进行中）· "
            "主图红/绿三角+虚线=片区DIF背离（补充），副图蓝线=DIF、柱=MACD · "
            "半透明蜡烛=未收盘LIVE（不入计算）· 双击图表或「⚡」=Y轴自适应，「↺」=复位视图 · "
            f"向左缩放自动加载更早历史（上限 {config.CHART_MAX_LOAD_BARS} 根，"
            f"计算恒为最后 {config.CHART_COMPUTE_BARS} 根，缩放不影响信号）"
        )
        if str(getattr(config, "BI_ENGINE", "czsc")) == "refined":
            # 次级别笔层来自 czsc 的 `BI.fake_bis`，自研笔没有 ⇒ 必然为空。
            # 不事先说明的话，用户开那一层会以为"数据缺了/接口挂了"。
            st.caption(
                "ℹ️ 当前笔引擎为 **refined（自研三层笔）** ⇒ 图上「**次级别笔**」图层"
                "**没有数据**（该层来自 czsc 的 `fake_bis`，属预期，非故障）。"
                "需要它请切回 `BI_ENGINE=czsc`。")
