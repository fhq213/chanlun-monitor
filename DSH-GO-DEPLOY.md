# 缠论监测 · 本机（DSH Go / Ubuntu 24.04）部署说明

> 部署时间：2026-11-08
> 部署方式：**没有装 Termux**。DSH Go App 自带的 Ubuntu 24.04.5（glibc + Python 3.12 + root）
> 就是 `mobile/README.md` 里要求的「proot Ubuntu」那一层，所以跳过了 `termux_setup.sh`
> 里「再套一层 proot」的步骤，其余（依赖、.env、四进程、手机页、通知）全部按原方案走。

## 1. 装在哪

| 东西 | 路径 |
|---|---|
| 项目本体 | `/opt/chanlun` |
| Python 虚拟环境 | `/opt/chanlun/.venv`（77 个包，1.1 GB） |
| 配置 | `/opt/chanlun/.env` |
| 数据（SQLite） | `/opt/chanlun/data/monitor.db` |
| 日志 | `/opt/chanlun/logs/` |
| 通知队列 | `/opt/chanlun-bridge/notify/`（已发：`/opt/chanlun-bridge/sent/`） |
| 控制入口 | 命令 `chanlun`（指向 `/opt/chanlun/mobile/dshgo/ctl.sh`） |

## 2. 日常命令

在 DSH 对话里让我执行，或在 App 内置 Ubuntu 的 shell 里：

```bash
chanlun status     # 进程 / 端口 / 通知桥
chanlun start      # 启动（四进程 + 通知桥）
chanlun stop       # 全部停止
chanlun restart
chanlun logs monitor   # panel|chartapi|monitor|watchdog|sup|notify
chanlun doctor
```

## 3. 入口

| 入口 | 地址 | 说明 |
|---|---|---|
| 手机页（推荐） | `http://127.0.0.1:8765/m/` | 轻量 H5，秒开：总览/图表/信号/链路/设置 |
| Streamlit 面板 | `http://127.0.0.1:8512/` | 全功能，首屏慢，手机 CPU 上吃内存 |

手机浏览器（Edge 已实测）直接打开即可，proot 与手机共用 127.0.0.1。

## 4. 通知栏（替代 Termux:API）

原方案：proot 写 JSON → Termux 的 `notify_bridge.sh` 调 `termux-notification`。
本机没有 Termux，改由 `mobile/dshgo/notify_bridge.py` 读同一个队列，调用
**DSH Go 的「手机操控」桥**（unix socket + MCP `notify` 工具）弹系统通知。
已实测通过（启动/测试通知都能弹）。链路：

```
notifier.py → /opt/chanlun-bridge/notify/*.json → notify_bridge.py → DSH Go 通知栏
```

要求：App 的「手机操控」开着（当前就是开的），且 App 在运行。发完的通知移到 `sent/`。

## 5. 配置

`.env` 由 `mobile/pip_setup.sh` 生成（`.env.example` + 手机覆盖段），默认：

- 行情源 `DATA_PROVIDER=binance`，REST `data-api.binance.vision`、WS `data-stream.binance.vision:9443`
  —— 国内实测可直连，**不需要代理**（`api.binance.com` 被墙，别改回去）
- 默认监控 `BTCUSDT 15m`（`SYMBOL` / `INTERVAL`，或 `MONITOR_SYMBOLS` 逗号分隔多个）
- Telegram / 钉钉留空 = 不往外部推，只走本地通知
- `ALTER_STARTUP_BASELINE` 见 `ALERT_STARTUP_BASELINE=1`：启动前已有信号不补推

改完 `.env` 必须 `chanlun restart` 才生效。标的增删也可以直接改面板「设置」，或：
`chanlun restart` 后走面板；文件里改 `MONITOR_SYMBOLS=BTCUSDT:15m,ETHUSDT:1h` 这类写法见 `config.py` 注释。

## 6. 保活 / 重启后的恢复（重要）

