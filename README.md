# 行情检测

基于 **CZSC 缠论引擎 + 币安实时行情 + Telegram 推送** 的背驰段监测服务。
当价格离开已成型中枢、且离开段 MACD 柱面积显著弱于进入段时，立即推送告警。

---

## ⚠️ 开工前必读：缠论技术口径

本项目所有缠论技术定义（K线包含 / 分型 / 笔 / 线段 / 中枢 / 走势类型 / 背驰 / 买卖点 /
级别）的**已确认口径**，全部集中在：

```
docs/缠论口径/缠论技术口径白皮书.md     ← 唯一权威来源
docs/缠论口径/audit/                   ← 逐层审计原始报告（含实测数据与踩坑记录）
```

**改任何缠论相关代码前，先查白皮书。** 与白皮书冲突的实现 = 缺陷，不是"另一种口径"。
白皮书没覆盖的问题，**去查原文或问用户，不允许自行推演**。

> 这份文档是项目最有价值的资产：丢了代码可以重写，丢了这些口径要重新对照 108 课再来一遍。

---

## 一键启动（Windows）

双击桌面上的 **「行情检测.bat」** 即可打开菜单（桌面图标是指向项目内同名文件的快捷方式）：

```
  [1] 启动实时监控             WebSocket 订阅 + 推送
  [2] 启动可视化面板           浏览器自动打开
  [3] 监控 + 面板 一起启动
  [4] 历史回放自检             main.py --scan
  [5] 工程自检                 verify.py
  [6] 安装 / 更新依赖
  [7] 设置监控品种 / K线级别   增删启停 + 12 种周期
  [8] 编辑配置 .env
  [0] 退出
```

- 启动器会自动查找虚拟环境：先找项目内 `.venv`，再找上级目录 `.venv`
- 首次使用建议先选 `[6]` 装依赖，再选 `[1]` 或 `[3]`
- 需要修改交易对 / Telegram 配置时选 `[7]`/`[8]`，`[8]` 会直接用记事本打开 `.env`
- 菜单由 `launcher.py` 提供；`行情检测.bat` 只有一行纯 ASCII 调用，
  避免 Windows 批处理对编码（需 GBK）与换行符（需 CRLF）的敏感问题

> 桌面快捷方式只是一个指向项目内 `行情检测.bat` 的 `.lnk`，不需要管理员权限。
> 若桌面没有该图标，把项目里的 `行情检测.bat` 复制到桌面（或右键 → 发送到 → 桌面快捷方式）即可。

## 快速开始

```bash
# 1. 创建虚拟环境（Python >= 3.10）
python -m venv .venv
.venv\Scripts\activate        # Linux/Mac: source .venv/bin/activate

# 2. 安装依赖
pip install -r requirements-panel.lock   # 面板+监控（含 core 闭包）
pip install -r requirements-chartapi.lock  # 图表数据服务（fastapi 闭包）—— 只有核心+面板锁装不到它
# 纯监控环境：只装 requirements-core.lock（不含 streamlit / plotly / fastapi）

# 3. 配置
cp .env.example .env          # 编辑 .env，至少填 Telegram（可留空，则只打日志）

# 4. 自检（推荐先跑这个，验证引擎能检出信号）
python verify.py
python main.py --scan

# 5. 实时运行
python main.py

# 6. 可视化面板（另开一个终端）
#    ⚠️ 务必带 --server.address 127.0.0.1：Streamlit 无内置鉴权，而面板可改
#    Telegram 凭据、启停监控进程。项目 .streamlit/config.toml 已兜底设了回环，
#    命令行显式写出来是为了让"手工启动"这路也万无一失。
streamlit run web.py --server.address 127.0.0.1
```

---

## 运行模式

| 命令 | 说明 |
|------|------|
| `python main.py` | 实时监控：WebSocket 订阅，K 线收盘即检测并推送（**不需要面板**） |
| `python main.py --scan` | 历史回放自检：逐根喂历史 K 线，列出所有检出的背驰点 |
| `python main.py --scan --limit 1000` | 指定回放使用的 K 线数量 |
| `python verify.py` | 工程自检：数据接入、引擎、检测、持久化、图表共 31 项 |
| `streamlit run web.py --server.address 127.0.0.1` | 可视化面板（只在要看图时才需要） |
| `python bgctl.py <子命令>` | **无界面控制台**：启停 / 状态 / 配置 / 开机自启（见下节） |

---

## 后台常驻（完全不开界面）

