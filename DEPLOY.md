# 部署说明书 · chanlun-monitor

> 缠论背驰段实时监测系统 —— 从零部署到稳定运行的完整说明
> 适用版本：schema v14 / Python ≥ 3.10（推荐 3.13）
> 最后更新：2026-10-11

---

## 1. 项目是什么

基于 **CZSC 缠论引擎 + 币安实时行情 + Telegram 推送** 的背驰段监测服务。

**它能做什么**

- 实时订阅 K 线（WebSocket），逐根收盘喂入缠论引擎
- 计算：分型 → 笔 → 线段 → 笔中枢 / 段中枢 → 走势类型 → 背驰 → 一/二/三类买卖点
- 三条信号链路：**笔级背驰、段级背驰与段买卖点、片区（DIF）背离**
- 命中条件时经 **Telegram / Webhook** 推送，同时落库供面板复盘
- 附带 Streamlit 可视化面板（K 线 + 笔 + 中枢 + 线段 + 信号标记）与图表数据服务

**技术栈**

| 层 | 技术 |
|---|---|
| 缠论内核 | `czsc==1.0.1`（锁死版本，Rust 重写版会静默改变 `fractals()` 行为） |
| 数据 | 币安 REST / WebSocket；AllTick（TradFi 标的如 SOXL、股票代币） |
| 存储 | SQLite（WAL 模式，schema v14） |
| 推送 | python-telegram-bot / 通用 Webhook |
| 面板 | Streamlit + Plotly（或 lightweight 后端 + FastAPI 图表服务） |

---

## 2. 环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | **Windows 10/11**（主要） | Linux 可运行核心逻辑，`.bat` 与部分进程管理为 Windows 专用 |
| Python | **≥ 3.10，推荐 3.13** | 项目在 3.13 上验证（当前测试 1222 例） |
| 磁盘 | ≥ 500 MB | 含 venv 与依赖；历史数据与日志会缓慢增长 |
| 内存 | ≥ 512 MB 空闲 | 单进程实测约 130–220 MB |
| 网络 | 能访问币安 API | 国内需代理，见 §9.1 |
| 可选 | Telegram Bot Token | 不配也能跑，只是只打日志不推送 |

---

## 3. 目录结构

```
chanlun-monitor/
├─ 行情检测.bat          # 一键启动入口（纯 ASCII，双击即用）
├─ launcher.py           # 菜单实现（启动器逻辑都在这里）
├─ main.py               # 监控主进程：数据 → 引擎 → 信号 → 推送 → 落库
├─ web.py                # Streamlit 面板入口
├─ chartapi/             # 图表数据服务（FastAPI，默认 127.0.0.1:8765）
├─ proc_watchdog.py      # 进程看门狗（崩溃自愈）
├─ panels/               # 面板各 Tab 实现（monitor/settings/ops/history…）
├─ config.py             # 全部配置项（.env 覆盖其默认值）
├─ storage.py            # SQLite 持久层（含版本化迁移）
├─ data_feed.py          # 行情接入（REST + WebSocket + 清洗校验）
├─ chanlun_engine.py     # 引擎门面：结构计算 + 五类信号检测
├─ bi_*.py               # 自研笔系统（包含/分型/笔/笔中枢）
├─ segment*.py           # 段体系（线段/段中枢/段背驰/段买卖点）
├─ zone_divergence.py    # 片区 DIF 背离
├─ alert.py / notifier.py# 推送
├─ requirements-*.in/.lock  # 依赖（core / panel / chartapi / dev）
├─ .env.example          # 配置模板（**复制为 .env 后修改**）
├─ .streamlit/config.toml# 面板配置（已设 headless + 仅回环监听）
├─ data/                 # SQLite 库（.gitignore，不随仓库分发）
├─ logs/  runtime/  OUT/ # 日志 / 运行时状态 / 渲染产物（均忽略）
├─ docs/                 # 设计与审查文档
└─ tests/                # pytest 用例（1222 例）
```

---

## 4. 从零部署

