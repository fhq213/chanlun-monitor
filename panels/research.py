"""🔬 研究 / 复盘 Tab（P0-P2 面板重组，2026-11-14 task-16）。

面板回归「运维 / 研究 / 复盘」定位后，日常看板在手机 H5，本页只做**离线研究**：

1. **信号统计**：读 `runtime/research.json`（由 `scripts/research_report.py` 产出）：
   信号总数、前向 20/40 根均值与胜率、按类型/品种统计、QJT 确认率与滞后、
   反馈（对/错/待观察）统计。
2. **一致性验收**：读 `/root/workspace/acceptance/consistency-audit-*.json`
   （只读脚本 `scripts/consistency_audit.py` 的产出），展示各样本/口径的
   确定性、append-one-bar 回改、已确认消失、层级近似比例与 bar_map 覆盖。
3. **生成/刷新**：按钮用 subprocess 触发研究脚本（st.spinner，可等），
   不阻塞监控进程；脚本缺失时只提示（研究脚本由另一任务产出，可能尚未就绪）。

设计约束（与其它 panel 一致）：
- 任何文件缺失/格式异常都不能把面板搞挂：一律 try/except + `st.info/warning`；
- 只读：本页不写 DB、不改 runtime 文件（研究脚本自己原子写）；
- 数据源单一：统计口径由研究脚本负责，本页只做展示，不重新计算。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

import config

# 研究脚本产出（scripts/research_report.py 原子写）
_RESEARCH_JSON = Path(config.BASE_DIR) / "runtime" / "research.json"
_RESEARCH_SCRIPT = Path(config.BASE_DIR) / "scripts" / "research_report.py"
# 一致性验收产出（只读脚本 scripts/consistency_audit.py；由验收任务写到 workspace）
_AUDIT_DIR = Path("/root/workspace/acceptance")
_AUDIT_GLOB = "consistency-audit-*.json"
_AUDIT_SUMMARY = _AUDIT_DIR / "consistency-audit-summary.md"


# ---------------------------------------------------------------- 小工具
def _read_json(path: Path) -> dict[str, Any] | None:
    """读 JSON；文件缺失/损坏都返回 None（展示层只提示，不抛）。"""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001  坏 JSON/权限问题都不该把面板弄挂
        return None


def _fmt_pct(value: Any, *, signed: bool = False) -> str:
    """比率/百分比统一显示：0~1 视为比率，其余原样当百分数。"""
    if value is None:
        return "—"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(num) <= 1.0:
        return f"{num * 100:+.1f}%" if signed else f"{num * 100:.1f}%"
    return f"{num:+.2f}%" if signed else f"{num:.2f}%"


def _fmt_mtime(ts: float | None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _signal_type_cn(kind: str) -> str:
    """信号类型中文名：复用引擎单表，取不到就原样显示。"""
    try:
        from chanlun_engine import SIGNAL_TYPE_CN

        return SIGNAL_TYPE_CN.get(kind, kind)
    except Exception:  # noqa: BLE001
        return kind


# ---------------------------------------------------------------- 研究脚本
def _run_research_script() -> tuple[bool, str]:
    """subprocess 触发研究脚本；返回 (是否成功, 输出尾部)。"""
    if not _RESEARCH_SCRIPT.is_file():
        return False, ("scripts/research_report.py 尚未就绪（由研究任务产出，"
                       "可能还在开发中），稍后再试")
    try:
        proc = subprocess.run(
            [sys.executable, str(_RESEARCH_SCRIPT)],
            cwd=str(config.BASE_DIR),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=600,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
    except subprocess.TimeoutExpired:
        return False, "研究脚本超时（>600s）已终止"
    except Exception as exc:  # noqa: BLE001
        return False, f"启动研究脚本失败：{exc}"
    out = (proc.stdout or "").strip()
    return proc.returncode == 0, out[-2000:]


# ---------------------------------------------------------------- 第一块：研究统计
def _render_research_stats() -> None:
    data = _read_json(_RESEARCH_JSON)
    col_refresh, col_gen = st.columns([1, 1])
    with col_refresh:
        if st.button("↻ 重新读取统计", key="research_reload",
                     help="只重读 runtime/research.json，不跑脚本"):
            st.rerun()
    with col_gen:
        has_script = _RESEARCH_SCRIPT.is_file()
        if st.button(
            "🔄 生成 / 更新研究报告", key="research_generate",
            disabled=not has_script,
            help=("运行 python scripts/research_report.py（读 DB + 行情，离线统计，"
                  "约 10–60s）；脚本未就绪时按钮禁用"),
        ):
            with st.spinner("正在运行研究脚本（读 DB + 行情，最长 600s）…"):
                ok, out = _run_research_script()
            if ok:
                st.success("研究统计已生成：runtime/research.json")
                if out:
                    with st.expander("脚本输出（尾部）"):
                        st.code(out)
                st.rerun()
            else:
                st.error("研究脚本执行失败")
                st.code(out or "（无输出）")

    if data is None:
        st.info(
            "**还没有研究统计**：`runtime/research.json` 不存在。\n\n"
            "生成方式：`python scripts/research_report.py`（或点上面的按钮）。"
            + ("" if _RESEARCH_SCRIPT.is_file() else
               "\n\n⚠️ 脚本 `scripts/research_report.py` 当前也不存在——"
               "该脚本由研究任务产出，就绪后再生成即可。"))
        return

    generated = data.get("generated_at") or "—"
    period = data.get("period") or []
    st.caption(
        f"生成时间：{generated}"
        + (f" · 样本区间：{period[0]} ~ {period[1]}" if len(period) >= 2 else "")
        + " · 口径由 scripts/research_report.py 统一负责（本页只展示）")

    signals = data.get("signals") or {}
    overall = signals.get("overall") or {}
    total = signals.get("total") or overall.get("n")

    st.markdown("#### 信号统计")
    cols = st.columns(5)
    cols[0].metric("信号总数", f"{total}" if total is not None else "—")
    cols[1].metric("20 根均值", _fmt_pct(overall.get("mean20"), signed=True))
    cols[2].metric("20 根胜率", _fmt_pct(overall.get("win20")))
    cols[3].metric("40 根均值", _fmt_pct(overall.get("mean40"), signed=True))
    cols[4].metric("40 根胜率", _fmt_pct(overall.get("win40")))
    st.caption("均值 = 前向 N 根方向收益（买多卖空）；胜率 = 方向正确占比。"
               "统计口径与 scripts/research_report.py 一致，本页不重算。")

    by_type = signals.get("by_type") or {}
    if by_type:
        rows = []
        for kind, stats in sorted(by_type.items()):
            stats = stats or {}
            rows.append({
                "类型": _signal_type_cn(kind) + f"（{kind}）",
                "信号数 n": stats.get("n"),
                "20根均值": _fmt_pct(stats.get("mean20"), signed=True),
                "20根胜率": _fmt_pct(stats.get("win20")),
                "40根均值": _fmt_pct(stats.get("mean40"), signed=True),
                "40根胜率": _fmt_pct(stats.get("win40")),
            })
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True,
                     key="research_by_type_table")

    by_symbol = signals.get("by_symbol") or {}
    if by_symbol:
        with st.expander(f"按品种 / 周期（{len(by_symbol)} 组）"):
            rows = []
            for key, stats in sorted(by_symbol.items()):
                stats = stats or {}
                rows.append({
                    "品种|周期": key,
                    "n": stats.get("n"),
                    "20根均值": _fmt_pct(stats.get("mean20"), signed=True),
                    "20根胜率": _fmt_pct(stats.get("win20")),
                    "40根均值": _fmt_pct(stats.get("mean40"), signed=True),
                    "40根胜率": _fmt_pct(stats.get("win40")),
                })
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True,
                         key="research_by_symbol_table")

    # ---- QJT / 反馈 ----
    st.markdown("#### QJT 确认与滞后")
    qjt = data.get("qjt") or {}
    qcols = st.columns(6)
    qcols[0].metric("QJT 事件", qjt.get("total", "—"))
    qcols[1].metric("待确认", qjt.get("pending", "—"))
    qcols[2].metric("已确认", qjt.get("confirmed", "—"))
    qcols[3].metric("未通过", qjt.get("failed", "—"))
    qcols[4].metric("确认率", _fmt_pct(qjt.get("confirm_ratio")))
    lag = qjt.get("lag_p50")
    lag_p90 = qjt.get("lag_p90")
    qcols[5].metric(
        "滞后 p50 / p90",
        (f"{float(lag):.1f}s" if lag is not None else "—")
        + " / " + (f"{float(lag_p90):.1f}s" if lag_p90 is not None else "—"))
    st.caption("QJT = 父级信号在次级别完成确认的生命周期；确认率 = confirmed / total，"
               "滞后为父级信号到次级别确认的秒数分位。")

    feedback = data.get("feedback") or {}
    st.markdown("#### 信号反馈")
    fcols = st.columns(3)
    fcols[0].metric("👍 判对", feedback.get("good", "—"))
    fcols[1].metric("👎 判错", feedback.get("bad", "—"))
    fcols[2].metric("🤔 待观察", feedback.get("neutral", "—"))
    total_n = sum(int(feedback.get(k) or 0) for k in ("good", "bad", "neutral"))
    if total_n:
        good = int(feedback.get("good") or 0)
        st.caption(f"共 {total_n} 条反馈；人工判对率 {good / total_n * 100:.1f}%。"
                   "反馈在手机 H5 的信号详情里提交（POST /api/m/feedback）。")
    else:
        st.caption("还没有人工反馈。手机 H5 → 信号 → 详情 → 👍/👎/待观察。")


# ---------------------------------------------------------------- 第二块：一致性验收
def _render_consistency() -> None:
    files = sorted(_AUDIT_DIR.glob(_AUDIT_GLOB),
                   key=lambda p: p.stat().st_mtime, reverse=True) \
        if _AUDIT_DIR.is_dir() else []
    st.markdown("#### 分解一致性验收（只读脚本产出）")
    if not files:
        st.info(
            "**没有找到一致性验收结果**："
            f"`{_AUDIT_DIR}/{_AUDIT_GLOB}` 不存在。\n\n"
            "生成方式：`python scripts/consistency_audit.py`（只读脚本，"
            "产出 JSON + markdown 摘要）。")
        return

    st.caption(
        f"共 {len(files)} 份样本结果；最新：{files[0].name}"
        f"（{_fmt_mtime(files[0].stat().st_mtime)}）。"
        "判定口径见 scripts/consistency_audit.py 与验收报告。")

    rows: list[dict[str, Any]] = []
    parsed: list[tuple[Path, dict]] = []
    for path in files:
        data = _read_json(path)
        if not data:
            continue
        parsed.append((path, data))
        modes = data.get("modes") or {}
        sample = f"{data.get('symbol', '?')} {data.get('interval', '?')}"
        for mode, detail in sorted(modes.items()):
            detail = detail or {}
            det = (detail.get("determinism") or {}).get("ok")
            app = detail.get("append_one_bar") or {}
            imm = detail.get("immutability") or {}
            level = detail.get("level") or {}
            bar_map = level.get("bar_map") or {}
            rows.append({
                "样本": sample,
                "口径": mode,
                "重复构建一致": "✅" if det else ("❌" if det is not None else "—"),
                "append 回改": f"{app.get('mismatch', '—')}/{app.get('checks', '—')}",
                "已确认回改": imm.get("confirmed_rev", "—"),
                "已确认消失": imm.get("confirmed_gone", "—"),
                "层级近似比例": _fmt_pct(level.get("ratio")),
                "bar_map 覆盖": (
                    f"{float(bar_map['coverage']):.3f}"
                    if bar_map.get("coverage") is not None else "—"),
            })
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True,
                     key="research_consistency_table")
        st.caption("「已确认消失」> 0 ⇒ 增量重放会把已确认段降级/合并（时间一致性问题）；"
                   "「层级近似比例」只证明时间轴对齐，不等于严格级别映射。")
    else:
        st.warning("一致性 JSON 存在但都无法解析（格式异常）；请重跑只读脚本。")

    if _AUDIT_SUMMARY.is_file():
        with st.expander("查看 markdown 摘要"):
            try:
                st.markdown(_AUDIT_SUMMARY.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                st.warning(f"摘要读取失败：{exc}")

    if parsed:
        with st.expander("查看原始 JSON（最新一份）"):
            newest_path, newest = parsed[0]
            st.caption(newest_path.name)
            st.json(newest)


# ---------------------------------------------------------------- 入口
def render() -> None:
    """🔬 研究 / 复盘 Tab 入口。"""
    st.caption(
        "离线研究 / 复盘：信号前向收益统计、QJT 确认率与滞后、人工反馈、"
        "分解一致性验收。数据来源 `runtime/research.json` 与 "
        "`acceptance/consistency-audit-*.json`，本页只读展示。")
    _render_research_stats()
    st.divider()
    _render_consistency()