`python main.py` 本身就是无界面的监控进程（不加载 Streamlit）。要做成开机自启的后台服务：

```bash
python bgctl.py service install   # 注册计划任务：登录自启 + 崩溃自动重启（pythonw 无窗口）
python bgctl.py status            # 进程 / 心跳 / WS / 各标的状态
python bgctl.py set div_alert=1   # 非交互改预警设置（可脚本化）
python bgctl.py logs 50           # 看日志尾部
python bgctl.py stop              # 优雅停止（走 monitor.stop 标记，会清理锁并推结束通知）
```

常用子命令：`status` `alerts` `set KEY=VALUE` `symbols` `add` `del` `enable` `start`
`stop` `restart` `logs` `service {install|uninstall|status|show}`。
`service install` 支持 `--dry-run` 先看将注册什么；`service show` 可打印完整任务 XML。

> 为什么用 `bgctl` 而不是 `cli.py`：`cli.py` 的配置命令都是**问答式交互**（无法脚本化），
> 而且命令行原本**没有停止入口**（只有面板能写停止标记，纯后台时只能 Ctrl+C 或 taskkill，
> 后者会留下 `monitor_health` 脏状态）。详见 `docs/06-运维与操作/后台运行方案_2026-09-16.md`。
>
> 资源占用实测：不启动面板时，5 个监控标的常驻约 **125 MB**（其中 116 MB 是解释器 +
> czsc + pandas 的固定基线，单引擎仅约 1.6 MB），内存**有界**（喂 2 万根 K 线仅增长 3.8 MB）；
> 每根 K 线判定耗时 0.015 ms（引擎满仓后 2.36 ms），对实时监控可忽略。

---

## 背驰段判定逻辑（状态机）

背驰段是**持续状态**而非一次性事件（`DivergenceState` 状态机，2026-09-10 重写）：

1. **趋势前提**：末尾「依次同向（不重叠）」中枢链 ≥ `TREND_MIN_ZS_COUNT`（默认 2），否则不参与背驰段判断（2026-09-10 匹配度报告 P1-1：由「中枢总数」收紧为「同向中枢链」，对齐原文「趋势=至少两个同向中枢」）
2. **离开中枢**：最后一笔起于中枢之后，且向上笔 `high > zg` / 向下笔 `low < zd`（中枢区间按结合律合并扩展后判定）；并要求**创新高/新低**（向上离开笔 `high` 须超过进入段 `high`，向下镜像——P1-2：原文趋势背驰的形态特征是创新极值而力度不创新极值）
3. **进入段**：紧邻中枢起点、与离开段同向的那一笔（`_find_enter_bi`）
4. **力度口径**：与段方向相同的 MACD 柱面积绝对值之和——上涨段只统计红柱、下跌段只统计绿柱（固定口径，`AREA_MODE` 已废弃）
5. **进入背驰段**：`离开段力度 / 进入段力度 < DIV_AREA_RATIO`（默认 1.0，即离开段力度弱于进入段）
6. **保持**：ratio 仍低于阈值 → 背驰段持续有效；**脱离**：ratio ≥ 阈值（离开段力度追平/反超）→ 退出背驰段；离开段/进入段换笔 → 状态机整体复位

每根新 K 线收盘时的更新顺序：`engine.update(bar)`（追加K线 → 增量 MACD → 更新笔/中枢）
→ `check_divergence()` 用最新结构重估并推进状态机（幂等，同K线重复调用结果一致）。

---

## 买卖点检测（一/二/三买 + 一/二/三卖）

对齐通达信缠论引擎的买卖点语义，由 `ChanlunEngine.check_buy_point()` / `check_sell_point()` 实现（2026-09-10 匹配度报告 P0：补齐卖点体系，使三类买点+三类卖点构成完备集合）：

| 信号 | 触发条件 |
|------|---------|
| **一买** | 走势已进入（底）背驰段且尚未脱离的期间内，离开段内「与段方向相同的 MACD 面积」出现力度递减（单根同向增量自峰值回落）；同一离开段只报一次 |
| **二买** | 一买候选（创新低+力度衰竭的向下笔）之后，第一次**回调（向下）笔**不创新低（回调低点 > 一买低点）。⚠️ P0-1 重写：旧实现比较「向上笔的 low 与前笔端点」，真实 czsc 笔中两值恒等（向上笔 low 就是前一笔端点），条件恒假——二买从未触发过 |
| **三买** | 中枢结束后**第一次**向上离开（突破 ZG）→ 紧邻回试笔低点 > ZG；仅认第一次回试（P2-1） |
| **一卖** | 镜像：顶背驰段（向上离开创新高 + 力度衰竭）内力度递减；顶背驰自此由「仅风险提示」升格为卖点信号 |
| **二卖** | 一卖候选后第一次**反抽（向上）笔**不创新高 |
| **三卖** | 中枢结束后第一次向下离开（跌破 ZD）→ 紧邻反抽笔高点 < ZD |

