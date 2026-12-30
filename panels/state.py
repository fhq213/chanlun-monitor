"""session_state 初始化（T3-1 / U1，2026-09-11）。

审查报告 U1：状态键散落（**当时** 13 个键分散在多处读写），状态机不集中难推理。
这里把**需要预置默认值**的那些键收敛到一处，web.py 入口最先调用，保证任何
控件创建前 session_state 已就绪（避免 Streamlit「default value 与 Session State
冲突」告警）。

审计 S3-2（2026-09-16）据实修正口径：T3-1 重构后键总数已远超 13（现约 40+），
本模块实际只初始化其中 **9 个**（symbol / interval / auto_refresh / refresh_secs /
y_adaptive_mode / y_adapt_rev / chart_view / chart_view_data_end / _reset_pending）。
其余键由各面板按需写入：`panels/data` 的 `bar_store`、`panels/chart_bridge` 的
视图与诊断键、`panels/settings|price_alert|push_channel` 的控件键。
原先「13 个键收敛到一处」的说法早已过期 —— 它描述的是**重构前**的问题规模，
不是当前实现，故改为上述口径以免误导。
"""
from __future__ import annotations

import streamlit as st

import config

# 由本模块预置默认值的键（新增一个就同步更新这份清单，便于 someday 做断言）
INITIALIZED_KEYS: tuple[str, ...] = (
    "symbol", "interval", "auto_refresh", "refresh_secs",
    "y_adaptive_mode", "y_adapt_rev",
    "chart_view", "chart_view_data_end", "_reset_pending",
)

# `_reset_pending` 的两种**原因**（2026-09-22）：前端据此决定要不要保留用户视窗记忆。
#   RESET_REASON_DATA —— 数据仓重装（换标换周期 / 会话重连后重建）：
#                        先试同标的的会话记忆，越界才回默认视窗；
#   RESET_REASON_USER —— 用户点「↺ 复位视图」：连记忆一起清，明确回默认视窗。
# 二者混用会导致「一个毁掉另一个」：只用布尔值时，会话重连会把用户正看的局部顶掉。
RESET_REASON_DATA = "data"
RESET_REASON_USER = "user"


def init_session_state() -> None:
    """初始化所有面板状态键的默认值（幂等，每次 rerun 调用安全）。

    单一真相源：st.session_state + 控件 key。不用 st.query_params 双向同步
    （旧实现「顶部读 + 结尾写回 URL」会形成反馈环，切交易对后图表停在旧值）。
    """
    # ---- 标的 / 周期（顶部栏控件）----
    if "symbol" not in st.session_state:
        st.session_state["symbol"] = config.DEFAULT_SYMBOL
    # 注：原「symbol_query」（顶部栏「搜索交易对」文本框）已于 2026-09-15 随控件
    # 一起移除——它与「交易对」下拉的逐键联想高度重复，别再把它加回来。
    if st.session_state.get("interval") not in config.SUPPORTED_INTERVALS:
        st.session_state["interval"] = config.INTERVAL
    # 注：「图表K线数量」滑块已于 2026-09-14 下线（被「向左缩放自动加载」取代），
    # 不再初始化 lookback——计算口径恒为 CHART_COMPUTE_BARS，视图口径由缩放决定。

    # ---- 自动刷新（📊 实时监控 Tab 控件）----
    # 默认开启（P1-1：作为「实时监测」工具，静止的面板是核心体验缺口）
    if "auto_refresh" not in st.session_state:
        st.session_state["auto_refresh"] = True
    # 默认 10s（2026-09-14 P1 实时化）：面板自拉最新K线（只 3 根，权重极低），
    # 未收盘那根画成 LIVE 蜡烛，无需手动刷新即可跟盘。
    if "refresh_secs" not in st.session_state:
        st.session_state["refresh_secs"] = 10

    # ---- 作废点口径（2026-09-29 移除 UI 开关）：固定 ever-broken ----
    # 曾被打穿的买卖点一律永久 ×（对齐回测审计口径），由 config.CHART_KEEP_BROKEN_POINTS
    # 控制（`data.seg_point_history_cached(keep_broken=True)` / chartapi 默认）。不再暴露开关，
    # 避免「开/关无差别」的假控件（默认 lightweight 后端本就不读该开关）。

    # ---- Y 轴自适应状态（panels/chart_bridge.py，2026-09-15 三态）----
    #   auto   —— 默认：前端在每次缩放/平移后重算可视区间高低价并写回 y 轴（零 rerun）
    #   locked —— 双击锁定：保持该区间，不随缩放变化；y_adaptive=(lo,hi) 供跨刷新记忆
    #   manual —— 用户拖动过 Y 轴：不再自动干预
    if "y_adaptive_mode" not in st.session_state:
        st.session_state["y_adaptive_mode"] = "auto"
    if "y_adapt_rev" not in st.session_state:
        st.session_state["y_adapt_rev"] = 0

    # ---- 图表可视区间（跨重跑保持视图）----
    # ⚠️ 铁律：figure 的 layout.xaxis.range 必须**始终为空或不写**。
    # 只要出现「这一次写了 range、下一次不写」，Plotly.react 就会把 range 由
    # 有值变 None 视为「属性被移除」→ 回落 autorange → 视窗复位（2026-09-15 实测根因）。
    # 因此：
    #   chart_view  —— 仅当「前端明确报告自己恢复不了视图」时才由 Python 回写，
    #                  且一旦有值就**每次都回写**（不许时有时无）；
    #                  平时保持 None → Python 从不写 range。
    #   默认视窗 / 复位全部交给前端（chart_bridge 的 applyDefaultView）。
    # _reset_pending —— 请求前端把视窗重置到默认位置（切标的、点复位时置位）。
    # render_window  —— 发送窗口（见 panels/data.get_render_window）。
    for _k, _v in (("chart_view", None), ("chart_view_data_end", None),
                   ("_reset_pending", False)):
        if _k not in st.session_state:
            st.session_state[_k] = _v
