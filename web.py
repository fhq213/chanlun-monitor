"""可视化面板（Streamlit）—— 入口。

与监控进程完全解耦：面板独立拉取行情、自建缠论引擎绘图，
历史信号从 SQLite（storage.py）读取，由监控进程写入。

启动：streamlit run web.py

T3-1（2026-09-11）：从单文件 1445 行（含 700+ 行侧栏）重构为顶部导航。
业务渲染逻辑拆到 panels/ 包（见 panels/__init__.py 模块说明），本文件只保留：
  set_page_config → init_db → 初始化 session_state → 顶部栏 → 功能分区 → 页脚。
侧栏默认折叠（控件已迁到对应分区），首屏信息密度大幅降低（修 F6/U4）。

UI 柔和重设计（2026-09-16）：
  - 顶层分区 6 → 5：「🎯 价格预警」与「📣 推送渠道」本质都是"通知"，
    合并为「🔔 通知设置」（内部两个子 Tab，入口一个不少）；
  - 柔和配色：.streamlit/config.toml（暖纸底/雾霾蓝主色/柔石板灰文字）
    + common.render_base_css()（指标卡成卡、圆角、留白）；
    图表与卡片语义色统一降饱和（theme.py，对比度仍满足可读性）。

P0-P2 面板重组（2026-11-14，task-16）：
  - 日常的「实时看板 / 链路透视」已迁到手机 H5（http://127.0.0.1:8765/m/），
    面板回归"运维 / 研究 / 复盘"定位；
  - 顶层分区：📈 历史/复盘、🔬 研究、🔔 通知设置、🖥 运维、⚙ 设置；
  - 原「📊 实时监控」「🔬 链路透视」**取消挂载**（panels/monitor.py、
    panels/pipeline.py 源码保留，后续归档；不要再加回顶层入口，H5 已覆盖）；
  - 新增「🔬 研究」页（panels/research.py）：读 runtime/research.json 与
    consistency-audit 摘要。
"""
from __future__ import annotations

import streamlit as st

import config
import storage
from logger import get_logger, setup_logging
from panels import (
    common,
    history,
    ops,
    price_alert,
    push_channel,
    research,
    settings,
    state,
)

# P2-2：面板单独一个日志文件。原先面板与监控进程共用 logs/monitor.log，
# 两个进程各持一个 RotatingFileHandler 指向同一文件，轮转时会互相踩
# （Windows 上典型的 PermissionError / 丢日志）。
setup_logging(config.LOG_DIR, config.LOG_LEVEL, filename="panel.log")
logger = get_logger("web")

# 初始化数据库（含所有表 + 版本化迁移），必须在任何 Tab 读取之前执行
storage.init_db()

# set_page_config 必须是第一个 streamlit 渲染命令
st.set_page_config(
    page_title="行情检测面板",
    page_icon="📈",
    layout="wide",
    # T3-1：侧栏默认折叠——原 700+ 行侧栏控件已迁到功能分区，
    # 首屏不再被密集控件淹没（修 F6 首屏信息密度高 / U4 上手门槛）。
    initial_sidebar_state="collapsed",
)

# 初始化 session_state（必须在任何控件创建前，避免 default 与 session_state 冲突告警）
state.init_session_state()

# 全局柔和基调（指标卡/表格圆角、暖灰分隔线等；主题底色由 .streamlit/config.toml 负责）
common.render_base_css()

# ---------------------------------------------------------------- 顶部固定栏
# 存活指示（秒级刷新的 fragment）+ 标的/周期快速切换。常驻，不随分区切换。
common.render_top_bar()

# 实时看板/链路已迁到手机 H5（task-16）：面板不重复实现，只留一行入口提示。
st.caption(
    "📱 **实时看板 / 链路透视**已迁到手机 H5（同源只读，打开即用）："
    "[http://127.0.0.1:8765/m/](http://127.0.0.1:8765/m/) "
    "— 面板保留 **历史/复盘 · 研究 · 通知设置 · 运维 · 设置**。"
)

# ---------------------------------------------------------------- 5 个功能区
# 按「看什么 / 管什么」分区：
#   📈 历史/复盘：信号记录（筛选/导出/QJT·反馈列）+ 笔·中枢明细 + 共振事件
#   🔬 研究：runtime/research.json 统计（胜率/均值/QJT/反馈）+ 一致性验收摘要
#   🔔 通知设置：预警规则 + 推送渠道（原两个顶层入口合并为子 Tab，入口不减）
#   🖥 运维：监控进程状态与控制 + 监控交易对管理 + 操作审计
#   ⚙ 设置：图表叠加层/配色/K线数量 + 背驰灵敏度 + 数据源/关于
#
# ⚠️ 2026-09-18（全栈审查 P1-3）：**不要用 st.tabs 做顶层导航**。
# `st.tabs` 只是视觉容器 —— Streamlit 每次 rerun 都会把全部分支执行一遍，
# 于是在「⚙ 设置」里动一下滑块，也会连带跑 history.render()（重建引擎 + 查上千行
# 信号），每次交互白卡 1~3 秒。改为单选导航 + 只渲染当前分支。
_TAB_LABELS = [
    "📈 历史/复盘", "🔬 研究", "🔔 通知设置", "🖥 运维", "⚙ 设置",
]
_SUB_LABELS = ["🎯 预警规则", "📣 推送渠道"]

_active = st.radio(
    "功能区", _TAB_LABELS, key="active_tab",
    horizontal=True, label_visibility="collapsed",
)

if _active == "📈 历史/复盘":
    history.render()
elif _active == "🔬 研究":
    research.render()
elif _active == "🔔 通知设置":
    # 「预警规则」与「推送渠道」是同一件事（通知）的两面：一个管"何时推"，
    # 一个管"往哪推"。合并成子 Tab 后顶层导航少一项，功能入口一个不少。
    # 子级用 st.tabs 无妨：只有两个，且只有选中本区时才执行。
    sub_alert, sub_push = st.tabs(_SUB_LABELS)
    with sub_alert:
        price_alert.render()
    with sub_push:
        push_channel.render()
elif _active == "🖥 运维":
    ops.render()
elif _active == "⚙ 设置":
    settings.render()

# ---------------------------------------------------------------- 页脚
common.render_footer()