> **已知限制（P1-3，务必知悉）**：原文三类买卖点定义在「**次级别走势类型**」层级并依赖区间套；本引擎是单周期系统，以「**笔**」作为次级别的代理（进出段=一笔、回试=一笔），几何骨架同构但级别语义降一档——买卖点信号是笔级近似，不是严格的次级别实现。

- 信号入库：`signals` 表 `div_type` 用 `buy1..3` / `sell1..3` 区分，`div_level` 标 `buy`/`sell`；类型字符串与中文名以 `chanlun_engine.SIGNAL_TYPE_CN` 为单一来源（P3 枚举收敛）。
- 实时监控：`on_kline_close` 里与背驰检测并行，同一笔去重后 Telegram 推送（`send_buy_point_alert` / `send_sell_point_alert`；一买≡底背驰、一卖≡顶背驰同事件只推一次）。
- 图表：Plotly 圆形/菱形/星形标记，买点在下（一买=琥珀、二买=青蓝、三买=紫）、卖点在上（一卖=砖红、二卖=品红、三卖=靛蓝），与红涨绿跌解耦。
- 回放：`python main.py --scan` 会同时统计背驰、买点与卖点信号。

> 说明：一买在同一离开段内只触发一次（引擎级去重），换段（新离开笔）后可再次触发；
> 实际使用可调小 `DIV_AREA_RATIO`（如 0.8）收紧背驰段进入阈值来降噪。

### ⚠️ 默认只开段体系（`DEFAULT_SYSTEM=segment`）

自 2026-09-21 起，`DEFAULT_SYSTEM` 的默认值是 **`segment`**，含义是：

- **全新安装**（或从未在面板里改过通道设置）的用户，**默认收不到**
  **笔级**买卖点（`buy1..3` / `sell1..3`）、**片区**背离与**多周期共振**的推送；
  只会收到**段体系**的信号（线段背驰 + 段级六买卖点）。
- **已有存库设置的用户不受影响** —— 该默认值只在首次初始化（无存库配置）时生效。
- 这是**有意的产品取舍**（段体系信号质量更稳），不是缺陷。面板里的逐项开关永远优先。
- 想恢复旧行为（全通道默认开）：在 `.env` 里设 **`DEFAULT_SYSTEM=all`** 后重启；
  也可直接在面板「预警」页逐项勾选（改动会写入 SQLite，长期生效）。

---

