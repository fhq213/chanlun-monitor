"""📈 历史信号 Tab（T3-1，从 web.py _render 的内部 tabs 抽出 + 增强）。

内容：历史信号表（筛选 + CSV 导出）+ 笔/中枢明细表。
原 _render 里这是两个内部 st.tabs（历史信号 / 笔·中枢明细），现提升为顶层 Tab，
并增加信号类型筛选与 CSV 导出（U4/体验增强）。

P0-P2（2026-11-14 task-16）：面板重组的「📈 历史/复盘」= 本页。
在信号表尾追加 **QJT 状态 / 人工反馈** 两列（v20 表）：
  · 后端已提供 storage helper 就用 helper；
  · helper 未就绪（另一任务还在做）时用只读 raw SQL fallback；
  · 表都还没有（旧库）→ 静默不加列，**绝不阻塞历史页**。
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

import pandas as pd
import streamlit as st
from czsc import Direction

import config
import storage
from chanlun_engine import SIGNAL_LEVEL_CN, SIGNAL_TYPE_CN
from panels import common, data

# 落库口径的中文名（v13，2026-09-26）：czsc = 改造前的旧口径；refined = 自研三层笔。
# ⚠️ 两种口径的**笔划分不同** ⇒ 信号集合与数量**不可直接对比**。
# 「未记录」= 加列之后、写库进程重启之前由**旧代码**写入的行（那段时间写的是 NULL）——
# 它既不能算 czsc 也不能算 refined，**如实标注**，不猜。
BI_ENGINE_CN = {"czsc": "旧口径", "refined": "自研笔", "未记录": "口径未记录"}

# QJT 状态 → 中文（与手机 H5 的标签口径一致）
QJT_STATE_CN = {"pending": "待确认", "confirmed": "已确认", "failed": "未通过"}
# 反馈 rating → 图标（good/bad/neutral，见 signal_feedback 表）
FEEDBACK_CN = {"good": "👍 对", "bad": "👎 错", "neutral": "🤔 待观察"}


def _db_path() -> str:
    """面板只读访问用的 SQLite 路径（与 storage 同一份配置）。"""
    raw = getattr(config, "DB_PATH", "") or os.path.join("data", "monitor.db")
    return raw if os.path.isabs(raw) else os.path.join(config.BASE_DIR, raw)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _extras_fallback(signal_rows: list[dict[str, Any]]) -> tuple[
        dict[int, str], dict[int, str]] | None:
    """raw SQL fallback：读 qjt_events / signal_feedback（v20 表）。

    返回 (qjt_state_by_signal_id, feedback_by_signal_id)；表不存在/任何异常 → None。
    **只读**（sqlite `mode=ro`），不建表、不迁移。
    """
    ids = [int(r["id"]) for r in signal_rows if r.get("id") is not None]
    if not ids:
        return None
    try:
        uri = f"file:{_db_path()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    except Exception:  # noqa: BLE001
        return None
    try:
        has_fb = _table_exists(conn, "signal_feedback")
        has_qjt = _table_exists(conn, "qjt_events")
        if not (has_fb or has_qjt):
            return None
        feedback: dict[int, str] = {}
        if has_fb:
            placeholders = ",".join("?" * len(ids))
            for sid, rating in conn.execute(
                    f"SELECT signal_id, rating FROM signal_feedback "
                    f"WHERE signal_id IN ({placeholders})", ids):
                feedback[int(sid)] = FEEDBACK_CN.get(str(rating), str(rating))
        qjt_state: dict[int, str] = {}
        if has_qjt:
            # (symbol, interval, point_type, anchor) → 最新 state（updated_at 最大）
            latest: dict[tuple[str, str, str, str], tuple[str, str]] = {}
            for symbol, interval, point_type, anchor, state, updated_at in conn.execute(
                    "SELECT symbol, interval, point_type, anchor, state, updated_at "
                    "FROM qjt_events"):
                key = (str(symbol), str(interval), str(point_type), str(anchor))
                prev = latest.get(key)
                if prev is None or str(updated_at or "") > prev[1]:
                    latest[key] = (str(state), str(updated_at or ""))
            for row in signal_rows:
                sid = row.get("id")
                anchor = row.get("anchor")
                if sid is None or anchor is None:
                    continue
                key = (str(row.get("symbol") or ""), str(row.get("interval") or ""),
                       str(row.get("div_type") or ""), str(anchor))
                hit = latest.get(key)
                if hit is not None:
                    qjt_state[int(sid)] = QJT_STATE_CN.get(hit[0], hit[0])
        return qjt_state, feedback
    except Exception:  # noqa: BLE001  UI 增强失败不能影响历史表
        return None
    finally:
        conn.close()


def _load_signal_extras(signal_rows: list[dict[str, Any]]) -> tuple[
        dict[int, str], dict[int, str]] | None:
    """优先用后端 storage helper，未就绪则 raw SQL fallback（只读）。"""
    ids = [int(r["id"]) for r in signal_rows if r.get("id") is not None]
    if not ids:
        return None
    qjt_state: dict[int, str] = {}
    feedback: dict[int, str] = {}
    try:
        if hasattr(storage, "feedback_map"):
            raw = storage.feedback_map(ids) or {}
            feedback = {int(k): FEEDBACK_CN.get(str(v.get("rating") if isinstance(v, dict) else v), str(v))
                        for k, v in raw.items()}
        if hasattr(storage, "list_qjt_events"):
            events = storage.list_qjt_events(limit=1000) or []
            latest: dict[tuple[str, str, str, str], tuple[str, str]] = {}
            for ev in events:
                key = (str(ev.get("symbol")), str(ev.get("interval")),
                       str(ev.get("point_type")), str(ev.get("anchor")))
                prev = latest.get(key)
                if prev is None or str(ev.get("updated_at") or "") > prev[1]:
                    latest[key] = (str(ev.get("state")), str(ev.get("updated_at") or ""))
            for row in signal_rows:
                sid = row.get("id")
                anchor = row.get("anchor")
                if sid is None or anchor is None:
                    continue
                key = (str(row.get("symbol") or ""), str(row.get("interval") or ""),
                       str(row.get("div_type") or ""), str(anchor))
                hit = latest.get(key)
                if hit is not None:
                    qjt_state[int(sid)] = QJT_STATE_CN.get(hit[0], hit[0])
        if hasattr(storage, "feedback_map") or hasattr(storage, "list_qjt_events"):
            return qjt_state, feedback
    except Exception:  # noqa: BLE001
        pass
    return _extras_fallback(signal_rows)


def render() -> None:
    """📈 历史信号 Tab 入口。"""
    symbol = st.session_state["symbol"]
    interval = st.session_state["interval"]
    # 与 📊 实时监控 Tab 同一计算口径（CHART_COMPUTE_BARS）：历史 Tab 的笔/中枢
    # 明细必须和主图看到的结构一致，否则「表里多一笔、图上找不到」。
    lookback = int(config.CHART_COMPUTE_BARS)

    sub_sig, sub_struct = st.tabs(
        ["📊 信号记录", "🧬 笔 / 中枢明细"],
        key="history_subtabs")

    with sub_sig:
        _render_signal_table(symbol, interval)
    with sub_struct:
        _render_structure(symbol, interval, lookback)


def _render_signal_table(symbol: str, interval: str) -> None:
    """历史信号表：筛选 + 表格 + CSV 导出。"""
    # 2026-09-18（P1-3）：走 15s 缓存，避免每次 rerun 重查 1000 行
    all_sigs = data.query_signals_cached(symbol, interval, 1000)
    if not all_sigs:
        st.warning(
            "暂无信号记录。可先运行 `python main.py --scan` 用历史数据回放生成，"
            "或启动 `python main.py` 实时监控等待信号。"
        )
        return

    # ---- 筛选 ----
    df_all = pd.DataFrame(all_sigs)
    # `bi_engine` 为 NULL 的行 = 加列之后、**写库进程重启之前**由旧代码写入的行
    # （迁移只回填了加列那一刻已有的行）。标成「未记录」而不是丢掉 ——
    # 否则筛选默认会静默把它们排除，看起来像"信号丢了"。
    if "bi_engine" in df_all.columns:
        df_all["bi_engine"] = df_all["bi_engine"].fillna("未记录")
    type_options = sorted(df_all["div_type"].dropna().unique().tolist()) \
        if "div_type" in df_all.columns else []
    c1, c2, c3 = st.columns([2, 2, 2])
    with c1:
        # ⚠️ 不要用 default=type_options：一旦 session_state 里已有 "hist_type_filter"
        # （哪怕是被清空的 []），default 会被忽略 → 下拉长期显示「Choose options」，
        # 看起来像"筛选器没有类型可选"。改为直接维护 session_state 值。
        if not st.session_state.get("hist_type_filter"):
            st.session_state["hist_type_filter"] = list(type_options)
        sel_types = st.multiselect(
            "信号类型筛选", options=type_options,
            key="hist_type_filter",
            format_func=lambda t: SIGNAL_TYPE_CN.get(t, t),
        )
    with c2:
        only_unpushed = st.checkbox("只看未推送", key="hist_only_unpushed",
                                    help="勾选后只显示 pushed=0 的信号")
    with c3:
        # v13（2026-09-26）：落库口径。切引擎后库里有两种口径的信号，
        # 混在一起看会误读（同一品种同一根的信号集合不同）⇒ 必须能筛。
        eng_options = sorted(df_all["bi_engine"].dropna().unique().tolist()) \
            if "bi_engine" in df_all.columns else []
        sel_engines = st.multiselect(
            "笔引擎口径筛选", options=eng_options,
            default=eng_options, key="hist_engine_filter",
            format_func=lambda e: f"{e}（{BI_ENGINE_CN.get(e, '未知')}）",
            help="czsc=改造前的旧口径；refined=自研三层笔。两者信号集合不同，不可直接对比。",
        )

    df = df_all
    if sel_types and "div_type" in df.columns:
        df = df[df["div_type"].isin(sel_types)]
    if only_unpushed and "pushed" in df.columns:
        df = df[df["pushed"] == 0]
    if eng_options and "bi_engine" in df.columns:
        df = df[df["bi_engine"].isin(sel_engines or eng_options)]

    if df.empty:
        st.info("当前筛选条件下无信号。")
        return

    # 混口径提醒：同一张表里两种口径不能直接比大小/比数量
    if "bi_engine" in df.columns and df["bi_engine"].nunique() > 1:
        st.warning(
            "⚠️ 当前筛选**同时包含两种笔引擎口径**（czsc 与 refined）。"
            "两者笔的划分不同 ⇒ 信号集合与数量**不可直接对比**；"
            "要比较请固定一侧口径。"
        )

    # ---- 展示列 + 中文重命名 ----
    show_cols = ["bar_dt", "div_type", "div_level", "price", "zs_zd",
                 "zs_zg", "area_in", "area_out", "ratio", "pushed", "source",
                 "bi_engine"]
    show_cols = [c for c in show_cols if c in df.columns]

    # v20（task-16）：QJT 状态 / 人工反馈 —— 表或 helper 未就绪时静默跳过
    extras = _load_signal_extras(all_sigs)
    if extras and "id" in df.columns:
        qjt_map, fb_map = extras
        df = df.copy()
        df["qjt_state"] = df["id"].map(
            lambda sid: qjt_map.get(int(sid), "") if sid is not None else "")
        df["feedback_rating"] = df["id"].map(
            lambda sid: fb_map.get(int(sid), "") if sid is not None else "")
        if df["qjt_state"].any():
            show_cols.append("qjt_state")
        if df["feedback_rating"].any():
            show_cols.append("feedback_rating")

    df_show = df[show_cols].rename(columns={
        "bar_dt": "K线时间", "div_type": "类型", "div_level": "级别",
        "price": "价格", "zs_zd": "中枢下沿", "zs_zg": "中枢上沿",
        "area_in": "进入段面积", "area_out": "离开段面积",
        "ratio": "面积比", "pushed": "已推送", "source": "来源",
        "bi_engine": "笔引擎", "qjt_state": "QJT", "feedback_rating": "反馈",
    })
    if "类型" in df_show.columns:
        df_show["类型"] = df_show["类型"].map(
            lambda t: SIGNAL_TYPE_CN.get(t, t))
    if "级别" in df_show.columns:
        df_show["级别"] = df_show["级别"].map(
            lambda lv: SIGNAL_LEVEL_CN.get(lv, lv))
    if "笔引擎" in df_show.columns:
        df_show["笔引擎"] = df_show["笔引擎"].map(
            lambda e: f"{e}（{BI_ENGINE_CN.get(e, '未知')}）")

    st.caption(
        "ℹ️ 末端虚线段的**预判（暂定）买卖点不入库**，仅在实时图表以空心标记显示；"
        "其分型被破坏即失效（推送侧会补发撤销）。本表只含**已确认**信号——"
        "暂定信号满足 67 课固化终结条件后才升级入库。")
    st.caption(f"共 {len(df_show)} 条信号")
    st.dataframe(df_show, width="stretch", hide_index=True, height=420,
                 key="chanlun_sig_table")

    # ---- CSV 导出 ----
    csv = df_show.to_csv(index=False).encode("utf-8-sig")
    st.download_button(
        "⬇️ 导出 CSV", data=csv,
        file_name=f"signals_{symbol}_{interval}.csv", mime="text/csv",
        key="hist_export_csv",
    )


def _render_structure(symbol: str, interval: str, lookback: int) -> None:
    """笔 / 中枢明细表（最近 30 笔 + 最近 15 个有效中枢）。"""
    try:
        # 2026-09-18（P1-3）：原用 load_panel_engine —— 每次 rerun 都重建 CZSC 引擎，
        # 而 K 线没变时结果完全相同。改用与实时监控页同款的指纹缓存（bars 未变即复用）。
        bars = data.get_shared_bars(symbol, interval, max(lookback, 200))
        engine = data.build_panel_engine_cached(symbol, interval, bars)
    except Exception as exc:  # noqa: BLE001
        common.render_data_error(symbol, interval, exc)
        return

    bi_rows = [{
        "序号": i + 1,
        "方向": "向上" if b.direction == Direction.Up else "向下",
        "起点": b.sdt, "终点": b.edt,
        "起点价": b.fx_a.fx, "终点价": b.fx_b.fx,
    } for i, b in enumerate(engine.bi_list[-30:])]
    st.markdown("**最近 30 笔**")
    st.dataframe(pd.DataFrame(bi_rows), width="stretch",
                 hide_index=True, key="chanlun_bi_table")

    zs_rows = [{
        "序号": i + 1,
        "起点": z.sdt, "终点": z.edt,
        "下沿 ZD": z.zd, "上沿 ZG": z.zg,
        "笔数": len(z.bis),
    } for i, z in enumerate(engine.valid_zs_list[-15:])]
    st.markdown("**最近 15 个已成型中枢**")
    st.dataframe(pd.DataFrame(zs_rows), width="stretch",
                 hide_index=True, key="chanlun_zs_table")
