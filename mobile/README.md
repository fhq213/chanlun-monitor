# 手机部署（Android / Termux）

> 目标：手机本地跑完整三进程 + 面板，信号直接弹**系统通知栏**，不依赖任何云服务、
> 不走钉钉/Telegram。适用配置：Android 12+ / ARM64 / 8GB 内存以上。
> 本机实测环境：iQOO + OriginOS，16GB 内存。

---

## 0. 一张图看懂结构

```
┌─────────────────────────────────────────────────────────────┐
│ Termux（Android 原生，bionic libc）                          │
│                                                             │
│  chanlun.sh ──┬── proot-distro login ubuntu                  │
│               │      └─ inner_ctl.sh start（常驻 supervisor） │
│               │           ├─ main.py          （监控）        │
│               │           ├─ run_chartapi.py  （图表服务 8765）│
│               │           ├─ streamlit web.py （面板 8512）   │
│               │           └─ proc_watchdog.py （业务级看门狗） │
│               │                                             │
│               ├── notify_bridge.sh  ← 轮询队列 → termux-notification
│               └── keepalive.sh      ← 巡检上面两者，死了重拉   │
│                                                             │
│  队列目录：~/chanlun-bridge/notify  ←── bind ──→ /opt/chanlun-bridge/notify
│  项目目录：~/chanlun                ←── bind ──→ /opt/chanlun
└─────────────────────────────────────────────────────────────┘
```

**为什么必须是「Termux + proot Ubuntu」两层，不能只用 Termux 一层**

`czsc==1.0.1` 是本项目的核心依赖（缠论分型/笔的唯一实现，锁死版本），它只发布
**glibc** 的 manylinux 轮（`manylinux_2_17_aarch64`）。Termux 原生 Python 跑在
Android **bionic** libc 上，二者 ABI 不兼容 —— 在 Termux 里 `pip install czsc`
必然失败（找不到匹配的轮，源码编译还会因为没有 glibc 头文件报错）。
proot-distro 的 Ubuntu 提供真正的 glibc，轮子直接装，全程无需编译。

**为什么 proot 会话必须常驻**

proot 是 ptrace 层实现的用户态容器，所有子进程的 syscall 都要经它的 tracer 翻译。
tracer 一旦退出，子进程要么被 SIGKILL，要么变成"进程还在但 syscall 全乱"的僵尸态
（日志刷莫名错误、端口不通）。这就是本项目 `start` 命令**不会返回**、必须用
`stop` 子命令停止的原因 —— 所有 `kill` 都由 proot 内部自己发，绝不从外面拍死 proot。

---

## 1. 准备（10 分钟）

### 1.1 装三个 APK（**必须同一来源，推荐 F-Droid**）

Google Play 上的 Termux 已停更、且与 termux-api 不兼容，不要用。

| 应用 | 用途 | 必需性 |
|---|---|---|
| **Termux** | 终端环境（宿主） | 必需 |
| **Termux:API** | 系统通知栏 / 唤醒锁 | 必需（否则没有通知） |
| **Termux:Boot** | 开机自启 | 可选 |

装完 Termux:API 后，**必须在 Termux 里再装一次命令行封装**（第 2 步的
`pkg install termux-api`），两者不是一回事：APK 提供能力，pkg 提供命令。

### 1.2 给 Termux 开通知权限（Android 13+ 默认拒绝）

设置 → 应用 → Termux → 通知 → 允许。
**没开权限时 `termux-notification` 不报错也不弹窗**，是最常见的"推送没反应"原因。

### 1.3 存储与网络

- 至少留 4GB（Ubuntu rootfs ~500MB + 依赖 ~1.5GB + 项目数据）
- 首次安装要访问 GitHub Releases（proot rootfs）和 PyPI，**建议在 WiFi 下做**

---

## 2. 把项目放到手机

### 方案 A：一键包（推荐）

在 **PC 的项目根目录**执行：

```bash
python scripts/make_phone_bundle.py --selfextract
```

产出两个文件（`dist/`）：

| 文件 | 大小 | 用法 |
|---|---|---|
| `chanlun-install.sh` | 1.6 MB | **单文件**，传到手机后 `bash chanlun-install.sh`，解压+装环境一步到位 |
| `chanlun-phone.zip` | 1.3 MB | 传手机解压到 `~/`，再跑 `mobile/install.sh` |

打包器会自动排掉 `.env`（含真实 Bot Token）、`.env.bak-*`、数据库、日志，打完再自检一遍，
命中密钥文件直接报错并删包。