### 4.1 获取代码

```bash
git clone https://github.com/fhq213/chan.git chanlun-monitor
cd chanlun-monitor
```

> 本仓库是**快照备份**（单提交、不含开发历史）。若从压缩包恢复，解压即可。

### 4.2 创建虚拟环境

```bash
# 项目内 venv（推荐，launcher 会优先找它）
python -m venv .venv

# 激活
.venv\Scripts\activate            # Windows
source .venv/bin/activate         # Linux/Mac
```

> `launcher.py` 的查找顺序：项目内 `.venv` → 上级目录 `.venv` → 环境变量 `CHANLUN_PYTHON`。

### 4.3 安装依赖

依赖按环境拆成三组，**按需选择**（`.lock` 是锁定版本，推荐生产用）：

| 场景 | 命令 | 含 |
|---|---|---|
| 只跑监控 | `pip install -r requirements-core.lock` | czsc / pandas / requests / telegram / psutil |
| 监控 + 面板 | `pip install -r requirements-panel.lock` | 上面 + streamlit / plotly |
| 全功能（推荐） | `pip install -r requirements-panel.lock`<br>`pip install -r requirements-chartapi.lock` | 上面 + fastapi / uvicorn |
| 开发/测试 | `pip install -r requirements-dev.lock` | 上面 + pytest / ruff / mypy |

⚠️ **`requirements-chartapi.lock` 必须单独装**：面板锁的闭包装不到 fastapi。
⚠️ `py7zr` 仅加密备份脚本 `backup_encrypted.py` 使用，已含在 core 中。
⚠️ 若 `.lock` 装完仍报缺包，说明 lock 与 `.in` 未同步 —— 用
`uv pip compile requirements-core.in -o requirements-core.lock` 重编译。

### 4.4 配置 `.env`

```bash
cp .env.example .env
notepad .env            # 或任意编辑器
```

**最少必填项**（其余留默认即可）：

```ini
# 监控标的与周期
SYMBOL=SOXLUSDT
INTERVALS=15m,1h

# Telegram（不填则只写日志、不推送）
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_CHAT_ID=123456789
```

⚠️ **`.env` 优先级高于 `config.py` 默认值**（`load_dotenv(override=True)`）。
改任何开关**必须改 `.env`**，只改 `config.py` 不生效。
⚠️ `.env` 已在 `.gitignore` 中，**绝不会**被提交 —— 请勿手动 `git add -f`。

**几个容易踩的开关**

| 变量 | 默认 | 含义 |
|---|---|---|
| `TREND_CRITERION` | `ggdd` | 趋势判据档位（最严，第20课定理二） |
| `SEG_ZS_STATE_MACHINE` | `1` | 四结构状态机版段中枢 |
| `SEG_MODE` | `race` | 段划分模式（生产用 race） |
| `MAX_BARS` | `5000` | 引擎保留 K 线上限 |
| `DATA_BAR_VALIDATE` | `1` | K 线数值校验（NaN / 非正价 / high<low 会丢弃） |
| `CHARTAPI_URL` | `http://127.0.0.1:8765` | 图表服务地址 |
| `HTTP_PROXY` / `HTTPS_PROXY` | 空 | 代理，见 §9.1 |

### 4.5 自检（强烈建议）

```bash
python verify.py          # 工程自检
python main.py --scan     # 历史回放自检：打印所有被检出的信号
```

`--scan` 能跑出信号，说明数据接入 + 引擎 + 信号判定全链路正常。

### 4.6 启动

**方式一：一键启动（推荐，2026-10-04 起）**

双击 `一键启动.bat`：一次拉起 **监控 + 图表服务 + 面板 + 看门狗** 四个进程，
本窗口自动关闭，之后由**系统托盘图标**常驻（绿=全活 / 黄=部分停 / 红=有崩溃），
面板窗口自动打开。等价于命令行 `py -3 start_all.py`。

