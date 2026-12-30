"""🔬 链路透视 Tab（2026-10-17）—— 把后台监测过程摊开看。

用户诉求：「如何拉取 K 线、如何判断买卖点，这个过程要能看见。」

四个区块 = 数据流的实际顺序：

  ① **数据接入**：数据源 / WS 状态 / 最后收盘 K 线 / 延迟（根）/ 缺口累计
  ② **结构加工**：K线 → 分型 → 笔 → 笔中枢 → 段 → 段中枢 → 高级别的**漏斗**
  ③ **判定现场**：当前每种信号的**引擎原始输出**（has_signal / 类型 / 面积比 / 中枢 / message）
  ④ **推送闸门**：从 `monitor.log` 解析最近被拦下的原因（冷却 / 通道 / 白名单 / 超龄 / 去重）

⚠️ 口径说明（必须让用户看见）：
  · ①的「WS 状态 / 心跳」来自**监控进程**落库的 `monitor_health`；
  · ②③是**面板进程自己复算**的（与监控进程同一套 `engine_factory`，但对象独立）；
  · 两边的 `bars/bi/seg` 数量若不一致，多半是「最后一根K线到达时间不同」，不是 bug。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import streamlit as st

import config
import storage
from intervals import interval_seconds
from panels import common, data

# 日志里的「拦截原因」模式（顺序即优先级）
_GATE_PATTERNS = (
    (re.compile(r"仅入库不推送（([^）]*)）：(.+)$"), "仅入库不推送"),
    (re.compile(r"跳过「超龄」暂定信号：([^ ]+) ([^ ]+) \| ([^ ]+)"), "超龄暂定"),
    (re.compile(r"跳过「过期越界」信号"), "过期越界"),
    (re.compile(r"同一笔已告警过（([^）]*)）"), "同一笔去重"),
    (re.compile(r"冷却中，距上次告警"), "冷却中"),
    (re.compile(r"通道已关闭"), "通道关闭"),
    (re.compile(r"不在推送白名单"), "白名单"),
    (re.compile(r"同一锚定段已报过"), "同锚去重"),
)


def render() -> None:
    """🔬 链路透视 Tab 入口（2026-10-17 用户口径：要**实时流**，不是表格）。

    主视图 = **每 2 秒刷新的滚动日志流**（像命令提示符 / `tail -f`）：
    能实时看到「拉了哪根 K 线 → 判了什么买卖点 → 更新到哪（笔/中枢/段）」。
    静态快照（数据接入/结构漏斗/判定现场/闸门）收进折叠区，按需展开。
    """
    symbol = st.session_state["symbol"]
    interval = st.session_state["interval"]
    st.subheader(f"{symbol} · {interval} 实时监测流")
    st.caption(
        "每 2 秒自动刷新，**最新在最下面**。"
        "看得到：拉了哪根K线（OHLC + 笔/中枢数）→ 判出什么信号（★）→ 为什么没推（拦截）。"
    )

    _render_live_stream(symbol, interval)

    # 静态快照默认**不加载**：它要建引擎（2~5s），会拖慢实时流的首次打开。
    # 需要时手动打开开关（与实时流互不阻塞）。
    if st.toggle("📊 加载静态快照（结构漏斗 / 判定现场 / 闸门）", key="load_snapshot"):
        with st.expander("当前快照", expanded=True):
            _section("① 数据接入：K 线怎么来")
            _render_ingest(symbol, interval)
            eng = _panel_engine(symbol, interval)
            if eng is not None:
                _section("② 结构加工：K 线 → 分型 → 笔 → 段 → 中枢")
                _render_funnel(symbol, interval, eng)
                _section("③ 判定现场：当前每种信号的引擎原始输出")
                _render_judgement(eng)
            _section("④ 推送闸门：最近被拦下的原因")
            _render_gates()


# ------------------------------------------------------------------ 实时流（主视图）
_STREAM_MODES = ["全部", "仅K线", "仅信号", "仅拦截"]
_SIGNAL_KEYS = ("★", "检测到", "进入背驰段", "已撤销", "已作废", "已确认")
_GATE_KEYS = ("仅入库不推送", "跳过", "冷却", "同一笔已告警", "通道已关闭", "白名单")


def _stream_match(line: str, mode: str) -> bool:
    if mode == "仅K线":
        return "K线收盘" in line
    if mode == "仅信号":
        return any(k in line for k in _SIGNAL_KEYS)
    if mode == "仅拦截":
        return any(k in line for k in _GATE_KEYS)
    return True


def _render_status_strip() -> None:
    """一行状态：**当前启用的监控组合**更新到哪根 K 线 / 笔 / 中枢 / 段。

    ⚠️ `engine_status` 里会残留**历史上监控过、后来删掉**的组合（实测 59 个），
    必须按 `get_enabled_interval_targets()` 收窄，否则状态条会被僵尸行淹没。
    """
    try:
        targets = {(str(t.get("symbol")), str(t.get("interval")))
                   for t in (storage.get_enabled_interval_targets() or [])}
    except Exception:  # noqa: BLE001
        targets = set()
    try:
        rows = storage.query_status() or []
    except Exception:  # noqa: BLE001
        rows = []
    if targets:
        status_map = {(str(r.get("symbol")), str(r.get("interval"))): r for r in rows}
        rows = [status_map.get(t, {"symbol": t[0], "interval": t[1]})
                for t in sorted(targets)]
    if not rows:
        st.caption("（暂无引擎状态：监控进程尚未写入 `engine_status`）")
        return
    h = storage.get_monitor_health() or {}
    parts = []
    for r in rows:
        _dt = str(r.get("last_bar_dt") or "—")
        parts.append(
            f"`{r.get('symbol')} {r.get('interval')}` {_dt[5:16]} "
            f"笔{r.get('bi_count') or 0}/枢{r.get('zs_count') or 0}/段{r.get('seg_count') or 0}"
        )
    st.caption(" ｜ ".join(parts))
    st.caption(
        f"共 **{len(rows)}** 个组合 ｜ WS **{h.get('ws_status') or '—'}** ｜ "
        f"心跳 {str(h.get('last_heartbeat') or '—')[:19]} ｜ PID {h.get('pid') or '—'}"
    )


def _render_live_stream(symbol: str, interval: str) -> None:
    c1, c2, c3, c4 = st.columns([2, 1, 1, 1])
    with c1:
        mode = st.radio("过滤", _STREAM_MODES, horizontal=True,
                        key="stream_mode", label_visibility="collapsed")
    with c2:
        rows = int(st.selectbox("行数", [60, 120, 200, 400], index=0,
                                key="stream_rows", label_visibility="collapsed"))
    with c3:
        # 用户 2026-10-17：默认**显示全部品种/周期**（后台的一切工作）
        only_cur = st.checkbox("只看当前标的", value=False, key="stream_only_cur")
    with c4:
        paused = st.checkbox("暂停滚动", value=False, key="stream_pause")

    @st.fragment(run_every=2)
    def _body() -> None:
        _render_status_strip()
        path = Path(config.LOG_DIR) / "monitor.log"
        lines = _tail(path, 5000)
        out: list[str] = []
        for ln in lines:
            if only_cur and symbol not in ln:
                continue
            if not _stream_match(ln, mode):
                continue
            out.append(ln)
        if paused:
            st.caption("⏸ 已暂停（内容冻结；取消勾选即恢复滚动）")
            return
        st.code("\n".join(out[-rows:]) or "（暂无匹配日志）", language=None)

    _body()


def _section(title: str) -> None:
    st.markdown(f"#### {title}")


# ------------------------------------------------------------------ ① 数据接入
def _status_row(symbol: str, interval: str) -> dict:
    """`storage.query_status` 返回 `list[dict]`，这里统一取第一行（无则空 dict）。"""
    try:
        rows = storage.query_status(symbol, interval) or []
        return dict(rows[0]) if rows else {}
    except Exception:  # noqa: BLE001
        return {}


def _render_ingest(symbol: str, interval: str) -> None:
    h = storage.get_monitor_health() or {}
    st_db = _status_row(symbol, interval)
    iv_sec = float(interval_seconds(interval, default=900) or 900)

    last_dt = st_db.get("last_bar_dt")
    lag_bars = None
    if isinstance(last_dt, str) and last_dt:
        try:
            dt = datetime.fromisoformat(last_dt)
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            lag_bars = (now - dt).total_seconds() / iv_sec
        except ValueError:
            lag_bars = None

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("数据源", f"{config.DATA_PROVIDER} / {config.MARKET_TYPE}",
              help=f"REST: {getattr(config, 'BINANCE_REST_URL', '-')}")
    c2.metric("WS 状态", h.get("ws_status") or "未知",
              help=(h.get("ws_detail") or "监控进程心跳落库的 WebSocket 状态"))
    c3.metric("最后收盘 K 线", str(last_dt or "—")[:16],
              delta=(f"滞后 {lag_bars:.1f} 根" if lag_bars is not None else None),
              delta_color="inverse")
    c4.metric("最后心跳", str(h.get("last_heartbeat") or "—")[:19],
              help="监控进程心跳；超过 MONITOR_STALE_SECONDS 未刷新即判失联")

    st.caption(
        "**拉取链路**：币安 WS（仅收盘 K 线）→ `kline_msg_to_raw_bar()` 数值校验 "
        "→ `engine.update(bar)` 增量喂入（MACD 增量 / 笔管线 append）→ 结构缓存失效、下次访问重算。"
        "WS 断流时由 REST 兜底 + 心跳对账补齐。"
    )


# ------------------------------------------------------------------ ② 结构漏斗
def _panel_engine(symbol: str, interval: str):
    limit = int(getattr(config, "CHART_COMPUTE_BARS", 2000) or 2000)
    try:
        bars = data.get_shared_bars(symbol, interval, limit)
        return data.build_panel_engine_cached(symbol, interval, list(bars))
    except Exception as exc:  # noqa: BLE001
        common.render_data_error(symbol, interval, exc)
        return None


def _render_funnel(symbol: str, interval: str, eng) -> None:
    db = _status_row(symbol, interval)
    rows = [
        ("K 线（已收盘）", len(eng.bars), db.get("bars")),
        ("分型", len(eng.fx_list), None),
        ("笔", len(eng.bi_list), db.get("bi_count")),
        ("笔中枢（全部/有效）", f"{len(eng.zs_list)} / {len(eng.valid_zs_list)}",
         db.get("zs_count")),
        ("段", len(eng.seg_list), db.get("seg_count")),
        ("段中枢", len(eng.seg_zs_list), None),
        ("高级别中枢（第2层）", len(eng.high_level_zs_list), None),
        ("第3层中枢", len(eng.higher_level_zs_list), None),
    ]
    st.dataframe(
        [{"环节": a, "面板复算": str(b), "监控进程(DB)": (str(c) if c is not None else "—")}
         for a, b, c in rows],
        use_container_width=True, hide_index=True,
    )
    st.caption(
        f"**加工链路**：包含处理(`bi_include`) → 严格分型(`bi_fx`) → 笔(`bi_build`, "
        f"间距≥MIN_GAP) → 笔中枢(`bi_zs`) → 段(`segment`, 特征序列) → 段中枢(`segment_zs`) "
        f"→ 高级别中枢（升格/扩张/延伸）。当前：`BI_ENGINE={config.BI_ENGINE}`、"
        f"`SEG_MODE={config.SEG_MODE}`、`TREND_CRITERION={config.TREND_CRITERION}`。"
    )
    if eng.gap_count:
        st.warning(
            f"时序缺口累计 **{eng.gap_count} 次 / 缺 {eng.gap_missing_bars} 根**；"
            f"最近一次：{eng.last_gap}"
        )


# ------------------------------------------------------------------ ③ 判定现场
def _render_judgement(eng) -> None:
    rows: list[dict] = []

    def _add(layer: str, name: str, hit: bool, detail: str, msg: str) -> None:
        rows.append({"层": layer, "信号": name,
                     "命中": "✅" if hit else "—", "关键数值": detail,
                     "说明": (msg or "")[:160]})

    # 笔级背驰
    try:
        d = eng.check_divergence() or {}
        _add("笔级", "背驰", bool(d.get("has_divergence")),
             f"ratio={d.get('ratio')}",
             str(d.get("message") or ""))
    except Exception as exc:  # noqa: BLE001
        _add("笔级", "背驰", False, "—", f"异常：{exc}")

    # 笔级买卖点
    for name, fn in (("一/二/三买", "check_buy_point"), ("一/二/三卖", "check_sell_point")):
        try:
            r = getattr(eng, fn)()
            _add("笔级", name, bool(getattr(r, "has_signal", False)),
                 f"类型={getattr(r, 'buy_type', None) or getattr(r, 'sell_type', None) or '-'}",
                 str(getattr(r, "message", "") or ""))
        except Exception as exc:  # noqa: BLE001
            _add("笔级", name, False, "—", f"异常：{exc}")

    # 段背驰
    try:
        sd = eng.check_segment_divergence()
        _add("段级", "背驰（窗口）", bool(getattr(sd, "has_divergence", False)),
             f"ratio={getattr(sd, 'ratio', None)}",
             str(getattr(sd, "message", "") or ""))
    except Exception as exc:  # noqa: BLE001
        _add("段级", "背驰（窗口）", False, "—", f"异常：{exc}")

    # 段级六类
    for name, fn in (("段一/二/三买", "check_segment_buy_point"),
                     ("段一/二/三卖", "check_segment_sell_point")):
        try:
            r = getattr(eng, fn)()
            _add("段级", name, bool(getattr(r, "has_signal", False)),
                 f"类型={getattr(r, 'point_type', None) or '-'} | "
                 f"area {getattr(r, 'area_in', None)}→{getattr(r, 'area_out', None)}",
                 str(getattr(r, "message", "") or ""))
        except Exception as exc:  # noqa: BLE001
            _add("段级", name, False, "—", f"异常：{exc}")

    st.dataframe(rows, use_container_width=True, hide_index=True)
    st.caption(
        "**判定口径**：一类=段背驰（离开段创新极值 + `area_out/area_in < "
        f"SEG_DIV_AREA_RATIO({config.SEG_DIV_AREA_RATIO})`）；二类=一买后首次回调不破极值"
        f"（`SEG_BP2_REQUIRE_SEG1_EXIST={config.SEG_BP2_REQUIRE_SEG1_EXIST}`）；"
        "三类=中枢后首次离开 + 回试不回箱体。"
    )


# ------------------------------------------------------------------ ④ 推送闸门
def _render_gates() -> None:
    path = Path(config.LOG_DIR) / "monitor.log"
    if not path.exists():
        st.info("尚未生成 `monitor.log`（监控进程启动后可见）")
        return
    rows: list[dict] = []
    for line in reversed(_tail(path, 5000)):
        for rx, label in _GATE_PATTERNS:
            m = rx.search(line)
            if m:
                rows.append({"时间": line[:19], "闸门": label,
                             "详情": m.group(0)[:140]})
                break
        if len(rows) >= 20:
            break
    if not rows:
        st.success("最近日志里没有被拦下的记录")
        return
    st.dataframe(rows, use_container_width=True, hide_index=True)
    st.caption(
        "闸门顺序：体系总闸 → 通道开关 → 品种/触发方式 → 周期白名单 → 类型白名单 "
        "→ 冷却 → 去重（同一锚定段/孪生）→ 暂定超龄/过期越界 → 启动基线。"
        "被拦下**不等于丢失**：信号仍会入库/上图，只是不推送。"
    )


def _tail(path: Path, n: int) -> list[str]:
    """读日志末尾 n 行（不把整份日志读进内存）。"""
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            block = min(size, max(n * 220, 64 * 1024))
            f.seek(size - block)
            text = f.read().decode("utf-8", errors="replace")
        return text.splitlines()[-n:]
    except OSError:
        return []