**用自解压包（最省事）**：

```bash
termux-setup-storage                       # 首次弹存储权限，允许
cp /sdcard/Download/chanlun-install.sh ~/
bash ~/chanlun-install.sh                  # 解压到 ~/chanlun 并自动开始安装
```

**用 zip**：

```bash
termux-setup-storage
unzip /sdcard/Download/chanlun-phone.zip -d ~/
bash ~/chanlun/mobile/install.sh
```

> ⚠️ 用 zip 传输时**不要用会改换行符的工具**（部分 Windows 压缩软件会把 `.sh` 变成
> CRLF，Linux 下会报 `bad interpreter: /usr/bin/env bash^M`）。本项目的打包器已把
> 条目固定为 LF；若仍遇到该报错：
> ```bash
> sed -i 's/\r$//' ~/chanlun/mobile/*.sh
> ```

### 方案 B：git clone

```bash
pkg install -y git
git clone https://<你的token>@github.com/<user>/<repo>.git ~/chanlun
```

### 2.1 .env（配置）

若你没带 `.env`，第 3 步的 `pip_setup.sh` 会自动从 `.env.example` 生成一份并追加
「手机覆盖段」（开启通知栏、清空 Telegram/钉钉）。

想复刻 PC 上的调参：把 PC 的 `.env` 整个拷到 `~/chanlun/.env` 覆盖，
再在文件**末尾**追加这几行（同键后出现的生效）：

```ini
TERMUX_NOTIFY_ENABLED=True
TERMUX_NOTIFY_DIR=/opt/chanlun-bridge/notify
TERMUX_NOTIFY_OPEN_URL=http://127.0.0.1:8512
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
DINGTALK_WEBHOOK_URL=
ALERT_STARTUP_BASELINE=True
```

### 2.2 要不要把 PC 的历史数据带过来？

不带也能跑（会重新拉 K 线，历史信号从零开始）。想带的话：

```bash
# ⚠️ PC 上必须先走 backup_db()，不能直接 cp（WAL 未回写会拿到残缺库）
python -c "import storage; print(storage.backup_db())"
# 把产出的 backup/monitor-*.db 传到手机，替换 ~/chanlun/data/monitor.db（停进程后操作）
```

---

## 3. 安装（**一条命令**，约 15-30 分钟）

```bash
bash ~/chanlun/mobile/install.sh
```

它按顺序做完五件事，中间不需要你操作：

| 步骤 | 内容 | 耗时 |
|---|---|---|
| ① | 体检：Termux 环境 / 网络 / 剩余空间 / 项目完整性 | 秒级 |
| ② | 装 proot Ubuntu 24.04 + Python 3.12 | 10–20 分钟 |
| ③ | 装 77 个 Python 依赖 + 生成手机端 `.env` | 5–15 分钟 |
| ④ | 装 4 个桌面图标（Termux:Widget） | 秒级 |
| ⑤ | 自检（含通知权限自测，会弹一条通知） | 秒级 |

**幂等**：中途断网、手滑 `Ctrl-C`、装一半退出，原样重跑即可，已完成的步骤自动跳过。

<details>
<summary>想分步执行，或只重跑其中一步</summary>

```bash
bash mobile/termux_setup.sh        # 只做 ②：proot Ubuntu + Python
bash mobile/chanlun.sh pip-setup   # 只做 ③：依赖 + .env（自动进出 proot）
bash mobile/chanlun.sh doctor      # 只做 ⑤：自检
```

**② proot Ubuntu** 做四件事：装 `proot-distro/termux-api/jq/git`、装 Ubuntu 24.04、
换国内 apt 源、装 Python 并**校验版本 ≥ 3.12**。

> ⚠️ **必须 3.12+**：锁文件里 `numpy==2.5.3` requires-python `>=3.12`、
> `pandas==3.0.5` 要求 `>=3.11`。如果 proot-distro 装成了 Ubuntu 22.04（Python 3.10），
> 脚本会在最后一步明确报错并告诉你换 `ubuntu-24.04`，不会让你装到一半失败。

**③ 依赖** 建 venv、装 77 个包（含 `czsc` 19MB 的 aarch64 轮）、跑导入自检。
用清华镜像，失败自动回退官方 PyPI。换源重试：

```bash
CHANLUN_PIP_INDEX=https://mirrors.aliyun.com/pypi/simple bash mobile/chanlun.sh pip-setup
```