## 配置说明（.env）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SYMBOL` | `BTCUSDT` | 监控进程的交易对 |
| `DEFAULT_SYMBOL` | `SOXLUSDT` | 面板默认打开的交易对（数据源无此对时自动回退到 `SYMBOL`） |
| `DEFAULT_ALERT_SYMBOLS` | `SOXLUSDT,BTCUSDT` | 预警品种默认列表（逗号分隔） |
| `INTERVAL` | `1h` | 1m/3m/5m/15m/30m/1h/2h/4h/6h/1d/1w/1M |
| `HISTORY_LIMIT` | `500` | 初始化历史K线数（czsc 建议 ≥150） |
| `BINANCE_REST_URL` | `https://data-api.binance.vision` | REST 域名 |
| `BINANCE_WS_URL` | `wss://data-stream.binance.vision:9443` | WebSocket 域名 |
| `DIV_AREA_RATIO` | `1.0` | 背驰段面积比阈值（进入/脱离状态机），**调小（如 0.8）可显著降低信号数量** |
| `TREND_MIN_ZS_COUNT` | `2` | 趋势前提：参与背驰段判断所需的最少**同向中枢链**长度（P1-1 语义收紧） |
| ~~`AREA_DECAY_RATIO`~~ | — | 已废弃（由 `DIV_AREA_RATIO` 取代，仅为兼容旧 .env 保留） |
| ~~`AREA_MODE`~~ | — | 已废弃（力度口径固定为「与段方向相同的柱」） |
| `MIN_BI_COUNT` | `5` | 最少笔数 |
| `MIN_ZS_BI_COUNT` | `3` | 有效中枢最少包含笔数 |
| `ALERT_COOLDOWN_SECONDS` | `3600` | 同类型告警冷却秒数 |
| 预警通道开关 | 面板/CLI | 七通道独立开关（存 SQLite）：`buy1_alert`（一买）/ `sell1_alert`（一卖）/ `div_alert`（进入背驰段，默认开）/ `buy3_alert`（三买，默认开）/ `sell3_alert`（三卖，默认开）/ `zone_div_alert`（片区顶/底背离兑现，默认开）/ `zone_cnl_alert`（片区背离取消，默认开）；面板「⚡ 一键开启全部预警」按钮批量开启各通道（改进一 2026-09-11；片区通道 2026-09-14） |
| `DEFAULT_SYSTEM` | `segment` | **新装/未存库用户的默认告警通道**：`segment`（只开段体系）/ `bi` / `all`。⚠️ 语义见「买卖点检测」一节的说明 |
| `BUY_SIGNAL_WINDOW` | `20` | 买点信号窗口（对齐通达信选股 COUNT 口径） |
| `TELEGRAM_BOT_TOKEN` | 空 | 留空则「信息推送 / 价格预警」自动降级为不推送（源码不再内联 Token） |
| `TELEGRAM_CHAT_ID` | 空 | |
| `TELEGRAM_PROXY` | 空 | 国内填 `http://127.0.0.1:7890`；留空则读取 `HTTPS_PROXY` |
| `DINGTALK_WEBHOOK_URL` | 空 | 钉钉群自定义机器人 Webhook（2026-09-11 起替代企业微信通道）。与 Telegram **并行**推送、互不影响；留空则该通道禁用。⚠️ URL 含 access_token 凭据，只放 .env |
| `DINGTALK_SECRET` | 空 | 仅当机器人安全设置选「加签」时填（SEC 开头）；选 IP 白名单 / 自定义关键词则留空 |
| `WS_SKIP_TLS_VERIFY` | `0` | WebSocket 关闭 TLS 证书校验。**默认开启严格校验**，仅自签代理调试时置 `1`，启动会打醒目告警 |
| `STALE_BAR_MULTIPLIER` | `2.0` | 最后 K 线滞后超过 N 个周期 → 判定断流并告警 |
| `RESYNC_REBUILD_MULTIPLIER` | `5.0` | 滞后超过 N 个周期 → 全量重建引擎 |
| `MAX_REPAIR_BARS` | `200` | 单次对账最多补齐的缺口根数 |

> **国内网络说明**：官方 `api.binance.com` / `stream.binance.com` 与 `api.telegram.org`
> 通常不可直连。本项目默认使用币安公开的 `binance.vision` 数据镜像（行情与官方一致）。
> Telegram 若在国内使用，需配置代理；若在境外服务器部署则无需代理。

---

## 告警冷却

同一交易对、同一背驰类型的告警受**双重控制**，避免刷屏又不漏新信号：

- 同一笔（`last_bi.sdt` 相同）只推送一次
- 不同笔之间间隔 ≥ `ALERT_COOLDOWN_SECONDS`

## 断流自愈（重要）

WebSocket 看门狗会自动重连，但**重连期间收盘的 K 线会缺失**。为此内置了三级自愈
（在心跳线程中运行，默认每 `HEARTBEAT_SECONDS` 秒一次）：

1. **对账**：每次心跳用 REST 补齐 `engine.last_dt` 之后的缺口；
2. **断流告警**：最后一根 K 线滞后超过 `STALE_BAR_MULTIPLIER` 个周期，打 `ERROR` 级日志；
3. **重建**：滞后超过 `RESYNC_REBUILD_MULTIPLIER` 个周期，直接全量重建引擎，避免结构被污染。

日志中搜 `数据断流` / `数据缺口过大` 即可定位异常。

---

## 可视化面板

```bash
# 默认只监听回环（.streamlit/config.toml 已设 [server] address=127.0.0.1）
streamlit run web.py
# 无头部署：streamlit run web.py --server.headless true --server.port 8501
# 需要远程访问时：必须先配反向代理认证 / SSH 隧道 / 防火墙白名单，再放开地址
#   streamlit run web.py --server.address 0.0.0.0   # ⚠️ 裸奔等于公开凭据与进程控制
```