- **必须让 DSH Go 在后台活着**：设置 › 后台运行（[打开](dshgo://open/background)）→ 按指南关电池优化、
  保留「引擎运行中」通知、最近任务里锁定 App。App 被系统杀掉时，proot 和里面四个进程会一起退出。
- **引擎重启会自动拉起服务**：装了 dsh-go 插件 `local-chanlun` 后，引擎每次启动（打开 App、
  引擎重启、手机重启后打开 App）都会调用 `mobile/dshgo/boot.sh`，已在跑就跳过，没跑就
  `chanlun start`。所以正常情况下不用再手动启动。
- 手机重启后：先打开 DSH Go（等引擎起来），服务会跟着起来；若没起来，说一句「启动缠论」，
  或执行 `chanlun start`。
- 进程自己挂掉：`proc_watchdog.py` 会拉监控，`inner_ctl.sh` 的 supervisor 会补四个进程。

## 7. 备份 / 恢复

```bash
# 备份（项目 + .env + 数据库，不含 venv）
bash /opt/chanlun/mobile/dshgo/backup.sh
# 产出：/sdcard/Download/DSH-Go/chanlun-backup-<日期>.tar.gz
```

恢复（比如 App 更新把环境重置了）：

```bash
bash /opt/chanlun/mobile/dshgo/restore.sh /sdcard/Download/DSH-Go/chanlun-backup-<日期>.tar.gz
# 会解包到 /opt/chanlun，然后重装依赖（联网）并启动
```

## 8. 部署时修的三个问题

1. **CRLF**：手机包里的 `mobile/pip_setup.sh`、`mobile/chanlun.sh` 是 Windows 换行，
   Linux 下 `bash` 报 `invalid option name`。已统一转 LF（`sed -i 's/\r$//'`）。
2. **`dedup_state.save()` 签名不匹配**：`main.py` 心跳调用
   `dedup_state.save(ctx, tentative_max_age_hours=...)`，但打包进来的
   `dedup_state.save(ctx)` 不接这个参数 → 心跳线程每轮抛 `TypeError` 后死掉。
   已把 `save()` 改成 `save(ctx, *, tentative_max_age_hours: float = 24.0)` 并透传给
   `snapshot()`（`snapshot` 本来就支持这个参数）。
3. **本机无 Termux**：用 DSH Go 手机桥替代 `termux-notification`（见第 4 节）。
4. **手机页「链路」页面板/图表日志为空**（2026-11-08 功能自检发现）：
   前端请求 `panel` / `chartapi`，手机部署里实际文件是 `panel_stdout.log` / `chartapi_stdout.log`。
   已给 `chartapi/mobile.py::_log_path` 加「同名优先、`*_stdout` 兜底」，重启图表服务后 5 个源都有数据。

## 9. 与原手机方案的能力差异

| 能力 | 本机情况 |
|---|---|
| 监控 / 信号 / 面板 / 手机页 | ✅ 与原 Termux 方案一致 |
| 系统通知栏 | ✅ 走 DSH Go 桥（点通知进的是 DSH，不是手机页） |
| Termux:Widget 桌面图标 | ❌ 无 Termux，用 `chanlun` 命令 |
| 开机自启（Termux:Boot） | ⚠️ 改为「App 后台常驻 + 手动 `chanlun start`」 |
| 唤醒锁（termux-wake-lock） | ❌ 由 DSH Go 的后台运行设置负责 |
| 回测 / 对拍 | ⚠️ 能跑但慢，建议在电脑上做 |

## 10. 独立窗口（PWA）与桌面图标

`frontend-mobile/` 已经是可安装的 PWA（`manifest.webmanifest` + `sw.js` + 图标），
用手机浏览器打开 `http://127.0.0.1:8765/m/` 后：

- **Chrome**：右上 ⋮ →「安装应用 / 添加到主屏幕」→ 确认。桌面出现「缠论」图标，
  点开是**没有地址栏的独立窗口**（display: standalone），和原生 App 一样。
- **Edge**：菜单 →「添加到手机」/「安装此站点」→ 确认。效果同上。
- 装好后可从桌面图标直接进；不想要就长按图标卸载（不会动服务）。

## 11. dsh-go 原生入口（胶囊 / 状态条 / 面板）

插件 `local-chanlun`（源码 `/opt/chanlun/mobile/dshgo/dsh-go-plugin/`，安装副本
`$DSH_HOME/dsh-go/plugins/local-chanlun`）在 DSH Go 里提供：

- 输入框上方胶囊「缠论」→ 打开原生面板（价格 / 四进程 / 24h 信号 / 笔中枢段）
- 输入框上方状态条「缠论 ● 75,814.39」→ 点开同一面板
- 面板里可「启动 / 停止 / 刷新 / 打开监控页」
  （打开监控页 = 发 127.0.0.1:8899 通知 → 点通知由 App 打开 `/m/` 总览）
- **引擎启动时自动拉起四进程**（长期后台运行的关键）

另一插件 `local-quant`（量化交易）只保留：
- 输入框上方状态条「量化 ±x.xx% · N仓」→ 点它 = 发 8899 通知 → 打开 `/m/#/quant` 量化页
- ~~输入框上方胶囊「打开监控」~~ 已移除（2026-12-16 用户选 B：与 local-chanlun 的
  「缠论」入口重叠，打开监控页的按钮移到 local-chanlun 面板里）

插件装法（重装 / 恢复时）：

```bash
cp -a /opt/chanlun/mobile/dshgo/dsh-go-plugin/. "$DSH_HOME/dsh-go/plugins/local-chanlun/"
dsh plugin --profile web add "$DSH_HOME/dsh-go/plugins/local-chanlun"
```

改插件代码后要在 App 的「引擎」页重启引擎才生效（注意：重启引擎会短暂停掉四个进程，
新引擎起来后 boot.sh 会自动拉起）。

## 12. 关于两次「中断」（2026-11-08 排查结论）

会话日志（`$DSH_HOME/sessions/--root-workspace--/<session>/session.v4.jsonl.zstd`）里：

```
turn/end  turn=1  reason={"kind":"aborted","reason":{"kind":"user"}}   00:58:21
turn/end  turn=2  reason={"kind":"aborted","reason":{"kind":"user"}}   01:04:22
```

即两次都是**客户端侧取消**（App 的停止/中断），不是部署失败、不是网络断、也不是进程崩溃
（同一时间后台的 pip 安装一直跑完，说明引擎和 proot 都没重启）。

常见触发：App 切到后台/锁屏时引擎被挂起或被系统回收、或误触停止按钮；当时正好是
「下载 1.1GB 依赖」这段长时间无输出的窗口，最容易以为卡住去点停止。

处理：

1. 设置 › 后台运行 配好（同第 6 节），App 在后台时回合不再被打断；
2. 现在的部署动作都改成后台任务，中断后重跑也是幂等的（`pip_setup.sh` / `ctl.sh` 可重入）；
3. 再遇到：直接说「继续」，不会丢进度。

## 13. 独立 App（WebView APK，自己构建）

浏览器 PWA 安装在本机不生效（Edge 的「安装」只生成快捷方式，国内没有 Google WebAPK 服务，
Chrome 又被应用锁挡住），所以**本地构建了一个 WebView 壳 APK**：

| 项 | 值 |
|---|---|
| 包名 / 名字 | `com.chanlun.web` ·「缠论监测」 |
| 源码 | `/opt/chanlun/mobile/dshgo/android/`（`src/com/chanlun/web/MainActivity.java` + `AndroidManifest.xml`） |
| APK | `/opt/chanlun/mobile/dshgo/android/chanlun-webview.apk`（v2.7，约 33 KB，debug 签名） |
| 手机上的安装包 | `/sdcard/Download/DSH-Go/chanlun-webview.apk` |
| 桌面图标 | 第 4 页「缠论监测」（应用图标，不是浏览器快捷方式） |

行为：启动直接加载 `http://127.0.0.1:8765/m3/`，全屏无地址栏；服务没起来时显示
「连不上缠论监测」+「重试」；返回键先退网页历史再退出 App。

v2.7（2026-12-23）新增「量化持仓」常驻通知：
- 每 5 秒读 `/api/m/quant/overview`，内容变化才刷新（量化引擎约 20 秒一轮）；
- 收起显示仓位数/总收益，空仓时显示最近一笔离场；展开显示逐仓方向、品种、周期、数量、
  开仓价、浮盈，以及最近 2 笔离场（原因/时间）和监控状态；
- 与「缠论监测 · 运行中」通知相互独立；点按直达监控页的「量化」tab；
- 通知被划掉后由服务 5 秒巡检补回，静音渠道，不响不震。

重新构建（依赖已装好：openjdk-17-jdk-headless / aapt / apksigner / zipalign /
android-sdk-platform-23 / dalvik-exchange）：

```bash
cd /opt/chanlun/mobile/dshgo/android && bash build.sh
# 产物 chanlun-webview.apk，覆盖安装：同签名，直接再装一次即可
```

安装方法（以后重装用）：把 APK 放到 `/sdcard/Download/DSH-Go/`，起一个本地下载服务：

```bash
setsid python3 /opt/chanlun/mobile/dshgo/apk_server.py 8899 &
# 手机 Edge 打开 http://127.0.0.1:8899/chanlun-webview.apk → 下载 → 点下载项 → 安装
```

> 注意：App 只是「窗口」，数据来自本机服务。DSH Go 被系统杀掉、引擎停了，
> App 里就会显示连不上；按第 6 节把后台运行配好即可。

## 14. 手机页 v2（2026-11-08）：用户操作 / 1000 根 / 图层 / 时间 / 刷新率

之前手机页只是「看板」，没有可操作项，K 线也只画 400 根。本次改造：

**图表页**
- 默认画 **1000 根** K 线（可选 500 / 1000 / 2000；结构仍按 5000 根计算后截取）
- **图层开关**（记忆到本地）：笔 / 段 / 中枢 / 笔买卖点 / 段买卖点 / 片区背离 / 背驰，逐项显隐
- **笔买点 vs 段买点分开画**：箭头 = 笔买卖点、圆点 = 段买卖点（带「段·」前缀、
  作废的标 ×）、方块 = 片区/背驰；底部图例写明，不再混在一起
- **K 线时间**：状态栏显示 最后收盘 K 线时间（UTC）+ 当前未收盘 K 线区间
  （UTC 与手机本地时区双向标注）+ 距收盘倒计时（每秒走）
- **刷新率可见可选**：关 / 10s / 15s / 30s / 60s，显示上次刷新时刻；
  自动刷新是「软刷新」，保留缩放/平移位置
- 周期芯片覆盖全部 12 个周期；「监控设置」按钮直达管理页

**设置页**
- 新增「监控品种与周期」：列表（启用开关 / 移除 ×）、添加行（代码 + 周期）、
  输入代码自动联想（走 `/api/m/symbols/search`，10 分钟缓存）
- 添加/移除后监控进程 5 秒内热加载，无需重启

**后端**
- 新增 `/api/m/symbols`（GET 列表 / POST add|remove|enable|disable）与
  `/api/m/symbols/search`（联想/热门），实现在 `chartapi/symbols_api.py`
  （与 mobile.py 分开：mobile.py 仍保持「零网络」纪律）
- 校验：非法代码 422、币安不存在 422、超上限 409

**兼容**
- Service Worker 缓存版本升到 v3；旧页面若没更新，关掉 App/标签页重开一次即可。

### 14.1 v2 细化（同日实测后）

- 图表页顶栏：品种 + **周期下拉**（12 个周期）、刷新、监控设置
- 控件两屏内全部可见：品种芯片 / 图层芯片（自动换行，7 个全显示）/
  K 线数量（500·1000·2000）/ 刷新率（关·10s·15s·30s·60s）
- **图例在图表上方**，不再被图表挤到屏幕外：箭头=笔买卖点、圆点=段买卖点、方块=片区/背驰
- 状态栏：最后收盘 K 线时间（UTC）、当前未收盘 K 线区间（UTC + 手机本地时区）、
  距收盘倒计时（每秒刷新）、刷新率与上次刷新时刻
- 首屏加载显示已用秒数（首开 3~10s，之后 0.3~3s），加载失败写明原因
- 图表高度按 `100dvh - 440px` 自适应；时间轴在常见手机上完整可见
- 设置页添加组合时周期默认 15m；输入代码 260ms 防抖联想，下拉/联想任选

### 14.2 段体系补齐（2026-11-08，同日）

用户报「图表上没有段中枢」。查 `/api/structures`：段中枢 `segZs` 一直有数据（当前 5000 根里 6 个，
其中 4 个已升级、6 个都扩展过；另有 2 个高级别中枢 `hlZs`），只是手机图表此前只画了**笔中枢** `zs`。

已补齐两个图表图层（默认开、可关、样式区分）：
- **段中枢**：紫色**虚线**框，标签「段ZG」，`segZs` 来源
- **高级别中枢**：青色**虚线**框，标签「高ZG」，`hlZs` 来源
- 图例同步增加「笔中枢 / 段中枢 / 高级别中枢」

段体系数据核查（BTCUSDT 15m，5000 根）：
| 项 | 结果 |
|---|---|
| 段划分 | 77 段 |
| 段中枢 segZs | 6（4 升级、6 扩展） |
| 高级别中枢 hlZs | 2 |
| 段买卖点（回放） | 50 个：seg_buy3 6 / seg_sell3 17 / seg_fill_buy 7 / seg_fill_sell 20（49 已作废标 ×） |
| 段背驰 segDiv / 段窗口 | 0 / 0（当前无活跃段背驰，属行情未触发） |
| 片区 zones | 31 |
| 段体系开关 | `DEFAULT_SYSTEM=segment`；段买卖点 / 段背驰推送均开启 |

未画项说明：段背驰**窗口带**（`windows`）目前无活跃窗口，手机图暂不画；段背驰/段买卖点
标记已按图层显示。多周期共振机制在，当前行情未触发。

## 15. 后台运行状态：通知栏常驻通知（2026-11-08，App v1.3）

需求：长时间后台跑时，能一眼知道「还在不在跑」，而且这条通知要和信号推送**互相独立**。

实现：`com.chanlun.web`（缠论监测 App）内置**前台服务** `StatusService`，启动 App 后自动拉起：

| 项 | 说明 |
|---|---|
| 通知标题 | 「缠论监测 · 运行中」/「未运行」 |
| 正文 | `N 组监控中 · 行情已连接/未连接` + 各品种价格 + 24h 信号/累计 + 更新时间 |
| 刷新 | 每 60 秒重新查 `/api/m/overview` |
| 常驻 | `setOngoing(true)`，不可划掉；渠道 `chanlun_status2`，低优先级、静音 |
| 交互 | 点通知打开 App；通知自带「停止常驻」按钮（停止后重开 App 会再拉起） |
| 异常 | 连不上本机服务 / 监控进程没心跳 → 标题变「未运行」，正文写原因 |
| 独立性 | 信号推送走 DSH Go 的通知（另一个应用、另一个渠道）；这条是缠论监测 App 的前台服务通知。两边的权限/静音互不影响 |

构建/安装：源码在 `mobile/dshgo/android/`，`bash build.sh` 产出 `chanlun-webview.apk`（v1.3，包名不变、同签名覆盖安装）。
注意：aapt 必须先生成 `R.java`（构建脚本已按「aapt → javac → dx → add → zipalign → sign」顺序）。

还需要在系统里做的（保活）：
- 设置 → 应用 → 缠论监测 → 电池：允许后台高耗电 / 不受限制；允许自启动
- DSH Go 的「后台运行」仍必须配好 —— 监控进程在 DSH 的 Ubuntu 里，这条常驻通知只负责「报告状态」，不能把 DSH 拉活
- 若通知变成「未运行」：打开 DSH Go 说「启动缠论」，或点「缠论」面板里的启动

风险/限制：
- 厂商（vivo/OriginOS）可能仍然杀后台；前台服务通知能大幅降低概率，但不是 100%
- 通知里的价格是 60 秒快照，不是实时 tick

### 15.1 「划不掉」的常驻通知（App v1.5，2026-11-08）

需求：像音乐播放器后台那样，常驻通知不能被右划清掉。

**Android 13+ 的系统限制**：从 Android 13 开始，系统**有意允许用户划掉前台服务通知**
（即使 `setOngoing(true)` 也拦不住），这是平台行为，第三方 App 无法 100% 禁止。
音乐类 App 的观感来自「媒体卡片 + 被划掉后立刻重新出现」。

v1.5 的组合拳：
1. **MediaStyle + MediaSession**：通知按媒体卡片样式绘制（多数 ROM 会归到播放器/常驻区，更稳）；
2. `setOngoing(true)` + 前台服务；
3. **`setDeleteIntent`**：用户划掉通知的瞬间回调服务，**立刻重新发**（通常 <1 秒）；
4. **5 秒看门狗**：`getActiveNotifications()` 发现通知不在就补发（兜底 deleteIntent 没触发的情况）。

所以效果是：右划后最多闪一下、马上回来，**无法保持被清掉的状态**。
如果 OriginOS 的通知长按菜单里有「锁定/设为常驻」，可以再叠加一层系统级锁定。

### 14.3 「段段买点」文案修正（2026-11-08）

用户截图里出现的「段段买点×」是**显示拼接 bug**：标签本来就是「段买点」，加上等级前缀
「段」后变成「段段买点」。实际信号类型是 `seg_fill_buy`（补全买点）。

- 已改：`seg_fill_buy → 补全买`、`seg_fill_sell → 补全卖`；图上显示「段补全买× / 段补全卖×」；
- 颜色区分：补全点用偏灰的圆点（买灰绿 / 卖灰粉），严苛段点（一/二/三买卖）仍用金色/粉色；
- `×` = 该点已被后续走势打穿、判作废（broken），仍保留供复盘，可用「段买卖点」图层整体隐藏。

**补全买卖点是什么**（`segment_fill_points.py`）：
严苛段买卖点（要求中枢 + 突破 ZG/ZD + 相对进入段创新极值）之外的一层「机械操作」平行层：
- 相邻同向段 A、B：B 相对 A **创新低（买）/创新高（卖）**，且 B 的段级 MACD 面积
  显著小于 A（力度衰竭）⇒ B 的终点即补全买/卖点；
- 不需要中枢过滤、不需要突破 ZG/ZD，只保留「创新极值 + 力度衰竭」；
- 定位是「撒网/机械单候选」，不是高置信；与严苛段点同段交叉时称「共振」＝质量最高；
- 可用 `FILL_POINTS_ENABLED` 整层关闭。

### 14.4 虚线：未确认笔 / 未确认段（2026-11-08）

- **段**：引擎最后一段可能是未确认段（`kind=provisional`、`confirmed=false`），并带
  `tailExt`（末段延伸）。手机图现在把未确认段单独画成**亮紫虚线**，并在段终点打
  「未确认段」小标；图例新增「虚线=未确认笔/段」。
- **笔**：`/api/structures` 的 `bi` 只给**已完成笔**（没有 confirmed 字段），`fakeBi` 目前恒为空
  ⇒ 当下没有「未确认笔」数据可画。前端已预留：若引擎将来给出 `fakeBi`，会自动画浅蓝虚线。
- 注意区分：**段中枢的虚线框**（紫色/青色虚线）与**未确认段的虚线折线**不是一回事。

### 14.5 虚拟段（未确认末段）参与买卖点判定

- 当前 `.env` 里 **`SEG_TENTATIVE_ENABLED=True`**，引擎三处判定（段一买/二买/三买、
  段背驰、补全点）都以 `allow_tentative=SEG_TENTATIVE_ENABLED` 放行**未确认的末段**；
  因此虚拟段**已经参与**段买卖点判断，结果带 `provisional` 身份（暂定点只推不落库）。
- 语义边界：只有**最后一段**未确认时可以当虚拟段参与（`confirmed=false` 且是末段）；
  中间/早期段仍要求 `confirmed=True`。关掉该开关就退回「只用已确认段」。
- 笔级：`BI_POINT_TENTATIVE_ENABLED=True`，笔点锚在末笔（末笔未确认），按暂定生命周期处理。

### 14.6 手机图 MACD 副图（2026-11-08）

- 图表底部新增 MACD 副图（同一时间轴，自动对齐/缩放）：**DIF 黄线 + DEA 青线 +
  柱状 Histogram**（柱 ≥0 红、<0 绿，国内口径 hist=(DIF-DEA)×2；DEA 由 DIF-hist/2 反推）。
- 数据来源：`/api/structures` 的 `macd`（t / dif / hist，与 5000 根计算同源），按当前
  K 线窗口裁剪；参数 `MACD_FAST=12 / MACD_SLOW=26 / MACD_SIGNAL=9 / MACD_HIST_MULT=2.0`。
- 图例已标注 MACD-DIF 与柱；副图与主图一起随周期/品种/刷新更新。

## 16. TradFi 合约品种（SOXLUSDT / KORUUSDT）与「现货→合约」切换

**为什么找不到**：`SOXLUSDT`、`KORUUSDT` 是币安 **USDⓈ-M 永续合约（TradFi）**，
只在合约市场，**不在现货**；当前部署 `MARKET_TYPE=spot`，搜索/监控只读现货
`exchangeInfo`，所以列表里没有。它们确实存在（`data.binance.vision` 的
`data/futures/um/monthly/klines/SOXLUSDT/15m/...`、`KORUUSDT/15m/...` 都能下到）。

**切合约的两个前提**：
1. `MARKET_TYPE=futures` + `SYMBOL_UNIVERSE=usdt_perp`（合约没有现货那套计价白名单）；
2. 合约端点 `fapi.binance.com` / `fstream.binance.com` 必须可达——国内直连被墙，
   需要**全局 VPN（tun）**或可用代理。本机实测直连全部超时。

**已准备好的脚本**：
```bash
bash /opt/chanlun/mobile/dshgo/check_futures.sh            # 只探测（直连）
bash /opt/chanlun/mobile/dshgo/check_futures.sh http://127.0.0.1:7890   # 经代理探测
bash /opt/chanlun/mobile/dshgo/futures_mode.sh             # 已开全局 VPN 时一键切换
bash /opt/chanlun/mobile/dshgo/futures_mode.sh http://127.0.0.1:7890
```
脚本会：验证 fapi 且 exchangeInfo 含 SOXLUSDT/KORUUSDT → 写 `.env`
（futures / usdt_perp / 可选代理）→ 重启四进程 → 通过手机 API 加入两个 15m 组合。

**注意**：
- 切到合约后，现货独有的组合（如 `BABABUSDT`，合约无此标的）会取不到数据，需要移除；
  BTCUSDT/ETHUSDT 在合约同样存在（已核对 S3）。
- 若开 VPN 后 DSH 会话短暂掉线：缠论四进程跑在本机 proot 里不会死，重新打开 DSH
  说「继续」即可；切换脚本可用 setsid 后台执行，不依赖聊天连接。
- 分流建议：VPN 用「绕过大陆 / 规则模式」，`*.binance.com` 走代理，
  `api.deepseek.com` 与 localhost 直连，这样 DSH 的模型连接不受影响。

## 17. 已切换到合约模式并接入 SOXLUSDT / KORUUSDT（2026-11-08）

- 配置：`MARKET_TYPE=futures`、`SYMBOL_UNIVERSE=usdt_perp`、
  `BINANCE_FUTURES_REST_URL=https://fapi.binance.com`、`..._WS_URL=wss://fstream.binance.com/ws`。
  当前走 VPN 的**新加坡**节点（美国节点会被币安 451 拒绝）。
- 修复：`data_feed.select_symbols()` 此前永续域只接受 `contractType==PERPETUAL`，
  而 SOXL/KORU 是 `TRADIFI_PERPETUAL`（币安美股 TradFi 永续）⇒ 已放行，合约标的列表
  从 522 增至 756，手机端可搜索到。
- 已加入监控：`SOXLUSDT 15m`、`KORUUSDT 15m`（热加载成功，WS 已订阅，
  K线/笔/段/中枢/MACD 均正常）。截图 `截图/SOXLUSDT图表.png`。
- `BABABUSDT` 合约市场没有该标的 → **已停用**（行保留，切回现货可再启用）。
- 依赖：**VPN 必须保持连接**（binance futures 直连不可达）；节点建议新加坡/日本/台湾/韩国，
  不要美国/加拿大/英国/荷兰。VPN 掉线时合约行情会中断（本地进程不会死）。

## 18. 推送链路实测（2026-11-08）

- 用项目真实推送函数 `AlertBot.send_segment_point_alert()`（监控进程推送段级信号用的同一个函数）
  发了一条测试：返回 `True`，`logs/notify_bridge.log` 记录
  `已推送 ... | 🟣【段系统·段三买预警】`，手机通知栏收到（见 `截图/推送测试.png`）。
- 链路：收盘检测 → 去重/冷却/通道开关/闸门 → `AlertBot._send_channels()` →
  `/opt/chanlun-bridge/notify/*.json` → `notify_bridge.py` → DSH Go 手机桥 → 系统通知栏。
  笔级、段级、补全点、价格预警都走这个出口；Telegram/钉钉/Webhook 未配置（只走本地通知）。
- 通知归属：信号推送显示在「DSH Go」通知分组（经手机桥发出）；「缠论监测」分组那条是
  后台运行状态的常驻通知（持续刷新），两者独立。
- 真实信号触发时同样落库 + 推送；暂定信号静默（轻提示），确认/共振响铃。

## 19. 行情掉线提醒（2026-11-08）

通知桥内置健康检查（不改 main.py，不影响信号判定）：

- 每 20 秒读 `/api/m/overview` 的 `process.monitor.ws`；
- **断开持续 ≥2 分钟** → 弹「⚠ 缠论行情掉线」通知，正文带当前组合、持续时间、
  合约需检查 VPN/节点的提示；仍断开则每 15 分钟重复一次；
- 恢复后弹「✅ 缠论行情已恢复」；
- 只有监控进程**存活但行情断开**才提醒；监控进程停了由「缠论监测 · 未运行」常驻通知负责；
- 阈值可用环境变量覆盖：`CHANLUN_MARKET_ALERT_SECONDS`（默认 120）、
  `CHANLUN_MARKET_REPEAT_SECONDS`（900）、`CHANLUN_MARKET_CHECK_SECONDS`（20）。
- 已用模拟 `ws=error` 跑通：2 秒阈值 → 写入队列 → 手机桥推送「⚠ 缠论行情掉线」。

## 20. 「服务未运行 / 启动不了」排查（2026-11-08）

典型现象：面板显示「监控进程未运行」、点启动 20 秒以上也没起来；日志里反复
`Connection to fapi.binance.com timed out`，最后 `所有交易对初始化失败，退出`。

原因（本次实测）：
- 手机 VPN 已断开（出口变回国内 IP），而当前是**合约模式**，fapi/fstream 直连不可达；
- monitor 初始化每个标的都要 15s×3 重试，5 个组合要几分钟，期间面板会一直显示未运行，
  失败后进程退出；supervisor 会再拉起，但只要 VPN 不通就会循环失败。

处理：
1. 把 VPN 重新连上**币安支持的地区**（新加坡/日本/台湾/韩国），确认出口不是美国；
2. 执行 `chanlun restart`（或面板先「停止」再「启动」；
   直接点「启动」可能被判定“已在运行”而不动作）；
3. 若长期不想挂 VPN：只能切回现货模式（`MARKET_TYPE=spot` + `SYMBOL_UNIVERSE=auto`，
   移除/停用 SOXLUSDT、KORUUSDT；BABABUSDT 可恢复）。

## 21. 双模式自动切换（完全模式 / 现货模式，2026-11-08）

守护进程 `mobile/dshgo/mode_manager.py`（ctl start 自动拉起，ctl status 显示模式）：

- **完全模式（futures）**：`MARKET_TYPE=futures` + `SYMBOL_UNIVERSE=usdt_perp`；
  组合 = BTC 15m、BTC 4h、ETH 15m、SOXL 15m、KORU 15m。
- **现货模式（spot）**：`MARKET_TYPE=spot` + `SYMBOL_UNIVERSE=auto`；
  组合 = BTC 15m、BTC 4h、ETH 15m、BABA 15m。
- 每 60s 探测：`fapi.binance.com`（含 fstream 443）与 `data-api.binance.vision`；
  合约可达→完全模式；合约不可达但现货可达→现货模式；两者都不达→**暂停四进程**并通知
  （避免 monitor 反复「启动失败」刷屏），每 60s 继续探测，恢复后自动重启并切换。
- 2 次连续确认 + 180s 冷却防抖；启动时若模式与网络不匹配立即纠正。
- 切换动作：改 `.env` → 启停监控组合 → `ctl.sh restart`（保留模式守护）→ 发通知。
- 状态：`runtime/mode.json`；日志：`logs/mode_manager.log`（`chanlun logs mode`）。

**本机当前限制**：VPN 关闭时，这台手机网络对境外 TLS 整体不通（实测 Binance、GitHub
均 TLS 握手超时，百度正常），因此无代理时现货模式也无法取数；双模式只能保证
“网络允许哪个就跑哪个”，不能凭空绕过网络封锁。VPN 关闭后需等网络恢复（或开 VPN）。

### 21.1 实测：关代理 → 自动切现货 → 开代理 → 自动切回（2026-11-08）

用「把 fapi.binance.com 指向 127.0.0.1」模拟代理断开（现货 data-api 仍可达）：
- 14:00:53 阻断 fapi；
- 14:01:23 自动切到**现货模式**：`.env` 改 spot/auto，启停组合
  （BABA 开，SOXL/KORU 关），重启四进程，发「🔁 已自动切换 · 现货模式」；
- 现货监控正常（BTC 15m/4h、ETH 15m、BABA 15m，WS connected）；
- 14:00:53 恢复（删除阻断）→ 14:05:14 自动切回**完全模式**（合约 5 组合恢复）。

参数：检测 30s；合约→现货 **1 次确认**（约 30–60s 切换）；现货→合约 2 次确认；
切换冷却 180s（防止抖动，所以切回最长约 3 分钟）。若两种模式都不可达 → 暂停并通知。

## 22. 稳定性问题排查与修复（2026-11-08 16:5x）

现象：用户反馈“系统运行不太稳定”。日志与诊断显示三类原因：

1. **DSH 引擎本身重启**：diagnostics 显示 16:34、16:46 两次 `launch method: proot`，
   整个 proot 重启 ⇒ 四进程、模式守护、通知桥全部重拉。这是 App/Android 层
   （用户关闭 App、系统回收）导致，chanlun 通过 `boot.sh` 自动恢复，但会中断 1–2 分钟。
2. **模式来回切换**：14:09（fapi 451，美国节点）、16:35、16:44（fapi 超时）各切一次，
   每次切换都会停/启四进程（约 40–60 秒），体感就是“时好时坏”。
3. **切换竞态**：旧实现先改 `.env`/组合再 restart，运行中的 monitor 会热加载到
   “新组合 + 旧市场”，出现 `Invalid symbol`（SOXL 去 spot 端点、BABA 去 fapi）和
   `monitor.lock 被占用` 的重复启动。

已修复：
- 切换改为**先停服务 → 改 `.env` + 组合 → 再启动**（不再有热加载错配/锁冲突）；
- 合约探测失败先 3 秒复测，过滤瞬时抖动；超时类失败需 2 次确认，451 直接切；
- 切换冷却 180s → **300s**；启动时也需 2 次确认；
- 两种行情都不可达时**暂停服务并通知**，不再反复“启动失败”刷屏；
- 当前状态：完全模式 5 组合运行中，队列 0，模式守护正常。

仍无法消除的中断：DSH 引擎被系统/用户杀掉、VPN 节点切换导致合约端点短时不可达。
建议：VPN 固定节点（新加坡/规则模式）、不要清理 DSH 后台、电池不受限；
要求真正 24/7 稳定，应迁移到服务器/电脑，手机只作为查看端。

## 23. Streamlit 面板改为按需启动（2026-11-08）

用户决定「以后都不打开面板，改成按需」。

- 默认：`runtime/panel.off` 存在 ⇒ `chanlun start/restart` 只启动 **monitor / chartapi / watchdog**
  三进程 + 通知桥 + 模式守护，**不启动 8512 面板**；supervisor 也跳过面板探活。启动更快。
- 需要看电脑版面板时：
  - `chanlun panel`：临时启动（约 3–10 秒起来）→ http://127.0.0.1:8512/
  - `chanlun panel stop`：停止
  - `chanlun panel auto`：恢复「随服务自动启动」（下次 start 生效）
- `chanlun status` 会显示「面板 ○ 按需启动」；引擎重启后 boot.sh 默认维持按需（除非项目根有 PANEL_AUTOSTART 文件）。
- 实测：启动面板→8512 up；停止→35 秒后仍 down，supervisor 没有把它拉起来。

## 24. 修复「两种模式都连不上」误报（2026-11-08 夜）

现象：代理关闭期间，通知栏多次出现「⚠ 行情不可达（两种模式都连不上）」，
但当时现货监控其实还在跑（或几十秒后就恢复）。

原因：模式守护每 30 秒探测一次；只要某一次采样里 `fapi` 失败（无代理恒 451）
**且** `data-api` 恰好超时，就立刻发告警。`data-api.binance.vision` 是海外 CDN，
国内偶发 TLS/网络抖动，单次失败很常见；历史告警 14:08、14:34、17:08、19:41、
21:24、21:43、22:55 基本都是这种瞬时抖动，22:56 复测现货已恢复 200。

修复：
- 两端同时失败时先等 5 秒**双端复测**，仍失败才计为一次「两端不可达」；
- 单次抖动只写日志，**不再发通知**；
- 连续 2 次（约 1 分钟）都不可达才进入「⏸ 已暂停监控」通知（此时确实无法取数）；
- 现货恢复后模式守护继续 spot 运行，不重启服务。

## 25. 结合律 / 走势类型 / 走势必完美（2026-11-08 夜）

新增三个纯计算模块（不改动现有线段/段中枢/买卖点代码）：

- `composition.py`：Unit / compose 结合律、3 合 1 高级别中枢、最大分组 + 多义性候选。
- `trend_type.py`：段中枢 → 走势类型（趋势/盘整/延伸合并）、高级别三合一、级别树。
- `perfection.py`：走势必完美规则校验（趋势≥2枢、交替、时间不重叠、状态机）+ 买卖点门控。

自检脚本：
```bash
python scripts/check_composition.py BTCUSDT 15m
python scripts/check_trend_types.py BTCUSDT 4h
```
测试：`python -m unittest discover -s tests`（36 个用例全过）。

真实数据（BTCUSDT）：
- 15m：78 段 / 6 段中枢 → 1 个下跌趋势（6 枢，forming）；结合律 75 组三元检查全过，
  24 组三合一分组，存在 8 种同分方案（多义性保留）。
- 4h：76 段 / 7 段中枢 → 3 个走势：上涨趋势（4 枢，completed）、下跌趋势（2 枢，completed）、
  盘整（1 枢，forming）；走势必完美 PASS，2 条“趋势已结束但未挂背驰证据”提示
  （当前 segDiv=0，属于数据未接，不是结构错误）。

边界：走势类型目前由中枢位移 + 同向趋势延伸合并得到，是工程近似；尚未把
segDiv 背驰证据、多级别独立引擎、图表/推送门控接入主流程。

## 26. segDiv 证据 / 走势图叠加 / 推送门控接入（2026-11-08 深夜）

1. **segDiv 证据**：`trend_type` 已能识别 structures 的 `segDiv`（`type=top/bot` 或
   `seg_top/seg_bot`），把背驰挂到对应走势并置 `state=diverged`；门控对一买/一卖
   额外注入当前背驰事件。structures 新增 `trends` / `trendsHigh` / counts.trends。
2. **图表叠加**：手机图新增「走势类型」图层（默认开，可关）——
   上涨趋势红虚线框、下跌趋势绿虚线框、盘整黄虚线框、高级别中枢浅黄框；
   标签带方向/状态/枢数，与笔/段/中枢同图。
3. **推送门控**：`main._trend_gate_for_seg_point()` 在段级六类点**推送前**复核走势类型：
   - 默认模式只做方向上下文过滤：一买遇上涨趋势 → 拦；一卖遇下跌趋势 → 拦；
     盘整/同向趋势放行；二/三类默认放行（原结构门已约束）；
   - `TREND_GATE_MODE=log` 只记录不拦；`TREND_GATE_STRICT=1` 要求已完成/已背驰才放行；
   - 补全层默认不拦（`TREND_GATE_APPLY_FILL=0`）；
   - 被拦时仍**落库**（`pushed=0`），保证历史/图表完整。
4. 验证：39 个单元测试通过；真实结构 4h 3 个走势、counts.trends=3；
   15m（下跌趋势）门控：buy1 放行、sell1 拦截；4h（盘整）buy1/sell1 均放行。

## 27. 手机页「没有走势类型图层」= 前端缓存（2026-11-08 23:5x）

现象：手机图表页仍有旧图层（无「走势类型」chip），但后端已下发 trends。

原因：图表页是**单页应用**，自动刷新只重拉数据、不重载 JS；WebView/Service Worker
保留了改版前的 chart.js。

修复：
- `index.html` 的 css/js 引用加版本号 `?v=20261109a`；
- `sw.js` 缓存 `v3 → v4`，外壳 fetch 改 `cache:'no-store'`；
- chartapi 对 `/m` 全部响应加 `Cache-Control: no-store, no-cache, must-revalidate`；
- 重启后验证：chart.js 35740 字节（含走势类型图层），新开浏览器图层 chip 存在、无 JS 错误。

用户操作：完全关闭「缠论监测」App 再打开（必要时两次，让 SW 更新）；仍旧则
设置→应用→缠论监测→存储→**清除缓存**（不是清除数据）后重开。

### 27.1 走势框「只显示盘整/只显示一个品种」修复

原因：走势类型起点常早于图表当前加载的 1000/2000 根 K 线；`timeToCoordinate(起点)`
对窗口外时间返回 null，整框被跳过。BTC4h 只有盘整框、15m 完全看不到，都是这个原因。

修复：
- 走势框起止 `t0/t1` 裁剪到当前 K 线窗口（clamp），跨窗口的趋势从图表左边界开始画；
- 新增 **走势摘要行**（K 线状态下方）：
  `走势 ↓下跌趋势·形成中 · 5枢 …`，即使框被裁剪，摘要也一定可见；
- 版本 `20261109c` + SW v6。

重开 App 后：BTC4h 显示「下跌趋势 + 盘整」，ETH/BTC15m 显示下跌趋势，BABA15m
显示下跌趋势 + 盘整；窗口外的上涨趋势不会列入（属于历史段）。

### 28. 简化：只标注最新中枢状态（2026-11-09）

用户反馈走势类型框/摘要不便看，改为：**只标注最新段中枢属于趋势第几枢/盘整**。

- 后端：每个段中枢新增 `trendKind / trendDirection / trendOrdinal / trendCount / trendState`；
- 前端：移除「走势类型」图层 chip、走势框、走势摘要列表；
- K 线状态下方固定显示：
  `最新中枢 ↓下跌趋势 · 第5/5枢 · 形成中` 或 `最新中枢 盘整中枢 · 形成中`；
- 最新段中枢框内也带 `段ZS{i} · …` 标签（框够宽时）；
- 版本 `20261109d` / SW v7，重开 App 生效。

### 28.1 最新中枢标识移到箱体右上角（2026-11-09）

- 最新段中枢的状态标签改为画在**箱体右上角**（右对齐 + 半透明底），
  不再用左上角 ZG 文案位置；框再窄也能看见。
- 顶部「最新中枢 …」小行保留，作为箱体不在可视区时的兜底。
- 版本 `20261109e` / SW v8，重开 App 生效。

### 29. 设置页新增「补全买卖点」开关（2026-11-09）

- 新列 `alert_settings.fill_point_alert`（schema v19，迁移时当前主行默认开）；
- 手机「设置 → 段级」新增开关「补全买卖点」；桌面面板同款 checkbox；
- 开关写 DB 即生效，**不用重启**：`_fill_push_policy` 每次读 DB，ON 时补全点全推，
  OFF 时只推「补全·共振」；
- 补全点数量较多（含暂定），开启后会持续收到；可在设置里随时关；
- 已实测：API 开关可写/回读，监控日志与通知桥均出现「补全买点·暂定预警」。

## 30. A 股监控（已封存，不启动，2026-11-14）

> **状态：已封存（未完善方案），进程已停止，启动入口会跳过。**
> 详见 `mobile/ASHARE_ARCHIVED.md`。下列内容保留作历史记录，恢复方式见该文件。

独立进程 `mobile/ashare_monitor.py`，与币安监控完全隔离：

- 数据源：腾讯行情（`ifzq.gtimg.cn` / `web.ifzq.gtimg.cn`，国内直连；东财作为回退）；
  日线用前复权 `qfqday`；分钟线用 `m15/m60`。
- 默认品种：600519 贵州茅台、000001 平安银行、300750 宁德时代、601318 中国平安；
  周期 15m + 1d；配置 `/opt/chanlun/ashare_config.json`。
- 结构：复用 `ChanlunEngine`（笔/段/段中枢/背驰/MACD/买卖点/补全点）；
- 通知：写手机通知队列 → `notify_bridge.py` → DSH 桥；标题 `A股·…`，与币安信号区分；
- 交易时段：周一至周五 09:25–11:35、12:55–15:05 轮询（30s），节假日无新K线自动空转；
- 启动/收盘后建立基线，**不补推历史信号**；只推启动后的新K线信号；
- 控制：`chanlun ashare status|start|stop|logs`（或 `mobile/ashare_ctl.sh`）；
  **2026-11-14 起已封存**：`ashare_ctl.sh start` / `ctl.sh start_ashare` / `boot.sh`
  都会检测 `ashare_config.json` 的 archived/enabled 并跳过启动；
  `chanlun status` 显示「A股监控 ○ 已封存（未完善方案，不启动）」。
- 边界：暂未做 A 股图表页/下单；15m 历史约 320 根（约 20 个交易日），1d 约 321 根；
  不处理涨跌停/停牌/节假日特殊规则，只按已收盘K线判信号。

### 31. 监控品种改为可折叠下拉（2026-11-09）

- 图表页原来的「监控」横排 chips 改成 `<details class="monpick">`：
  - 收起时只占一行：「监控品种 · N 组 · ▾」；
  - 点开显示全部组合，选择后自动收起并切换图表；
- 当前选中组合仍高亮；图层/K线行保持不变；
- 版本 `20261109f` / SW v9，重开 App 生效。

### 32. 图层要素选择改为可折叠下拉（2026-11-09）

- 图表页「图层」横排 chips 改成 `<details class="monpick">`：
  - 收起：「图层 · 8/9 开启 · ▾」只占一行；
  - 展开：全部 9 个图层开关，点开关时保持展开，方便连续调整；
- 与「监控品种」同一套折叠样式；
- 版本 `20261109g` / SW v10，重开 App 生效。

### 33. 图例改为可折叠下拉（2026-11-09）

- 图表页原来的图例横排改成 `<details class="monpick legendpick">`：
  收起只占一行「图例 · 符号说明 · ▾」，点开显示全部 13 项颜色/形状说明；
- 与监控品种、图层同一套折叠样式；默认收起，给图表留空间；
- 版本 `20261109h` / SW v11，重开 App 生效。

## 34. 通知提升到最高优先级（App v1.7，2026-11-09）

- 「缠论监测」App 新增 `SignalReceiver` + 高优先级通道 `chanlun_signal_max`：
  `IMPORTANCE_HIGH`、默认提示音、震动、锁屏可见、悬浮横幅；普通 App 能到的上限
  （无法绕过用户手动开启的勿扰/静音）。
- Python 侧 `notify_bridge.py` 优先用 `am broadcast -n com.chanlun.web/.SignalReceiver`
  触发 App 高优先级通知；失败则回退 DSH 手机桥（旧 APK 不丢通知）。
- 安全门：只有 `runtime/app_high_priority_ready` 存在时才走高优先级，避免旧 APK
  对「不存在的接收器」返回成功而误判丢通知；安装 v1.7 后由我创建该标记并重启桥。
- 常驻「运行中」状态通知仍是低优先级静音，只有信号/生命周期通知走最高级。
- APK：versionCode 8 / versionName 1.7，同签名覆盖安装；已放到
  /sdcard/Download/DSH-Go/ 并下载到 /sdcard/Download/chanlun-webview (1).apk。

### 34.1 v1.7 安装后启用高优先级（2026-11-09 20:04）

- 用户已安装 v1.7（含 SignalReceiver）；创建 `runtime/app_high_priority_ready` 标记并重启通知桥；
- 实测：通知桥日志显示「高优先级已发」，测试通知「【最高优先级测试】缠论监测」已发出；
- 若手机无声音/无震动：检查 设置→通知→缠论监测→「缠论信号（最高优先级）」的重要性/声音/震动，
  以及系统是否静音/勿扰；仍不行再修 App 的通道 sound 反射。

### 34.2 确认 v1.7 已安装 + 广播到 stopped app 修复（2026-11-09 20:08）

- `cmd package list packages --show-versioncode` 确认 `com.chanlun.web versionCode:8`（v1.7），
  不是旧包；APK manifest 含 `.SignalReceiver`，dex 含 SignalReceiver。
- 之前收不到的原因：新装/更新后 App 处于 **stopped 状态**，普通显式广播不会投递；
- 修复：`am broadcast` 加 `--include-stopped-packages`，并打开一次 App；
- 验证：通知栏已出现「【高优先级测试2】缠论监测」，说明高优先级通道已通；
  声音/震动仍受系统静音/勿扰和通道设置影响（通道 sound 反射可后续再加固）。

## 35. 走势类型按级别独立（2026-11-09 用户口径）

- 口径：**中枢升级/合并只生成更高一级中枢，不删除原级别趋势**；原级别趋势是否结束，
  只看该级别自己的背驰 / 最后中枢被有效破坏 / 反向同级别走势。
- `trend_type.ZSView` 新增 `level`、`upgraded`；新增 `build_trends_by_level()`：
  按 level 分组，同层独立构建，绝不混级别；`upgraded=True` 不删除原中枢。
- `chartapi/serialize`：`/api/structures` 新增 `trendsByLevel`（level 0 / 2 / 3 各自走势），
  高等级 `hlZs` 也带上本层 `trendKind/trendOrdinal/trendCount/trendState`；
  旧 `trends`/`trendsHigh` 保留兼容。
- `main` 的段点走势必完美门控只看 level 0，不再被高级别中枢干扰。
- 验证：BTCUSDT 15m 同时返回 `level 0 下跌趋势 6 枢` + `level 2/3 盘整`；
  44 个测试通过。
- 另修复：补全点心跳去重调用 `_already_emitted` 未定义导致的异常（已补函数）。

### 36. 修复「要么不推、要么一下推好多条」（2026-11-09）

- 实测 21:18 模式切换/监控重启后，BTC/ETH 15m 的 4 个现存暂定点被同时推送，
  5 分钟后又有 2 条作废 —— 根因是启动基线**不记录暂定信号**（旧口径「刚确认的也推」），
  重启时引擎里现存的暂定点被心跳全部补推。
- 新增 `ALERT_STARTUP_QUIET_SECONDS`（默认 180，.env 已写 180）：
  进程启动/模式切换后的前 180 秒，**暂定点/暂定背驰不推送、不登记**；
  后续若确认，仍正常推「已确认」，不会漏真信号；确认点不受静默期影响。
- 21:32 重启验证：4 个暂定点全部打印「启动静默期…不推送」，通知栏只收到「监控已启动」。
- 另：补全点的心跳重复推送此前已修（`_already_emitted`），不会再每 5 分钟重推。
- 未做：同一品种多空两侧同时出点（如 seg_buy1 + seg_sell3）的互斥/聚合；如需要可加。

## 37. 全面体检与修复（2026-11-09 深夜）

### 已修
- **monitor.pid 僵尸/假死**：main 拿到单实例锁后写真实 PID；supervisor 的 pid_of 识别僵尸（stat=Z）；
  launch_monitor 发现旧进程仍在则跳过重复启动。实测 kill 监控后 supervisor 自动拉起，PID 文件与真实进程一致。
- **启动暂定信号补推**：启动基线把已存在的暂定信号记入 `startup_tentative_seen`，永久只跳过其“暂定”推送；
  静默期内新暂定也记入该集合；确认后仍走确认推送。避免静默期一过又补一批。
- **补全点心跳 `_already_emitted` 未定义**：补齐函数，心跳不再每轮报错。
- **通知通道**：v1.8 新通道 `chanlun_signal_max2`，修正 AudioAttributes 反射，带声音/震动/横幅；App 装后需打开一次。
- **配置/静态检查**：清理 .env 重复 key（保留最后一次）；pyflakes 无未定义/未使用告警；44 tests 通过。
- **走势类型按级别独立**：level 0/2/3 分别构建，升级不删原级别趋势；接口 trendsByLevel。

### 剩余风险（按优先级）
1. **币安期货 WS 不稳定**：日志多次 180s 无消息/SSL EOF，重连成功但实时性受影响；属网络/代理层。
2. **高优先级通知缺少送达 ack**：App 被 force-stop/接收器不可用时，am broadcast 仍可能返回成功，
   桥不会回退 DSH，可能“日志已发但手机没有”。需 ack 或双发兜底。
3. **生命周期通知偏多**：sent 中“监控已启动”36 次、“列表已更新”18 次、“启动失败”7 次，
   主要来自开发期频繁重启/模式切换；如需可做 5 分钟节流/合并。
4. **A 股监控**：独立进程只监控+通知，无图表页；15m 历史 320 根，无节假日/涨跌停特殊处理；无单元测试。
5. **补全点全量推送**：当前 FILL_POINT_PUSH_ENABLED=True，数量偏多，可在手机设置里关。
6. **高优先级接收器 exported**：任何本机 App 可发同名广播伪造通知；如需可加 token/权限。

### 38. 高优先级送达确认 + DSH 回退（v1.9，2026-11-09）

- 通知桥本地启动 ack 服务 `127.0.0.1:8898`；App v1.9 收到高优先级广播后，
  用 `goAsync()` 在后台 POST/GET `/ack?id=...`，桥 3 秒内收到才认为送达；
  收不到（App 被 force-stop/接收器异常/通知权限关）→ **自动回退 DSH 手机桥**，不再静默丢通知。
- 同时加入生命周期通知节流：同一标题（监控已启动/列表已更新/行情掉线等）
  默认 300 秒内只投递一次，信号通知不受影响；`CHANLUN_LIFECYCLE_THROTTLE_SECONDS` 可调。
- 已用 v1.8 实测回退：日志出现「高优先级无送达确认 → 回退 DSH」并且队列清空；
  v1.9 APK 已生成、下载中，安装后走 ack 正常路径。
- v1.9 versionCode 10，同签名覆盖安装。

### 38.1 v1.9 安装与验证（2026-11-09 23:47）

- 确认 `com.chanlun.web versionCode:10`（v1.9）；
- 打开一次 App 后，发送「【v1.9 ack 测试2】」：桥日志 `高优先级已发`，**未出现**「无送达确认/回退 DSH」→ ack 通道正常；
- 生命周期节流实测：连续两条「监控已启动」，第二条被 `生命周期通知节流跳过`；
- 结论：高优先级送达确认 + DSH 回退 + 生命周期节流三条链路均验证通过。

### 39. 期货 WS 稳定性兜底（2026-11-09）

- WS 看门狗判定闲置掉线（默认 180s）时，先调用 `_rest_fallback_once()` 用 REST
  拉最新已收盘 K 线喂引擎，再触发重连；避免半开连接期间整段行情/信号丢失。
- 连续重连失败仍沿用既有 REST 轮询兜底；测试 44 通过。
- 注意：这只能兜底代码侧；fstream 能否稳定仍取决于代理节点质量。
- 当前进程：supervisor 1083 / monitor 1621 / chartapi 1893 / watchdog 1909 /
  通知桥 20366 / A股 13491；monitor.pid 已同步到真实 PID。

### 40. 后台通知收不到（v2.0，2026-11-10）

- 现象：打开 App 时高优先级通知有声音/震动；退到后台后没有。
- 实测：后台时 `am broadcast` 到 manifest `SignalReceiver` 无 ack，桥回退 DSH 静默通道；
  打开 App 后 ack 正常 → 根因是系统对后台 manifest receiver 的广播限制，不是 App 前台才推送。
- 修复：App v2.0 在常驻前台服务 StatusService 里**动态注册** `ACTION_DYNAMIC` 接收器；
  通知桥先发这个动态入口，收不到 ack 再发 manifest 入口，最后才回退 DSH。
- v2.0 versionCode 11，同签名覆盖安装；装后需打开一次 App 让前台服务运行。

### 41. 后台通知 v2.1（2026-11-10）

- v2.0 的动态接收器在部分 ROM 上默认未 exported，后台仍无法收广播；v2.1 在 API33+
  用 `RECEIVER_EXPORTED` 动态注册。
- v2.1 versionCode 12；注意 Edge 缓存的旧下载文件可能仍是 v2.0，
  以 `/sdcard/Download/chanlun-webview-2.1.apk` 或 `chanlun-webview-latest.apk` 为准。
- 安装后打开一次 App，等前台服务注册完动态接收器，再做后台测试。

### 42. 首页右上角显示实际 APK 版本（2026-11-10）

- 新增 `/api/m/appversion`：直接查 Android 包管理器 `com.chanlun.web versionCode`，
  映射成 versionName（10→1.9 / 11→2.0 / 12→2.1 / 13→2.2）。
- 首页顶栏右侧新增版本小标签 `v2.x`，30 秒缓存；页面缓存不会掩盖真实安装版本。
- 前端版本 `20261110a` / SW v12。当前手机显示 v2.0，说明 v2.1 还没装上。
- v2.1 文件已放到文件管理可见的 `下载/Download/chanlun-webview-2.1.apk`。

### 43. vivo 后台通知恢复（2026-11-10 19:02）

- 开启 vivo「关联启动 + 后台弹出界面」后，背景测试通过：
  - 设置页在前台、App 后台：桥日志 `高优先级已发`，无回退；
  - 手机锁屏、App 后台：桥日志 `高优先级已发`，无回退。
- 说明后台 manifest receiver 已恢复；无需再改前台服务轮询（如厂商再次冻结再启用）。
- 仍需用户确认锁屏测试是否有实际声音/震动（ack 只证明通知已投递，不代表系统未静音）。

### 43.1 manifest 优先，去掉 3 秒延迟（2026-11-10 19:04）

- vivo 权限开启后 manifest receiver 已能在后台可靠 ack；通知桥改为**先发 manifest**，
  动态入口仅作 fallback。
- 实测「【manifest优先测试】」立即 `高优先级已发`，不再经历动态入口超时。

### 44. vivo 系统提醒方式开启（2026-11-10 19:05）

- 用户已在「缠论监测」系统通知设置里打开：熄屏通知 / 锁屏通知 / 悬浮通知；
  允许通知开、静默通知关、智能静默关；类别「缠论信号（最高优先级）」优先显示。
- 19:05 发送【声音震动测试】，桥日志 `高优先级已发`，无回退。
- 投递链路 + 系统提醒方式均已就绪，等待用户确认实际声音/震动/横幅。

### 45. 后台通知最终验收（2026-11-10 20:18）

- 完成 vivo 关联启动/自启动 + 后台耗电白名单 + 熄屏/锁屏/悬浮通知设置；
- 白名单后测试【白名单后测试】桥日志 `高优先级已发`，用户确认有声音/震动/横幅；
- 目标「后台、切 App、切网络稳定通知」完成；v2.1 + manifest 优先 + ack/回退链路保留。
- 长期建议：若厂商再次强杀，再接 Bark/ntfy/Telegram 外部推送兜底（本地链路不保证绝对不死）。

### 46. 通知正文显示时间（2026-11-10 21:10）

- 通知桥统一在正文第一行加时间头：
  - 即时：`🕐 21:10（刚刚）`
  - 延迟 1 小时：`🕐 20:08（1小时前）`
  - 跨天/更久：`🕐 11-08 21:10（2天前）`
- 覆盖所有走本地队列的通知：信号/补全/段背驰/A股/生命周期/行情掉线。
- 时间取队列落盘时刻；后台被拖延后才送达时，相对时间会如实显示延迟。

### 47. 通知横幅右上角时间戳（v2.2，2026-11-10）

- 之前 SignalReceiver 没有显式 `setWhen/setShowWhen`，横幅右上角不显示时间。
- v2.2：通知构建显式 `setWhen(队列落盘时间).setShowWhen(true)`；
  通知桥把队列文件 mtime 作为 `ts` extra 传给 App；状态通知也 setWhen。
- versionCode 13；APK 在 /sdcard/Download/DSH-Go/chanlun-v2.2.apk，
  文件管理可见副本 /sdcard/Download/Download/chanlun-v2.2.apk。

### 48. 正文第一行改为信号触发时间（2026-11-10 21:16）

- 通知桥从正文的「信号K线 / K线时间 / 触发时间」提取信号时间；
- 正文第一行格式：`🕐 20:45（信号时间 · 31分钟前）`；
- 横幅右上角 `setWhen` 也使用信号时间（不再是补发/通知时间）；
- 生命周期/无信号时间通知才回退到队列时间。

### 49. 手机图表改为绿涨红跌（2026-11-10 22:xx）

- 手机端 K 线：涨绿 `#0ECB81`、跌红 `#F6465D`；
- MACD 柱：正绿、负红；图例文案同步；
- 买卖点语义保持：买绿、卖红（不随涨跌色反转）；
- 前端版本 20261110b / SW v13；桌面面板尚未同步。

### 50. Phase 0/1：基线与端点分离（2026-11-10）

- Phase 0：新增 `scripts/export_signal_baseline.py`，导出最近 N 天信号 JSON 到 runtime/，
  当前基线 46 条；新增 `tests/test_endpoint_split.py`。
- Phase 1：`Segment` 已有 `ext_px/ext_dt`（结构极值端点）与 `end_px/end_dt`（信号端点）；
  新增 `segment.struct_end_px/dt`、`signal_end_px/dt`；
  `SEG_STRUCT_ENDPOINT_MODE=tail|extreme`（.env 已设 extreme）；
  `segment_zs` 的中枢/离开段判定改用结构端点，段点价位仍用信号端点；
  `/api/structures` 的 seg 增加 `structEnd/signalEnd`。
- 实测 tail vs extreme：BTC/ETH 15m、BTC 4h 的段/中枢/背驰/买卖点数量一致，差异可忽略；
  47 个测试通过。

### 51. Phase 2：级别/区间套（log-only，2026-11-10）

- 新增 `level_context.py`：本级别/父级别走势快照、`nested` 判定（纯函数）。
- 新增配置：
  - `NESTED_GATE_MODE=log`（off/log/block；log 不改变信号数量）；
  - `LEVEL_HIERARCHY_JSON` 默认 `{"5m":"15m","15m":"4h","30m":"4h","1h":"4h","4h":"1d"}`。
- 段点 payload 附加：`level/levelInterval/nested/nestedLevel/nestedReason/
  higherInterval/higherTrendKind/higherTrendDirection/higherTrendState`；
  只在 nested 时打 info，其余 debug；**不参与去重/排序/推送门控**。
- 父级别未监控时 `nested=false, reason=父级别未监控`，不联网拉取。
- 52 个测试通过；监控重启无异常。

### 52. Phase 3：背驰/必完美多因子 shadow（2026-11-10）

- 新增 `divergence_model.py`：面积比、价格高度、量能、级别、区间套加权评分；
  纯函数，`DIV_SCORE_MODE=shadow` 只写字段/不拦截。
- 段背驰/段点 payload 新增：`divScore/divShadowPass/divScoreParts/divScoreMode`。
- `level_context.perfection_shadow()`：本级别走势必完美校验，payload 新增
  `perfectionOk/perfectionViolations/perfectionWarnings/perfectionState`；不门控。
- 配置：`DIV_SCORE_MODE=shadow`、`DIV_SCORE_THRESHOLD=0.60`、权重 JSON 可调。
- 55+ 测试通过；监控重启无异常。shadow 观察 2–3 天后接 gate。

### 53. 通知时间口径修正 + 重复补全点（2026-11-11 19:05）

- 现象：通知显示「信号 08:00 · 8小时前」，但实际 08:00:27 已推送。
- 原因：正文「信号K线」是结构锚定K线（4h bar 的 00:00），不是触发时刻；
  之前时间头优先取它。
- 修复：优先取正文「触发时间」作为时间头/横幅 setWhen；信号K线仅在无触发时间时回退。
- 另给段点结果列表加同锚定段去重，避免同一次补全事件推两条（监控已重启）。

### 54. 补全点增加分型门 + 旧点仅价格撤销（2026-11-11 19:52）

- 用户口径：补全买/卖点也必须有末端分型成立；暂定段末端分型成立也算。
- 新增 `FILL_REQUIRE_FRACTAL=True`：锚定段 c 的 `end_fx_dt` 必须存在；
  买=向下段末端底分型、卖=向上段末端顶分型（方向由 c.direction 决定）。
- 补全层结构重算/端点重锚**不再发“已撤销”**，只有 `_tent_break_check`
  的价格越界才撤销；旧的撤销路径 `_tent_retract_stale(allow_structure=False)`。
- 新增 `tests/test_fill_fractal.py`；58 个测试通过；监控已重启。
- 注意：暂定槽仍是每侧单槽；新分型点出现时旧槽会被静默替换（不推送撤销），
  如需同时保留多个旧点需改多槽状态机。

### 55. 同向单有效点（2026-11-11 20:00）

- 用户校正：一段同方向有效点最多 1 个；旧点未被价格破坏，新点不可能成立。
- 新增 `_tent_active_unbroken`：同 side/src 已有暂定点且价格未越界 ⇒ 跳过新点，
  只保留旧点；不再用结构重锚替换。
- 段点/补全点 `_tent_retract_stale(allow_structure=False)`：结构变化不撤销；
  只有 `_tent_break_check` 的价格越界才撤销。
- 58 个测试通过；监控已重启；单槽设计符合该口径，无需多槽。

### 56. 补全点极值门与 side 串桶修复（2026-11-12 18:10）

- 用户口径：补全买卖点必须加极值门；**MACD 面积/阈值与严苛买卖点标准一律不改**。
- 核查：`scan_fill_points` 本已有 `require_extreme`（买 c.low<a.low / 卖 c.high>a.high），
  生产配置 `FILL_REQUIRE_NEW_EXTREME=True`；本次未改 MACD 计算与 `FILL_DIV_AREA_RATIO`。
- 发现真实噪音源：`_fill_points_of` 把 scan 返回的**两侧全部结果**按 side 缓存，
  导致 buy 列表里混入 sell 点、sell 列表混入 buy 点（同一批点两侧重复）。
  修复：`filter_side` 按 `is_buy` 过滤后再入 side 缓存。
- 同数据 1000 根对比（BTC/ETH 15m + BTC 4h）：修复前每侧各 10 条（合计 20 条候选），
  修复后 buy 7 + sell 3 = 10 条；所有候选均满足极值门。
- 60 个测试通过；监控已重启。

### 57. 48h 重复提醒审计与修复（2026-11-12 18:20）

48h 共 21 条信号通知；重复分为两类：

1. **同秒完全重复**（6 组）：
   - BTC 4h 72691（08:00 ×2、16:00 撤销 ×2）
   - BTC 4h 73184.3（16:00 ×2）
   - KORU 15m 8.33（17:32 ×2）/ 8.39（18:17 ×2）
   - ETH 15m 2084.3（05:15 ×2）
   - 根因：`scan_fill_points` 返回两侧结果，`_fill_points_of` 按 side 缓存时未过滤，
     buy/sell 各拿全量 → 同一秒双发。
   - 修复：`filter_side` 按 is_buy 过滤（18:08 已部署）。

2. **同位置隔数小时再推**：
   - SOXL 15m 69.79：信号根 01:30，12:15 才推（42 根后）
   - ETH 15m 2085.11：信号根 04:45，13:00 才推（32 根后）
   - 根因：`SEG_POINT_MAX_AGE_BARS` 只拦 provisional，已确认信号在重启/回填时
     重新算出会绕过超龄门（DB 已有旧记录仍再推）。
   - 修复：超龄门覆盖**已确认 + 暂定**全部段点信号；重启回填的旧点直接跳过。
     （18:20 部署，60 测试通过）