> 已验证：三份锁文件的 **77/77 个包在 aarch64 + Python 3.12 上都有预编译轮**，
> 全程零编译。这个检查可以随时在 PC 上复跑：
> `python scripts/check_arm64_wheels.py`

</details>

---

## 4. 启动与验证

```bash
bash mobile/chanlun.sh doctor     # ① 自检，应全 ✔（会弹一条测试通知）
bash mobile/chanlun.sh start      # ② 启动，等面板端口就绪
bash mobile/chanlun.sh notify-start   # ③ 启动通知桥（start 已自动带，可跳过）
```

打开界面（proot 不隔离网络，宿主的 127.0.0.1 与 proot 内是同一套端口）：

| 入口 | 地址 | 特点 |
|------|------|------|
| **手机页（推荐）** | `http://127.0.0.1:8765/m/` | 纯静态 H5，秒开；总览/图表/信号/链路/设置 五屏 |
| Streamlit 面板 | `http://127.0.0.1:8512/` | 全功能（含回测、参数调优），首屏慢 |

手机页与面板**读同一个 `data/monitor.db`**，只是取数路径不同：手机页只查
SQLite 几张小表和日志文件（总览接口实测 **11ms**），面板会重建缠论引擎（秒级）。
详见第 4.1 节。

日常命令：

```bash
bash mobile/chanlun.sh status        # 进程 + 端口
bash mobile/chanlun.sh logs panel    # 跟踪日志（panel|chartapi|monitor|watchdog|sup|notify）
bash mobile/chanlun.sh restart
bash mobile/chanlun.sh stop
bash mobile/chanlun.sh shell         # 进 proot 排查
```

---

## 4.1 手机页（`/m`）—— 这是什么、怎么用

### 它是什么

`chartapi`（8765）除了给桌面前端提供 JSON 接口，还额外挂了两样东西：

```
http://127.0.0.1:8765/m/          ← 静态页（frontend-mobile/，4 个文件 + 1 个本地库）
http://127.0.0.1:8765/api/m/*     ← 移动端专用数据接口
```

**同源同进程**：没有新服务、没有 CORS、没有额外端口。停掉 Streamlit 面板
（8512，占内存最多）手机页照样能用。

### 为什么不给 Streamlit 面板做移动布局

| | Streamlit 面板 | 手机页 |
|---|---|---|
| 打开一次 | 重建引擎 + 抓 5000 根K线（秒级） | 查 4 条 SQL（11ms） |
| 内存 | 常驻一个 Streamlit 运行时 | 无额外内存 |
| 交互 | 每次控件变更整页 rerun | 原生 fetch + DOM |
| 首屏 | 白屏几秒 | 立即出骨架，数据随后填 |

手机上 90% 的打开动作只是"看一眼有没有新信号"，为此重建 11 个引擎是纯浪费。
故手机页刻意**只读 DB 与日志**，不建引擎、不抓K线 —— 图表页才走既有的
`/api/klines` 与 `/api/structures`（那里本来就要算结构，且已有缓存）。

### 五屏

| 屏 | 内容 |
|---|---|
| **总览** | 四进程存活 + 4 个 KPI（24h 信号/24h 已推送/组合数/累计）+ 各组合最新价与最新信号 |
| **图表** | K线 + 笔 + 段 + 中枢（canvas 覆盖层手绘）+ 买卖点标记；切换品种/周期 |
| **信号** | 推送状态三筛 + 按事件折叠（同一信号被反复报出会合并成一行并标 `×N`）+ 类型筛选 |
| **链路** | 5 个日志源（监控/面板/图表/看门狗/监控·原始输出）的实时滚动流（SSE，先补 80 行历史再持续 tail）+ 暂停/只读 + 自动滚底 |
| **设置** | 12 个推送开关（段级/笔级/片区）+ 通道"是否配置过"状态 |

> ⚠️ **设置页只能开关，不能改密钥**。`/api/m/settings` 走白名单（只放 0/1 列），
> 传入 `tg_token` / `webhook_url` 一律 422 —— chartapi 无鉴权，手机页不该有写密钥的能力。

### 时间显示

数据库里全是 **naive UTC**。手机页按 UTC 原样展示并标 `UTC`，**不做 ±8h 换算**
（面板也是这个口径）。看到 `10-17 08:00 UTC` 就是北京时间 16:00。

### 桌面/局域网访问