> **启动方式（2026-09-26 改造）**：配置里已设 `headless = true`，Streamlit **不会**
> 再唤起系统默认浏览器（那会带上一整套扩展 / 同步 / 历史 / 后台联网，启动慢、占用高）。
> 启动菜单「[2] 启动可视化面板」改由 `panel_window.py` 拉起一个**专用轻窗口**：
> Chromium 应用模式（`--app=`）无标签栏与地址栏 + 项目内独立 profile + 全套瘦身参数，
> 单实例复用（已开着就切前台，不多开窗口）；载体按「最轻最快」自动选 Edge → Chrome → Brave。
> 需要覆盖时用环境变量：`CHANLUN_PANEL_WINDOW_EXE`（指定 exe）、
> `CHANLUN_PANEL_WINDOW_SIZE`（如 `1600,1000`）、`CHANLUN_PANEL_WINDOW_GPU=0`（关 GPU 更省）。
> 载体缺失时**只提示地址**，不会退回默认浏览器。

> **安全提示**：Streamlit 没有内置鉴权，而面板可改写 Telegram Bot Token 并启停监控进程。
> 任何非回环监听都必须前置认证层。

面板与监控进程**完全解耦**：面板独立拉行情、自建缠论引擎绘图，历史信号从
SQLite 读取（监控进程写入）。因此面板重启不影响监控，监控重启也不丢历史信号。

面板内容：

- **顶部指标**：最新价（15s 轻量刷新，带涨跌差）、笔数/有效中枢数、累计信号数、最后 K 线时间、监控进程是否在线
- **当前状态**：实时判定当前是否处于背驰段
- **主图**：K 线 + 笔（红涨绿跌）+ 中枢矩形 + 背驰信号标记（▼ 顶 / ▲ 底）
- **副图**：MACD 柱，直观对照力度衰竭
- **历史信号 / 笔中枢明细**：以标签页呈现，贴近主流交易终端布局
- **价格预警设置**：侧栏可配置预警发送地址（Webhook / 企业微信 / 钉钉 / 飞书）、
  上下破阈值、预警内容模板（支持 `{symbol}` `{interval}` `{price}` `{time}` `{type}` `{message}` 占位符）

侧栏可切换交易对与周期、调整图表 K 线数量、开启自动刷新。
交易对支持**自动联想**：无搜索词时显示热门交易对（BTC/ETH/BNB 等）+ 按字母序的 50 个；
在「搜索交易对」框输入关键字（如 `ETH`），下拉自动过滤全部 800+ 交易对。

## 价格预警

面板侧栏「⚙ 价格预警设置」可配置完整预警规则，设置存入 SQLite（`alert_settings` 表），
由**监控进程心跳**轮询判定并发送；面板与监控进程解耦，重启面板不丢设置。

### 配置项一览

| 配置项 | 说明 |
|--------|------|
| **启用预警** | 总开关，关闭后两类触发都不发送 |
| **触发方式** | `价格` / `进入背驰段` / `两者都触发` |
| **预警品种** | 逗号分隔的交易对列表（默认含 `SOXLUSDT`） |
| **生效时间窗** | 可选「限定每日生效区间」，如 08:00–22:00，支持跨午夜 |
| **时区** | 时间窗参照的 UTC 偏移小时（默认 `+8` 北京） |
| **价格上破 / 下破** | 价格触发阈值，留空表示不触发该项 |
| **推送渠道** | `Telegram Bot`（Bot Token + Chat ID）或 `Webhook` |
| **Webhook 类型** | `generic` / `wecom`(企业微信) / `dingtalk`(钉钉) / `feishu`(飞书) |
| **内容模板** | 支持 `{symbol}` `{interval}` `{price}` `{time}` `{type}` `{message}` 占位符 |

### 触发与交互逻辑

- **时间窗**：`time_window=0` 全天生效；`=1` 时仅在 `[start_hour, end_hour)` 内评估，
  时间用本地时区表达（`tz_offset` 默认 +8）。跨午夜（如 22:00 → 06:00）自动判定。
- **价格触发**：遍历「预警品种」里的每个交易对，用当前价（监控进程内的引擎价，
  或 REST 轻量拉取）对比上破/下破阈值；穿越阈值（≥上破 / ≤下破）的**边沿**只通知一次，
  回落到另一侧后再次穿越才再次通知，避免阈值附近反复刷屏。
- **背驰触发**：基于缠论引擎 `check_divergence()` 结果，进入背驰段（顶/底背驰）时通知，
  同一品种持续背驰只报一次，解除（无背驰）后再次进入才重新报。
