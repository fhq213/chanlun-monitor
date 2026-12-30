"""共享 UI 基础设施（T3-1，从 web.py 抽出）。

包含：主题工具、顶部栏（存活指示 + 标的/周期快速切换）、监控进程状态诊断、
数据源健康角标、数据加载错误降级页、页脚。供 web.py 入口与各 Tab 共用。
"""
from __future__ import annotations

import time
from collections.abc import Iterable
from datetime import datetime

import pandas as pd
import streamlit as st

import config
import data_feed
import storage
import symbol_search
import theme
from error_handling import FAILURES
from panels.data import (
    HOT_SYMBOLS,
    get_shared_bars,
    load_symbol_infos,
    refresh_symbol_list,
)
from proc_watchdog import MonitorState, diagnose
from web_utils import esc

# 下拉最多渲染的匹配条数：命中再多也先给排序最优的这些（旧实现是按字典序
# [:200] 静默截断，宽关键字会吞掉后半段；现在全量参与排序，仅渲染层限量并明示）。
_DROPDOWN_LIMIT = 300


# ---------------------------------------------------------------- 主题工具
def theme_colors() -> dict:
    """返回当前主题下的卡片/图表配色（D1/D2：跟随 Streamlit 主题，暗色不割裂）。

    集中主题逻辑（修 F5：原 _render/alive_indicator/_render_data_error 各自
    判断一遍 st.get_option("theme.base")，新增组件易漏暗色分支）。
    """
    dark = str(st.get_option("theme.base") or "light") == "dark"
    # 图表底色可独立切换（侧栏「图表配色」覆盖全局主题，仅影响图表）
    theme_mode = st.session_state.get("ov_theme", "跟随主题")
    if theme_mode == "夜间":
        chart_template = "plotly_dark"
    elif theme_mode == "日间":
        chart_template = "plotly_white"
    else:
        chart_template = "plotly_dark" if dark else "plotly_white"
    return {
        "dark": dark,
        "chart_template": chart_template,
        # 色值统一来自 theme.py（审计 S2-3）
        # 注：card_text 暗色用 #E3E6EA（柔白，14.2:1）而非 DESIGN_TOKENS 的
        # text_primary #FFFFFF —— 后者只给 Streamlit 原生文本（config.toml），
        # 自绘卡片正文用柔白长时间阅读更不刺眼。**有意偏差，非遗漏**（2026-09-21）。
        "card_text": theme.CARD_TEXT_DARK if dark else theme.CARD_TEXT_FALLBACK,
        "div_top_bg": theme.DIV_TOP_BG_DARK if dark else theme.DIV_TOP_BG_LIGHT,
        "div_bot_bg": theme.DIV_BOT_BG_DARK if dark else theme.DIV_BOT_BG_LIGHT,
        "buy_bg": "rgba(140,146,155,0.12)" if dark else None,
        "alive_text": theme.TEXT_ON_DARK if dark else theme.TEXT_STRONG_LIGHT,
        "alive_sub": theme.TEXT_MUTED_DARK if dark else theme.TEXT_MUTED_LIGHT,
        "err_bg": theme.ERROR_BG_DARK if dark else theme.ERROR_BG_LIGHT,
        "err_text": theme.TEXT_ON_DARK if dark else theme.ERROR_TEXT_LIGHT,
    }


# ---------------------------------------------------------------- 存活状态诊断
_ALIVE_WS_LABELS = {
    "connected": "✅ 已连接", "subscribed": "✅ 已订阅",
    "reconnecting": "🔄 重连中", "disconnected": "⚠️ 已断开",
    "error": "❌ 异常", "reconnect_exhausted": "🚫 重连耗尽",
    "starting": "🟡 启动中", "stopped": "⏹ 已停止",
}

# 状态统一诊断：原先顶部状态条用 ALIVE_STALE_SECONDS(30s)、侧栏用
# MONITOR_STALE_SECONDS(900s) 判同一个 last_heartbeat，进程死后侧栏最长 15 分钟
# 仍显示「🟢 运行中」与顶部「🔴 失联」自相矛盾。现统一走 proc_watchdog.diagnose()。
_ALIVE_STATE_UI = {
    MonitorState.NEVER_STARTED: ("⚪", "监控进程未启动"),
    MonitorState.RUNNING: ("🟢", "系统活跃"),
    MonitorState.STOPPED: ("⏹", "监控已停止"),
    MonitorState.NETWORK_ISSUE: ("🟡", "网络异常（进程存活）"),
    MonitorState.LOST_DEAD_PID: ("🔴", "进程失联"),
    MonitorState.LOST_HUNG: ("🔴", "进程失联（疑似卡死）"),
    MonitorState.STALE_DATA: ("⚪", "监控进程未启动"),
}
# 进程「存活」状态集合：RUNNING 与 NETWORK_ISSUE 都说明进程还活着
ALIVE_STATES = {MonitorState.RUNNING, MonitorState.NETWORK_ISSUE}