```bash
一键启动.bat                      # 双击即用（内部调用 start_all.py）
py -3 start_all.py               # 等价命令行
py -3 start_all.py --dry-run     # 只打印启动计划，不真拉起（部署前先验证进程/端口）
py -3 start_all.py --no-tray     # 不启托盘（四个进程仍后台运行）
```

⚠️ 一键启动会派生**独立托盘进程**并退出承载窗口 —— 这是设计行为，不是闪退。
长期运行建议保留托盘（进程崩溃 → 图标变红 + 气泡告警，指向对应日志）。

**方式二：交互菜单（逐项启停 / 管理）**

双击 `行情检测.bat` 进入菜单，可单独启停各进程、改配置、设品种：

```
  [1] 启动实时监控             WebSocket 订阅 + 推送
  [2] 启动可视化面板           浏览器自动打开
  [3] 监控 + 面板 一起启动
  [4] 历史回放自检             main.py --scan
  [5] 工程自检                 verify.py
  [6] 安装 / 更新依赖
  [7] 设置监控品种 / K线级别
  [8] 编辑配置 .env
  [0] 退出
```

**方式三：命令行（调试用）**

```bash
python main.py                                          # 监控
python main.py --scan                                   # 历史回放
streamlit run web.py --server.address 127.0.0.1         # 面板（端口默认 8501）
python chartapi/app.py                                  # 图表服务（可选，8765）
python proc_watchdog.py                                 # 看门狗（可选）
```

⚠️ 面板**必须**绑 `127.0.0.1`：Streamlit 无内置鉴权，而面板能改 Telegram 凭据、启停监控进程。
`.streamlit/config.toml` 已兜底设了回环，命令行再写一遍是双保险。
⚠️ 面板端口：`一键启动.bat` / `start_all.py` 默认 **8512**，直接 `streamlit run` 默认 **8501**，
两者都行，只要和 `.streamlit/config.toml` 里的端口一致即可（托盘/面板窗口按 8512 探测）。

---

## 5. 三个进程 + 看门狗

| 进程 | 入口 | 作用 | 必需 |
|---|---|---|---|
| **监控** | `main.py` | 订阅行情 → 引擎 → 信号 → 推送/落库 | ✅ |
| **面板** | `web.py` | 可视化 + 配置 + 历史复盘 | 可选 |
| **图表服务** | `chartapi/` | 给面板提供图表数据（lightweight 后端） | 可选（不启则面板自动降级为 Plotly 内联渲染） |
| **看门狗** | `proc_watchdog.py` | 监控进程崩溃自动重启 | 可选（长期运行建议开） |

**长期运行建议**：用 `bgctl.py` 把监控与看门狗注册成 Windows 计划任务，实现开机自启 + 崩溃自愈：

```bash
python bgctl.py service install     # 注册开机自启 + 失败自动重启（Windows 计划任务）
python bgctl.py service status      # 查看计划任务状态
python bgctl.py status              # 进程 / 心跳 / WS / 各标的状态
python bgctl.py service uninstall   # 卸载
```

⚠️ 看门狗有心跳归属校验（比对 PID），冷启动期不会误杀刚起的进程（`d1e3bdc` 修复）。

---

## 6. 数据与持久化

- **数据库**：`data/monitor.db`（SQLite，WAL 模式，schema v14）
- **表**：`signals`（信号）、`alert_settings`（推送通道开关）、`monitor_intervals`（监控周期）、
  `audit_log`、`watchlist`、`resonance_events`
- **去重键**：`UNIQUE(symbol, interval, bar_dt, div_type)`
- **时间语义**：`bar_dt` = K 线**开盘**时刻、`created_at` = 同一根的**收盘**时刻，
  两者同时区（naive UTC），**差值恒等于一个周期**。⚠️ **不要按 ±8h 换算**。

### 备份

```bash
# ✅ 正确：先 checkpoint 再复制（WAL 未回写时直接 cp 会丢失绝大部分数据）
.venv\Scripts\python.exe -c "import storage; storage.backup_db()"

# ✅ 加密整包备份（7z + AES-256，输出到 OneDrive）
.venv\Scripts\python.exe backup_encrypted.py
```