- **预警通道（改进一 2026-09-11；片区通道 2026-09-14）**：一买/一卖/三买/三卖/进入背驰段/
  片区顶-底背离兑现/片区背离取消各通道独立开关，
  侧栏「一键开启全部预警」批量开启；开关只控制**推送**，信号始终入库、图表始终标记。
  一卖成立时自动跳过顶背驰重复推送。二买/二卖无开关，维持始终推送。
- **推送渠道**：Telegram、Webhook、钉钉三者可同时生效（各自独立尝试，
  任一失败仅记日志不影响主流程）；Telegram 的 Token/Chat ID 面板留空时
  回退到 `.env` 的 `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`。
- **钉钉通道（2026-09-11，替代原企业微信 MCP）**：在 `.env` 填 `DINGTALK_WEBHOOK_URL`
  即启用，与 Telegram **并行独立**——钉钉故障不影响 Telegram，反之亦然；
  正文与 Telegram 逐字一致（HTML 自动转纯文本），首行同样是【XX预警】。
  安全设置三选一：IP 白名单 / 自定义关键词（把词填 `DINGTALK_KEYWORD`，正文缺词会自动补到首行）/
  加签（需另填 `DINGTALK_SECRET`）。
  ⚠️ 成败按响应体 `errcode` 判定：关键词不匹配、IP 不在白名单、限流等
  **拒收**情形钉钉仍返回 HTTP 200，旧实现会误记为成功，现已修正并在日志给出原因。
- **执行方**：预警由 `python main.py` 监控进程的心跳线程触发（默认每 300s，见 `HEARTBEAT_SECONDS`），
  面板只负责配置与保存。

### 关于默认交易对 SOXLUSDT

用户要求预警品种必须包含 `SOXLUSDT` 且设为默认交易对。`SOXLUSDT`（Direxion 三倍做多
半导体 ETF）是币安 **2026-05-15 上线的 TradFi 永续合约（USDⓈ-M）**，**只在合约市场，
不在现货**。因此监控/图表默认 SOXLUSDT 时必须：

- 设 `MARKET_TYPE=futures`，数据层自动切到 `/fapi/v1/klines` 与 `fstream` WS；
- 合约端点 `fapi.binance.com` / `fstream.binance.com` 国内不可直连，需在 `.env` 配
  `HTTP_PROXY`。

切回现货只需 `MARKET_TYPE=spot` + 对应现货币对。详见 `操作说明.md` 第 7 章。

## 图表引擎：Plotly

面板用 **Plotly** 自绘主图（K线 / 笔 / 中枢 / 分型 / 背驰与买卖点标记 / 片区级DIF背离）：

- **数据**：面板独立拉取币安历史 K 线 + 自建缠论引擎计算，副图叠加 MACD 柱 + DIF 线。
- **叠加层**：缠论 分型 / 笔 / 中枢 / 背驰信号，以及**片区级 DIF 背离**（顶/底背离连线+箭头、
  副图 DIF 线与片区底色）由 Python 端 `chanlun_engine` / `zone_divergence` 计算后绘制，
  坐标为 time+price，随缩放/平移自动对齐。
- **显示开关**：侧栏「📐 缠论画图（叠加层）」可逐项勾选分型/笔/中枢/背驰与买卖点/片区背离，
  并可设「笔幅度阈值 %」隐藏窄幅震荡里的短笔（纯显示层，不影响信号判定）。
- **自动刷新**：面板 `st.fragment(run_every=...)` 定时重跑数据区，配合引擎缓存
  （ttl=120）与手动「立即刷新」保持图表更新。

> 数据源与 `config.BINANCE_REST_URL` 一致（默认 `data-api.binance.vision` 镜像）。

> 数据持久化：SQLite（`data/monitor.db`），表 `signals` 与 `engine_status`。
> 信号按 `(symbol, interval, bar_dt, div_type)` 唯一，重复回放不会产生重复记录。
> 冷期内未推送的信号也会入库（标记 `pushed=0`），保证面板看到完整序列。

---

## 目录结构