def ws_label(ws: str) -> str:
    return _ALIVE_WS_LABELS.get(ws, (ws or "未知"))


def fmt_uptime(td) -> str:
    """把时间差格式化为「Xd Xh Xm Xs」中文运行时长。"""
    s = int(td.total_seconds())
    if s < 0:
        s = 0
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m, sec = divmod(rem, 60)
    if d:
        return f"{d}天 {h}时 {m}分 {sec}秒"
    if h:
        return f"{h}时 {m}分 {sec}秒"
    if m:
        return f"{m}分 {sec}秒"
    return f"{sec}秒"


def monitor_snapshot() -> dict:
    """统一读取并诊断监控进程状态，返回顶部状态条与运维 Tab 共用的同一份结论。"""
    health = storage.get_monitor_health()
    if health is None:
        return {"state": MonitorState.NEVER_STARTED, "age": None, "ws": "",
                "uptime": "—", "pid": None, "detail": "监控进程未启动",
                "error_flag": 0, "error_message": "", "started_at": None}
    state, detail = diagnose(health)
    now = storage.utcnow_naive()
    age = None
    hb_raw = health.get("last_heartbeat")
    if hb_raw:
        try:
            age = (now - datetime.strptime(
                hb_raw, "%Y-%m-%d %H:%M:%S")).total_seconds()
            if age < 0:
                age = 0.0
        except Exception:  # noqa: BLE001
            age = None
    uptime = "—"
    started = health.get("started_at")
    if started:
        try:
            uptime = fmt_uptime(
                now - datetime.strptime(started, "%Y-%m-%d %H:%M:%S"))
        except Exception:  # noqa: BLE001
            uptime = "—"
    return {"state": state, "age": age, "ws": health.get("ws_status", ""),
            "uptime": uptime, "pid": health.get("pid"), "detail": detail,
            "error_flag": health.get("error_flag", 0),
            "error_message": health.get("error_message", ""),
            "started_at": health.get("started_at")}