⚠️ **绝对不要 `cp data/monitor.db`**：库跑在 WAL 模式且连接长期不关闭，
实测主库 0.22 MiB 而 `-wal` 有 4.12 MiB —— 直接复制会拿到缺了绝大部分写入的快照。

---

## 7. 日常运维

| 操作 | 命令 / 位置 |
|---|---|
| 看监控日志 | `logs/monitor.log` |
| 看面板日志 | `logs/panel.log` |
| 看推送是否发出 | 搜日志关键字 `仅入库不推送` |
| 改推送通道 | 面板「🔔 通知设置」→ 或直接改 DB `alert_settings` |
| 查进程健康 | `python bgctl.py status` |
| 改监控品种 | 菜单 `[7]` |
| 全量测试 | `pytest -q --junitxml=OUT/logs/junit.xml` |

⚠️ **改代码后必须重启进程**：监控进程常驻并加载旧代码（曾出现连跑 3 天带旧引擎、
症状「图上有、推送没有」）。`code_fingerprint.py` 会比对关键文件指纹并在心跳里告警。

⚠️ **跑 pytest 务必设** `CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD=1000000`，
否则沙箱删除守卫会在收尾时中断、拿不到汇总；判断成败只认 exit code + junit 里的计数。

---

## 8. 从 GitHub 备份恢复

```bash
git clone https://github.com/fhq213/chan.git chanlun-monitor
cd chanlun-monitor
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-panel.lock
.venv\Scripts\python.exe -m pip install -r requirements-chartapi.lock
copy .env.example .env      # 然后填 Telegram 等配置
.venv\Scripts\python.exe verify.py
```

### 备份到 GitHub（本仓库的备份脚本）

```bash
set GITHUB_TOKEN=github_pat_xxx
.venv\Scripts\python.exe scripts\backup_to_github.py fhq213/chan --yes
```

脚本行为：导出**当前工作区快照**（跟踪文件 + 未提交改动）→ 过**安全门禁** →
`git init` 单提交 → 推送。**刻意不含 git 历史**，因为历史里有早期明文密钥。
门禁会拒绝任何含 `.env` / `*.db` / `.venv` / `secrets*` / 真实 bot token 的快照。
另含 **`.env.example` 一致性门禁**：推送前会跑 `gen_env_example.py --check`，
若源码新增了配置键却没同步进 `.env.example` 就中止，避免目标机漏配新开关。

> ⚠️ 若推送报 `schannel: server closed abruptly` 或 `CONNECT tunnel failed, response 502`，
> 是直连 GitHub 不通，见 §9.1。

---

## 9. 常见问题

### 9.1 连不上币安 / GitHub（国内网络）

国内网络**时好时坏**：同一台机器，某天必须走代理，另一天直连反而通、代理却没开。
**所以推送前先测一次，别把代理写死。**

**第一步 · 测直连**

```bash
curl -sS -o /dev/null -w "%{http_code}\n" --max-time 10 https://github.com
```

- 返回 **200** → 直连可用，**不要**加 `--proxy`
- 返回 **502 / 000**，或报 `CONNECT tunnel failed, response 502` → 直连不通，走第二步

**第二步 · 找代理**

代理软件（Clash / v2ray 等）默认端口不一，挨个试：

```bash
# 常见端口探一遍（Windows 上用 Python 最省事，bash 的 /dev/tcp 在 Git Bash 下不一定可用）
.venv\Scripts\python.exe -c "
import socket
for p in (7897, 7890, 1080, 10809, 10808, 8889):
    s = socket.socket(); s.settimeout(0.6)
    try: s.connect(('127.0.0.1', p)); print(p, 'OK')
    except Exception: pass
    finally: s.close()
"
```

拿到可用端口后验证它真能出网：

```bash
curl -sS -o /dev/null -w "%{http_code}\n" --max-time 15 -x http://127.0.0.1:7897 https://github.com
```