```
chanlun-monitor/
├── config.py           全局配置 + 校验
├── intervals.py        周期定义单一数据源（秒数 / 周期字符串）
├── logger.py           日志（控制台 + logs/monitor.log 滚动）
├── data_feed.py        REST 历史 + WebSocket 实时（含看门狗重连 / 时钟安全边界）
├── chanlun_engine.py   CZSC 封装 + 逐根 MACD/DIF + 背驰检测 + 买卖点（三买三卖）判定 + 片区背离入口
├── zone_divergence.py  片区级 DIF 背离引擎（补充信号源，移植 TradingView v6/G7：兑现/取消）
├── alert.py            Telegram 推送（代理 / 容错）
├── notifier.py         通用通知（Webhook / 钉钉 / 飞书 / 企业微信，含 errcode 判定与加签）
├── price_alert.py      价格预警引擎（时间窗 + 双触发 + 多品种 + Telegram/Webhook）
├── storage.py          SQLite 持久化（WAL / 信号 + 引擎状态 + 预警设置）
├── chart.py            Plotly 缠论图表（K线/笔/中枢/分型/MACD+DIF/信号/片区背离）
├── theme.py            全项目统一色板（涨跌/买卖点/中枢/面板配色唯一真相源，审计 S2-3）
├── web.py              Streamlit 可视化面板（顶部栏「交易对」逐键联想 + 缠论叠加开关）
├── main.py             主入口（实时 + --scan，含心跳对账自愈）
├── bgctl.py            无界面控制台（启停/状态/非交互配置/开机自启托管）
├── launcher.py         一键启动器菜单（行情检测.bat 调用它）
├── 行情检测.bat         双击入口（纯 ASCII，调用 launcher.py）
├── verify.py           自检脚本（31 项，失败返回退出码 1）
├── tests/              pytest 离线单元测试
├── pyproject.toml      ruff / pytest / mypy 配置
├── requirements-{core,panel,dev,chartapi}.in    人类维护的顶层依赖清单（真相源）
├── requirements-{core,panel,dev,chartapi}.lock  机器生成的锁文件（CI / Docker / 安装都用这份）
│                                    chartapi = FastAPI+uvicorn 闭包，需跑图表服务时**额外**装一次
├── .github/workflows/  CI（lint + 类型 + 离线测试 + 覆盖率 + 自检 + 面板冒烟 + 前端桥）
├── data/               SQLite 数据库
└── logs/               运行日志
```

---

## Telegram Bot 创建

