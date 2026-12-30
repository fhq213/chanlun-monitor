# 缠论背驰监测系统 · AI 跨机部署指南

> **读者**：在另一台 Windows 电脑上辅助部署本项目的 AI 系统。
> **目标**：从 GitHub clone 本仓库后，用最小人工介入把系统跑起来。
> 人类可读完整版见 `DEPLOY.md`；本文件是「AI 可机械执行的快速路径」。

## 1. 系统是什么

缠论（Chan Theory）背驰段实时监测系统。Python + Streamlit + TradingView Lightweight Charts。四个常驻进程：

| 进程 | 入口 | 作用 | 端口 |
|---|---|---|---|
| 监控 | `main.py` | WebSocket 订阅行情 + 缠论计算 + 推送 | — |
| 图表服务 | `chartapi/app.py` | FastAPI 给面板供图 | 127.0.0.1:8765 |
| 面板 | `web.py`（Streamlit） | 网页控制台 | 8512（一键启动）/ 8501（streamlit run） |
| 看门狗 | `proc_watchdog.py` | 崩溃自愈 | — |

统一入口：`一键启动.bat` 或 `py -3 start_all.py`。

## 2. AI 自动执行的步骤

```bat
git clone <repo-url>                 :: 公开仓库，直接 clone 即可
cd <repo-root>
python -m venv .venv
.venv\Scripts\activate
python -m pip install -U pip
pip install -r requirements-panel.lock
pip install -r requirements-chartapi.lock
copy .env.example .env
python verify.py                                  :: 工程自检
python scripts\gen_env_example.py --check         :: 配置键一致性（应通过）
python main.py --scan                             :: 历史回放自检（可选，需联网）
```

> - 只跑监控可只装 `requirements-core.lock`；全功能装 panel + chartapi 两个 lock。
> - ⚠️ `requirements-chartapi.lock` 必须单独装（panel 锁闭包装不到 fastapi）。
> - Python 版本：项目锁定 3.13（3.11+ 一般可用），用 `py -3` 或 `python` 启动器均可。

## 3. 必须向用户索取的信息（AI 无法自己生成）

`.env` 里只有「密钥 / 通道 / 数据源」这几项需要用户提供，其余缠论参数全部有默认值、无需改动：

| 类别 | 键 | 说明 | 能否留空 |
|---|---|---|---|
| 行情源 | `DATA_PROVIDER` | `binance`（默认，公开行情无需 key）或 `alltick` | binance 无需 token |
| 行情源 token | `ALLTICK_API_TOKEN` | 仅 `DATA_PROVIDER=alltick` 时填 | 可空（用 binance） |
| 推送·Telegram | `TELEGRAM_ENABLED` / `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | BotFather 建 bot 拿 token；chat_id 是接收人 | 可空（改用钉钉/企微） |
| 推送·钉钉 | `DINGTALK_WEBHOOK_URL` / `DINGTALK_SECRET` | 钉钉群机器人 | 可空 |
| 推送·企微 | `WECOM_WEBHOOK_URL` | 企微群机器人 | 可空 |
| 代理 | `HTTP_PROXY` / `HTTPS_PROXY` / `TELEGRAM_PROXY` | 国内访问 Binance/GitHub/Telegram 需要 | 可空（海外） |
| 监控标的 | `MONITOR_SYMBOLS` / `SYMBOL` / `INTERVAL` | 默认 SOXLUSDT / 1h | 可空（用默认） |

**务必向用户问清三件事**：
1. 用哪个行情源 —— `binance` 直连是否需要代理；
2. 用哪个推送通道 —— Telegram 需要 token + chat_id，钉钉/企微需要 webhook；
3. 是否在国内 —— 是则需要配代理（否则行情/推送/克隆都失败）。

## 4. 必须由用户手动做的（AI 做不了）

1. **填 `.env` 密钥** —— 上表的值只有用户本人能拿到，AI 不要凭空编造。
2. **双击 `一键启动.bat`** —— Windows 上常驻进程必须由用户启动（AI 拉起的子进程会被回收、服务静默死，实测不可靠）。

## 5. 验证

```
netstat -ano | findstr :8765     :: chartapi 起来了
netstat -ano | findstr :8512     :: 面板起来了（一键启动端口）
浏览器打开 http://127.0.0.1:8512  :: 面板
type logs\monitor.log            :: 无「仅入库不推送」/ 401
```

## 6. 关键陷阱（务必读）

1. **`.env` / `data/` / `.venv` 不在仓库里**（安全门禁有意排除）—— clone 后必须 `cp .env.example .env` 重建；`data/monitor.db` 首跑自动初始化空库，历史监控数据不会迁移。
2. **`.env.example` 是自动生成的**（`scripts/gen_env_example.py` 从 `config.py` 生成），不要手改它的键；改了 `config.py` 要重跑该脚本。
3. **改配置必须重启进程才生效**（`.env` 由 `load_dotenv(override=True)` 读取，压过 config 默认值）。
4. **面板必须绑 127.0.0.1**（无鉴权，能改 Telegram 凭据）；`.streamlit/config.toml` 已兜底，命令行再写一遍双保险。
5. **`OUT/` 下的探针文件**是本地历史误入库的可再生产物，仓库里没有是正常的，不影响运行。
6. **跨机差异**：原机曾用盘符 junction（C 盘链接到 G 盘实体），新机无需复刻，普通目录即可。
7. **回放自检需实时数据**，缓存可能过期；`main.py --scan` 需联网。

## 7. 目录速览

```
config.py                 # 配置默认值（.env 覆盖它）
main.py                   # 监控主进程
web.py                    # Streamlit 面板
chartapi/app.py           # 图表数据服务
segment*.py / *_zs*.py    # 缠论引擎（笔/段/中枢/背驰）
frontend/                 # TradingView Lightweight Charts 前端
scripts/backup_to_github.py   # 备份脚本（快照、不带历史）
scripts/gen_env_example.py    # .env.example 生成/校验
DEPLOY.md                 # 人类可读完整部署说明
```