**第三步 · 推送**

```bash
# 直连可用
set GITHUB_TOKEN=<PAT>
.venv\Scripts\python.exe scripts\backup_to_github.py fhq213/chan --yes --force

# 需要代理（端口换成你实测可用的）
.venv\Scripts\python.exe scripts\backup_to_github.py fhq213/chan --yes --force --proxy http://127.0.0.1:7897
```

#### 两种失败症状恰好相反，别搞混

| 报错 | 含义 | 处理 |
|---|---|---|
| `Failed to connect to github.com:443 over proxy 127.0.0.1` | **代理没开**（配了但连不上） | **去掉** `--proxy`，或先启动代理软件 |
| `CONNECT tunnel failed, response 502` | **直连被拦，该走代理** | **加上** `--proxy`，或换端口 |
| `schannel: server closed abruptly` | TLS 被中途掐断，多为网络不稳 | 重试；仍不行则改走代理 |

#### 其他注意

- **git 不读 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量** —— 必须用 `--proxy`（脚本内部会转成
  `git -c http.proxy=... -c https.proxy=...`）或手工指定：
  ```bash
  git -c http.proxy=http://127.0.0.1:7897 -c https.proxy=http://127.0.0.1:7897 push origin main
  ```
- 直连时建议清掉沙箱/系统注入的坏代理：`env -u HTTP_PROXY -u HTTPS_PROXY ...`（bash）
- 币安 API 的代理是另一条链路，配在 `.env` 的 `HTTP_PROXY` / `HTTPS_PROXY`，与 git 推送互不影响

### 9.2 收不到推送

按顺序查这几处：

1. **DB 里的 5 道闸**（通道开关存在 `alert_settings` 表，**不是代码默认值**）：
   总开关 → `trigger_mode` → 品种白名单 → 时间窗 → 信号类型通道
2. `.env` 里 `SEG_DIV_PUSH_ENABLED` 是否为 1
3. 冷却时间是否未到（各体系有独立冷却）
4. 日志搜 `仅入库不推送`，会写明是被哪一道闸挡下

### 9.3 面板打不开 / 图表空白

- 确认端口没被占：面板默认 8501，图表服务 8765
- 图表服务没启 → 面板会静默降级为 Plotly 内联渲染（功能正常，只是慢）
- 浏览器窗口由 `panel_window.py` 负责（Chromium `--app=` 模式），
  探测顺序 Edge → Chrome → Brave → PATH；**兜底只提示地址，不会退回默认浏览器**

### 9.4 K 线数据异常

- `DATA_BAR_VALIDATE=1` 会丢弃非法 K 线（NaN / 非正价 / `high<low` / 负成交量）并记 warning
- 排查用 `DATA_BAR_VALIDATE_LOG_ONLY=1`（只告警不丢）
- 时序缺口：引擎 `gap_count` / `gap_missing_bars` / `last_gap` 会累计，
  日志搜「K线时序缺口」

### 9.5 部署安全检查清单

- [ ] `.env` 从未被提交（`git check-ignore .env` 应有输出）
- [ ] `data/*.db` 从未被提交
- [ ] 传给备份脚本的 GitHub token 用完后立即删除
- [ ] Telegram Bot Token 若曾明文外泄，到 BotFather 执行 `/revoke` 重发

---

## 10. 关键设计约束（改代码前必读）

- **`.env` 压过 `config.py`**：改开关必须同步改 `.env`
- **改代码必须重启进程**：常驻进程不会热加载
- **段端点必须笔对齐**：段延伸只能新增字段（`tail_ext_px` 等），**绝不能改** `end_px` / `end_dt`
- **共享热路径读引擎新属性一律 `getattr(engine, "x", None) or []`**：项目大量用假引擎驱动单测
- **前端 `mergedSignals()` 必须补 `broken`**：快照通道该字段恒 False，漏补会导致图上永不显示已作废点

更完整的口径与陷阱见 `.workbuddy/memory/MEMORY.md` 与 `docs/`。