1. 私聊 [@BotFather](https://t.me/BotFather)，发送 `/newbot`
2. 按提示设置名称与用户名，得到 **Token**（形如 `123456789:AAHxxx`，**必须含冒号**）
3. 给你的 Bot 发一条任意消息
4. 浏览器打开 `https://api.telegram.org/bot<TOKEN>/getUpdates`，在返回的 `chat.id` 拿到 Chat ID
5. 填入 `.env`

## 币安 API（可选）

公开行情接口**不需要** API Key。如需访问鉴权接口：
在币安后台创建 API，**仅勾选"读取"权限**，绑定 IP 白名单，**严禁开启提现权限**。

---

## 部署

```bash
# nohup
nohup python main.py > nohup.out 2>&1 &

# screen
screen -S chanlun && python main.py        # Ctrl+A D 脱离

# systemd（/etc/systemd/system/chanlun.service）
[Unit]
Description=Chanlun Monitor
After=network.target
[Service]
WorkingDirectory=/opt/chanlun-monitor
ExecStart=/opt/chanlun-monitor/.venv/bin/python main.py
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
```

### Docker Compose 部署

```bash
# 1) 准备 .env（从 .env.example 复制并填好密钥）
cp .env.example .env

# 2) 构建并启动（panel + monitor 双服务）
docker compose up -d --build

# 3) 查看状态与日志
docker compose ps
docker compose logs -f panel
docker compose logs -f monitor

# 4) 浏览器打开（默认仅本机可达）
# http://127.0.0.1:8512
```

**默认值**（2026-09-11 修正 E8；2026-09-16 审计 S3-2 据实更正表述）：
compose 在**未设环境变量**时的兜底是 `MARKET_TYPE=spot` / `SYMBOL=BTCUSDT` / `INTERVAL=15m`
（`docker-compose.yml` 的 `${SYMBOL:-BTCUSDT}` 等）。旧版兜底 `futures/SOXLUSDT`
会因合约端点国内不可达导致面板加载失败，故刻意选现货。

⚠️ 注意它与随仓库分发的 `.env.example` **并不相同**：后者是面向本机使用的样本
（`SYMBOL=SOXLUSDT` / `INTERVAL=1h`，走合约需配 `HTTP_PROXY`）。实际生效值以
你复制成的 `.env` 为准——compose 只在该键**未提供**时才用它自己的兜底。
（原文曾称「与 .env.example 对齐」，实测两者不一致，已更正。）

### ⚠️ 远程访问安全（C2）

Streamlit **无内置鉴权**，而面板可改 Bot Token / 启停监控进程 / 修改预警规则。
默认配置下面板只绑 `127.0.0.1`（仅本机可达），这是有意为之的安全基线。

**如需远程访问，必须通过反向代理 + 鉴权，不要直接暴露 0.0.0.0 到公网。**

三种推荐方案：

**方案 A：SSH 隧道（最简单，适合个人使用）**
```bash
# 在本地机器执行，把远程 8512 映射到本地 8512
ssh -L 8512:127.0.0.1:8512 user@your-server
# 然后本地浏览器打开 http://127.0.0.1:8512
```

**方案 B：Caddy 反向代理 + Basic Auth（推荐生产使用）**
```caddyfile
# /etc/caddy/Caddyfile
chanlun.example.com {
    basicauth {
        # 用 caddy hash-password 生成
        admin $2a$14$xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
    }
    reverse_proxy 127.0.0.1:8512
}
```
```bash
# 生成密码哈希
caddy hash-password --plaintext 'your-strong-password'

# docker compose 需改绑 127.0.0.1（默认即是），Caddy 在同机或同网络
docker compose up -d
```

**方案 C：Nginx + HTTP Basic Auth**
```nginx
server {
    listen 443 ssl;
    server_name chanlun.example.com;

    ssl_certificate     /etc/letsencrypt/live/.../fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/.../privkey.pem;

    auth_basic "Chanlun Monitor";
    auth_basic_user_file /etc/nginx/.htpasswd;  # htpasswd -c 生成

    location / {
        proxy_pass http://127.0.0.1:8512;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
    }
}
```

**如确需容器直接监听所有网卡**（不推荐，仅在已配好防火墙/反代时）：
```bash
PANEL_BIND=0.0.0.0 PANEL_HOST=0.0.0.0 docker compose up -d
```

---

## 注意事项

- WebSocket 每 24 小时会被币安强制断开，本项目在 23 小时主动重连；另有闲置超时重连
- 未收盘 K 线不入引擎；重复/回退 K 线会被丢弃（否则会污染笔结构）
- 推送永不中断主程序，失败只记日志
- `.env` 已加入 `.gitignore`，切勿提交密钥
- **凭据存储（I8/S2）**：面板填写的 Bot Token / Webhook 会存入 `data/monitor.db`（SQLite）。
  生产环境建议优先用 `.env` 的 `TELEGRAM_BOT_TOKEN` 等环境变量（留空面板输入框即回退到 env），
  避免明文落库。POSIX 下 `data/` 目录已自动收紧为 `0700`（其他账户不可读）；
  Windows 请用 NTFS 权限手动收紧。设置变更 / 进程启停 / 凭据修改均记入 `audit_log` 表
  （敏感值自动掩码），可在面板「运维」追溯。
- 本工具只做信号提示，**不构成投资建议**

---

## 实现说明：与原始需求文档的差异

本项目基于需求文档 **V2 修订版**实现，修订原因是 CZSC 1.0+ 重写了 API，
原始文档中的若干假设在实测中不成立。关键差异：

| 项 | 原始文档 | 本项目（实测修正后） |
|----|---------|---------------------|
| 笔对象 | `Bi.macd_area` | CZSC 1.0 无此属性，自行实现 MACD 与面积 |
| 笔方向 | `"向上"` 字符串 | `Direction` 枚举（`== "向上"` 恒为 False） |
| 4h 周期 | `Freq.F120` | `Freq.F240`（F120 是 2 小时） |
| 数据依赖 | `python-binance` | `requests` + `websocket-client`（域名可配） |
| 数据源 | `api.binance.com` | `binance.vision` 镜像（国内可直连） |
| 中枢 | 直接取 `zs_list[-1]` | 过滤未成型中枢（可能只有 1 笔） |
| 日志 | `print()` | `logging` + 滚动文件 |
| 图表 | `CZSC.to_plotly()` | 该方法是 Rust 版占位实现（返回 "not implemented"），自行用 Plotly 绘制 |
| 面板 | 预留 `web.py` | Streamlit 面板 + SQLite 持久化，与监控进程解耦 |

详细的修订记录见需求文档 `提示词工程.txt` 的"修订记录"章节。