# P1-2：原 run_every=1（每秒整机重跑 + 每秒 DB 读）。判定阈值 ALIVE_STALE_SECONDS
# 默认 30s，1s 精度无意义。改成阈值的 1/10 且不低于 2s。
_ALIVE_RUN_EVERY = max(2, int(config.ALIVE_STALE_SECONDS) // 10)


@st.fragment(run_every=_ALIVE_RUN_EVERY)
def alive_indicator():
    """实时存活指示（顶部状态条）：秒级跳动，随时确认监控进程是否仍活跃。

    显示：进程状态 / 运行时长 / 最后心跳 / WS 状态 / 当前 UTC 时间。
    独立于数据区自动刷新，始终持续刷新——预警稀少时也能一眼判断系统存活。
    """
    c = theme_colors()
    now = storage.utcnow_naive()
    snap = monitor_snapshot()
    state = snap["state"]
    dot, label = _ALIVE_STATE_UI.get(state, ("⚪", "未知"))

    if state is MonitorState.NEVER_STARTED:
        bg = theme.MON_BG_NEVER_DARK if c["dark"] else theme.MON_BG_NEVER_LIGHT
        uptime_str = hb_str = "—"
        ws_str = "未运行"
    else:
        if state is MonitorState.RUNNING:
            bg = theme.MON_BG_RUNNING_DARK if c["dark"] else theme.MON_BG_RUNNING_LIGHT
        elif state is MonitorState.NETWORK_ISSUE:
            bg = theme.MON_BG_WARN_DARK if c["dark"] else theme.MON_BG_WARN_LIGHT
        else:
            bg = theme.MON_BG_ERROR_DARK if c["dark"] else theme.MON_BG_ERROR_LIGHT
        uptime_str = snap["uptime"]
        ws = snap["ws"]
        age = snap["age"]
        if state is MonitorState.STOPPED:
            ws_str = "已停止"
            hb_str = "—"
        elif state in ALIVE_STATES:
            ws_str = ws_label(ws)
            hb_str = f"{int(age)}s 前" if age is not None else "—"
        else:
            ws_str = "最后记录：" + ws_label(ws)
            hb_str = (f"{int(age)}s 前（超时）" if age is not None else "—")

    # P2-22：看门狗自身存活指示灯（独立读 key='watchdog' 心跳）。看门狗是「最后一道
    # 防线」，它静默死掉时监控进程仍可能正常——必须单独可见，否则守护消失无人知。
    wd = storage.get_watchdog_health()
    wd_str = "未运行"
    if wd and wd.get("last_heartbeat"):
        try:
            wd_age = max(0.0, (now - datetime.strptime(
                wd["last_heartbeat"], "%Y-%m-%d %H:%M:%S")).total_seconds())
            wd_str = ("✅" if wd_age <= int(config.WATCHDOG_STALE_SECONDS)
                      else f"⚠️ 失联 {int(wd_age)}s")
        except Exception:  # noqa: BLE001
            wd_str = "—"

    # I9/S3/F3：ws_str 源自 DB monitor_health.ws_detail（监控进程写入），是真正注入面；
    # label/uptime_str/hb_str 一并转义做纵深防御。颜色值/emoji 代码受控不转义。
    st.markdown(
        f"""
        <div style="background:{bg};border-radius:10px;padding:8px 14px;
             display:flex;align-items:center;gap:18px;flex-wrap:wrap;
             font-size:13px;color:{c['alive_text']};margin-bottom:10px;
             box-shadow:0 1px 3px rgba(60,55,50,0.05);">
          <span style="font-size:15px;font-weight:700;">{dot} {esc(label)}</span>
          <span>⏱ 运行时长：<b>{esc(uptime_str)}</b></span>
          <span>💓 最后心跳：<b>{esc(hb_str)}</b></span>
          <span>🔌 WS：<b>{esc(ws_str)}</b></span>
          <span>🐕 看门狗：<b>{esc(wd_str)}</b></span>
          <span style="margin-left:auto;color:{c['alive_sub']};
               font-variant-numeric:tabular-nums;">
            🕓 {now.strftime('%Y-%m-%d %H:%M:%S')} UTC</span>
        </div>
        """,
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------- 全局基调 CSS
# UI 设计规范（2026-09-21，深色沉浸）：设计令牌经 CSS 变量（:root）落地，
# 基底样式统一引用 var(--...)，令牌唯一来源是 theme.DESIGN_TOKENS。
# Streamlit 原生控件底色/主色由 .streamlit/config.toml 的 [theme] 负责，
# 这里只做 config 覆盖不到的细节——指标卡成卡、表格/按钮圆角、分隔线、
# 说明文字降饱和、统一区块留白。幂等：每次 rerun 注入同一份。

def _css_var(name: str) -> str:
    """DESIGN_TOKENS 的键 → CSS 变量名（下划线转连字符）。"""
    return name.replace("_", "-")


def _tokens_root() -> str:
    """把 theme.DESIGN_TOKENS 展开为 :root 内的 CSS 自定义属性。"""
    lines = [
        f"  --{_css_var(name)}: {val};"
        for name, val in theme.DESIGN_TOKENS.items()
    ]
    return ":root {\n" + "\n".join(lines) + "\n}"


_BASE_CSS_TMPL = """
<style>
__TOKENS__
/* 指标卡：深面细边圆角，弱化默认的裸数值观感 */
section[data-testid="stMetric"] {
  background: var(--surface-1);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 14px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.3);
}
section[data-testid="stMetric"] label { color: var(--text-tertiary); }
/* 表格：圆角 + 细边，替代默认直角 */
div[data-testid="stDataFrame"] {
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
}
/* 按钮：圆角；主色/悬停仍由主题 primaryColor 控制 */
.stButton > button { border-radius: 8px; }
/* 分隔线与说明文字：降饱和、低存在感 */
hr { border-color: var(--border); }
p[data-testid="stCaption"], .stCaption { color: var(--text-tertiary); }
/* expander：圆角细边，收起时近乎隐形 */
div[data-testid="stExpander"] {
  border: 1px solid var(--border);
  border-radius: 10px;
}
div[data-testid="stExpander"] details summary span { color: var(--text-primary); }
/* 版本徽标（顶部栏最右）：低存在感但一眼可辨；title 悬停给完整口径 */
.wv-badge {
  display: inline-block;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-1);
  color: var(--text-tertiary);
  font-size: 0.78rem;
  line-height: 1.7;
  white-space: nowrap;
  cursor: help;
}
</style>
"""
# CSS 含字面量 {}（:root 与规则块），故模板不能用 f-string；先单独拼好 :root
# （_tokens_root），再经 .replace 注入。令牌仍指向「唯一色彩真相源」theme.py。
_BASE_CSS = _BASE_CSS_TMPL.replace("__TOKENS__", _tokens_root())


def render_base_css() -> None:
    """注入全局基调样式（web.py 在 set_page_config 之后调用一次即可）。"""
    st.markdown(_BASE_CSS, unsafe_allow_html=True)


# ---------------------------------------------------------------- 顶部栏
def _on_symbol_or_interval_change() -> None:
    """切换交易对/周期时的缓存处理。

    S2-5（2026-09-16）：原实现一律 `.clear()` 三个**全局**缓存
    （data.get_shared_bars / chart._fractal_cache / chart._figure_cache）→
    多标签页各看不同标的时会互相踢缓存，表现为「切来切去图表反复重算」。
    而这三个缓存的键**本就含 symbol/interval**：
      · get_shared_bars(symbol, interval, limit) —— st.cache_resource 按参数分键
      · chart._fractal_cache —— 内容键（symbol/interval/last_dt/bars 长度）
      · chart._figure_cache  —— 含 _view_fp（x_range 指纹）
    所以「切过去看到旧标的的数据」这个原始顾虑并不成立，无需整体清空。
    这里只做**确实需要**的一件事：清掉本会话的K线仓与视窗状态
    （`reset_bar_store()` 只动 `st.session_state`，属会话级，
    不会影响其它标签页 —— 与原来清全局模块缓存截然不同）。

    真正需要「立刻拿最新数据」时，用面板的「立即刷新」按钮，
    或等 get_shared_bars 的 ttl(45s) 自然过期。
    """
    from panels import data

    data.reset_bar_store()


def _turnover_caption(age: float, status: str) -> str:
    """成交额层的新鲜度/降级说明（面板底部 caption 用）。

    刻意「有问题才吭声」：正常刷新与用户主动关闭都不占地方；后台加载中 / 暂用旧表
    属于过渡态，用普通文字；只有真降级（刷新失败、不可用）才标 ⚠️，
    否则用户会以为排序坏了。
    """
    if "关闭" in status:
        return ""
    if status:
        if any(w in status for w in ("失败", "不可用")):
            return f" · ⚠️ {status}"
        return f" · {status}"
    if age is None or age < 0:
        return ""
    mins = int(age // 60)
    return " · 成交额排序刚刷新" if mins < 1 else f" · 成交额排序 {mins} 分钟前刷新"


# ---------------------------------------------------------------- 逐键联想（type-ahead）
_TYPEAHEAD_ALIAS_MAX = 2          # label 里最多带几个中文名（控 payload）
_TYPEAHEAD_OFFDOMAIN = "不在当前检索域"
# "添加"类表单的占位选项：选中它等同没选（保留旧文本框留空时的提示行为）。
# 下拉不像文本框有"空"这个状态，不塞哨兵就会默认停在第一个（最活跃）品种，
# 用户点"添加"于是加错东西——这条不是洁癖，是防误操作。
PICKER_UNSET = "（未选择）"


def typeahead_labels(infos: list, aliases: dict | None = None) -> dict[str, str]:
    """symbol → 下拉显示串，**这个串同时就是浏览器里逐键过滤要匹配的文本**。

    为什么把中文名打进 label、而不是等用户在关键字框里按回车：Streamlit 1.63 的
    selectbox / multiselect 下拉自带搜索框，其过滤规则是 react-select 的
    `matchFrom: 'any'`（子串匹配、忽略大小写与重音），而被匹配的字符串是
    ```${label} ${value}```。于是只要 label 里出现过的片段就能被"敲出来"：

      · 敲一个字母 `a` → 所有含 a 的品种立刻全列出来（不必先想好完整代码）；
      · 敲中文「比特」→ 命中 BTCUSDT（以前必须先走关键字框并按回车）；
      · 敲 `ETH USDT` → 命中 ETHUSDT（`base 空格 quote` 在 label 里是连续片段）。

    label 刻意保持简短：`代码 · base quote · 中文名1/中文名2`。实测当前检索域
    829 个标的约 23KB、构建 1.1ms；即使切到 `spot_all`（约 3700 个）也只是 ~110KB
    量级，下拉本身是虚拟列表，不会卡。
    """
    table = (symbol_search.load_symbol_aliases(config.SYMBOL_ALIASES)
             if aliases is None else aliases)
    out: dict[str, str] = {}
    for it in infos:
        sym = str(getattr(it, "symbol", "") or "")
        if not sym:
            continue
        base = str(getattr(it, "base", "") or "")
        quote = str(getattr(it, "quote", "") or "")
        names = [str(a) for a in (table.get(base) or []) if a][:_TYPEAHEAD_ALIAS_MAX]
        tail = " ".join(x for x in (base, quote) if x)
        parts = [sym] if tail == sym else ([sym, tail] if tail else [sym])
        if names:
            parts.append("/".join(names))
        out[sym] = " · ".join(parts)
    return out


def typeahead_options(infos: list, *, watchlist: list[str] | None = None,
                      turnover: dict[str, float] | None = None,
                      extra: Iterable[str] = (),
                      aliases: dict | None = None,
                      ) -> tuple[list[str], dict[str, str]]:
    """全量标的的**有序**下拉选项 + 显示串（逐键联想的数据源）。

    返回 (options, labels)。顺序：自选（按加入顺序）→ 其余按 24h 成交额降序
    （没有成交额表时退回代码长度→字典序）。`extra` 用于"值必须能在选项里"的
    兜底——预警框里存着一个已下架的代码时，若它不在 options 里，控件会直接把它
    丢掉甚至报错，所以把它追加到末尾并在 label 上标注「不在当前检索域」。

    客户端过滤保持这个顺序不变（react-select 只做筛选不做重排），所以"哪个品种
    更该被先看到"仍然由服务端决定，跟 `symbol_options` 的精筛排序是同一套依据。
    """
    labels = typeahead_labels(infos, aliases=aliases)
    ranked = [str(getattr(i, "symbol", "") or "") for i in infos]
    ranked = [s for s in ranked if s]
    available = set(ranked)

    raw_watch = (storage.watchlist_symbols() if watchlist is None
                 else [str(s).upper() for s in (watchlist or [])])
    watch = [s for s in raw_watch if s in available]
    rest = [s for s in ranked if s not in set(watch)]
    ordered = watch + (symbol_search.sort_by_activity(rest, turnover) if turnover
                       else sorted(rest, key=lambda s: (len(s), s)))

    # extra 里不在检索域的值：仍然给出（否则控件会吞掉已保存的值），但明确标注
    unknown = [str(s).upper() for s in extra if s and str(s).upper() not in available]
    for sym in unknown:
        labels.setdefault(sym, f"{sym} · （{_TYPEAHEAD_OFFDOMAIN}）")
    return ordered + [s for s in unknown if s not in ordered], labels


def render_symbol_picker(label: str, *, options: list[str], labels: dict[str, str],
                         key: str, value: str | None = None,
                         values: Iterable[str] | None = None,
                         help: str | None = None, placeholder: str | None = None,
                         accept_new: bool = False, disabled: bool = False,
                         on_change=None):
    """带逐键联想的品种选择控件（给 `values` 就是多选，否则单选）。

    `filter_mode="contains"` 是这里的关键选择，不是随手写的：Streamlit 默认是
    `"fuzzy"`（按**in-order 子序列**匹配、并且**按匹配分数重排**），既不符合
    "含该字母的品种全部列出来"，还会把服务端算好的自选/成交额顺序冲掉；
    `"prefix"` 又只认开头。`"contains"` = 大小写不敏感的**子串**匹配且不重排。

    只走 `index=` / `default=`，本函数自己**不预置 session_state**：同传 key 与
    value/default、而状态里已有该 key，Streamlit 会报「default 与 SessionState
    冲突」（本项目踩过，见 tests 里的注释）。新增的两个控件（运维「添加交易对」、
    预警「额外预警品种」）因此是干净的。⚠️ 顶部栏 `key="symbol"` 是例外：它的
    session_state 由 `panels/state.py` 为 URL 同步预置，所以仍会带那条
    "created with a default value but also had its value set via the Session State
    API" 提示——这是加联想层之前就有的既有行为，不是这里引入的。
    """
    fmt = lambda sym: labels.get(sym) or sym  # noqa: E731  # 缺标签时回退原代码
    if values is not None:
        return st.multiselect(label, options=list(options), default=list(values),
                              key=key, format_func=fmt, help=help, disabled=disabled,
                              placeholder=placeholder, filter_mode="contains",
                              accept_new_options=accept_new, on_change=on_change)
    opts = list(options)
    idx = opts.index(value) if value in opts else 0
    return st.selectbox(label, options=opts, index=idx, key=key, format_func=fmt,
                        help=help, disabled=disabled, placeholder=placeholder,
                        filter_mode="contains", accept_new_options=accept_new,
                        on_change=on_change)


def picker_options(*, extra: Iterable[str] = (), use_turnover: bool = True
                   ) -> tuple[list[str], dict[str, str]]:
    """一站式取"可逐键联想的品种下拉数据"（供运维/预警等 Tab 复用，排序口径同源）。

    成交额层走 `data_feed.get_24h_turnover()` 的 TTL 缓存（默认 10 分钟），命中缓存
    零网络请求；`use_turnover=False` 时彻底不碰这一层（退回代码长度→字典序），
    离线用例与"不想为排序多发一次请求"的场景用它。
    """
    infos = load_symbol_infos()
    turnover = None
    if use_turnover:
        turnover, _age, _status = data_feed.get_24h_turnover()
        turnover = turnover or None
    return typeahead_options(infos, turnover=turnover, extra=tuple(extra or ()))


# ---------------------------------------------------------------- 顶部栏候选（精筛）
def symbol_options(query: str, infos: list, current: str,
                   aliases: dict | None = None,
                   watchlist: list[str] | None = None,
                   turnover: dict[str, float] | None = None,
                   ) -> tuple[list[str], int, str]:
    """关键字精筛：query → 下拉选项 + 隐藏数 + 提示语（纯函数，便于离线单测）。

    ⚠️ 现状（2026-09-15）：它的 UI 入口——顶部栏「搜索交易对」文本框——已移除，
    因为它与「交易对」下拉的逐键联想高度重复（实测 12 组关键字里 8 组命中集合
    完全一致）。函数本体保留的两个理由：① 它是 `symbol_search` 分级打分在面板侧
    装配的唯一回归入口（tests/test_symbol_search.py、test_watchlist.py、
    test_turnover.py 直接打它）；② 以后若要把精筛以折叠区/popover 形式加回来，
    这就是现成实现。移除后下拉**做不到**的三件事也记在这里，免得又当 bug 查：
    多关键字 AND 且顺序无关（如「USDT BTC」）、错一位容错（如「BTCUSDY」）、
    按命中质量重排（搜「btc」时 BTCUSDT 会排在高成交量的 SOLBTC 等后面）。

    排序优先级：**分级分数 > 本市场主流计价 > 24h 成交额 > 代码长度 > 字典序**。

    - 有关键字：走 `symbol_search`（多关键字 AND + 分级打分），全量命中参与排序，
      只渲染前 _DROPDOWN_LIMIT 条，其余计入 `hidden` 并在提示语里明示（不再静默截断）；
    - 无关键字：**自选 → 热门 → 最活跃的前 50 个兜底**（自选来自 storage.watchlist，
      按加入顺序）；不在当前检索域（如切到永续后留下的现货自选）自动跳过，不塞进下拉；
    - 当前选中标的**始终**保留在选项里（否则 selectbox 会跳掉），但不计入命中数；
    - `aliases`/`watchlist` 缺省时各自去读词表文件与数据库（词表内部按 mtime 缓存）；
      `turnover` 只接受调用方显式传入（None 即不参与排序），保证本函数不偷偷发网络请求。
    """
    all_symbols = [i.symbol for i in infos]
    available = set(all_symbols)
    query = (query or "").strip()
    # 主流计价币加权：检索域不限计价币时（如 spot_all）同分组按字典序会把
    # SOLBTC 排在 SOLUSDT 前面，这里按当前域的主计价币顶一下
    quotes = config.universe_quote_assets()
    preferred = quotes[0] if quotes else "USDT"

    if query:
        table = (symbol_search.load_symbol_aliases(config.SYMBOL_ALIASES)
                 if aliases is None else aliases)
        res = symbol_search.search(query, infos, limit=_DROPDOWN_LIMIT,
                                   preferred_quote=preferred, aliases=table,
                                   turnover=turnover)
        matches, total, hidden = list(res.matches), res.total, res.hidden
        if not total:
            note = "无匹配标的（可搜中文如「比特币」、base 如 BTC、计价币如 USDC）"
        elif hidden:
            note = f"命中 {total} 个 · 另有 {hidden} 个未显示，继续输入缩小范围"
        else:
            note = f"命中 {total} 个"
    else:
        raw_watch = (storage.watchlist_symbols()
                     if watchlist is None else list(watchlist or []))
        watch = [s for s in raw_watch if s in available]
        skipped_watch = len(raw_watch) - len(watch)
        # 有序去重拼接：HOT_SYMBOLS 里 DEFAULT_SYMBOL 与 BTCUSDT/ETHUSDT 会重复出现
        matches: list[str] = []
        for sym in watch + [s for s in HOT_SYMBOLS if s in available]:
            if sym not in matches:
                matches.append(sym)
        rest = [s for s in all_symbols if s not in set(matches)]
        # 兜底那 50 个：有成交额表就按活跃度排（留空时看到"今天谁在被交易"），
        # 没有表则退回原来的列表序（稳定、不依赖网络）
        matches += (symbol_search.sort_by_activity(rest, turnover)[:50]
                    if turnover else rest[:50])
        hidden = max(0, len(all_symbols) - len(matches))
        lead = f"自选 {len(watch)} · " if watch else ""
        extra = (f"（{skipped_watch} 个自选不在当前检索域，已跳过）"
                 if skipped_watch else "")
        note = (f"{lead}显示热门 {len(matches) - len(watch)} 个，"
                f"输入关键字检索全部 {len(all_symbols)} 个{extra}")

    # 当前选中标的始终保留（否则下拉会跳走），但不计入命中数/热门数
    if current and current not in matches and current in available:
        matches.insert(0, current)
    return matches, hidden, note


def render_version_badge() -> None:
    """顶部栏**最右**的版本徽标：`🔖 R5 · 10-05 · 4e9c6c4d`（悬停给完整口径）。

    口径见 `version_info.py` 模块头（2026-10-05 用户要求「右上角显示当前版本号，
    并把以前的改动都编号」）：
      · `R5`   ＝ **哪一批**改动（人工维护，同步写进 `CHANGELOG.md`）；
      · `4e9c6c4d` ＝ 进程里跑的**到底是不是**这份代码（`code_fingerprint` 自动算）。
    ⚠️ 两者**不可互相替代**：改了代码忘重启时 R 号不变、指纹与磁盘不一致 —— 只看 R 号
    会误以为"已生效"（2026-09-28「图上有、推送没有」事故即此）。

    徽标纯展示，任何异常都降级成一行提示，**绝不能把面板搞挂**。
    """
    try:
        import version_info as vi

        text, tip = vi.badge_text(), vi.tooltip()
    except Exception:  # noqa: BLE001
        text, tip = "版本未知", "读取 version_info 失败"
    # ⚠️ `title` 属性里的双引号会截断 HTML 属性 ⇒ 一律换成单引号
    tip = str(tip).replace('"', "'")
    st.markdown(
        f'<div class="wv-badge" title="{tip}">🔖 {text}</div>',
        unsafe_allow_html=True,
    )


def render_top_bar() -> None:
    """顶部固定栏：存活指示 + 标的/周期快速切换（T3-1，原侧栏顶部控件提到主区）。"""
    alive_indicator()

    infos = load_symbol_infos()
    all_symbols = [i.symbol for i in infos]
    current = st.session_state.get("symbol", config.DEFAULT_SYMBOL)
    # 若默认交易对在当前数据源不存在，回退到可用品种，避免图表空白
    if current not in all_symbols and config.SYMBOL in all_symbols:
        st.session_state["symbol"] = config.SYMBOL
        current = config.SYMBOL

    watch = storage.watchlist_symbols()
    watched = str(current or "").upper() in {s.upper() for s in watch}
    # 24h 成交额：内部按 TTL 节流（默认 10 分钟一次），命中缓存零网络请求
    turnover, tv_age, tv_status = data_feed.get_24h_turnover()

    col_sym, col_iv, col_star, col_btn, col_ver = st.columns(
        [3.2, 1.2, 1.0, 1.0, 1.3])
    # 「搜索交易对」文本框已于 2026-09-15 移除：实测与「交易对」下拉的逐键联想
    # 高度重复（12 组关键字里 8 组命中集合完全一致，其余仅差在多关键字 AND 顺序
    # 无关 / 错一位容错 / 命中质量重排）。两个并排的检索入口会让人先问"该用哪个"。
    matches, labels = typeahead_options(infos, watchlist=watch,
                                        turnover=turnover or None, extra=(current,))
    with col_sym:
        render_symbol_picker("交易对", options=matches, labels=labels, value=current,
                             key="symbol", placeholder="敲代码 / 中文即可联想",
                             on_change=_on_symbol_or_interval_change)
    with col_iv:
        st.selectbox("K线周期", options=list(config.SUPPORTED_INTERVALS),
                     key="interval",
                     on_change=_on_symbol_or_interval_change)
    with col_star:
        st.markdown("<div style='height:2px'></div>", unsafe_allow_html=True)
        if st.button("★ 已自选" if watched else "☆ 加自选", key="btn_watch_toggle",
                     help="自选标的固定排在下拉最前面（只影响选标的，不影响计算与推送）"):
            _now_in, msg = storage.toggle_watchlist(current)
            st.toast(msg)
            st.rerun()
    with col_btn:
        # 标的列表变化很慢（缓存默认 6h），新上/下架时用本按钮强制重拉
        st.markdown("<div style='height:2px'></div>", unsafe_allow_html=True)
        if st.button("↻ 刷新列表", key="btn_refresh_symlist",
                     help="重新拉取币安标的列表与 24h 成交额（新上市/下架交易对立即生效）"):
            refresh_symbol_list()
            data_feed.reset_turnover_cache()
            st.toast("标的列表与成交额已重新拉取")
            st.rerun()
    with col_ver:
        # 右上角版本徽标（R 号 + 代码指纹）。放最右列 ⇒ 视觉上即"界面右上角"，
        # 且顶部栏常驻、不随 Tab 切换（不需要任何 fixed 定位，避开内容遮挡）。
        st.markdown("<div style='height:4px'></div>", unsafe_allow_html=True)
        render_version_badge()
    st.caption(f"检索域：{config.universe_label()} · 共 {len(all_symbols)} 个标的可用 · "
               "点开「交易对」直接敲即可联想（子串匹配、支持中文别名如「比特」）"
               f"{_turnover_caption(tv_age, tv_status)} · "
               f"数据源 {config.rest_base()}")


# 数据源角标：label →（名称, 是否常驻）。常驻项永远显示，其余只在有过记录时出现。
_DATA_SOURCES: tuple[tuple[str, str, bool], ...] = (
    ("engine_build", "缠论引擎", True),
    ("live_price", "实时价", True),
    ("symbol_list", "标的列表", False),
    ("live_bars", "实时K线", False),
    ("alert_price", "价警取价", False),
    ("db_save", "数据库写入", False),
    ("resync", "全量重建", False),
    ("backfill", "缺口对账", False),
)


# ---------------------------------------------------------------- 数据源状态角标
def data_source_status_bar() -> None:
    """I5/H2：数据源健康角标（UI 柔和重设计后默认折叠收纳）。

    数据来自 error_handling.FAILURES 计数器。核心两项常驻（用户最需要知道"引擎在跑吗、
    价新鲜吗"），其余按 `_DATA_SOURCES` 顺序、**只在有过记录时**显示——以前只展示两处，
    标的列表/取价/DB 写入/重建失败的计数攒了一堆却看不见。
    应在数据采集之后渲染，才能反映本次结果。

    2026-09-16 布局重排：九个状态块平铺在图表上方，是首屏视觉杂乱的主要来源。
    现收进 expander——**全部正常时默认收起**（标题只报一句摘要），
    **任一数据源连续失败时自动展开**并点亮标题，诊断信息不丢、平时不打扰。
    """
    sources = [(label, name) for label, name, always in _DATA_SOURCES
               if always or FAILURES.snapshot(label)["ever_seen"]]
    now = time.time()
    failing = [name for label, name, _always in _DATA_SOURCES
               if FAILURES.snapshot(label)["fail_count"] > 0]
    if failing:
        title = f"⚠️ 数据源异常：{'、'.join(failing)}（点击查看详情）"
    else:
        title = "🔌 数据源健康（全部正常，点击展开明细）"
    with st.expander(title, expanded=bool(failing)):
        cols = st.columns(max(1, len(sources)))
        for col, (label, name) in zip(cols, sources, strict=False):
            snap = FAILURES.snapshot(label)
            with col:
                if not snap["ever_seen"]:
                    st.info(f"ℹ️ {name}：尚未采集")
                elif snap["fail_count"] > 0:
                    st.error(f"❌ {name}：连续失败 {snap['fail_count']} 次")
                    if snap["last_error"]:
                        st.caption(snap["last_error"][:80])
                else:
                    ago = int(now - snap["last_success_ts"])
                    st.success(f"✅ {name}：{ago}s 前正常")


# ---------------------------------------------------------------- 数据加载错误降级页
def render_data_error(symbol: str, interval: str, exc: Exception) -> None:
    """数据层加载失败时的优雅降级（修复「UI 无法加载」的空白页观感）。

    原实现用 st.stop()：数据拿不到时整页只剩顶部状态条 + 一行错误，用户误以为
    「界面打不开」。现改为：明确诊断（错误/数据源/当前代理）+ 可点「重试」+
    兜底展示数据库里已有的历史信号，页面永远可用。
    """
    c = theme_colors()
    msg = str(exc)
    # I9/S3/F3：str(exc) 与 symbol/interval（可能来自 URL 参数）转义后再拼接
    st.markdown(
        f"""
        <div style="border-left:4px solid {theme.ERROR_ACCENT};background:{c['err_bg']};
             border-radius:6px;padding:12px 16px;margin:8px 0;color:{c['err_text']};">
          <div style="font-weight:700;font-size:15px;margin-bottom:4px;">
            ⚠️ 行情数据加载失败（{esc(symbol)} · {esc(interval)}）</div>
          <div style="font-size:13px;line-height:1.6;">{esc(msg[:300])}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.caption(
        f"检索域：{config.universe_label()} · 数据源：{config.rest_base()} · "
        f"当前代理：{config.mask_url(config.HTTP_PROXY) if config.HTTP_PROXY else '（无，直连）'}"
    )
    st.info(
        "提示：若为 SSL / 连接 / 502 错误，多为国内直连币安合约端点受限。"
        "请在项目 `.env` 设置可用的 `HTTP_PROXY`（如 `http://127.0.0.1:7897`）"
        "后重启面板；或确认网络可访问该数据源。"
    )
    if st.button("🔄 重试加载", key="btn_retry_load", use_container_width=True):
        # C3：清空只读K线缓存，强制重拉
        get_shared_bars.clear()
        st.rerun()
    # 兜底：展示数据库中已有的历史信号，避免整页空白
    try:
        sigs = storage.query_signals(symbol, interval, limit=50)
    except Exception:  # noqa: BLE001
        sigs = []
    if sigs:
        st.markdown("**数据库中的历史信号（离线可读）**")
        st.dataframe(pd.DataFrame(sigs), width="stretch", hide_index=True,
                     height=240, key="chanlun_err_table")


# ---------------------------------------------------------------- 页脚
def render_footer() -> None:
    st.markdown("---")
    st.caption(
        f"页面渲染时间：{storage.utcnow_str()} (UTC) · "
        f"数据库：{config.DB_PATH} · 本面板仅作信号提示，不构成投资建议"
    )