同一 WiFi 下，电脑浏览器开 `http://<手机IP>:8765/m/` 也能看。
前提是 chartapi 监听在 `0.0.0.0`（默认 `CHARTAPI_HOST=127.0.0.1`，只允许本机）。
**不建议**为了这个改绑定地址 —— 服务无鉴权，暴露到局域网等于任何人都能读你的库。

### 排障

| 现象 | 原因 |
|---|---|
| 打开 `/m/` 是 404 | chartapi 没起，或版本旧（`frontend-mobile/` 目录缺失） |
| 页面骨架出来但全空 | 打开浏览器控制台看 `/api/m/overview` 是否 500 |
| 图表页一直"正在拉取…" | 取不到K线：断网 / 该品种在币安不存在 / chartapi 刚启动还在缓存 |
| 链路页不动 | 监控进程没在跑（总览页顶部会红字提示） |
| 中枢方块画不出来 | 只有 canvas 覆盖层，浏览器禁用 canvas 或 DPR 异常时会空 |

---

## 5. 保活（这一步不做，前面全白费）

Android 会冻结/杀死后台进程。**OriginOS（iQOO）尤其激进**，必须逐项设置：

### 5.1 系统设置（必做）

| 位置 | 设置 |
|---|---|
| 设置 → 应用 → Termux → 电池 | **不受限制 / 允许后台高耗电** |
| 设置 → 电池 → 后台耗电管理 | Termux 设为「允许后台高耗电」 |
| 设置 → 电池 → 睡眠模式 | 关闭，或把 Termux 加入白名单 |
| i管家 → 应用管理 → 自启动 | Termux 允许自启动 |
| 最近任务（多任务界面） | Termux 卡片**下拉锁定**（出现小锁图标） |
| 设置 → 电池 → 极致省电 | 关闭 |

### 5.2 关掉子进程限制（**最关键，Android 12+ 必做**）

Android 12 起有「phantom process killer」：后台进程数超过 32 个就被批量杀掉。
proot 里的四个 Python 进程正是它眼中的 phantom process —— 表现是**跑几十分钟后
四个进程一起消失，日志没有任何异常**。

- **Android 14+**：设置 → 系统 → 开发者选项 → 打开 **「停用子进程限制」**
  （英文 `Disable child process restrictions`）。
  没开开发者选项：设置 → 关于手机 → 连续点「版本号」7 次。
- **Android 12/13**：没有这个开关，需要电脑 adb 一次性设置：
  ```bash
  adb shell "/system/bin/device_config set_sync_disabled_for_tests persistent"
  adb shell "/system/bin/device_config put activity_manager max_phantom_processes 2147483647"
  adb shell settings put global settings_enable_monitor_phantom_procs false
  ```

### 5.3 用脚本兜底

`chanlun.sh start` 已自动做两件事：

1. `termux-wake-lock` —— 持 CPU 唤醒锁，防深度休眠冻结（锁屏后信号照常跑）
2. 拉起 `keepalive.sh` —— 每 60s 巡检 proot 会话与通知桥，死了自动重拉

### 5.4 开机自启（可选）

```bash
mkdir -p ~/.termux/boot
cp ~/chanlun/mobile/boot_start.sh ~/.termux/boot/chanlun.sh
chmod +x ~/.termux/boot/chanlun.sh
```

需要 **Termux:Boot** 应用，且**手动打开它一次**（否则系统不会给 Termux 注册开机广播）。

---

## 6. 通知栏

信号会以系统通知的形式弹出（带横幅 + 提示音），点击打开面板。

- 通知标题 = 信号首行（品种 + 周期 + 类型），正文 = 完整预警内容
- 「轻提示」类信号（暂定/预判）→ `priority=normal`、不响铃
- 「响」类信号（确认/共振）→ `priority=high`、响铃
- 通知按 `group=chanlun` 归组，不会刷满通知栏

**队列机制**：proot 里的 Python 只负责把通知写成 JSON 文件（
`~/chanlun-bridge/notify/<纳秒>.json`），Termux 侧的 `notify_bridge.sh` 轮询并弹窗。
任何一侧挂了都能看出来：目录里积压条数就是"桥没在跑"的直接证据。

**启动排水**：桥接启动时，积压超过 3 条的部分会移入 `dead/drained/`（不硬删，
可事后查），只弹最新的 3 条 —— 避免手机重启后几十条历史通知同时涌出。

---

## 7. 常见问题

