"""兼容 shim —— 功能已全部合并进 panels/chart_bridge.py（2026-09-15 重构）。

P2 的「缩放自动加载」与 P1 的「Y 轴自适应」共用同一条 JS 桥（两个
`st.components.v1.html` 会抢同一个 Plotly 实例、互相打断），故统一在
chart_bridge 内实现；2026-09-15 又把交互全面下沉到前端（缩放 / 平移 /
Y 轴适配不再引发 rerun）。本模块仅保留旧名字，避免既有引用报错。

新代码请直接用：

    from panels import chart_bridge
    chart_bridge.handle_events(symbol, interval, store)
    chart_bridge.resolve_view(data_start, data_end, interval)
    chart_bridge.render_controls(engine)
"""
from __future__ import annotations

from panels.chart_bridge import (  # noqa: F401
    Y_MODE_AUTO,
    Y_MODE_LOCKED,
    Y_MODE_MANUAL,
    render_controls,
)


def handle_y_adaptive_events(symbol: str = "", interval: str = "",
                             store: dict | None = None) -> None:
    """旧名兼容：完整交互桥（need_more / Y 轴模式 / 视图恢复兜底）。"""
    from panels.chart_bridge import handle_events

    return handle_events(symbol, interval, store)


def render_y_adaptive_controls(engine) -> None:
    """旧名兼容：显式控件（Y 轴自适应 / 复位视图 / 加载更早）。"""
    render_controls(engine)
