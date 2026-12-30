# HANDOFF · chanlun-monitor 图表改造（档2）

> **任何 AI 冷启动，先读本文件，再读 `docs/handoff/state.yaml`。不要依赖任何未落盘的对话记忆。**
> 本文件只放"锚"（目标 / 当前阶段 / 下一步 / 铁律 / 启动方式），细节一律去 `docs/handoff/`。

- **项目**：把 `chanlun-monitor` 面板图表由 **Plotly** 换成 **TradingView Lightweight Charts**，保留引擎 / 数据 / 信号 / 面板业务逻辑不动。
- **完整方案**：`docs/01-架构与设计/改造旧系统_档2_实施与交接方案_2026-09-25.md`（务必先通读）

## 当前状态（唯一真相源 = `docs/handoff/state.yaml`）
- 当前阶段：**全部完成（P0–P7 done）**
- 已完成：`chartapi`（health/klines/structures/signals/**segpoints**/**ws**）+ **14** 个自研图元 + MACD 副图 + 图层开关（默认值对齐面板 config）+ 实时 + **对拍 17 项零差异** + 面板内嵌（**默认后端已切 lightweight**）+ 日/夜主题 + 导出 PNG + Y 轴双击锁定 + 历史信号与「已作废 ×」+ **段级买卖点（双档回放）**
- 下一步（可选）：①人工在 `http://127.0.0.1:8512/` 过一遍面板（含段点观感）；②深色主题配色微调；③`chart_bridge.py` 归档（需先决定是否退役 plotly 回滚路径）；④`CHART_SEGPOINT_TAIL_BARS` 调优
- 启动（**推荐走启动器**）：`行情检测.bat`；菜单 **[2] 启动面板 / [3] 监控+面板** 会**自动带起图表服务**，
  也可用 **[9] 只启动图表服务**。面板默认 **8512**、图表服务 **8765**。
- 手动启动（等价）：`python scripts/run_chartapi.py` → `http://127.0.0.1:8765/`；
  `python -m streamlit run web.py --server.port 8512 --server.address 127.0.0.1`（**无需再设 CHART_BACKEND**）
- 回滚：`CHART_BACKEND=plotly`
- 对拍：`python scripts/replay_compare.py BTCUSDT 15m`（退出码 0 = 零差异）
- 实时自检：`python scripts/probe_chartapi_ws.py BTCUSDT 1m 95`
- 段点自检：`python scripts/probe_segpoints_api.py ETHUSDT 1h`（尾部/全量/缓存三档契约）
- **面板实测**：`python scripts/probe_panel_browser.py`（CDP 驱动真实 Chrome；自适应等待，~2-4 分钟，退出码 0=全通）
- ⚠️ 口径：引擎输入深度 = `CHART_COMPUTE_BARS`(5000)（D7）；分型=笔端点、笔=过幅度阈值（D10）；K线与结构**同源快照**（D13）；`signals` = 引擎当下 + SQLite 历史（D15）；**段级买卖点不在 DB 里**，只能靠 `panels/data._replay_seg_point_history` 逐根回放（D19）
- ⚠️ **不要用 `--dump-dom` 验面板**：Streamlit 内容靠 WS 会话渲染 → 只能拿空壳；图表还在**跨端口 iframe**（跨源）里。
  两条正路：① 图表页用 `--dump-dom` + `?dump=1`；② 面板用 `scripts/probe_panel_browser.py`（CDP `Page.createIsolatedWorld` 穿透 iframe）。
  且**必须自适应等待**：面板首屏 ~28-55s 才出 iframe，iframe 内图表再要 ~18-21s（固定 sleep 必误判）
- ⚠️ 状态行的「信号0」是**引擎"当下"信号**（事件型常为 0），与图上的历史标记不是同一口径；dump 的 `signalsSource` 分列 `hist` / `segpt` / `live`
- ⚠️ **前端改动必须抓浏览器控制台**：`node --check` **不按 ESM 语义解析**，会漏掉真错（实测漏了注释 `*/` 提前闭合导致的 SyntaxError）。
  用 `msedge --headless=new ... --enable-logging=stderr --log-level=0 --dump-dom <url> 2>console.log`，再
  `grep -i "CONSOLE.*(Uncaught|SyntaxError)"`，**并确认 `#status` 被填上**（停在 `…` = 模块没跑起来）

- **2026-09-28 现状对账**：①**服务已由用户重启并全部在跑**（监控 + chartapi 12:57、面板 16:54；面板 **8512** / chartapi **8765**）；②**回放缓存 `SEG_REPLAY_CACHE_VER` ＝ v10 已生效**（chartapi 段点指纹实测 `v10|4999|2026-09-28 12:00:00`）⇒ 09-27 晚落地的段端点 `tail` / `SEG_TAIL_MIN_LEN=5` / D26 / D27 口径**已真实生效，不再是「待重启」**；③同轮完成全方位审查与文档归类（7 份分域报告 + 00 总览，见 `docs/审查报告_2026-09-28/`；勘误与未闭环项台账见 `docs/勘误与未闭环项.md`）；④⚠️ **读任何"规范/口径"文档前，先看 `docs/勘误与未闭环项.md`** —— 13 篇文档含已失效结论。
- 图元数订正：`frontend/primitives/` 实测 **14** 个（此前本文件与 `state.yaml` 均写 11，已于 2026-09-28 校正）。

## 三条铁律
1. 引擎 / 数据 / 信号 / 面板业务逻辑 **一行不改**（只换渲染层 + 新增数据服务）。
2. 图表数据 **不走 Streamlit 回传**；品种 / 周期选择器放在前端页内。
3. **开工先跑基线 `pytest -q`；收工必更新 `state.yaml` + 追加 `PROGRESS.md`**。

## 环境与启动
- Python：项目内 `.venv`（Windows）
- **入口**：`行情检测.bat`（= `launcher.py` 菜单 1~9）。
  - **[2] 面板 / [3] 监控+面板 会自动带起图表服务**（2026-09-26 起）—— 此前只有手动启动项，忘了就静默降级 Plotly。
  - 端口：面板 **8512**（`PANEL_PORT`）、图表服务 **8765**（`CHARTAPI_URL` 的单一来源）。
- 手动启动图表服务：`python scripts/run_chartapi.py` → `http://127.0.0.1:8765`
- 联网脚本先清空代理：`HTTPS_PROXY= HTTP_PROXY=`；合约需 `HTTP_PROXY`

## 交接文件
| 文件 | 用途 | 规则 |
|---|---|---|
| `docs/缠论知识库/` | **缠论结论总入口**（原文规则 / 成笔规则实测 / 常见误读与已证伪 / 验证方法论）。讨论缠论规则前**先读它** | 只追加，推翻的条目保留并标注 |
| `docs/handoff/state.yaml` | 机器可读状态 | 每轮**覆盖**更新 |
| `docs/handoff/PROGRESS.md` | 进度日志 | **只追加** |
| `docs/handoff/DECISIONS.md` | 关键决策 | **只追加** |

> 完成时：把本文件顶部状态改为 **DONE**，并在 PROGRESS 记录。