**Q1：`start` 卡在"等待面板端口"，150 秒超时**
先看 `bash mobile/chanlun.sh logs sup`（supervisor 日志）和 `logs panel`。
首次启动要拉 5000 根 K 线并在 proot 里算缠论，**proot 下慢 3-5 倍**，
1-3 分钟属正常。若日志里有 `ModuleNotFoundError` → 第 3 步没装完。

**Q2：面板能开，但图表是空的**
图表服务（8765）没起来。`bash mobile/chanlun.sh status` 看 `chartapi` 那一行，
不通就 `logs chartapi`。

**Q3：没有任何通知**
按顺序查：
1. `bash mobile/chanlun.sh doctor` 里 `termux-api 命令` 是否 ✔
2. 系统设置里 Termux 的**通知权限**是否允许（Android 13+ 默认拒绝）
3. Termux:API 应用是否装了（装的是 pkg 不是 APK 也会缺能力）
4. 队列里有没有积压：`ls ~/chanlun-bridge/notify/ | wc -l`
   - 有积压 → 桥没跑，`notify-start`
   - 无积压 → Python 侧没写，检查 `.env` 的 `TERMUX_NOTIFY_ENABLED=True`

**Q4：跑一段时间后四个进程同时消失**
子进程限制没关（见 5.2）。看 `~/chanlun/logs/proot_supervisor.log` 有没有
「收到退出信号」；没有就是被系统杀的。

**Q5：锁屏后信号停了，解锁才补上**
wake-lock 没持住。`bash mobile/chanlun.sh doctor` 看 `termux-wake-lock 命令`，
并确认电池设置里 Termux 是「不受限制」。

**Q6：`bad interpreter: /usr/bin/env bash^M`**
脚本被转成 CRLF 了。`sed -i 's/\r$//' ~/chanlun/mobile/*.sh`。

**Q7：面板按钮点「启动监控」没反应**
手机上不要在面板里启停进程 —— 面板的启动走 `process_ctl`，它派生的是
面板自己的子进程，面板一重启就带走了。**统一用 `chanlun.sh`**。

**Q8：内存/温度**
16GB 机型三进程常驻约 1.2-2GB，正常。若觉得热，可在 `.env` 把
`CHART_COMPUTE_BARS` 从 5000 降到 2000（图表精度换功耗，信号判定逻辑不变）。

---

## 8. 与 PC 版的差异

| 能力 | 手机 | 说明 |
|---|---|---|
| 监控 / 信号 / 面板 | ✅ | 完全一致 |
| 系统通知栏推送 | ✅ | `TERMUX_NOTIFY_*` |
| Telegram / 钉钉 / webhook | ⚠️ | 能用但不建议（手机挂着推送反而更耗电） |
| 系统托盘（tray.py） | ❌ | 无 GUI 环境，改用 `chanlun.sh status` |
| 一键启动.bat / 菜单 | ❌ | 用 `chanlun.sh` |
| 回测 / 对拍脚本 | ⚠️ | 能跑但很慢（回放约 O(n^1.84)，proot 再慢 3-5 倍），建议在 PC 上做 |

---

## 9. 文件清单

| 文件 | 跑在哪 | 作用 |
|---|---|---|
| `install.sh` | Termux | **一键安装**：体检 → proot → 依赖 → 桌面图标 → 自检 |
| `termux_setup.sh` | Termux | 第 1 步：proot-distro + Ubuntu + Python |
| `pip_setup.sh` | proot Ubuntu | 第 2 步：venv + 77 个 wheel + .env |
| `chanlun.sh` | Termux | **唯一入口**：start/stop/status/logs/doctor/… |
| `inner_ctl.sh` | proot Ubuntu | 四进程启停 + 常驻 supervisor |
| `notify_bridge.sh` | Termux | 队列 → 系统通知栏 |
| `keepalive.sh` | Termux | 巡检 proot 会话与通知桥 |
| `boot_start.sh` | Termux | Termux:Boot 开机自启模板 |
| `ui/preview.html` | PC 浏览器 | 手机端 UI 设计稿（5 屏，`?f=0,1` 只显示指定屏） |
| `../frontend-mobile/` | **手机浏览器** | **手机页本体**：`index.html` + `style.css` + `app.js` + `chart.js` + `vendor/` 本地图表库 |

`frontend-mobile/_shot.html` 是 PC 侧截图工具（iframe 锁 393×852），
**不进安装包**（`make_phone_bundle.py` 的 `EXCLUDE_REL_PREFIX` 已排除）。

打包工具在 PC 侧：`scripts/make_phone_bundle.py`。
