"""panels —— 缠论背驰监测面板的 UI 模块包（T3-1，2026-09-11）。

原 web.py 单文件 1445 行（含 700+ 行侧栏），首屏信息密度高、业务逻辑与渲染耦合
（审查报告 M1/M2/F6）。重构为顶部 6-Tab 导航 + 模块化：

  state.py        session_state 初始化（集中管理，修 U1 状态键散落）
  data.py         数据加载：load_symbols / fetch_live_price / get_shared_bars /
                  load_panel_engine（C3 只读隔离）
  signals.py      信号卡片：signal_styles(dark)/signal_card(dark=)
  y_adaptive.py   Y 轴双击自适应 JS 桥（S_d：含显式控件降级）
  chart_bridge.py 图表交互桥：前端缩放/平移事件回传 Python（含视图持久化）
  common.py       面板公共件：主题色 / 存活与数据源状态条 / 顶部栏 / 错误卡
  actions.py      操作辅助：推送 / 启动监控进程 / 看门狗
  monitor.py      📊 实时监控 Tab
  history.py      📈 历史信号 Tab
  price_alert.py  🔔 通知设置 → 🎯 预警规则 子 Tab（2026-09-16 由顶层 Tab 并入）
  push_channel.py 🔔 通知设置 → 📣 推送渠道 子 Tab
  ops.py          🖥 运维 Tab（监控交易对 + 后台运行监测）
  settings.py     ⚙ 设置 Tab（缠论画图 + 背驰灵敏度 + 自动刷新 + 数据源）
  research.py     🔬 研究 Tab（runtime/research.json 统计 + 一致性验收摘要，2026-11-14）

web.py 瘦身为入口：set_page_config → init_db → init state → 顶部栏 → 5 分区。

⚠️ 2026-11-14（task-16）面板重组：日常「实时看板 / 链路透视」迁到手机 H5
（http://127.0.0.1:8765/m/）。`monitor.py` / `pipeline.py` **源码保留但不挂载**，
不要再把它们加回 web.py 顶层入口。

审计 S3-2（2026-09-16）修正：原清单里写了一个**并不存在**的 `status.py`
（存活/状态诊断实际在 `common.py`），且漏掉了 `chart_bridge.py`。
这类「文档声称存在的东西不存在」比文字不准更误导，故一并更正。
"""
