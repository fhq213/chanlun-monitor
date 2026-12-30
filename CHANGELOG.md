# 更新日志（CHANGELOG）

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格；日期为 Asia/Shanghai。
仅记录值得留痕的行为/口径/工程变更；细碎提交看 `git log`。

> 🔢 **修订号（R 号）**：自 **2026-10-03**（本文件建立）起，给**每一次值得留痕的改动**编号，
> 形如 `R5 · 2026-10-05`。面板**右上角徽标**显示当前 R 号 + 代码指纹前 8 位。
> `version_info.py` 是**单一来源**，本文件每条小节标题必须与它同号
> —— `tests/test_version_info.py` 锁死一致性（漏改即红）。
> ⚠️ **R 号 ≠ 代码指纹，不可互相替代**：R 号答「这是**哪一批**改动」（人工、有语义）；
> 指纹答「进程里跑的**到底是不是**这份代码」（自动、按关键文件 mtime 算）。
> 改了代码忘重启时 **R 号不变、指纹与磁盘不一致** —— 只看 R 号会误以为"已生效"
> （2026-09-28「图上有、推送没有」事故即此）。
> **2026-10-03 之前**的历史只留 `git log`（近 200 条，多为 docs/style 细碎提交），**不编号**。

---

## R94 · [2026-12-11] 段口径 A/B 回测：race vs strict（41 数据集）

- `seg_backtest.py` 新增 `--seg-mode` / `--seg-strict`（进程内切段口径，不碰生产）；
- 新增 `scripts/seg_strict_ab.py`：段结构 + 段背驰 + 段买卖点 A/B；
- 回测结论：strict 信号 -64%（238→86），成功率 12.2%→8.1%、胜率 19.3%→12.8%，
  平均净收益同为 -0.4%；**不建议切换生产**，strict 仅用于教学/复盘（segMode=strict）；
- 报告：acceptance/SEG-AB-2026-12-11.md；版本 1.11.51-r94。

---

## R93 · [2026-12-11] 段划分：严格 67 课档（教学/视频只读）

### 背景
视频复盘发现「工具算出的段，端点不在段内极值」；ep19 设计稿核对 67/78 课原文。

### 实现
- `config.SEG_FEATURE_SEQ_STRICT`（默认 0，生产零变化）：严格档关闭非原文判据
  （紧毁坏笔 B / 假段吞并 / 毁坏笔单笔段），段终点钳回区间极值（仅 ≥3 笔时）；
- `segment.derive_segments(..., strict_fx=...)` + `ChanlunEngine(seg_mode=, seg_strict=)`；
- `/api/structures?segMode=strict`：只读教学口径，不写缓存，不影响生产；
- 新增 `tests/test_segment_strict.py`（4 项）；
- 报告：acceptance/SEG-STRICT-2026-12-11.md；版本 1.11.50-r93。

### 实测（段/非极值）
| 数据集 | race | feature_seq | strict |
|---|---|---|---|
| BTC 4h | 78/23 | 33/3 | **39/0** |
| BTC 15m | 78/28 | 33/8 | **45/1** |
| ETH 4h | 75/29 | 28/3 | **43/4** |
| ETH 15m | 82/33 | 29/5 | **46/1** |
| KORU 15m | 14/2 | 11/1 | **11/0** |

生产仍为 race（未切换）；段中枢 race 8→strict 4（BTC 4h），切换需先做信号/回测 A/B。

---

## R92 · [2026-12-10] 性能审计：段点回放降载与慢请求观测

### 审计发现（完整报告 acceptance/PERF-AUDIT-2026-12-10.md）
- 段点回放实测：尾档 **16s**、全量 **32~77s**（今天 BTC 一天跑了 6 次全量）；
  H5 每次加载都带 `warm=1` ⇒ 每根K线收盘触发一轮全量回放，多品种并发时把 CPU 打满；
- 冷启动新符号：`/api/klines` 5 页顺序拉取 6~9s，`/api/structures` 排在同一把锁后等待；
  图表首屏冷加载 18.4s；
- 图表页 5 个请求里，段点回放会阻塞首屏，且 6s 客户端超时后服务端仍在算（白算）。

### 修复
- `chartapi/segpoints.py`：新增全局并发闸 `CHART_SEGPOINT_MAX_PARALLEL`（默认 1），
  回放排队 >5s 记 WARNING；杜绝多品种同时回放抢 CPU；
- H5：段点改为**首屏之后异步补拉**，且 `warm=0`（不再触发全量回放风暴）；
- chartapi：新增 `>3s` 慢请求 WARNING（`chartapi.slow`），便于持续观测；
- `chart.js v20261210a`；版本 1.11.49-r92。

### 效果（实测）
| 指标 | 修复前 | 修复后 |
|---|---|---|
| 图表首屏（已缓存品种） | 1.15s（含段点） | **0.77s** |
| 冷符号 LTC 15m | 18.4s | **6.4s** |
| 全量回放触发 | 每根K线 × 每个浏览品种 | **不再由看图触发** |
| 回放并发 | 多线程同时跑 | **串行（可配置）** |

---

## R91 · [2026-12-05] A股键盘精灵：代码/名称/拼音联想

### 报障
「没有键盘精灵自动联想，有些股票看不到」——只能点 5 个预设，输中文名还会报非法代码。

### 实现
- `ashare_feed` 新增全市场列表与搜索：
  · `universe()`：新浪分页（100/页，实测 5581 只）→ 落盘 `data/ashare_universe.json`（7 天）；
    后台线程加载，未就绪时用 40 只常用股种子兜底；
  · `search(q)`：代码（600519 / 600519.SH）、名称（中国平安 / 茅台）、拼音首字母（gzmt）
    统一评分排序；`resolve(q)` 名称/拼音 → 标准代码；
- chartapi 新增 `/api/ashare/search`、`/api/ashare/resolve`；
- H5：输入框实时联想（220ms 防抖）→ 点联想直接出图；
  「查看」支持中文名（中国平安 → 601318.SH）与拼音；
- 顶栏构建标记改为真实版本号 `20261205c`（此前误留 'g'，无法据此判断版本）；
- `chart.js v20261205c`；版本 1.11.48-r91。

### 验收
- `resolve?q=中国平安` → 601318.SH；
- `search?q=茅台` → 600519.SH；`q=600519` → 600519.SH；`q=gzmt` → 600519.SH；
- 全市场：`q=301556` → 托普云农、`q=中航成飞` → 302132.SZ；
- jsdom：输入「中国平安」出 2 条联想，点选跳转 `chart/601318.SH/15m`；
- `tests/test_ashare_feed.py` 15 项全过；pytest/CI 全绿。

---

## R90 · [2026-12-05] 图表页加 A 股入口与常用代码

### 报障
A 股接入后用户找不到入口（只能看监控品种的图）。

### 修复
- 图表操作条新增 **`A股` 按钮**（不用先翻设置面板）；
- 点它打开设置面板并聚焦「市场/代码」区；
- 该区新增 5 个常用预设：贵州茅台/平安银行/宁德时代/中国平安/五粮液，一点即出图；
- 仍支持输入任意代码（600519.SH / 000001 / 430047 均可）；
- `chart.js v20261205b`；版本 1.11.47-r90。

---

## R89 · [2026-12-05] env 扫描器识别 env_get + MODE_LOCK 示例

- 配置审计门禁此前只认 `os.getenv/_get_*`，导致 `mobile/dshgo/mode_manager.py` 新增的
  `env_get("MODE_LOCK", ...)` 读法被漏判 ⇒ `.env` 里的 MODE_LOCK 被当成孤儿键，CI 红；
- 扫描器补上 `env_get` 模式，`.env.example` 收录 `MODE_LOCK=`（留空=自动切换）；
- 不改 `mode_manager.py`（那是用户尚未提交的改动）；
- 版本 1.11.46-r89。

---

## R88 · [2026-12-05] A股只读接入：能看图

### 目标（用户 2026-12-05 拍板）
先把 A 股接成“能看图”，监控/推送暂缓。

### 实现
- 新增 `ashare_feed.py`：腾讯 + 东财双源、**前复权日线**、分钟线（明确标注不复权）、
  交易时段/交易日判断、脏行清洗（东财 `fqt=1` 早期负价格）、失败重试与最近成功兜底；
- `data_feed`：`is_ashare_symbol` / `market_of`，`fetch_klines` 对 `.SH/.SZ/.BJ` 路由到 A 股适配器；
- chartapi：
  · `_validate_symbol` 允许点号（仍拒 `..`/首尾点，路径穿越防护不退化）；
  · `_validate_interval` 按品种裁剪（A 股只允许 1m/5m/15m/30m/1h/1d）；
  · `/api/meta` 返回 market/adjust(前复权或分钟不复权)/session/tradingDay；
  · `/api/signals`、`/api/segpoints` 对 A 股返回空结构（只读看图阶段不接信号库）；
  · `/api/klines` 的 live 蜡烛对 A 股置空；
- H5 图表页：A 股标记与复权口径、周期自动裁剪、设置面板新增「市场/代码」快速输入；
- `chart.js v20261205a`；版本 1.11.45-r88。

### 验收
- `/api/meta?symbol=600519.SH`：market=ashare、adjust=qfq、session/tradingDay 正常；
- `/api/structures?symbol=600519.SH&interval=15m`：400 根、fx29/bi29/段中枢 1 个；
- `interval=1d`：800 根、fx66/bi65/段 14；
- `interval=4h` → 400（提示可选周期）；非法 symbol → 422（路径穿越被拒）；
- 币安品种不受影响（BTCUSDT 仍 4999 根、6 个段中枢）；
- `tests/test_ashare_feed.py` 12 项全过；pytest / CI 全绿。

---

## R87 · [2026-11-24] 通道全关写入即告警 + CLI 改局部更新

### 背景
R86 让"启动时"能看见通道状态，但**写入瞬间**仍可能把通道清零而不自知
（11-15 那次就是这样静默了十几天）。

### 修复
- `storage.save_alert_settings` 落库后自检：**所有信号通道关闭** → WARNING；
  `trigger_mode=price` → WARNING；任何调用方（CLI/面板/手机端）都覆盖；
- `cli.py` 的预警设置改成 `merge_alert_settings(...)`：CLI 只覆盖交互到的几项，
  不再依赖"手动补全每个不在交互范围内的列"（那段注释本身就是踩坑记录）；
- 新增 2 项回归（save 全关告警 / price-only 告警），共 7 项；
- 版本 1.11.44-r87。

---

## R86 · [2026-11-24] 推送通道自检 + 设置局部更新防覆盖

### 报障
「最近都不弹预警了，是不是坏了」。排查结论：**推送链路没坏，是所有信号通道被关了**。
`alert_settings` 里只有 `seg_div_alert` / `seg_bp_alert` 还是 1，其余
（buy1/sell1/buy2/sell2/buy3/sell3/div/zone/resonance）全是 0，最后一次写入
`2026-11-15 06:02:28`。期间信号仍在生成（日志可见 `★ 笔级买卖点` + `通道已关闭，仅登记不推送`），
只是一条都没发出去。

### 根因（两层）
1. `save_alert_settings()` 是**全量 UPSERT**、每个参数都有默认值：
   任何"半张表"的写入都会把没传的列重置 —— 11-15 那次就是这么把通道清零的；
   本次手工修配置时又踩了一次：只传通道布尔值 ⇒ `trigger_mode` 被默认成 `price`，
   背驰类推送会被静默拦掉；
2. 通道全关时**没有任何提示**，日志里只看到零散的「通道已关闭」，不显眼。

### 修复
- 新增 `storage.merge_alert_settings(**patch)`：读全量 → 合并 → 类型收敛 → 写回，
  杜绝"改一个通道顺手重置其它列"；
- 启动自检 `_log_alert_channels_state()`：
  · 全部信号通道关闭 → **WARNING**「只会收到价格与生命周期通知」；
  · `trigger_mode=price` → **WARNING**「背驰/买卖点类推送会被拦下」；
  · 正常时 INFO 打印已启用通道数；
- 已把生产配置恢复：六类买卖点 + 背驰 + 段背驰 + 段点 + 片区 + 共振 = 13 个通道开启，
  `trigger_mode=both`，补全点保持关闭（噪音层）；
- 新增 `tests/test_alert_channel_selfcheck.py`（5 项）；
- 版本 1.11.43-r86。

---

## R85 · [2026-11-23] 负缓存并发写修复 + exchangeInfo 超时收紧

- `_save_primary_skip`：monitor/chartapi 并发写同一 `.tmp` 会产出半截 JSON（实测出现），
  改为持锁 + 进程/线程唯一临时名 + 原子替换；新增并发回归 1 项；
- 币安 `exchangeInfo` 超时 20s → 10s：启动期 7 worker 并发争锁时它是最大阻塞点，
  失败仍有 `BINANCE_SPOT_FAIL_TTL` 退避兜底；
- 实测启动：修复前「0/7 就绪、40s 全超时」→ 修复后「7/7 就绪，30.2s」，
  再启动（负缓存已持久化）预计更快；
- 版本 1.11.42-r85。

---

## R84 · [2026-11-23] 两日审计修复：启动超时 / 假挂起 / 推送风暴

### 审计发现（完整报告 acceptance/LOG-AUDIT-2026-11-23.md）
1. **夜间挂起每天都在发生**（11-21 4.2h、11-22 5.8h、11-23 2.8h+2.2h）——
   R81 的检测与恢复对账生效了，但空窗仍在；
2. **每次重启启动阶段大面积超时**：11 次「0 个组合就绪（7 个超时/失败）」，
   40s 预算被「币安现货 exchangeInfo 失败 ×20s 超时」与冷启动 OKX 超时吃光；
3. **假挂起 520921 秒（≈6 天）**：monotonic 归零/改时间被当成挂起；
4. **通知桥重试风暴**：手机熄屏时 DSH 手机桥必失败，旧实现固定 5s 无限重试，
   单日 6240 次失败 + 12659 行 linker 警告（notify_bridge.log 一天 25k 行）。

### 修复
- `env_clock.suspend_gap`：`monotonic` 回退 ⇒ 视为重启返回 0；gap > 24h 一律不可信返回 0；
- `binance_spot_symbols`：新增 `BINANCE_SPOT_FAIL_TTL`（默认 120s）失败退避，
  不再每次路由判定都等 20s；`force=True` 可强刷；
- 主源负缓存**持久化**到 `runtime/primary_skip.json`（`MULTI_SOURCE_PRIMARY_SKIP_PERSIST`）：
  冷启动即跳过已知不可用主源，不再重新付超时；
- `notify_bridge`：失败指数退避（2→4→…→300s 上限），日志前两次记全、之后每分钟一条，
  不再打印完整堆栈；
- 新增回归：`test_env_clock` +1、`tests/test_data_source_backoff.py` 3 项、
  `test_primary_skip` +1（退避序列）；
- 版本 1.11.41-r84。

---

## R83 · [2026-11-21] 中枢左右边界互斥：禁止同级别重叠

### 报障
KORUUSDT 15m 图上两个段中枢横向重叠（用户：中枢不允许重叠，除非高低级别）。

### 根因
R64 只保证**段成员不重复**，但没有约束**时间边界**：
```
ZS2 body[4,5,6] ext[10]  → 11-13 16:00 ~ 11-17 23:00
ZS3 body[7,8,9]          → 11-15 09:00 起
```
ZS3 整个落在 ZS2 的 **extension 范围**内 —— 后中枢成立后，前中枢仍把更靠后的段
当成自己的延伸段，于是两个箱子时间上嵌套。

### 修复
输出前按段下标排序，逐对检查：
- 前中枢的 extension 中凡下标 ≥ 后中枢最小成员 → 剔除并重算
  `n_seg / gg / dd / edt / upgraded / role_audit`；
- 若前中枢**本体**已越过后中枢起点（真嵌套）→ 保留先成立者，丢弃后中枢；
- 新增不变量测试 `test_central_time_ranges_disjoint`；
- 缓存 v33 → **v34**；版本 1.11.40-r83。

---

## R82 · [2026-11-21] 恢复标记 10s 轮询，立即补数据

- 心跳间隔默认 300s，靠心跳消费 resume 标记最坏要等 5 分钟才补数据；
- 新增 `resume_watch_loop()`：每 10s 检查 `runtime/resume.mark`，命中即
  `_consume_resume_mark_once()` 对所有组合 `reconcile(force=True)` 并清除标记；
- 端到端验证：注入「挂起 600s」的时钟文件 → 看门狗 15s 内检测到 595s、
  记事件 + 写标记；监控收到标记立即强制对账；
- 新增回归 1 项（共 8 项环境相关）；版本 1.11.39-r82。

---

## R81 · [2026-11-21] 环境挂起检测 + 恢复强制对账

### 背景（日志审计 P0）
2026-11-20 01:42–06:46 整个 proot 环境冻结 **5 小时 04 分**：monitor / chartapi /
watchdog / proot_supervisor / notify_bridge 日志**全部空白**，期间零信号；
看门狗自己也被冻住，只能等恢复后才发现「心跳停了 18264s」，缺口原因不可追溯。

### 原理
Linux `CLOCK_MONOTONIC` 在系统挂起期间**不推进**，`time.time()` 会继续走：

    gap = Δwall − Δmono = 环境被冻结的秒数

每个进程定期把 `(wall, mono)` 落盘，醒来即可算出「我刚被冻了多久」。

### 实现
1. 新增 `env_clock.py`：`suspend_gap()` 纯函数 + 采样落盘 + resume 标记 +
   `runtime/suspend_events.jsonl` 事件审计；
2. 看门狗 `check_once`：检测到挂起 ≥ `WATCHDOG_SUSPEND_SECONDS`（默认 120s）⇒
   告警 + 记录事件 + 写 `runtime/resume.mark`，本轮不判失联（避免刚醒来就重启）；
3. 监控进程心跳：检测到挂起或读到 resume 标记 ⇒ 本轮对所有组合
   `reconcile(ctx, force=True)`，**跳过「数据新鲜」闸门**，强制 REST 对账补齐缺口
   （滞后超阈值仍走全量重建，避免结构被污染）；
4. 新增回归：`tests/test_env_clock.py`（4 项）、`tests/test_reconcile_force.py`（3 项）；
5. 版本 1.11.38-r81。

---

## R80 · [2026-11-20] 负缓存命中降噪

- `multi_source.failover_fetch` 新增 `quiet` 参数，负缓存命中时的换源降为 debug；
- 实测：KORUUSDT 取数 第 1 次 17.1s（OKX 超时后换源，1 条 WARNING），
  第 2 次 **0.38s 且零警告**（直接走 gate）；
- 新增回归 1 项（`test_negative_cache_hit_logs_no_warning`，共 6 项）；
- 版本 1.11.37-r80。

---

## R79 · [2026-11-20] 主源负缓存 + OKX 标的列表失败退避

### 背景（日志审计 P1）
- KORU/SOXL/ZHONGJI 等非币安标的**每次**取数都先打 OKX，超时 8~15s 才换 gate：
  实测 626 次换源、293 次「拉取 OKX 标的列表失败」；
- OKX 标的列表失败后没有退避，下一次调用又付一次 15s 超时。

### 修复
1. `MULTI_SOURCE_PRIMARY_SKIP_SECONDS`（默认 900）：
   主源（binance/okx）失败后该标的在本值秒内**直接走备用源**，不再先等超时；
   ⚠️ 备用源也失败时**立刻清除缓存并回退尝试主源**，不会把临时故障变成永久绕过；
   负缓存命中时的换源只记 debug，不再每根K线刷一条「★ 多源换源」警告。
2. `OKX_INSTRUMENTS_FAIL_TTL`（默认 120）：
   OKX 标的列表请求失败后本值秒内不再重试网络，直接用快照；`force=True` 可强刷。
3. 新增回归：`tests/test_primary_skip.py`（5 项）、
   `tests/test_okx_instruments_backoff.py`（2 项）；
4. 版本 1.11.36-r79。

---

## R78 · [2026-11-20] 日志审计修复：停机投递 + 测试日志隔离

### 审计结论（完整报告 /root/workspace/acceptance/LOG-AUDIT-2026-11-20.md）
- **P0**：2026-11-20 01:42–06:46 全环境冻结 5h04m，所有进程日志空白、期间零信号；
  证据指向宿主内存压力（可用 393MB、swap 用 10.9G）与 Android 挂起；
- **P1**：KORU/SOXL/ZHONGJI 每次取数先打 OKX 再超时后换 gate（626 次换源、293 次列表失败）；
- WS 断线 1210 次 / ping 超时 543 次（13 天）；推送被手机桥取消 117 次；
- 历史问题（`_already_emitted` NameError、Invalid symbol、锁占用）均已消失。

### 本次修复
1. `nest_trigger.on_bar_close`：停机窗口投递到已关闭线程池不再抛 ERROR+堆栈
   （实测 149 次），改 debug 级；新增 `tests/test_nest_shutdown.py` 2 项回归；
2. 测试日志隔离：`logger.setup_logging` 支持 `CHANLUN_LOG_DIR` 强制覆盖，
   `tests/conftest.py` 在 import 前改到临时目录 —— 修掉「pytest 写进生产 logs/monitor.log」
   （462+848 行，含测试故意制造的 "db down" WARNING）；
   验证：整轮 pytest 后生产日志新增 pytest 行 0；
3. 版本 1.11.35-r78。

---

## R77 · [2026-11-19] 背驰段逐段独立绘制，消除跨段连线

### 报障
R76 之后图上仍有横跨的橙色线。

### 根因（两层）
1. R76 用「同一条 series + whitespace 断点」实现断开，但图表库对 whitespace 的处理
   并不能可靠断开折线 ⇒ 多段仍被连成一条长线；
2. 历史点来源若混入别的品种（全局信号流），时间会被映射到本图不相干的段上。

### 修复
- 改为**每个连续段 run 一根独立 series**（`applyDivRuns`），run 之间根本不存在连线；
- 切 run 时加「时间相接」判定：相邻点间隔超过 3 根K线也强制断开；
- 历史点只保留最近 12 段，避免 series 无限增长；
- 全局信号流按 `symbol` 过滤，别的品种的点不会落到本图；
- 历史背驰段降为细线（`#FFB067`，2.2px），活动窗口仍为粗线；
- 顶栏新增**构建标记**（`KORUUSDT · 15m · g`），用于确认 App 真的加载了新 JS；
- `chart.js v20261119g`；版本 1.11.34-r77。

### 验收
- 真实数据回放（node + jsdom 跑 chart.js）：逐段检查 run 内相邻点间隔，
  确认不存在「跨段长线」判定违规；
- `scripts/ui_accept_chart.js` 39 项全 PASS。

---

## R76 · [2026-11-19] 历史背驰段改实线并断开跨段连线

### 报障
图上一段橙色虚线横跨中枢区域，看起来像乱画的。

### 根因（两个）
1. R62 把「历史背驰段」画成**虚线**，但本项目的虚线语义是「未确认/暂定」——
   历史背驰是**曾经成立过**的事实，画虚线会被误读成还没确认；
2. 更要紧的是：所有历史段被塞进**同一条 LineSeries**，图表库会把
   「段A终点 → 段B起点」直接连起来，于是出现一条横跨很远的直线。

### 修复
- 历史背驰段改为**橙色实线**（`#FF9F43`，线宽 2.8），不再用虚线；
- 背驰段按「连续段」切成若干 run：连续段合并成一条折线，
  跳段处插入一个 whitespace 点**断开折线**，不再跨段连线；
- 活动窗口（顶=洋红/底=青绿）风格不变；
- `chart.js v20261119e`；版本 1.11.33-r76。

### 验收
- `scripts/ui_accept_chart.js` 39 项全 PASS；
- `pytest` / `ci.sh` 全绿。

---

## R75 · [2026-11-19] 横屏改为原生旋转，修复触控与中枢

### 报障
- 进全屏横屏后双指缩放、自动缩放失效，触控位置诡异；
- 横屏下中枢显示错位。

### 根因
R74 在不支持全屏 API 时用 `transform: rotate(90deg)` 假装横屏：
- lightweight-charts 的 pointer 命中测试与容器尺寸都按「未旋转」假设工作，
  旋转后点击/双指坐标全部偏移 ⇒ 缩放、拖动失效；
- overlay canvas 用 `getBoundingClientRect()` 取尺寸，旋转后得到的是**变换后外接框**
  （宽高互换），画布尺寸与 `timeToCoordinate` 坐标对不上 ⇒ 中枢框错位/拉伸；
- 没有 `resize` 后的重排，图表库仍按旧视口布局。

### 修复
- **彻底删除 CSS 旋转方案**，改为让视口真的横过来：
  1. App 内：新增 Android 宿主桥 `window.ChartHost.setLandscape(true/false)`，
     Activity 切 `SENSOR_LANDSCAPE`（WebView 视口真旋转，命中测试正常）；
  2. 浏览器内：`requestFullscreen()` + `screen.orientation.lock('landscape')`；
  3. 都不支持：退化为**沉浸竖屏**（只隐藏界面元素，不旋转）——
     宁可竖着看，也不把触控搞坏；
- 新增 `resize` / `orientationchange` / `fullscreenchange` 监听，
  视口变化后重绘 overlay（修复横屏中枢错位）；
- APK：`versionCode 16 / versionName 2.5`，新增 r75 包；
- `chart.js/style.css v20261119d`；版本 1.11.32-r75。

### 验收
- `scripts/ui_accept_chart.js` 扩到 **39 项**，新增/改写 6 项：
  沉浸兜底不旋转、宿主桥调用 `setLandscape(true)`、退出调用 `setLandscape(false)`、
  走桥时不做 DOM 旋转等 —— 全部 PASS。

---

## R74 · [2026-11-19] 图表横屏全屏查看

### 交互
- 操作条新增 `⛶` 全屏按钮；进入后隐藏顶栏/操作条/信息行/底部导航，只留图；
- 图表右上角浮动 `✕`，点它退出；离开图表页自动退出；
- 退出后恢复原布局并重绘中枢。

### 实现（两级）
1. **原生全屏 + 横屏锁**：`requestFullscreen()` + `screen.orientation.lock('landscape')`；
2. **CSS 旋转兜底**：WebView 不支持全屏 API（或系统关闭自动旋转）时，
   容器改为 `width:100dvh / height:100dvw` 并旋转 90°，不依赖系统旋转设置。
   ⚠️ 兜底规则写成 `body.fs-on #chartbox.fs-rot`，否则会被
   `body.fs-on #chartbox{height:100dvh}` 以更高特异性盖掉，图表被拉成长条。

### 验收
- `scripts/ui_accept_chart.js` 扩到 **37 项**，新增 9 项全屏断言：
  按钮存在、进入全屏态、旋转兜底生效、退出按钮、退出恢复、二次进入、
  离开页面自动退出 —— 全部 PASS；
- `chart.js/style.css v20261119c`；版本 1.11.31-r74。

---

## R73 · [2026-11-19] K线上限对齐计算深度（5000）

### 背景（实测）
- 纯绘图 10000 根没有明显压力：接口体约 763KB、解析 ~7ms(PC)、图表只画可视区；
- 但服务端计算深度 `CHART_COMPUTE_BARS=5000`，`/api/klines?limit=10000` 被静默截到 4999 根；
- 真正贵的是**段点全量回放**：计算深度 5000 → 83.7s，7000 → 168.1s，10000 → >350s（超时未完成）；
- 尾部回放（最近 1500 根）与深度无关，恒 ~7s。

### 决策
- 方案 A：K线档位改为 `500 / 1000 / 2000 / 5000`，与计算深度对齐；
- 不提供 10000：既拿不到数据，也会让计算侧回放时间近似平方增长；
- `chart.js v20261119b`；版本 1.11.30-r73。

### 验收
- `scripts/ui_accept_chart.js` 扩到 **28 项**：新增「档位为 500/1000/2000/5000」
  「不含 >5000 档」「5000 档可选中/落盘」三项断言，全部 PASS；
- 服务端实测：`limit=2000 → 2000 根`、`limit=5000 → 4999 根`，结构端点与K线末根一致，
  结构数量相同（segZs 9 / seg 89）⇒ 视图与计算同源，不会出现「左半段没有结构」。

---

## R72 · [2026-11-19] 图表页极简：非图表因素收入设置面板

### 目标
图表页只保留「操作条 + 开高低收 + 图表」，其余全部收纳。

### 版面
- 操作条一行：品种 · 周期下拉 · 最新价（涨绿跌红）· 刷新 · 设置；
- 信息行一行：开高低收 + K线时间；
- 图表填满剩余高度（`100dvh - 210px`，最小 320px）；
- 设置面板（底部 sheet）分五类：
  1. 行情状态（最后K线/当前K线/倒计时/刷新时刻 + 最新中枢与趋势）
  2. 监控品种
  3. 图层（含 N/10 计数）
  4. 显示（K线数量、刷新频率）
  5. 图例

### 行为
- 点 ☰ 打开、点 × 或遮罩关闭；切品种自动收起；
- 图层/数量/频率改动即时生效并落盘 localStorage；
- 面板计数随图层开关同步；
- `chart.js v20261119a` / `style.css v20261119a`；
- 版本 1.11.29-r72。

### 验收
- 新增 `scripts/ui_accept_chart.js`：jsdom 真跑 chart.js，24 项断言
  （结构 5 项 / 面板开合 3 项 / 图层 3 项 / K线 3 项 / 刷新 2 项 /
   品种跳转 2 项 / 周期 1 项 / 图例 2 项 / 其他 3 项），全部通过。

---

## R71 · [2026-11-19] 中枢成立恢复 + 离开段方向一致

### 报障
- 图上明明有中枢结构却不画中枢；
- 下跌中枢里出现 up 段被标成「离开段」。

### 根因
1. R66 设 `SEG_ZS_EXITED_ONLY=True`：只有拿到离开段的中枢才输出，
   正在形成的中枢（第三段已完成、尚未走出离开段）被整段隐藏 ⇒ 图上没有箱子；
2. 段背驰在 v2 不校验「进入段与离开段同向」，方向相反也去算面积比；
3. 连接段把反向回抽段也写进 `leave_segments_idx`，图上把 up 段标成离开段。

### 修复
- `SEG_ZS_EXITED_ONLY=False`：恢复原文口径「中枢在第三段走完那一刻成立」，
  离开段只是后置标签；R65 的本体/延伸成员互斥仍然生效，不会横向重叠；
- 段背驰新增方向门：进入段方向 ≠ 离开段方向 → 不比较背驰；
- `leave_segments_idx` / `leaveSegments` 只保留**真正参与力度**的同向段；
- 缓存 v32 → **v33**；版本 1.11.28-r71。

---

## R70 · [2026-11-18] 一类点事件时间：禁止后验回填

### 根因
- 结构一类点使用“后来确认的旧离开段”的极值作为 mark_dt；
- 真正背驰成立却在几十根之后，图上表现为 `rep_dt - mark_dt = +23/+58`；
- 这不是分型确认延迟，而是把后来的结论回填到更早的极值。

### 修复
- 一类结构点只允许 `leave_seg is 当前最后一根虚拟段（未确认）`；
- 若背驰来自已确认旧段/连接段 → 不生成结构一类点，改为等待当前虚拟段自己的分型；
- 所有非 fractal 结构点 `price_dt = 当前报出根`，不再回填极值；
- 分型候选 `price_dt=end_fx_dt` 保持（虚拟段端点）；
- 缓存 v31 → **v32**；版本 1.11.27-r70。

---

## R69 · [2026-11-18] 分型候选优先于结构点

### 根因
- R68 后直接调用 `_seg_fractal_candidate` 已能在虚拟段成立当根出候选；
- 但 `_seg_points_impl` 仍先跑结构 `scan_points`；结构层同根返回二/三类点时，
  候选永远不会被调用，回放里仍全是 `triggerMode=None`。

### 修复
- `SEG_BP_TRIGGER=fractal` 时，虚拟段成立当根先判一类分型候选；
- 候选成立立即返回 provisional 一买/一卖，后续确认/撤销走暂定生命周期；
- 结构点的正式趋势门不变；缓存 v30 → **v31**；版本 1.11.26-r69。

---

## R68 · [2026-11-18] 虚拟段分型触发改用 end_fx_dt

### 根因
- R67 虽然放开了趋势门，但 `_seg_fractal_candidate` 仍在比较
  `last.end_dt`（段内极值笔终点）；
- 虚拟段真正成立的时刻是 `last.end_fx_dt`（末笔终点分型），两者实测可差 10~20 根；
- 所以分型候选永远对不上当前分型，历史点仍是 `triggerMode=None` + `gap=19/23/58`。

### 修复
- 分型候选改用 `last.end_fx_dt` 与 `fx.dt` 对齐；`price_dt` 也改为 `end_fx_dt`；
- 只在虚拟段成立当根触发，随后由结构确认/撤销；
- 缓存 v29 → **v30**；版本 1.11.25-r68。

---

## R67 · [2026-11-18] 虚拟段成立当根分型触发

### 报障
一买 `gap_bars` 常见 +19/+23/+58 根，全部 `triggerMode=None`；配置虽是
`SEG_BP_TRIGGER=fractal`，分型候选却被正式一买的趋势门挡住，直到结构确认才报。

### 修复
- `_seg_fractal_candidate` 不再使用 `SEG_BP1_REQUIRE_TREND`，改由
  `SEG_BP_FRACTAL_REQUIRE_TREND`（默认 False）控制；
- 只在该虚拟段成立的那根分型（段未确认、end_dt=分型）触发；
- 正式一买结构点的趋势门保持不变；
- 候选仍带 `trigger_mode=fractal` / `provisional=True`，后续确认/撤销走暂定生命周期；
- 缓存 v28 → **v29**；版本 1.11.24-r67。

---

## R66 · [2026-11-17] 中枢必须有离开段才成立

### 报障
ZS8 没有离开段却显示为中枢，并与 ZS9 冲突。

### 修复
- 生产开启 `SEG_ZS_EXITED_ONLY=True`：v2 只输出已经拿到 leave 的中枢；
- 没有离开段的箱体不再作为正式中枢进入图/趋势/角色；
- 缓存 v27 → **v28**；版本 1.11.23-r66。

---

## R65 · [2026-11-17] 中枢本体/延伸成员互斥

### 报障
SOXL 15m 两个中枢箱体横向重叠。

### 根因
- v2 确认流程把段 62 同时收进前中枢 ext 和后中枢 body（ZS8 ext=62、ZS9 body=62）；
- 两个中枢的 `seg_indices` 共用同一段，导致左右边界重叠。

### 修复
- 输出前按本体/延伸段做互斥兜底：重叠段若只在前中枢 extension，则从前中枢剔除；
- 若前中枢 body 包含该段，则后中枢无效；进入/离开段不计入 `seg_indices`，仍允许共用；
- 重算剔除后的 `n_seg` / `edt` / `gg` / `dd` / `upgraded` / 角色审计；
- 缓存 v26 → **v27**；版本 1.11.22-r65。

---

## R63 · [2026-11-17] 历史背驰信号映射为橙色段

- 历史 top/bot/seg_top/seg_bot 信号不再画方块；
- 把信号落点映射回所在段，用橙色虚线保留历史背驰段；
- 活动窗口仍为洋红/青绿，历史与活动互斥；
- chart.js f / 顶栏 f；版本 1.11.21-r63。

---

## R62 · [2026-11-17] 历史背驰段改为橙色保留

- 活动背驰段：顶洋红/底青绿；
- 已破坏的历史背驰段：由灰色改为**橙色虚线 `#FF9F43`**；
- 不恢复方块 marker；历史窗口继续保留（引擎最近 5 个，前端最近 3 个）；
- chart.js e / 顶栏 e；版本 1.11.20-r62。

---

## R61 · [2026-11-17] 移除全部背驰方块标记

- 段背驰窗口已由段变色表达；历史/实时 top/bot 背驰方块也一并移除；
- 背驰图层现在只控制段高亮，不再产生 marker；
- chart.js d / 顶栏 d；版本 1.11.19-r61。

---

## R60 · [2026-11-17] 移除段背驰方块标记

- 段背驰窗口已经由段变色/灰虚线表达，不再画活动/失效方块 marker；
- `DIV_KINDS` 只保留笔级 top/bot（段级 seg_top/seg_bot 方块也移除）；
- 顶栏/chart.js 版本 c；版本 1.11.18-r60。

---

## R59 · [2026-11-17] 修复背驰段高亮数据未入 lastData

### 根因
- R56 已计算 `divSegPts`，但写 `lastData` 时漏了该字段；
- `applyLayers()` 读 `lastData.divSegPts` 永远为空，所以背驰段颜色从未出现；
- 顶栏版本号 `v20261117a` 能证明新 JS 已加载，但高亮数据链断在这里。

### 修复
- `lastData.divSegPts` 补回 top/bot/closed；
- 顶栏版本号升为 `v20261117b`，`chart.js?v=20261117b`；
- 版本 1.11.17-r59。

---

## R58 · [2026-11-17] App 版本号提升：强制覆盖旧壳

### 根因
- r50/r57 APK 的 AndroidManifest `versionCode` 一直是 14；
- 同 versionCode 覆盖安装可能被系统当成“无更新”，旧 WebView 进程继续跑；
- 服务端访问日志显示升级后只有 `/ws` 连接，没有新的 `GET /m3/`，证明 App 根本没重新加载页面。

### 修复
- APK versionCode 14 → **15**，versionName 2.3 → **2.4**；
- 新 APK `缠论监测-r58.apk`；安装时系统会真正替换旧包并杀掉旧进程；
- 版本 1.11.16-r58。

---

## R57 · [2026-11-17] m3 版本可见入口 + 强制刷新

- 新增 `/m3/`：不注册 SW，和 /m、/m2 完全独立；
- 图表顶栏显示 `v20261117a`，可直接判断 App 是否加载新 JS；
- App 源码入口改 `/m3/?v=57&nosw=1`；
- 新 APK：`/sdcard/Download/DSH-Go/缠论监测-r57.apk`；
- 版本 1.11.15-r57。

---

## R56 · [2026-11-17] 背驰段高亮（方案 B）

### 方案
- 不画背驰时间背景带；只把实际参与力度的背驰段（连接段）高亮；
- 活动顶背驰：洋红 `#FF2D78`；活动底背驰：青绿 `#00D4A0`；
- 已破坏窗口：同一段灰色虚线 `#777` + 终点 `失效·原因` 标记；
- 保留最近 3 个窗口，活动窗口优先；
- 段高亮受“背驰”图层开关控制。

### 数据
- `SegWindowState` 增加 leave/enter/leave_segments 与最近 5 个 history；
- `/api/structures` 新增 `divWindows`；`segDiv` 增 `leaveSegments`；
- H5 用 `divWindows.leaveSegments` 对齐原始段下标（`seg.i - 1`）；
- `chart.js?v=20261117a`；版本 1.11.14-r56。

---

## R55 · [2026-11-16] 修正 H5 chart.js 缓存串版本

- R54 改 `chart.js` 后，index 仍引用 `20261115f`，导致浏览器/H5 继续加载旧 chart.js；
- index 统一改为 `chart.js?v=20261116a`；
- 版本 1.11.13-r55。

---

## R54 · [2026-11-16] H5 实时 WS + 缩短 chartapi TTL

### 报障
H5 收盘后感觉慢不止一根K线。

### 根因
- H5 chart.js 只做 HTTP 轮询，没有订阅 chartapi `/ws`；
- chartapi TTL 原为 15m/5m 120s、1m 54s，且 stale-while-revalidate；
- 页面 10/15s 轮询经常拿到旧快照。

### 修复
- `chart.js` 打开图表后 WebSocket 订阅当前 symbol/interval；
- 收到 `structure`/`kline` 推送后 100ms 合并重拉 `/api/structures`；
- 断线自动重连（3s 起，指数退避到 15s），20s 心跳；
- 定时 HTTP 轮询保留为兜底；
- chartapi TTL 改为 `周期 × 0.5`，夹在 15–60s（不再 120s）；
- `chart.js?v=20261116a`；版本 1.11.12-r54。

---

## R53 · [2026-11-15] v2 离开段移出中枢范围

### 修改
- v2 `_build()` 不再把 `leave_idx` 放进 `seg_indices` / `extension_indices` / `n_seg` / `edt` / `upgraded`；
- `leave_idx` 独立保留，`leave_candidates=()`；
- 中枢箱体时间止于最后一个 extension；
- 进入段原本已在成员之外；
- 缓存 v25 → **v26**；版本 1.11.11-r53；
- 回归测试：leave 不在成员/延伸/候选，n_seg=len(seg_indices)。

---

## R52 · [2026-11-15] 回滚 v2，撤销 v3/角色着色

- 生产 `SEG_ZS_ENGINE=v2`；
- 撤销 R51 段角色着色（chart.js 返回 R50 版本）；
- `trend_type.displacement` 恢复 R47 前的 v2 口径；
- 回放缓存 v24 → **v25**；
- v3 代码保留但不再使用；版本 1.11.10-r52。

---

## R51 · [2026-11-15] 段角色着色：进入/离开/本体/延伸

- H5 段线按 `/api/structures.segZs` 角色着色：
  - 进入段 / 离开段：红色；
  - 进入 + 离开叠加：黄色；
  - 中枢本体三段：蓝色；
  - 延伸段：白色；
  - 未分配段：保留原紫色。
- 角色按 API `segZs.body/ext/enter/leave` 原始段下标对齐（`seg.i - 1`）；
- 图例增加四类说明；`chart.js?v=20261115g`；
- 版本 1.11.9-r51；不改中枢判定，仅显式化角色。

---

## R50 · [2026-11-15] App 干净入口 /m2/ + 中枢核心修正

### App
- 旧 App WebView 的 `/m/` Service Worker 缓存可能连 API 一起缓存，导致新 JS + 旧中枢数据；
- 新增 `/m2/` 静态入口，App 源码改为 `http://127.0.0.1:8765/m2/?v=50&nosw=1`；
- `/m2/` 不注册 Service Worker，彻底绕开旧 `/m/` 外壳缓存；
- 新 APK：`/sdcard/Download/DSH-Go/缠论监测-r50.apk`。

### 中枢（R48/R49）
- v3 离开段回中枢自动退回 extension；
- 趋势方向改用 GG/DD；
- 中枢 dir 与走势 trendDirection 分开显示；
- segRoles 显示 leave 角色；
- 缓存 v24。

---

## R49 · [2026-11-15] 中枢角色审计补 leave 角色

- `segment_zs._role_map_of` / `chartapi.serialize._ROLE_ORDER` 增 `leave` 角色；
- `/api/structures.segRoles` 现在能看到 enter/body/extension/leave；
- 与 R48 中枢动态回吸配合，避免离开段在角色审计里显示为 unassigned；
- 版本 1.11.7-r49；pytest/CI 绿。

---

## R48 · [2026-11-15] 中枢动态回吸 + 趋势 GG/DD + 中枢方向显示

### 中枢 v3
- 离开尝试若重新触及本体：离开段及中间非触及段全部退回 **extension**；
- 只有最后一次离开尝试才是 final leave；
- 但一旦后面出现新的三连重叠初始体，当前中枢停止吸收后续行情；
- 中枢方向 `dir` 与走势趋势 `trendDirection` 在图上分开显示。

### 趋势
- `trend_type.displacement()` 改为比较 **GG/DD（low/high）**；
- 只有 `后DD > 前GG` 才判上涨延续，`后GG < 前DD` 才判下跌延续；
- 两中枢 GG/DD 重叠 → 盘整/更大级别中枢，不再只看箱体 ZD/ZG。

### 其他
- `/api/structures.segZs` 增 `leave` 字段；
- H5 `chart.js` f、SW shell v15、reset 页 v48；缓存 v24；
- 版本 1.11.6-r48。

---

## R47 · [2026-11-15] 旧 App WebView 外壳自动清理

### 报障
浏览器 H5 已正确，App（com.chanlun.web WebView）仍是混乱旧中枢。

### 根因
- App WebView 外壳把入口硬编码为 `/m/?v=16`；
- 旧 Service Worker/外壳缓存与浏览器独立，服务端更新不会自动覆盖 App WebView。

### 修复
- `/m/?v=16` 由 chartapi 302 到 `/m/reset.html`；
- reset.html 注销旧 Service Worker、删除 CacheStorage，再进入 `/m/?v=46`；
- App 源码入口改为 `/m/?v=47`（新装 APK 用）；
- 版本 1.11.5-r47。

---

## R46 · [2026-11-15] H5 外壳缓存刷新 + 中枢范围校验

- H5 `chart.js` 缓存版本 `20261115d → 20261115e`，Service Worker shell `v13 → v14`；
- 目的：排除 WebView 旧脚本/旧外壳导致“中枢箱体没变化”的假象；
- 现场调试确认 canvas 中枢绘制正常（全图层开启时 boxes=18 / drawn=12）；
- 中枢数据仍按 R45：leave 不进 seg_indices/edt/n_seg/gg/dd；当前图如果仍未变，先确认「段中枢」图层开启并强制刷新页面。

---

## R45 · [2026-11-15] v3 离开段移出中枢成员/范围

### 用户纠正
离开段、进入段都独立于中枢之外；行情可回到中枢使离开段变成延伸段，
但只要还是离开段，就**不参与中枢任何范围判断**。

### 修复
- v3 的 `seg_indices` 只含 body + extension；
- 离开段只保留 `leave_idx` 字段，不再进 `seg_indices`、`n_seg`、`edt`、`upgraded`、`leave_candidates`；
- `gg/dd` 仍只由 body + extension 计算，离开段不参与；
- 中枢箱体显示时间（`edt`）到最后一个 extension，不再拖到离开段终点；
- 回放缓存 v22 → **v23**；版本 1.11.3-r45。

---

## R44 · [2026-11-15] v3 41 集最终对拍通过，生产切换 v3

### 41 集对拍
- 7 品种 × 6 周期 − XAUTUSDT 1m（历史不足）= 41 集；
- v2：136 中枢、131 处段角色冲突；
- v3：163 中枢、**0 处段角色冲突**；
- 报告：`acceptance/ZS-V3-FINAL-41-COMPARE-2026-11-15.md`。

### 切换
- `.env`：`SEG_ZS_ENGINE=v3`；
- 回放缓存 v21 → **v22**（中枢口径变化，必须失效旧图/旧回放）；
- 测试隔离 `tests/conftest.py` 仍固定 v2，避免旧夹具被生产 v3 改写；
- 回滚：`.env` 改 `SEG_ZS_ENGINE=v2` 并重启。

---

## R43 · [2026-11-15] v3 背驰 enter/leave 直连 + 本地全量对拍

### 改动
- `SEG_ZS_ENGINE=v3` 时，段背驰不再向前扫描同向段：
  - 直接取末中枢 `enter_idx / leave_idx`；
  - 进入/离开段方向相反 → 不比较背驰；
  - 离开段/进入段必须存在且中枢 formal。
- 新增 `scripts/compare_zs_v2_v3.py`：本地 16 组合对拍。
- 报告：`acceptance/ZS-V3-FULL-COMPARE-2026-11-15.md`。

### 对拍结果
- v2：73 中枢，角色冲突 69；
- v3：88 中枢，角色冲突 0；
- 16 个本地组合全部通过 v3 下游 smoke（买/卖/背驰调用无异常）。
- 注意：`data/backtest_cache` 的 41 集缓存不存在，本轮仅为本地 16 组合，不是完整 41 集。

### 状态
- 生产默认仍为 `SEG_ZS_ENGINE=v2`；v3 待完整 41 集对拍后再切。

---

## R42 · [2026-11-15] v3 段中枢旁路：初始体→进入段→离开段 + 段账本

### 新增
- `segment_zs_v3.py`：按新口径推导段中枢：
  - 先找三连重叠初始体；
  - 向前搜索最近的重叠段作为进入段；
  - 向后等离开段，离开段可为虚拟段；
  - 离开段出现才 formal；无离开段只输出 candidate；
  - 段使用账本：唯一允许 `A.leave == B.enter`，禁止 body/ext 跨中枢、禁止进入 C。
- `SEG_ZS_ENGINE=v2|v3` 选择器，**默认 v2**；v3 供影子对拍，不切生产。
- 新增 `tests/test_zs_v3.py`：非紧邻进入段、无进入段、虚拟离开段、相邻共享、角色账本。
- 影子对拍报告：`acceptance/ZS-V3-SHADOW-2026-11-15.md`。

### 对拍初步
- v2 在 6 个组合上有 1~4 处段角色跨中枢冲突；v3 为 0。
- BTCUSDT 5m 5000 根 v3 恢复 [68501,69110] 段中枢。
- 生产默认仍 v2；下一步改段背驰 enter/leave 口径并全量对拍。

---

## R41 · [2026-11-15] 中枢候选出现离开段即确认，修复缺枢

### 报障
BTCUSDT 5m，11-13 05:00–23:15 的段中枢 `[68501,69110]` 没有显示。

### 根因
- 该中枢本体 69/70/71、进入段 68（18:30→次日05:00）都已成立；
- 但 v2 状态机只在「延伸段完成」时确认，候选 69/70/71 出现离开段后仍是 candidate；
- 后面 77/78/79 新候选出现时，旧候选被丢进 waiting；新候选确认时清空 waiting
  ⇒ 已成立的中枢被顶掉，图上缺枢。
- 进入段/离开段应只由与**本中枢**的关系决定，不能因为后续还有新候选就不确认。

### 修复
- 候选一旦出现离开段（`leave` 落定），立即确认，不再等待延伸段；
- 新增回归 `tests/test_zs_candidate_leave.py`；
- 版本 1.10.5-r41。

---

## R40 · [2026-11-15] 中枢箱体跨屏绘制修复

### 报障
图上有明显中枢，但段中枢箱体不显示；趋势标签还在。

### 根因
`drawZS()` 对中枢起止时间调用 `timeToCoordinate()`；当箱体起点在可视区左侧之前时，
LightweightCharts 返回 `null`，旧代码任一坐标为空就整箱跳过 ⇒ 跨屏大中枢（尤其最新段ZS）
完全消失。

### 修复
- 用 `timeScale().getVisibleRange()` 取可视时间范围；
- 起点早于可视区 → 从画布左边缘画；终点晚于可视区 → 画到右边缘；
- 只画可见部分，不再因一个端点离屏丢掉整箱；
- `chart.js` 缓存 `20261115c` → `20261115d`；版本 1.10.4-r40。

---

## R39 · [2026-11-15] H5 app.js 缓存刷新

- `index.html` 的 `app.js?v=20261114a` → `20261115a`，确保 R38 的静态通道只读 badge 立即生效；
- 无行为变更；版本 1.10.3-r39。

---

## R38 · [2026-11-15] UI 推送开关审计：补全通道解耦、暂定/撤销补总闸

### 审计发现
- 手机「段买卖点」开关同时控制补全点（`seg_fill_*` 映射到 `seg_bp_alert`）；
- 暂定点触发与暂定撤销**绕过**总开关/触发方式/品种范围，关闭总开关仍可能收到；
- 系统通知/Webhook/Telegram 画成开关但点击无事件，属于伪交互。

### 修复
- 补全通道改用独立 `fill_point_alert`；补全不加入「一键全开」清单，避免批量刷屏。
- 暂定点触发、暂定撤销统一走 `alert_gate` + `_channel_enabled`。
- 系统通知/Webhook/Telegram 改成只读 badge，注明电脑端设置。
- 新增 `tests/test_ui_toggles.py`：逐个开关持久化、未知字段 422、补全通道独立。
- 审计报告：`/root/workspace/acceptance/UI-INTERACTION-AUDIT-2026-11-15.md`。

### 验证
- pytest/ruff/CI 全绿；H5 headless、面板 AppTest 全过。

---

## R37 · [2026-11-15] H5 图层拆分：段买卖点与补全点独立显隐

### 报障
手机 H5 图层的「段买卖点」把严苛段点和补全点合在一个开关里，只能一起显示/隐藏。

### 修复
- `/api/segpoints` 每项新增 `sourceKind`（`zs` = 严苛段点 / `fill` = 补全点）。
- H5 图层从 9 项增加到 10 项：
  - `segPoints`：段一/二/三买卖点（严苛段点）；
  - `fillPoints`：补全买卖点（弱观察层，默认也开启，但可单独关闭）。
- `buildMarkers` 按 `sourceKind` 分流；旧接口没有该字段时按 `kind` 是否含 `fill` 兜底。
- 图例增加「补全点（弱观察，独立图层）」；`chart.js` 版本 `20261115c`。
- Plotly 面板原本已有独立「补全买卖点标记」复选框，不需要改。

### 验证
- node --check、pytest、ruff、CI 全绿；重启 chartapi 后 API 带 sourceKind。

---

## R36 · [2026-11-15] 三买/三卖只认回试段，取消每个分型的早候选

### 报障
KORU 5m 图上，段三卖（候选）几乎在每个回调顶分型上出现，远多于真实三卖。

### 根因
- R32 的 `_seg_fractal_third_candidate` 在**离开段之后的每个顶/底分型**都出候选；
- 它没有要求「回试段（虚拟段/已确认段）成立」，也没有「同一中枢只报一次」的状态；
- 图表回放会把每个候选都保存成点，导致三卖标签刷屏。

### 修复
- `SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 默认/生产 **False**：
  - 三买/三卖不再用分型早候选，必须等回试段成立，由 `third_point` 结构判定；
  - 一买/一卖的分型候选保留（`SEG_BP_TRIGGER=fractal`）。
- 三买/三卖增加**同中枢只报一次**：
  - 第一次回抽失败（回到中枢）不登记，允许下一次离开重新尝试；
  - 已报出三买/三卖的中枢锁定，后续同中枢不再重复；
  - 新中枢（中枢标识变化）自动重置。
- 若显式打开 `SEG_THIRD_FRACTAL_TRIGGER_ENABLED`，仍要求「离开段之后第一个回试分型」，
  不再每个顶/底都出候选。
- 缓存 v20→v21。

### 验证
- 新增三卖第二回抽拒绝测试；全量 pytest/ruff/CI 绿；
- 重启后 KORUUSDT 5m 的段三卖候选刷屏应消失，只保留结构三卖。

---

## R35 · [2026-11-15] 恢复一买趋势门、简化二买、二三买卖重合标签

### 一买趋势门
- `SEG_BP1_REQUIRE_TREND` 恢复默认/生产 **True**：一类点必须是 `div_level=trend`；
- 盘整背驰仍保留在结构层（`consolidation` 标签、候选/展示），但不再冒充趋势一买；
- 分型候选同样受趋势门约束。

### 二买简化
- 原文口径：一买之后的第一次回试不破一买极值，即二买；
- 去掉“一买与回试之间只能隔单段”和“二买候选自身必须满足一买形态/MACD 背驰”的过严条件；
- `second_point` 改为：最近同类一买状态 + 最后一个回试段，只要求回试不破一买极值；
- 支持复合走势（中间允许多段）；`SEG_BP2_REQUIRE_DIV` 默认/生产 False。

### 二三买卖重合
- `scan_points` 同时评估三买/二买；若重合，主类型仍三买优先，但返回
  `overlap_points=(seg_buy3, seg_buy2)` 并在 message 标「二/三类重合」；二卖/三卖镜像。
- `seg_point_event_payload` 增 `overlap_points/overlap_label`。

### 缓存/验证
- `SEG_REPLAY_CACHE_VER` v19→v20；新增复合二买、重合标签测试；
- 全量 pytest/ruff/CI 绿。

---

## R34 · [2026-11-15] 一类去次高/次低：必须是最近中枢后行情的新高/新低

### 报障
项目会把同一个中枢震荡行情里的**次高点**标成段一卖；一卖必须首先是「最近中枢之后行情的新高」，
不能只比进入段高、也不能只比当前中枢 GG 高。

### 修复
- 分型候选和结构背驰都增加「最近中枢后参照极值」：
  - 扫描中枢本体之后、离开/触发段之前的所有段（不分方向），取最高 high / 最低 low；
  - 一卖要求 `last.high > max(zs.gg, 进入段 high, 中枢后已出现最高 high)`；
  - 一买要求 `last.low < min(zs.dd, 进入段 low, 中枢后已出现最低 low)`；
- 连接段模式也不能跳过这段扫描（原实现只在非连接段扫，导致次高点漏网）。
- 文案标明「最近中枢后最高/最低」；新增次高拒绝回归。
- `SEG_REPLAY_CACHE_VER` v18→v19。

### 验证
- 4h 9/21 一卖仍成立（中枢 GG=82300，新高 87395）；
- 1m 02:41 三买候选不受影响；
- 新增「同一中枢震荡次高点不得成一卖」测试；pytest/CI 绿。

---

## R33 · [2026-11-15] 一类分型触发门槛：新高必须突破 GG，新低必须跌破 DD

- 用户口径：触发段一卖的段必须是**新高段超越 GG**；一买必须是**新低段跌破 DD**。
- `_seg_fractal_candidate` 增加严格门槛：
  - 一卖：`last.high > zs.gg`（且 > 进入段 high）；
  - 一买：`last.low < zs.dd`（且 < 进入段 low）；
  - 只在「突破波动极值」的出段上触发分型候选，避免把中枢内部延伸当一类点。
- 候选文案标明「新高突破 GG / 新低跌破 DD」。
- `SEG_REPLAY_CACHE_VER` v17→v18；新增 GG/DD 候选回归测试。
- 实测 4h 9/21 顶：GG 82300 / 新高 87395 → 仍触发；1m 三买候选不受影响。

---

## R32 · [2026-11-15] 三买/三卖分型触发：候选标记 = 触发分型极值

### 报障
1m 图 `段三买+11根`：三买候选等结构确认才报，且标记落点看起来像回头找段内低点，不是触发分型极值。

### 修复
- `_seg_fractal_third_candidate`：三买/三卖在**回试底分型/反抽顶分型确认的下一根**出候选：
  - 三买：最后向上离开段突破 ZG；回试底分型 `low > ZG`；候选价 = 该底分型 low；
  - 三卖：最后向下离开段跌破 ZD；反抽顶分型 `high < ZD`；候选价 = 该顶分型 high；
  - 锚点 = 离开段终点（retest 起点）；`provisional=True, trigger_mode=fractal`。
- 结构结果仍优先；候选走 main 暂定生命周期（先推、可能撤销、确认升级）。
- 候选只在分型确认下一根报，**不在之后回头找段内更低/更高点**。
- `/api/segpoints` 增 `triggerMode`；H5 显示 `段三买(候选)+N根`；`SEG_REPLAY_CACHE_VER` v16→v17。

### 实测（BTCUSDT 1m，截图同一段）
- 回试底分型：2026-11-15 02:41，low **64572.83**；
- 分型候选：02:42（+1 根），价 64572.83，锚点 02:36；
- 结构三买报出：03:12（原 +11 根）；
- 候选/结构锚点与价格一致，可升级同一事件。

---

## R31 · [2026-11-15] 分型触发候选 + 结构确认

### 目标
- 段一卖不再等 31 根才报：顶分型确认的下一根先出**临时候选**；
- 候选走现有暂定生命周期：即时推送、可能撤销；结构确认后补发「已确认」；
- 结构判定本身不变（confirmed 信号仍由 scan_points/连接段产生）。

### 实现
- `SEG_BP_TRIGGER=fractal`（生产 .env；新增合法档）：新增 `_seg_fractal_candidate`：
  - 顶/底分型确认的下一根（`cur_i - fx_i == 1`）；
  - 当前末段方向与分型一致、终点落在该分型、位于 A 本体之后；
  - 相对最后中枢进入段创新高/新低，且离开段 MACD 面积 < 进入段；
  - 返回 `provisional=True, trigger_mode="fractal"` 的 seg_buy1/seg_sell1 候选。
- 结构结果优先；只有结构还没结果时才补候选（不改变结构点）。
- `seg_point_event_payload` 增 `trigger_mode`；main 现有暂定生命周期负责推送/撤销/确认升级。
- `/api/segpoints` 增 `triggerMode`；H5 标记显示「段一卖(候选)+1根」；
  `SEG_REPLAY_CACHE_VER` v15→v16。

### 实测（BTCUSDT 4h）
- 9/21 20:00 顶 87395.67；
- **9/22 00:00 分型候选**（结构尚未确认，推临时信号）；
- 9/27 00:00 结构结果首次成立（仍 provisional）；
- 结构确认非 provisional 的时间可能更晚或最终撤销，走 main 生命周期。
- 候选锚点/价格与结构点一致：anchor 9/15 16:00 / price 87395.67，保证能升级同一事件。

### 验证
- 新增 tests/test_fractal_trigger.py（候选、买卖镜像、力度不足不报、非 fractal 不报）。
- 全量 pytest / ruff / CI 全绿。

---

## R30 · [2026-11-15] 段→中枢角色时间线：a+(A+n) / 离开段集合 / 同向背驰

### 模型
- 明确 `a + (A + n)`：A 是本体三段；n 先延伸，越过 `[dd,gg]` 后同时是延伸段+离开候选；
- 回到中枢 → 离开候选撤销；B 本体三段完成 → A 的离开身份锁定；
- 离开段不是单段，而是 `A.leave … B.enter` 的连续集合（A.leave 可等于 B.enter）；
- 只有方向与进入段 a 相同的离开集合段参与 MACD 力度比较（虚拟段可参与）。

### 数据/接口
- `SegmentZS` 新增 `body_indices / extension_indices / leave_candidates / pending_leave /
  open_indices / leave_connection / role_audit`；旧 `seg_indices/n_seg/...` 语义不变。
- 新增纯函数 `audit_segment_roles`：逐段角色（可多角色）；未归属段显式 `unassigned`。
- `SegmentDivergenceResult` 正式内联 `leave_segments_idx / leave_direction`（不再用类属性桥接）。
- `area_out` 改为离开 span 内与进入段同向的段面积之和；反向段不再计入离开力度；
  无 span 回退旧口径（合成连接段 + P3 尾部延伸）。
- 当前 BTCUSDT 4h 混合 span 样本：旧 area 17505 / ratio 0.648 → 新 **14020 / 0.519**；
  段一卖仍在（价 87395.67、标记 9/21 20:00）。
- 图表/API：`/api/structures` 的 `segZs` 增角色字段、顶层 `segRoles`；
  `scripts/inspect_seg_roles.py SYMBOL INTERVAL [--json]` 可查角色与未分配段。
- `SEG_REPLAY_CACHE_VER` v14→v15。

### 验证
- 当前 5000 根：77 段/7 中枢；25/26 角色 = `leave_connection`（ZS3 span 23–31）；
  2000 根窗口下 25/26 显式 `unassigned`（不静默消失）。
- pytest **200 passed**、ruff/CI 全绿；面板/前端未改。
- 已知遗留：当前 2000 根窗口仍有 7 个 `unassigned` 段（0/1/2/11/12/25/26），
  属连接/折返或角色字段未覆盖，需下一轮定位；不伪装成已分配。

---

## R29 · [2026-11-15] 段买卖点增加标记K→触发K根距（+N根）

- 回放记录新增 `gap_bars`：`触发K(bars 报出根) - 标记K(价格极值/落点)` 的 K 线根数；
  正数表示标记在前、触发在后，`+0` 表示同根。
- `/api/segpoints` 透传 `gap_bars`；H5 段买卖点标记文本末尾直接显示 `+N根`
  （如 `段一卖+31根`），图层名改为「段买卖点(+N根)」。
- 修复同一 kind 多个历史点被 `_k` 去重成只剩一个：key 现在带时间。
- 旧接口/旧缓存没有 `gap_bars` 时，前端用 `t_rep - t` 按当前周期折算兜底。
- 实测 BTCUSDT 4h：段一卖 标记 2026-09-21 20:00、触发 2026-09-27 00:00 → **+31 根**。
- `SEG_REPLAY_CACHE_VER` v13→v14，旧缓存（无 gap_bars）强制重算。
- pytest/CI 全绿。

---

## R28 · [2026-11-15] 纠正 R27：保留盘整背驰一类点，保留连接段/极值落点修复

### 背景
R27 为了排除“误标记”，把 `SEG_BP1_REQUIRE_TREND` 默认收紧为 True，结果把
**确有 MACD 背驰的盘整点**也删了。用户指出：该处最后一个中枢的进入/离开段 MACD
确实明显背驰，不能因为级别是盘整就不算。

### 纠正
- `SEG_BP1_REQUIRE_TREND` 恢复默认 False（生产 `.env` 同步 False）：盘整背驰仍产生
  段一买/一卖（文案明确标“盘整顶/底背驰”），不冒充也不删除。
- 保留 R27 的正确部分：
  - `SegmentDivergenceResult.leave_seg` 携带实际连接段对象；
  - `SegPointResult.price_dt` + `segpoint_replay` 用价格极值时间做 `mark_dt`；
  - 连接段 `ext_dt/ext_px`、未确认连接段 `kind=provisional`。
- `SEG_REPLAY_CACHE_VER` v12→v13，旧缓存强制重算。
- 本案例：`seg_sell1 price=87395.67`、`price_dt=2026-09-21 20:00`（顶），
  `bar_dt=2026-09-26`、`rep_dt=2026-09-27`；图上标记回到顶分型，不再落在下跌段。
- 触发时点仍是引擎报出根（`rep_dt`），与“分型 K 即触发”的差异保留，后续单独处理。

---

## R27 · [2026-11-15] 修复段一卖：严格趋势门槛 + 连接段对象 + 极值落点

### 问题
用户截图报障：4h 图上的「段一卖」画在下跌段里，那里既没有创新高也没有顶分型，看起来完全不对。

### 根因
- R22 把段点 `signal_price` 从「段终点价 end_px」改成「判据极值（段 high/low）」；
- 但图表横坐标仍按 `CHART_SEG_MARK_AT=vertex` 取 `end_dt`（段终点）；
- 结果：**价位是 9/21 的顶 87395，横坐标却是 9/26 段终点**，标记悬在已经下跌后的位置，视觉上就是"下跌段里的卖点"。
- 判据本身并未失效：该点对应前一段高点 81272→87395 的新高顶分型，面积比 0.648 的盘整顶背驰。

### 修复
- **段一买/一卖恢复趋势门槛**：`SEG_BP1_REQUIRE_TREND` 默认 True（生产 `.env` 同步 True）。
  盘整背驰不再冒充一类点；本案例（`div_level=consolidation`）不会再显示「段一卖」。
- **离开段对象对齐**：`SegmentDivergenceResult` 回填实际消费的 `leave_seg` 对象（连接段是
  合成对象），`segment_points.first_point` 不再用 `leave_seg_idx` 回取到反向段。
- 合成连接段补 `ext_dt/ext_px`；未确认连接段保持 `kind=provisional`，避免 `_usable` 误杀。
- `SegPointResult` 新增 `price_dt`：一类点 = 离开段的价格极值时间；二/三类 = 回试段极值时间。
- `segpoint_replay` 在 `vertex`/`price` 档使用 `price_dt` 作为 `mark_dt`；`end` 档仍用 `end_fx_dt`。
- `SEG_REPLAY_CACHE_VER` v10→v12 让磁盘缓存强制重算。
- 图表"标记→报出根"引导线仍保留（`t_rep`），可看出报出滞后。

### 验证
- **严格趋势门槛生效**：BTCUSDT 4h 全量回放不再出现该 `seg_sell1`（`div_level=consolidation`
  被拒绝）；盘整背驰不再冒充一类点。
- **落点回归**：用 `LEVEL_TREND` 的同类点测试，`price_dt/mark_dt` = 价格极值时间（9/21 顶），
  不再是 9/26 段终点；三类回归见 `tests/test_seg_first_trend_marker.py`。
- pytest 173/CI 全绿。

---

## R26 · [2026-11-14] P0/P2：QJT 生命周期入库 + 级别快照 + 反馈 + 研究页/面板重组

> P0 = 信号生命周期可见 + 研究/复盘；P2 = 告警反馈 + 数据运维。**P1 不做**（自上而下区间套/严格级别映射），
> **冗余不改**（只讨论）。推送语义/买卖点数量不变。

### 数据层（v20）
- 新增 `qjt_events`（候选→pending/confirmed/failed/timeout 同一行）、`level_snapshots`
  （每个组合最新 LevelGraph）、`signal_feedback`（signal_id 评价 good/bad/neutral）。
- 迁移幂等；`SCHEMA_VERSION=20`；旧库自动升级。
- QJT 提交/结果/超时全部 upsert 生命周期；DB 失败只 warning，不影响信号。
- main 保存 LevelGraph 快照；启动时清理不在 `monitor_intervals` 的陈旧 `engine_status`。

### API（chartapi）
- `GET /api/m/qjt`、`GET /api/m/levels`、`POST /api/m/feedback`（403/422/404 校验）。
- `/api/m/signals` item 增 `anchor/qjt/feedback`；`/api/m/overview` 增 qjt 计数与
  `source_health`（近 24h 多源换源统计）。
- H5 信号列表加 QJT 状态标签，详情 sheet 显示 QJT/LevelGraph/反馈按钮。

### 研究/面板
- `scripts/research_report.py`：严格六类信号 → 20/40 根方向收益 + QuantStats + polars，
  输出 `runtime/research.json`/`research-report.md`；支持离线/失败降级。
- Streamlit 面板重组为「历史/复盘、研究、通知设置、运维、设置」；
  实时监控/链路取消挂载（H5 覆盖，源码保留）；新增研究页读 research JSON + 一致性审计。
- 历史页增 QJT/反馈列；H5 版本 `20261114a`。

### 验证
- pytest **170 passed**、ruff/CI 全绿；coverage 22.96%（≥17%）。
- 面板 AppTest、H5 无头 JS 20 断言、临时 chartapi 21 项 API 联调全过。
- 重启后：迁移 no-op、清理 1 条 SOLUSDT 5m 旧行、新 API 生效、qjt 事件随信号产生。

### 版本
- 项目 1.8.0 → 1.9.0；R26；chartapi 自动跟随 `1.9.0-r26`。

---

## R25 · [2026-11-14] 区间套 QJT Phase 3：二/三类 + 历史子级点 + 回测验收（log）

### 新增
- `qjt.py`：
  - 二买/二卖走「次级别相应走势的一类点」（第 17 课买卖点定律一）；
  - 三买/三卖形态学直接 confirmed（lag=0，不冒充区间套）；
  - pending 候选按父级 K 线重试（`QJT_MAX_WAIT_BARS`）；
  - 子级末段无点时增加**有界历史回放**（`QJT_HISTORICAL_SCAN`），
    避免“子级一类点已在前面出现、切片末端看不到”的误 pending；实盘后台单次 16.3s。
- `scripts/qjt_backtest.py`：真实历史 K 线回测（无未来函数），统计确认率/首根/滞后；
  产出 15m/4h 验收 JSON/Markdown。
- `main.py`：每根父级收盘推进 QJT 候选（后台线程），payload 增 qjt*；不推送/不落库。
- 测试：QJT 9 项；全量 **149 passed**；ruff/CI 全绿。

### 回测验收（BTCUSDT）
| 周期 | 参与 | 确认率 | 一/二类 | 三类 | 滞后 |
|---|---|---|---|---|---|
| 15m | 10 | 70.0% | 一买 2/3、二买 0/2 | 5/5 | 0 根 |
| 4h | 6 | 83.3% | 一卖 1/1、二卖 0/1 | 4/4 | 0 根 |
| 合计 | 16 | **75.0%** | **3/7 = 42.9%** | 9/9 | **0 根** |

**结论**：log/观测通过；**confirm 全局门控暂不通过**（二类 0/3、样本小）；
保持 `QJT_MODE=log` 继续观察，灰度只考虑一买/一卖且限定品种。
报告：`acceptance/qjt-acceptance.md`。

### 版本
- 项目 1.7.0 → 1.8.0；R25；chartapi 自动跟随 `1.8.0-r25`。

---

## R24 · [2026-11-14] 区间套 QJT Phase 2：一买/一卖子级别确认（log）

> 只做 log：不改变买卖点数量、不改变推送、不落库；为 Phase 3 的确认门控做准备。

### 新增
- `qjt.py`：一买/一卖 QJT 状态机（log）：
  - 父级候选 = 段一买/一卖（`seg_buy1`/`seg_sell1`），窗口 = 锚定段 start → engine.last_dt；
  - 子级别复用 `sublevel_slice.analyze` 的按需自适应下钻，子级需要段中枢 + 同向一类点；
  - 结果三态：confirmed / pending / failed；只写日志与内存统计，**不改推送**；
  - `QJT_ENABLED`（默认 1）、`QJT_MODE=log`（off 可关）。
- `main.py`：段点产出时提交 QJT 候选（后台线程，不阻塞收盘）；payload 增
  `qjtState/qjtReason/qjtChildInterval/qjtChildZs/qjtChildPoint/qjtLagSeconds/qjtMode`。
- `tests/test_qjt.py`（6 项离线，mock 切片）：confirmed/pending/failed/仅一类/去重/状态。
- 全量 pytest **146 passed**；ruff/CI 全绿。

### 边界（明确未做）
- 不做二买/三买、不做多层递归（Phase 3/4）；
- 不做 confirm 门控、不写 signals 表、不推送；
- 子级数据按需拉取，复用现成 `_nest_bars_provider`（5 分钟缓存，不写监控表）。

### 版本
- 项目 1.6.0 → 1.7.0；R24；chartapi 自动跟随 `1.7.0-r24`。

---

## R23 · [2026-11-14] LevelGraph Phase 1：级别阶梯 / bar_map / 只读快照

> 理论前置（R22）之后，为区间套 QJT 搭数据层；**不改变推送/买卖点数量**。

### 新增
- `level_bars.py`：低级别 K 线 → 父级别 K 线的 `bar_map` 纯函数（按开盘时间包含，
  缺口→None；覆盖率/父K线数统计）；单测覆盖边界/缺口/空数据。
- `level_graph.py`：按 `LEVEL_CHAIN_JSON` 为每个监控组合建级别图：
  - 操作级别 = 组合周期；父级 = 阶梯上一档、子级 = 下一档；
  - 每级快照（bars/last_dt/走势类型/中枢数）、可用性、相邻级别 bar_map；
  - 父/子级别未监控时明确 `available=false` + warning，**不取网络、不建引擎**；
  - `payload()` / `summary()`，标注 `level_proxy=true`。
- `config.py`：`LEVEL_GRAPH_ENABLED`（默认 1，可关）、`LEVEL_CHAIN_JSON`
  （默认 `["1d","4h","1h","30m","15m","5m"]`）及 `level_chain_*` helper。
- `main.py`：段点 payload 附加 `levelGraph`/`levelGraphSummary`，并打一行级别图日志；
  只读，不改推送；异常兜底不影响信号。
- `scripts/level_probe.py`：手工探针（按链拉 500 根建图，打印 payload/summary）。
- 新增 `tests/test_level_bars.py`、`tests/test_level_graph.py`（9 项离线测试）。

### 验证（真实数据探针）
- BTCUSDT 15m（链 `1h→15m→5m`）：父 1h/子 5m 均可用；
  父链 bar_map 497/499（coverage 0.996，2 根边界缺口）、子链 497/499；
  级别 3/3 可用；summary 正常。
- 全量 pytest（131→140）、ruff、CI 全绿；未改推送/信号判定。

### 版本
- 项目 1.5.0 → 1.6.0；R23；chartapi 自动跟随 `1.6.0-r23`。

---

## R22 · [2026-11-13] 理论前置修复：连接段/面积/信号价/笔中枢9段 + 背驰诊断

> 为后续 LevelGraph/区间套准备可靠的「一买/一卖」父级信号；不改补全点、不切推送默认。

### 修复（按影响排序）
- **连接段情形1误用（根因）**：`_seg_connection_leave` 把「A→B 的连接段（B 的进入段）」
  当成「从 B 离开的段」，随后 `leave_idx <= body_end` 恒真 → 段背驰永久静默。
  修法：span 必须越过末中枢本体（`hi > body_end`）才采用，否则走情形2/旧口径回退。
  实测 BTC 15m 5000 根：段背驰 0 → 191 根/3 次；段一买/二买 0/0 → 5/2；4h：一卖/二卖 0/0 → 1/1。
- **段级 MACD 面积/成交量重复计入**：相邻笔共享端点 K 线直接累加 → 按 `dt` 去重；
  面积膨胀中位 1.112 → 1.000（15m 78/80 段偏差 → 0）。
- **信号价 = 判据极值**：一/二/三类买点用 low、卖点用 high（`ref_end_px` 保留旧终点价仅审计）；
  `point_broken` 与判据同源，修复「报的价与判断价不是同一个」。
- **笔中枢 9 段延伸上限**：`BI_ZS_UPGRADE_AT=9`（0=回退旧口径）；30/31 笔巨枢 → 最大 9 笔；
  ⚠️ 4h 趋势链≥2 根数 559→270（切块后邻块 GG/DD 重叠），笔级通道默认关，段级不受影响。
- **背驰诊断**：`engine.status()["diag"]`（近 500 根 active/拦截原因/口径快照）+ 启动口径日志；
  `PREREQ_LOOSE_DIV` 宽松档默认关（笔级背驰会 4→53，暂不默认切）。
- 连接段修复后，段级剩余瓶颈从「leave 门 100%」变为「突破 GG/DD 84–86%」；
  是否放宽属原文口径决策，宽松档可 A/B。

### 验证
- BTC 15m 5000 根 / 4h 2000 根逐根回放前后对照（报告 `fixes-theory-prereq.md`）；
- 新增 5 个测试文件 +27 项；全量 **131 passed**、ruff 全项目通过；
- 近 4.5 天窗口 15m 段点：1（三卖）→ 4（一买×2/二买/三卖），不再是 0。

### 版本
- 项目 1.4.0 → 1.5.0；R22；chartapi 自动跟随 `1.5.0-r22`。

---

## R21 · [2026-11-13] 工程二轮：启动并行/观测/预热SWR/测试门禁/配置清理

> 依据验收报告的“工程/性能”剩余项；不改变缠论判定口径。

### 启动与可靠性
- `main.py` 组合初始化改 **7 并发 + 单组合 40s 超时 + 启动期 REST 5s×1 快速换源 + 0 就绪降级运行**；
  实测 7 组合就绪 **43s**（旧串行 6m13s）；超时组合由热加载稍后重试。
- 第三控制面收口：`process_ctl.launch_monitor` 优先写 `runtime/restart.request` 交 supervisor；
  `start_all`/`bgctl` 显式走该通道；无 supervisor 才旧直连（`CHANLUN_CTL_DIRECT=1` 可强制旧行为）。
- 资源/退出观测：`scripts/resource_sampler.py`（RSS/VmSwap/线程，60s → `runtime/resource.json` 滚动+峰值）；
  `runtime/monitor.exit.history.jsonl`（最近 50 条）；watchdog 死因日志附带历史与资源峰值。
- WS 重连/SSL EOF 日志限频：每轮抖动首次 WARNING、后续 DEBUG、恢复 INFO（不改重连行为）。
- 通知桥常驻 6h 检查一次每日自动备份（不再只依赖“启动时”）。

### chartapi 性能/安全/口径
- 启动后台预热（读 `monitor_intervals`，最多 8 组合、2 worker、不阻塞就绪）；
  **stale-while-revalidate**（过期先返回旧快照+后台只刷一次）；同 key 并发 **single-flight**（只拉一次）；
  未收盘 live 蜡烛 3s 短缓存。
- `/api/health`、`/api/m/overview` 增加 `compute_bars=5000`/`monitor_bars=500`/`basis` 口径说明；
  新增只读 `GET /api/basis`。
- 可选 `CHARTAPI_TOKEN`（默认空=完全兼容；启用后除 health 外 `/api/*` 需 `X-Chanlun-Token`，H5 自动注入）；
  写接口保留 `X-Chanlun-Client` 校验。
- 版本统一：chartapi `__version__` 读项目版本（当前 1.4.0-r21）；overview 增 `notify` 队列统计；
  chartapi 业务日志落 `logs/chartapi.log`（2MB×2 轮转）。

### 测试/质量/配置
- 新增 5 个离线测试文件（引擎 update 幂等、dedup_state、storage 迁移、通知深链、适配器解析），
  测试 67→104；覆盖率 9.31%→17.61%；`fail_under` 60→17（门禁真正生效）。
- 新增 `scripts/ci.sh` 四段门禁（ruff / pytest+cov / .env.example 一致性 / .env 重复·死键），
  `scripts/quality_gate.sh` 收敛为同口径；本地全绿（--no-lint 约 40s）。
- 配置审计 `scripts/config_audit.py`：清理 `.env` 重复 `DATA_FEED_MODE` 与死键 T_FLAG/T_NUM，
  `.env.example` 补齐键名；审计报告重复/孤儿/缺失均为 0。
- 数据库维护 `scripts/db_maintenance.py`：清理 `engine_status` 中已移除组合的 3 条旧行；
  旧备份归档脚本 `scripts/archive_old_backups.sh`（默认 dry-run，需人工 --apply）。

### 版本
- 项目 1.3.0 → 1.4.0；R21；chartapi 版本自动跟随 `1.4.0-r21`。

---

## R20 · [2026-11-13] 通知点击直达品种图表页（Android v2.3 深链）

> 用户口径：点「SOXLUSDT 15m 补全买点」通知 → 直接打开 SOXLUSDT 的 15m 图表页。

### 变更
- **Python 侧**：`notifier.chart_open_url_from_text()` 从通知正文解析「📊 交易对 / ⏱ 周期」，
  生成深链 `http://127.0.0.1:8765/m/#/chart/{SYMBOL}/{INTERVAL}`；
  `alert._send_channels()`（所有信号通知）与 `price_alert` 用它作为 `open_url`（解析失败回退首页）。
- **通知桥**：`mobile/dshgo/notify_bridge.py` 读取队列里的 `open_url`，传给 Android
  高优先级广播（`--es url ...`，仅允许 127.0.0.1:8765 白名单）；DSH 桥回退路径保持标题/正文。
- **Android App（v2.2 → v2.3）**：`SignalReceiver` 接收 `url` extra 并挂到点击 PendingIntent；
  `MainActivity` 启动/`onNewIntent` 读取并加载白名单深链。
- **实测**：装 v2.3 后，点测试通知直接进入 SOXLUSDT 15m 图表页（用户确认）；真实信号通知由
  同一路径生成（`alert` 捕获验证 open_url 正确）。

### 版本
- 项目 1.2.0 → 1.3.0；Android APK 2.2 → 2.3（versionCode 14）。

---

## R19 · [2026-11-12] 验收整改（工程）：单一重启控制 + 退出可观测 + chartapi TTL/安全 + 多源指纹/测试/自动备份

> 依据 `/root/workspace/acceptance/ACCEPTANCE.md`（验收结论 6.7/10，条件通过）：本轮只修**非理论**
> 部分，不改变笔/段/中枢/背驰/买卖点的判定口径（理论 P0 另行整改）。

### 修复（工程 P0）
- **单一重启决策者**：`proc_watchdog` 不再自己 spawn monitor，只写 `runtime/restart.request`；
  `mobile/inner_ctl.sh` supervisor 成为唯一拉起者（5s 巡检、只补缺失进程，避免全栈重启）。
- **pid 落盘时机**：`process_ctl._record_pid` 与 `inner_ctl launch_monitor` 均改为“2s 复核存活 +
  cmdline 校验通过后才写 pid”，子进程秒退不再留下死 pid 文件。
- **退出可观测**：`main.py` 接管 SIGTERM/SIGINT（先落库再清理），所有退出路径写
  `runtime/monitor.exit`（ISO 时间/reason/code/signal）；watchdog 在监控死亡时读取并区分
  143(SIGTERM)/130(SIGINT)/1(业务退出)/137(SIGKILL、无记录推断)。
- **启动宽限**：`boot_grace` 60s → 150s（7 组合冷启动已 34s，弱网不再被误杀）。
- **日志重复**：watchdog stdout 改 `logs/watchdog_stdout.log`，不再与 logging 的 `watchdog.log` 同文件。

### 性能 / 安全 / 运维
- chartapi 缓存 TTL 从固定 15s 改为“按 K 线周期（15–120s）”，缓存键上限 32 并有锁清理，
  减少重复全量拉 5000 根；uvicorn access log 关闭。
- 写接口（`POST /api/m/settings`、`POST /api/m/symbols`）增加 `X-Chanlun-Client: mobile` 校验，
  可选 `CHARTAPI_WRITE_TOKEN`；H5 统一携带客户端头。
- 自动备份：`mobile/dshgo/autobackup.sh`（每日一次、root-only `/root/chanlun-autobackups`、
  保留 7 份），`inner_ctl.sh start` 时异步调用。
- 多源代码纳入 `code_fingerprint` 关键文件清单（`multi_source.py`、`exchange_adapters/*`、
  `chartapi/*`、`mobile/dshgo/*` 等）。
- 新增单测 `tests/test_multi_source.py`（优先级/冷却/清洗/指纹）；质量门禁脚本
  `scripts/quality_gate.sh`（pytest + ruff）。
- 历史遗留：补 `perfection.py` 缺失的 `Sequence` 导入（F821）；ruff 全项目清零
  （UP031 按“日志 %-style 惰性格式化是有意”加入 ignore）。

### 版本
- 项目 1.1.0 → 1.2.0；chartapi 0.1.0 → 0.2.0。

---

## R18 · [2026-11-07] 手机页 H5（读同一个 monitor.db）：五屏 + chartapi /api/m/*

### 背景（用户需求）
R17 交的是设计稿，用户看完明确要**真能跑的页面**，并指定路线：
「单独写一个轻量 H5 读取同一个 monitor.db」，最后要**解压即用**的交付物。

### 决策：为什么不是「给 Streamlit 加移动布局」
| | Streamlit 面板 | 手机页 |
|---|---|---|
| 打开一次 | 重建引擎 + 抓 5000 根K线（秒级） | 查 4 条 SQL（**11ms**） |
| 交互 | 每次控件变更整页 rerun | 原生 fetch + DOM |

手机上 90% 的打开动作只是「看一眼有没有新信号」，为此重建 11 个引擎是纯浪费。
故手机页**只读 SQLite 与日志文件**，图表页才复用既有的 `/api/klines` +
`/api/structures`（那里本来就要算结构，且已有缓存）。

### 新增（Added）
- **`chartapi/mobile.py`（`/api/m/*`，同源同进程、零新增服务、零 CORS）**：
  `overview`（总览，仅 4 条 SQL + 2 次 TCP 探测）/ `signals`（分页 + 折叠）/
  `kinds`（类型直方图）/ `logs`（尾部快照）/ `logs/stream`（**SSE**：先补 80 行
  再持续 tail，轮转自动 reset，16s 心跳）/ `settings`（12 个开关）。
- **`frontend-mobile/`（纯静态五屏）**：总览 / 图表 / 信号 / 链路 / 设置。
  挂载在 chartapi 的 `/m`，与根静态站**同进程**。`index.html` 只有 840 字节。
- **`storage.py` 新增 5 个聚合查询**（移动作业全部来源）：
  `latest_signal_per_target()`（取 `MAX(id)` 而非 `MAX(bar_dt)`）、
  `count_signals_since()`（比 `bar_dt` 而非 `created_at`）、
  `query_signals_page()`（分页 + 总数，原 `query_signals` 只给尾部）、
  `query_signal_kinds()`、`query_signals_grouped()`。
- **`chartapi/kinds.py`：`kind → label/side` 单一来源**。
  此前移动端自带一份表、`/api/structures` 干脆不下发 → 图表页标记渲染成
  `undefined`。现 `/api/structures` / `/api/signals` / `/api/m/signals` 三处共用。
- **信号按事件折叠**：监控每根K线重判，同一买卖点会反复落库。
  实测 **1966 行 → 1141 个事件**；`SOXLBUSDT 30m 补全买 139.46` 被报 **161 次**。
  折叠键 `(symbol, interval, div_type, COALESCE(price,-1))`，每行带 `dup`，
  界面标 `×N`，可一键切回原始视图。
- **桌面图标新增「④ 打开手机页」**（`termux-open-url .../8765/m/`），
  原「打开面板」降为「⑤」；`TERMUX_NOTIFY_OPEN_URL` 默认值改为手机页。

### 修复（Fixed）
- 🔴 **图表页全黑**（有 OHLC 数字、图区纯黑）：`render()` 每次重写 `#screen`
  的 innerHTML，图表库 canvas 挂在旧节点上一起丢；`ensureChart()` 却复用了该
  实例 ⇒ 新节点上永远不画。加 `destroyChart()` + `chartHost !== box` 判断。
- 🔴 **中枢方块"画了但看不见"**：`overlay` canvas 与 `#chart` 同为
  `position:absolute` 的兄弟节点，光靠 DOM 顺序**抢不过** lightweight-charts
  （它内部有 transform 形成层叠上下文）。诊断数据：`__chartStat()` 报
  `drawn:4`、canvas 非透明像素 13782 个，截图上却一个都看不到。
  修法：显式 `#chart{z-index:1}` / `#overlay{z-index:2}` / `#chartmsg{z-index:3}`。
- 中枢填充 `.13` + 1px 虚线在手机屏上肉眼不可见（1px 虚线会碎成点）
  ⇒ `.30` 填充 + 实线描边；ZG 标签改画在盒**内**顶端（原先画在盒上方，
  最上面那个中枢的 `ZG 81,200` 直接顶出画布、压在价格刻度上）。
- **买卖点标记文字显示 `undefined`**：`/api/structures` 的 signals 项**没有**
  `label` 字段。根因不是"前端忘了兜底"，而是**标签表有两份**（见 Added 第三条）。
- **页面滚动条压住图表右侧价格刻度**（把 74000~85000 盖掉一截）
  ⇒ `main` / `.logwrap` 一律隐藏滚动条（手机上本无拖动条需求）。
- **总览首次 517ms** → **11ms**：① `get_enabled_interval_targets()` 首次连接触发
  Windows `icacls` 收紧 ACL（**242ms**）⇒ lifespan 里 `warm()` 预热；
  ② 端口**关闭**时 Windows 不返回 RST 而是静默丢包，`create_connection` 要等满
  timeout（**265ms**）⇒ `_port_open_cached`（TTL 3s、timeout 0.12s）。
- **日志中文全是 `��`**：`*_stdout.log` 是 subprocess 重定向产物（Windows 按
  cp936 写盘），`monitor.log` 是 logging 的 UTF-8 ⇒ `_decode()` 先 utf-8 再 gbk。
- **信号列表同一信号重复 7~161 行** ⇒ 折叠（见 Added）。
- 链路页长 URL 换行后回到第 0 列（`display:flex` 导致）：`.logline` 改回
  inline 流 + `white-space:pre-wrap`；日志框自己滚（`.logwrap`），
  否则自动滚底会把顶部筛选芯片顶出屏幕。
- 设置页直接进入永远停在「正在读取…」：`renderSettings()` 不再等 `overview`。

### 安全
- `/api/m/settings` 走**白名单**（只放 0/1 通道列）。传 `tg_token` /
  `webhook_url` 一律 **422** —— chartapi 无鉴权，手机页不该有写密钥的能力。
  响应只回报"是否配置过"，**不回传密钥**。
- `/api/m/settings` 的 patch 必须**先读全量再合并写回**：`save_alert_settings()`
  每个参数都有默认值，直接透传半张表会把 `tg_token` 清空（实测）。
- 日志名走**白名单字典**，绝不拼接用户输入（防路径穿越）。

### 测试
- 新增 `tests/test_chartapi_mobile.py`（**40 项**）：kind 表单一口径、
  `calendar.timegm` 时间口径（`1970-01-01 00:00:00` 必须为 0，TZ 无关）、
  折叠语义、`since` 用 `bar_dt`、`MAX(id)` 取最新、设置白名单与密钥保留、
  日志白名单与 GBK 解码、端口缓存 TTL、路由注册与 `/m` 挂载、
  `mobile.py`/`kinds.py` **不得依赖 streamlit/engine/service**、
  前端资源齐备且 `index.html` 引用不悬空、`_shot.html` 不进安装包。

---

## R17 · [2026-11-07] 手机一键安装包（自解压）+ 移动端 UI 设计稿

### 背景（用户需求）
「能不能给我一个一键安装的 APK 文件，或者其它一键安装的，另外，设计好手机页面的 UI 界面」。

APK 这条路走不通（详见下），改把「安装」压成一条命令 + 单文件包，并先出移动端设计稿。

### 新增（Added）
- **`mobile/install.sh` 一键安装**：体检 → proot Ubuntu → 77 依赖 + `.env` →
  桌面图标 → 自检，五步串成一条命令。幂等（断点重跑自动跳过已完成项）。
  只编排不重复实现：② 转调 `termux_setup.sh`、③ 转调 `chanlun.sh pip-setup`。
- **`scripts/make_phone_bundle.py` 打包器**：产出
  `dist/chanlun-phone.zip`（1.3 MB / 228 文件）与 `dist/chanlun-install.sh`
  （1.6 MB 自解压单文件 = bash 头 + base64(tar.gz)）。
  手机端 `bash chanlun-install.sh` 一步解压到 `~/chanlun` 并自动开装。
- **4 个桌面图标**（Termux:Widget 快捷方式，由 install.sh 写入 `~/.shortcuts/`）：
  ① 启动监控 ② 停止监控 ③ 看运行状态 ④ 打开面板（启动 + `termux-open-url`）。
- **`mobile/ui/preview.html` 移动端设计稿**：5 屏（总览 / 图表 / 链路透视 /
  信号列表 / 通知设置），取色直接复用 `theme.py` 的 `DESIGN_TOKENS` 与
  `SIGNAL_COLOR_DARK`（红涨绿跌、六类买卖点暗色变体），不是另起一套配色。

### 修复（Fixed）
- 🔴 **打包器曾把 `.env.bak-*` 打进包**：排除规则只写了 `.env`，两个备份
  （`.env.bak-before-refined-switch`、`.env.bak-segbp-20260926_181019`）照样带着
  **真实 Bot Token** 进了 zip。改为「除 `.env.example` 外所有 `.env*` 一律排除」，
  并在打包后**重新开包审计**，命中即删包退出。实测 231 → 228 文件。

### 说明（为什么没有 APK）
本机无 JDK / 无 Android SDK，无法编译；更关键的是**即使编出 APK 也解决不了问题**：
后端要 Python 3.12 + `czsc==1.0.1`（仅发 manylinux glibc 轮），Android 是 bionic
libc —— 只能跑在 proot Ubuntu 里，APK 顶多做个 WebView 壳去打开
`http://127.0.0.1:8512`。**壳能做的，桌面图标 + 浏览器「添加到主屏幕」同样能做到**，
且不必让用户装未知来源的包。故不做壳，把力气花在真正的一键安装上。

## R16 · [2026-11-07] 手机部署：Termux + proot Ubuntu 全栈运行 + 系统通知栏推送

### 背景（用户需求）
「把整个项目迁移到手机」—— 要求**本地运行**（Android 零成本）、**本地通知栏推送**
（明确不要钉钉/Telegram）、iQOO/OriginOS 保活、16GB 内存跑全量三进程。

### 新增（Added）
- **手机本地通知通道**（`notifier.send_termux_notification`）：写 JSON 队列
  （纳秒时间戳文件名、`*.tmp` → `os.replace` 原子改名）。`alert._send_channels`、
  `alert.push_notice_sync`、`price_alert._dispatch` 三处接入，语义与既有通道一致
  （任一成功即 `True`；异常只记日志）。`silent=True` → `priority=normal` + 不响铃。
- **`scripts/check_arm64_wheels.py`**：迁移前预检。逐包查 PyPI，判定
  `OK / WARN / FAIL / MISS`（纯 Python 轮、aarch64 + cp312/abi3 轮、仅 sdist）。
  **实测结果：三份锁 77/77 个包在 aarch64 + Python 3.12 上全部有预编译轮，零编译。**
- **`mobile/` 部署套件**（7 个脚本 + README，全部 LF）：
  | 文件 | 位置 | 作用 |
  |---|---|---|
  | `termux_setup.sh` | Termux | proot-distro + Ubuntu + Python（含版本硬校验） |
  | `pip_setup.sh` | proot | venv + 依赖 + `.env` 手机覆盖段 |
  | `chanlun.sh` | Termux | **唯一入口**（start/stop/status/logs/doctor/…） |
  | `inner_ctl.sh` | proot | 四进程启停 + 常驻 supervisor |
  | `notify_bridge.sh` | Termux | 队列 → `termux-notification` |
  | `keepalive.sh` | Termux | 巡检 proot 会话与通知桥 |
  | `boot_start.sh` | Termux | Termux:Boot 开机自启模板 |
- `.gitattributes`：`*.sh` 钉 `eol=lf`（CRLF 会让 shebang 变 `bash\r`，报
  `bad interpreter: /usr/bin/env bash^M`）；`*.bat` 钉 `eol=crlf`。

### 改动（Changed）
- `process_ctl.launch_panel` 的 **POSIX 分支**：stdout 由 `DEVNULL` 改为落盘
  `logs/panel_stdout.log`（带轮转）。旧实现在 Linux/Docker/手机上启动即崩时
  **一个字节都留不下**，无法排障。Windows 路径（`nt` 分支）逐字未改。

### 口径（Notes）—— 三条硬约束（踩过才会知道）
1. **必须 Ubuntu 24.04 / Python ≥3.12**：锁文件里 `numpy==2.5.3` 要求 `>=3.12`、
   `pandas==3.0.5` 要求 `>=3.11`。Ubuntu 22.04 自带 3.10 → 装 numpy 直接
   `No matching distribution`。`termux_setup.sh` 会在最后一步硬校验并给出换别名指引。
2. **必须 proot（glibc），不能只用 Termux 原生**：`czsc==1.0.1` 只发布
   `manylinux_2_17_aarch64`（glibc）轮，Termux 是 bionic libc，ABI 不兼容，
   原生 `pip install czsc` 必失败。
3. **proot 会话必须常驻，不能"起完就退出"**：proot 是 ptrace tracer，tracer 退出后
   tracee 要么被 SIGKILL、要么"进程还在但 syscall 全乱"。所以 `inner_ctl.sh start`
   起完四进程后进入 `supervise` 循环不返回，Termux 侧 `nohup` 挂后台；
   停止必须走 `stop` 子命令（先立 `.stopping` 标记让 supervisor 自己退出，再收尸），
   **绝不从外面 `kill` proot 主进程**。
   supervisor 用**轮询**而非 `wait`：`proc_watchdog` 重启出的 main.py 不是它的子进程，
   `wait` 会在旧 main.py 死掉那刻返回、连带把整个 proot 会话带走。

### 修（Fixed）
- `notify_bridge.sh` 排水逻辑两处：
  ① 原用 `ls -1 | while read` 收集路径，Windows/Git Bash 下 `ls` 输出 CRLF，
     `read -r` 把 `\r` 读进数组 → `mv/rm` 全部 "No such file" 且被 `2>/dev/null`
     吞掉，表现成"日志说移走了、文件还在"。改用 glob 收集（不产生 `\r`）。
  ② 排水由**硬删**改为移入 `dead/drained/`（超 1000 条才清空）—— 信号被静默丢弃后
     无法追溯"到底推没推过"，留原文才能事后查。

### 验证
- 通知通道：真 `notifier` 写队列 → 假 `termux-notification` 收参，验证
  标题提取（首行去标签截 60 字）/ `priority` high↔normal / `sound` / `--id` 唯一 /
  `--action` 仅白名单 `http://127.0.0.1:*` / 空正文拒发 / 积压裁剪保留最新 N 条。
- 脚本：7 个 `bash -n` 全过、CRLF=0、`inner_ctl.sh status` 在 venv 缺失场景输出正确。
- 代码：`ruff` 全过、新脚本 `mypy` 零错误、推送/进程控制相关 **95 项测试全过**。

---

## R15 · [2026-10-17] 新增「链路透视」面板 Tab（数据接入→结构漏斗→判定现场→推送闸门）

### 背景（用户需求）
「需要一个监测后台可视化的功能：如何拉取 K 线、如何判断买卖点，这个过程要能看见。」

### 新增（Added）
- 面板新增第 6 个 Tab「🔬 链路透视」（`panels/pipeline.py`）。
- **主视图 = 实时滚动流**（`st.fragment(run_every=2)`，像命令提示符 / `tail -f`）：
  每 2 秒刷新、**最新在底部**。能实时看到：
  · `K线收盘 <sym> <iv> <dt> | O/H/L/C | 笔= 中枢=`（**拉了哪根 K 线 + 更新到哪**）；
  · `★ 进入背驰段 / 检测到买点 / 段级买卖点`（**判出什么信号**）；
  · `仅入库不推送 / 跳过 / 冷却`（**为什么没推**）。
  过滤：全部 / 仅K线 / 仅信号 / 仅拦截；**默认显示全部品种×周期**
  （`只看当前标的` 默认不勾选）；行数 60/120/200/400；`暂停滚动` 可冻结画面。
- 顶部状态条：**当前启用的监控组合**（`get_enabled_interval_targets`，实测 11 个）各自更新到
  哪根 K 线 / 笔 / 中枢 / 段 + 组合数 / WS / 心跳 / PID。
  ⚠️ `engine_status` 会残留**历史监控过、后来删掉**的组合（实测 59 行），必须按启用列表收窄，
  否则状态条会被僵尸行淹没。
- 静态快照（数据接入 / 结构漏斗 / 判定现场 / 推送闸门）收进**手动开关**（默认不加载，
  避免建引擎拖慢实时流），按需展开。
- `main.py` 的「K线收盘」日志补上**周期**（`K线收盘 BTCUSDT 15m ...`），便于多周期区分。

### 口径（Notes）
- ①来自监控进程落库（`monitor_health` / `engine_status`）；
- ②③由**面板进程按同口径复算**（`engine_factory` 同一套，对象独立）；
  两边数量不一致多半是「最后一根 K 线到达时间不同」，不是 bug；
- ④是**只读**日志解析，不改变任何推送行为。

### 验证（Tests）
- AppTest 切到该 Tab：`exceptions == []`，3 个 dataframe + 4 个指标卡正常渲染。

---

## R14 · [2026-10-17] 启动基线：摒弃历史信号（只推监控开始后产生的）

### 背景（用户口径）
「信息预警应该更加严格，摒弃历史信号，只推监控开始以后产生的（包含监控开启瞬间）。」
实测取证：10-17 **10:23** 启动，**10:29** 就推了一条信号价 **81670**（对应 10-17 02:00 的笔）
—— 属于启动前已存在的历史信号。

### 修复
- `_build_context` 在 `init_engine + backfill` 之后调用 `_mark_startup_baseline(ctx)`：
  把**启动时已存在**的当下信号（笔级背驰/买卖点、段背驰、段级六类、补全点）
  记入 `alerted_bi` / `emitted`（**不推送、不落库、不碰图表**）。
- 后续链路走原有 L1 去重 ⇒ 历史信号被跳过；启动后新收盘 K 线产生的新锚点不在基线里
  ⇒ 正常推送（这就是"包含监控开启瞬间"）。
- **暂定信号不进基线**（用户 2026-10-17「刚确认的也推」）：启动时是暂定、启动后确认
  （同一锚点）时，走「暂定→确认」升级并推送；历史暂定的噪音由既有超龄门槛拦截。
- 新配置 `ALERT_STARTUP_BASELINE`（默认 True）；置 0 回到旧行为。

### 覆盖范围
- 笔级背驰、笔级买卖点、段背驰（窗口族键）、段级六类、补全点；
- 片区背离/共振**不覆盖**：它们按「窗口期 + 冷却」去重，且启动时旧窗口通常已 closed。

### 测试
- 新增 `tests/test_startup_baseline.py`（8 例）：标记 / 开关关 / 无信号 / **不落库** /
  补全多条 / 段背驰只写族键 / **暂定不进基线** / 标记后 L1 判据。

---

## R13 · [2026-10-17] 去重状态：暂定槽位不跨重启回填 + 存盘按年龄过滤（幽灵撤销修复）

### 背景（用户报障）
「一打开监控系统就收到一堆取消预警；成立与取消不配对，取消远多于成立。」

### 根因（实测取证）
- `dedup_state.snapshot()` 把 `tentative_live`（暂定槽位）也落盘；
  `restore(max_age_hours=DEDUP_STATE_MAX_AGE_HOURS=168)` 重启时**整槽回填**。
- 实测快照：`BNBUSDT_15m`(10-07) 存 10-06/10-07 锚点；`ETHUSDT_4h`(10-07) 存 **10-02**；
  `BABABUSDT_1d`(10-17) 存 **10-08** ⇒ 槽位本身会残留陈旧点（某链路停摆时无人回收）。
- 重启后第一轮：`_tent_retract_stale` 发现「当前结构与陈旧槽位不符」→ 批量 `pop` +
  推送「已撤销」= **幽灵撤销**；每次重启重复一遍 ⇒ 用户体感「取消远多于成立」。

### 修复（A + C）
- **A**：`dedup_state.restore` **不回填** `tentative_live`（暂定点是「当下结构」的产物，
  重启后引擎会重算）。代价：重启后可能重复推一次暂定点（符合「宁可重复、不可漏推」）。
- **C**：`snapshot` 存盘前按锚点年龄过滤（新键 `DEDUP_TENTATIVE_MAX_AGE_HOURS`，默认 24h），
  防止磁盘继续积累陈旧点；`restore` 同时按该阈值统计并记日志（残留可观测）。

### 测试（Tests）
- 新增 `tests/test_dedup_tentative_restore.py`（9 例）：A 不回填 / 其余容器照常回填 /
  已在内存的槽位不受影响 / C 存盘过滤 / `<=0` 不过滤 / naive-UTC 年龄（防 8h 误杀）/
  无 anchor 保留 / 字符串 anchor / 空输入。
- 更新 `tests/test_dedup_state.py::test_all_containers_round_trip`：回填容器数 5→4，
  并断言 `tentative_live` 为空（口径锁）。

### 配置（Config）
- 新增 `DEDUP_TENTATIVE_MAX_AGE_HOURS=24`（`.env.example` 已同步）。

### 运维（Ops）
- 改后须**重启监控进程**生效；重启日志将出现
  「暂定槽位不回填（A，2026-10-17）：快照 N 项…丢弃 M 项」。

---

## R12 · [2026-10-16] 极值段门控：买卖点只允许「极值成段」作锚定段（产出时判定）

### 背景（用户主张）
现成段规则允许末笔不创极值（`SEG_ENDPOINT_MODE=tail`），部分买卖点锚在"非极值段"上。
用户拍板：**极值段参与买卖点触发+标注；非极值段不参与；两者都参与背驰力度比较**。
（依据：`docs/03-方案与实施/极值段门控改造计划_2026-10-16.md` 及 `Desktop/极值段门控改造计划_定稿`。）

### 口径（冻结）
- **极值成段** = 末笔创本段极值（`end_px == high`（向上段）/ `end_px == low`（向下段））。
- **产出时判定（D2）**：非极值期间不产出新点（不落库、不记账 ⇒ 锚段变回极值仍可产出）；
  已产出的点不受身份翻转影响（不撤销、不抹除）。
- **三类只门控锚=回试段（D3）**；突破段（leave）是结构条件不门控。
- **补全层跟随门控（D4）**；**一买≡底背驰孪生同门控**（只门控一侧 ⇒ 孪生破裂的历史 bug 已记）。

### 改动（全部挂开关 `SEG_POINT_REQUIRE_EXTREME_SEG`，默认 False = 零行为变化）
- `segment.py`：新增 `_at_extreme` + `is_extreme_formed`（极值性判据单一来源）；`_make_seg` 改用它。
- `segment_points.py`：新增 `anchor_extreme_ok(segs, res)`（`seg_idx` 优先，回落 `leave_seg_idx`）；
  顺带 `import config`。
- `config.py` + `.env.example`：新增 `SEG_POINT_REQUIRE_EXTREME_SEG`（默认 False）。
- `main.py`：`_tent_register` 加 `allow_new` 参数；`_run_seg_point_lifecycle`（段买卖点）与
  `_handle_segment_divergence`（段背驰）的**暂定分支**（`allow_new`）与**确认分支**
  （`not _promoted` 门控）共四处分接入；`engine.seg_list` 取用一律 `getattr` 兜底。
- `segpoint_replay.py`：回放 `_emit` 同源门控（`import segment`）。

### 测试（Tests）
- `tests/test_extreme_segment_gate.py`（新增 11 例）：判据 / D2-A 不抹除 / D2-B 可再产出 /
  暂定分支 / 确认分支 / 段背驰孪生 / 补全 D4 / 开关关回归锁。

### 对拍（Tools）
- `scripts/compare_extreme_gate.py`：on/off 两档点数、逐类型计数、差异（**纯收窄校验**：
  新增点应为 0）、报出根后移。

### 验收（Acceptance）
- 开关**默认 False**（保持现状）；对拍评审通过后置 1 启用，改后须重启监控/图表服务。
- 预期点数减少区间 **−11.5% ~ −34%**（实测 BTC 15m −27.7% / BTC 1h −32.4% / ETH 15m −28.6%）。

---

## R11 · [2026-10-11] 推送时间显示改北京时间（触发时间 / 信号K线对齐用户时区）

### 背景（用户提问）

> 「现在信号从触发到钉钉发送到我手机上，我要怎么才能知道这个信号触发和我收到的时间间隔多久？」

R9 加入的「触发时间 / 信号K线」**显示的是 UTC**，而 `logs/monitor.log` 的行首是
**本地（北京）时间** ⇒ 同一条推送，日志写 `08:00:00`、钉钉写 `00:00 UTC`。
两者本是**同一刻**，用户拿手机收信时刻去减会**多算 8 小时**。

### 修复（Fixed）

- **`main.fmt_dt`**：datetime（内部 naive UTC）→ **+8 后**格式化，产出北京时间；
  **字符串一律原样透传**（单测假 bar 的 `dt` 是字符串，对它 +8 会得到错误时间；
  此容错分支是 R9 实测炸过 6 个既有测试换来的，**不得删**）。
- **`alert._trigger_stamp`**：改用 `datetime.now(timezone(timedelta(hours=8)))`，
  后缀 `UTC` → `（北京时间）`。
- **`alert._signal_time_line`**：后缀 `UTC` → `（北京时间）`。
- ⚠️ **`bars_ago`（距触发 N 根）仍用 UTC 相减** —— 根距是**结构量**，与用户时区无关，
  刻意不受展示层影响（已有测试锁住这一点）。

### 一致性（Changed）

与项目既有惯例对齐：生命周期通知 `main._now_cn_str()` 本来就是北京时间（UTC+8），
而 DB / 日志 / 图表**内部**仍一律 naive UTC（MEMORY §8）—— **只有"给人看的推送文案"
用北京时间**，两者不冲突。

### 测试（Tests）

- 更新 3 处断言（`UTC` → `北京时间`；`signal_dt`/`trigger_dt` 换算后的值）。
- 新增 `test_fmt_dt_converts_to_beijing_time`：datetime → +8；字符串透传；None / 非时间值容错。
- 全量回归：**1763 项，0 失败 0 错误，2 跳过**（`test_results/junit_20261011_1420.xml`）。

### 附：三买三卖判据的澄清（本次一并核实，未改代码）

用户同日提问「三买的判定是 gg/dd 还是 zg/zd」⇒ **答案是 zg/zd**：
`segment_points.third_point()` 全文只用 `zs.zg` / `zs.zd`，`.gg` / `.dd` **零命中**。
`TREND_CRITERION="ggdd"` 是**趋势判据**（服务于段背驰 / 一类点的同向中枢链前提），
与三买三卖无关 —— 三类点是六类里唯一**零力度门、零趋势门**的，只判几何位置。

### 附：文档更新 —— `买卖点预警逻辑与缠论原文匹配度报告.md`（2026-10-11 第二次更新）

同日第三问：「三类点纯靠中枢相对位置、没有力度对比，原文有类似的纯结构方法吗？
**次级别走势类型内部肯定也要有背驰，不然怎么精准定位？**」

⇒ 判断成立。原报告（2026-09-10，**只覆盖笔级**）已就地更新：

- 顶部加「第二次更新」说明；§4.1 表内修正两条**已过时**结论
  （「一/二/三类卖点缺失」已实现、「三买未校验唯一性」已修复）；
- **新增 §4.3「三类买卖点的『精准定位』从哪来 —— 完备性与递归」**：
  · 第 20 课判「**是不是**」（结构，无力度）；第 21 课《完备性》判「**落在哪**」
    （递归归结为某级别的第一类买卖点＝背驰点）+ 708 区间套；
  · 项目三层对照：结构骨架 ✅ / 唯一性 ✅ / **落点 🔴 代理**（取"回试段终点 `end_px`"）
    / 级别语义 ⚠️（`nest_trigger`+`sublevel_slice`（2026-10-01）＝**周期代理的近似区间套**，
    深度恒 1、**只服务段背驰**，**不服务三类点落点**）；
  · 结论一句话：**三类点在项目里是「结构完整、落点代理」**，缺的是**级别递归（708）**；
- §5 改进建议补「落实状态（2026-10-11 复核）」表：P0/P1-2/P2-1/P2-2 已完成，
  P2-3 未复核，**唯一剩下的结构性缺口＝三类点落点层**。

---

## R10 · [2026-10-11] 段开段校验：回调笔不得反超新段起点（段方向价格自证）

### 背景（用户报障）

SOXLBUSDT 15m 图上出现「连续三段同向」，其中一段是**绿色的下跌段却在上涨**：
`down 114.87 → 117.63`（净 **+2.76**）。用户原话：

> 「一段的终点比起点还高怎么可能是下跌段？这从根本的判断逻辑就出错了……
> 要真正能识别上涨段和下跌段，而不是根据『上涨段下一段就是下跌段』这种逻辑判断。」

### 根因（判定层，不是端点口径）

`segment.py` 的 race 状态机在「三笔完成」开新段后，用 **`i = c + 3` 盲跳该段自己的
两根骨架笔**（回调笔 `c+1`、攻击笔 `c+2`）—— 这两笔**从未进入 ①②③ 判定**，
新段于是在「零价格证据」下成立。

SOXL 15m 实测（真实引擎路径复现）：父段在 bi71 由 ③ 开出，`a_ext = 119.00`，
但"末笔高"仅 114.87（骨架两笔被跳过、没刷新 a_ext）；随后反向段在 bi74 被开出，
其回调笔 bi75（高 **118.90**）**反超了新段起点**（bi74 高 **114.87**）——
原实现看不见这个否证，遂登记出 `down 114.87→117.63`。

诊断数据（46 个标的/周期）：段**方向标签**与段内极值方位一致 **527/527**
（结构性必然 ⇒ 方向判据没错）；「段终点与方向相反」**3/527 = 0.57%**、
「段终点 ≠ 段内极值」**36.8%** —— 是两个层次的问题，本次治的是前者。

### 变更（Changed）

- **`SEG_OPEN_VERIFY`（默认 True）**：race 在 ③ 开新段**前**校验
  **「回调笔不得反超新段起点」**（新段 down：`high(c+1) < high(c)`；up 镜像）。
  不满足 ⇒ 价格未证明反转成立 ⇒ **不新开段**、由父段继续（`i = c + 1` 重扫）。
  ⚠️ 与「不校验攻击笔是否创新极值」（2026-09-21 拍板保留）**正交** —— 它不是收紧成段。
- `.env` 显式写 `SEG_OPEN_VERIFY=1`；置 0 即回退（无 schema 变更、无数据迁移）。
- `tests/conftest.py`：新增 autouse 夹具 + import 期赋值，把该开关**钉回代码默认**
  （与 `SEG_BP_TRIGGER` / `CHART_SEG_MARK_AT` 同一约定：部署开关不得决定断言期望值）。

### 实测（Added / 46 个标的/周期，离线缓存）

| 口径 | 段数 | 方向冲突 | 相邻同向 | 1 笔段 |
|---|---|---|---|---|
| 旧（`SEG_OPEN_VERIFY=0`） | 1642 | **13** | 0 | 0 |
| 新（默认开） | 1521（**−7.4%**） | **0** | 0 | 0 |

对比：从源头「要求攻击笔创新极值」的收紧会 **−46.5%**（2026-09-21 已否决），
本方案代价约其 **1/6**。SOXLBUSDT 15m 复现：冲突段 **1 → 0**。

### 测试（Added）

`tests/test_segment_race.py` 新增 3 例（夹具 `_SOXL_CAST` 复刻真实笔序列）：
开关开 ⇒ 不产生该反向段；开关关 ⇒ 复现 `down 110→114`；向下镜像。

### ⚠️ 已知代价（连带影响，如实记录）

v3 会把「回调反超起点」的三笔小结构**并回父段** ⇒ **震荡区的小中枢可能被吞掉**。
12 个标的/周期：段中枢 **41 → 42（净 +2.4%）**，但 **2 个组合 −1 / 3 个组合 +1**。

实例：BTCUSDT 15m 切片 `[300..600]`（czsc 口径）原本 `down/up/down` 三段重叠成 1 个中枢；
v3 后并成一条 down 段 ⇒ **中枢 0**。连带 `tests/test_sublevel_slice.py`
的窗口整体后移 **+200 根**（已按该文件 2026-10-04 的同类先例，在测试内注明原因）。

变体对照：**v4**（"回调越界 **且** 攻击笔未创新极值"才否决）段 446 / 中枢 **40** ⇒
比 v3 更差、且重新引入攻击笔判据 ⇒ **不采用**。

### 未采纳（说明）

`hybrid 端点`（已确认段端点改取段内极值）**本次未落地**：实测它会经
`segment_zs._end_px()`（离开段判定的唯一输入）改变中枢 —— 12 个组合中
**箱体 5/12 变、exited 4/12 变、方向分布 3/12 变、数量 1/12 变**。
详见 `docs/02-审查与审计/段方向识别方案_2026-10-11.md` §7.2，需单独立项 A/B。


## R9 · [2026-10-10] 暂定信号噪音治理（同锚定段合并 + 超龄静默）+ 全信号触发时间

### 背景（用户报障）

用户收到钉钉「段系统·段一卖·**暂定**预警」，**信号价 86999.11**，而通知那一刻
当前价 **82879.71**（相差 4.74%），并且**打开图找不到这个信号**。

排查结论（`logs/monitor.log*` + `runtime/dedup/BTCUSDT_4h.json` 双重印证）：

1. 信号**真实产生过** —— 首次 `2026-10-05 19:11:25`，累计触发 **29 次**；
2. 它**从未落库、从未被确认**（`signals` 表 `seg_sell1` = 0 条；
   段点落盘文件最后一条停在 `2026-09-28`）⇒ 图上（只画已确认段点）自然没有；
3. 86999.11 是 **10-05 之前那段上涨的「离开段高点」**（日志 10-05 16:00
   「向上离开但未创新高（离开段高 86999.1100 <= 进入段高 87395.6700）」），
   而当前价是通知那一刻的市价 —— 中间隔了 5 天、跌了 4119 点。

### 修复（Fixed）

- 🔴 **方案 A：族内同锚定段暂定事件合并** —— 新增 `SEG_TENT_SAME_ANCHOR_MERGE`
  （默认 `True`）+ `SEG_TENT_REANCHOR_TOL_PCT`（默认 `0.5`）。
  段顶背驰（`seg_top`，端点取末段 `seg.high` ＝ 87220.0）与段一卖（`seg_sell1`，
  取离开段极值 ＝ 86999.11）是**同一事件**的两条链路，共用同一暂定槽位却给出
  **不同端点价位** ⇒ `tent_key` 不同 ⇒ **每轮 4h 收盘互相判「结构否证/端点重锚」，
  各补发一次撤销、各重建一次**（实测每轮固定 4 条噪音）。
  现判据：**锚定段相同 且 价位相对差 ≤ 容差** ⇒ 视为「同一事件的呈现切换」，
  `_tent_retract_stale` 不撤销、`_tent_register` 不顶替不推送，
  槽位保持**首次登记**的锚定价。超容差（末段真延伸出新端点）或换锚定段 ⇒
  仍「撤旧推新」——**规则②（2026-09-20）语义完整保留**。
- 🔴 **方案 B：暂定点超龄静默** —— 新增 `SEG_POINT_MAX_AGE_BARS`（默认 `6`）。
  已有 `SEG_POINT_STALE_BARS` 只拦「**已越界**且过期」的点；但**卖点**的信号价
  天然**高于**当前价（背驰点已过、价格回落），回落过程中价格**永远不会升破
  锚定价** ⇒ 「已越界」前提**永不成立** ⇒ 5 天里每 4h 重推一次。
  新门槛**不看是否越界**，只按「信号根（段端点 `end_dt`，与图上标记同源）到当下的
  根数」拦：超过 N 根 ⇒ **不登记、不推送**。🔴 六类同等、不设类型豁免。

### 新增（Added）

- **所有信号推送显示「触发时间」**（用户要求：「不然我都不知道他什么时候触发的，
  和我接收到信息的时间差了多少」）：
  · `alert._append_trigger_stamp` 在 `_send_channels` **统一追加**
    「🕐 触发时间: &lt;推送发出时刻&gt; UTC」，**幂等** —— 放在这一层而非逐模板添加，
    保证段级六类 / 补全 / 段背驰 / 笔级 / 片区 / 多周期共振 / 混合 / 撤回作废
    **零遗漏**；
  · 段级买卖点与段背驰额外显示「📍 信号K线: &lt;结构给出信号的那一根&gt; UTC
    （距触发 N 根）」—— 这正是回答报障「为什么差 4.74%」的关键一行。
  · 时间语义＝项目全链路 naive **UTC**（MEMORY §8），显式标注、**不做 ±8h 换算**。
  · ⚠️ 时间格式化走 `main.fmt_dt` **容错**：项目大量单测用**假 bar**（`dt` 是字符串）
    ⇒ 直接 `.strftime()` 会 `AttributeError`（初版实测炸 6 个既有测试）。

### 工程（Changed）

- 段点生命周期中「过期越界拦截」块重构为**「时效拦截」两级门槛**
  （① `SEG_POINT_STALE_BARS` 越界+过期；② `SEG_POINT_MAX_AGE_BARS` 超龄），
  位置约束不变（`_tent_break_check` 之后、`_tent_register` 之前）。
  `tests/test_seg_point_staleness.py` 的源码顺序锁与反向锁同步更新
  （期望字符串随层级变化调整，**「六类同等」的反向锁意图不变**）；
  该文件的 `wired` fixture 显式关闭新门槛，以保持其「只测越界」的纯粹语义。
- 记忆事实勘误：工作区 `MEMORY.md` 与 `docs/memory/00-架构与机制总览.md` 的
  schema 版本由 **v17 → v18**（`test_memory_facts` 曾因此报红）。

### 测试（Tests）

- 新增 `tests/test_tent_same_anchor_merge.py`（16 例）：用户场景复现、镜像顺序、
  容差边界、超容差仍重锚、换锚定段仍撤、双开关回退、判据矩阵与非法输入。
- 新增 `tests/test_seg_point_max_age.py`（22 例）：超龄/新鲜/边界、与越界解耦、
  六类同等、开关回退、拦截不留痕迹、反向锁（判据附近不得出现 `point_type`）。
- 新增 `tests/test_alert_trigger_time.py`（13 例）：追加幂等、`_send_channels` 端到端、
  `_inject_signal_time` 根距计算与假对象容错、段级/段背驰文案断言。
- 全量回归：**1759 项**，改动前 7 项红（6 项为本次 `strftime` 未容错、1 项为
  上述记忆勘误），修复后全绿。

---

## R8 · [2026-10-05] 补全点：极值门（B 段须创新极值）+ 独立图表显示开关

### 新增（Added）
- 🔴 **`FILL_REQUIRE_NEW_EXTREME`（默认 True，用户拍板口径）**：补全点的**对比两段
  必须创新极值** —— 卖点：向上段 B 的高点 **>** 向上段 A 的高点；买点：向下段 B 的
  低点 **<** 向下段 A 的低点（镜像）。零容差，相等不算创新。
  语义＝缠论背驰的**标准形态「创新极值 + 力度衰竭」**；只有衰竭、不创极值的那种属于
  「盘整中的力度缩小」，在震荡里会反复出点。
  ⚠️ 这是补全层**唯一**保留的严苛体系门槛（中枢门 / 突破门仍去掉）；
  置 0 即退回 R7 的"纯力度衰竭"口径。
- **`CHART_SHOW_SEG_FILL`（默认 True）**：补全买卖点的**独立图表显示开关**，
  与段买卖点 `CHART_SHOW_SEG_BP` 并列。**只管画不画** —— 是否计算/推送仍由
  `FILL_POINTS_ENABLED` / `FILL_POINT_PUSH_ENABLED` 等管理，互不影响。
- **轻量后端图层面板新增「补全买卖点」复选框**（`frontend/index.html::ly-sigfill`）：
  与「笔级信号」「段买卖点」并列，会话级即时生效（默认后端是 lightweight，
  这条路径才是日常可见的那条）。
- `chartapi` 下发 `flags.visibility.signalsFill`；`FillPointResult` 新增
  `prev_extreme`（前段极值，供审计与文案）。

### 修复（Fixed）
- 🔴 **引导线未按 kind 分门**（CDP 实测发现）：`segMarkLinks.setData()` 原先把整条
  引导线挂在一个门上，**关掉「段买卖点」会把补全点的引导线一起清掉**（实测 57→0），
  表现为"补全标记还在、连线没了"。现改为段点引导线跟 `ly-sigseg`、补全点引导线跟
  `ly-sigfill`，与标记本身同一把门。

### 实测（面板同款实时数据，生产口径 refined，每标的 4999 根）
| 口径 | 中枢点 | 补全点 | 共振 | 独有 | 比值 |
|---|---|---|---|---|---|
| 极值门 **关**（R7 口径） | 63 | **504** | 64 | 440 | 8.0× |
| 极值门 **开**（新默认） | 63 | **172** | 6 | 166 | 2.7× |
- ⇒ 补全点 **−65.9%**；**中枢点 63 逐个不变**（严苛体系完全不受影响）。
- ⚠️ **共振大幅减少（64 → 6，占比 13% → 3%）**：加门后仍与严苛点同锚定段的补全点
  变少，两层交集收窄 —— 这是"更严"的必然结果，也是本次加门的直接代价。

### 前端交互实测（CDP 无头 Edge，`?dump=1` 自证）
| 动作 | signals 标记 | 引导线 |
|---|---|---|
| 初始 | 116 | 57 |
| 关「补全买卖点」 | **46** | **11**（只剩段点的） |
| 关「段买卖点」 | **93** | **46**（只剩补全点的） |
- 11 + 46 == 57 ⇒ **两门完全独立**；恢复勾选后逐项回到初始。
- 无 JS 报错（`console` 无 Uncaught/SyntaxError）。

### 回归锁
- `tests/test_segment_fill_points.py` 新增 6 例：买/卖两侧未创新极值被拦、相等不算创新、
  两个极值都回填、关开关退回旧口径、极值字段缺失时**漏报优先**（绝不放行）。
- `tests/test_fill_points_engine.py` 新增 2 例：开关**即时生效**（已进 `_fill_cache`
  缓存键，防空转）+ 极值门不误伤正常情形。
- `tests/test_chart_fill_switch.py`（新，12 例）：显示开关**默认开**；**只影响显示**
  （逐项对照 FILL_* 判定类开关默认值）；Plotly 三档门互不牵连；轻量后端 `signalsFill`
  下发；前端复选框存在 / 登记进 `LAYER_INPUTS` / **判序先补全后段**（前后端一致）/
  **引导线按 kind 分门**。

---

## R7 · [2026-10-05] 补全买卖点（Fill Points）平行补全层

> 依据：`docs/05-可行性评估/补全买卖点_可行性评估与实施计划_2026-10-05.md`
> 定位：既有段买卖点偏严苛（无一买则无二买、必须依附段中枢 + 突破 + 创极值），
> 行情发展中给的操作机会过少。本版取材缠中说禅**「机械操作」**，在严苛体系**旁边**
> 另加一层「撒网式」补全层；两者是"精选"与"撒网"的关系，交叉处标**共振**。

### 新增（Added）
- **`segment_fill_points.py`（新模块，纯函数裁决器）**：
  **只要相邻同向段就直接比力度**（段级同向 MACD 面积），
  `段1↓ 段2↑ 段3↓ ⇒ 段1 与段3 比面积；后段更弱（ratio < 阈值）⇒ 段3 终点即补全点`。
  · ❌ 不需要中枢过滤、❌ 不需要突破 ZG/ZD、❌ 不需要相对进入段创新极值；
  · ✅ 段**不失效、可重复参与比较**（同一段既作"后段 c"又作"前段 a"，单层遍历天然实现）；
  · `usable_indices(allow_tentative=...)` ⇒ 与严苛体系**同一把筛子**（虚拟段参与、退化段剔除）；
  · 🔴 锚定价位取 **`end_px`**（段终点 == 2026-09-27 用户拍板口径），**不是**段内极值
    —— 这样才能与中枢点共用同一把作废尺子 `point_broken`；段内极值另存 `extreme` 备查。
- **引擎只读接口**（`chanlun_engine`）：`check_fill_buy_point` / `check_fill_sell_point`
  （实时：最近一个）、`fill_points(side)`（回放：**全部**）、`_fill_zs_anchors`（共振比对）。
  结果缓存 `_fill_cache` 与 `_seg_bp_cache` 同组失效（**随 `update()` 清空**）。
- **中枢共振**（计划 §6.6）：补全点与中枢点**同侧 + 同锚定段** ⇒ `zs_resonance=True`
  （最高质量一档）。引擎用 `_fill_zs_anchor_memo` **累积**"曾报出过的中枢点锚定段"
  —— 中枢点一旦报出，其结构随后必然变化、`check_segment_*` 再也拿不到它，
  只看当根会漏掉绝大多数历史共振。⚠️ 该备忘**只影响标记**，不参与任何判定。
- **回放/图上**（`segpoint_replay`）：补全点与中枢点**并行收集**、共用同一套
  落点冻结 / 作废两态 / 恢复逻辑；新增字段 `source_kind`（`zs` / `fill`）与
  `fill_zs_resonance`。图例新增独立样式（**空心三角** + 灰调低饱和色，区别于段点的圆/菱/星），
  图层开关「补全买卖点标记」与段买卖点**独立**（面板「设置 → 元素级开关」）。
- **实时链路**（`main`）：`_handle_fill_points` + `_fill_point_results`（**每侧返回列表**，
  补全点每侧可同时成立多个）+ `_fill_push_policy`（推送三档）+ `_push_policy_check`。
- **配置**（`config.py` / `.env` / `.env.example`）：`FILL_POINTS_ENABLED`(1)、
  `FILL_DIV_AREA_RATIO`(1.0)、`FILL_POINT_PUSH_ENABLED`(**0**)、
  `FILL_RESONANCE_PUSH_ENABLED`(1)、`FILL_REPLAY_ENABLED`(1)；
  `config` 校验区补 `FILL_DIV_AREA_RATIO > 1 / <= 0` 与"补全开但段体系关"三条告警。
- 注册表：`SIGNAL_TYPE_CN`（补全买/卖点）、`SIGNAL_LEVEL_CN`（`fill_buy`/`fill_sell`
  —— **独立级别值**，不与"段买点/段卖点"混同）、`SIGNAL_ALERT_COL`（复用 `seg_bp_alert` 通道）。

### 修复（Fixed）
- 🔴 **`point_broken` 认不出 `seg_fill_*`** ⇒ 补全点会**永不作废、永不恢复**
  （`"seg_fill_buy".startswith("seg_buy")` 是 **False**，中间多了 `fill_`）。
  已显式列入前缀元组（**纯扩宽**，既有分支判据一字未改）。
- 🔴 **`_tent_side_point` 同样认不出 `seg_fill_*`** ⇒ 补全点取不到族侧 ⇒
  暂定槽位键全 `None` ⇒ **整层信号静默失效**（不登记、不推送）。已扩宽。
- 🔴 **`alert.py` 级别中文会说反方向**：原判 `stype.startswith("seg_buy")`，
  补全买点会被显示成「段卖点」。已改为按"是否为补全层 + buy/sell"两维判定。

### 设计要点（Notes）
- 🔴 **与严苛六点物理隔离（三处，缺一不可）**：
  | 隔离项 | 严苛层 | 补全层 |
  |---|---|---|
  | 暂定槽位 | `ctx.tentative_live["buy"]` | `ctx.tentative_live["fill_buy"]` |
  | 去重记账 | `alerted_bi("seg_buy1")` | `alerted_bi("seg_fill_buy")` |
  | 族键（跨链路去重/发射标记） | `seg_bp:*` | `seg_fill:*` |
  ⚠️ **只靠 `src` 字段不够** —— `ctx.tentative_live` 是 `dict[side]`、**每 side 只一条**，
  `src` 只管"谁能回收谁"，不改变槽位归属。故 `_run_seg_point_lifecycle` 内用
  `_slot_side()` 把补全层的 side 映射为 `fill_buy`/`fill_sell`（笔级 `_TENT_SIDES_BI` 同款手法），
  且**槽位键一并 slot 化**（否则两者共用同一个 `seg_point_dead` 作废封锁）。
- **共享实现体**：`_handle_segment_points` 的主体抽为 `_run_seg_point_lifecycle`
  （`results` / `src` / `layer` / `push_policy` 四个参数），严苛层与补全层各写一个薄壳。
  抽出后严苛层行为**逐行等价**（`src="bp"`、`layer="seg_bp"`、无额外推送策略）。
- **推送三档**（计划 §6.9，默认只推共振）：`FILL_POINT_PUSH_ENABLED=0`（默认）
  ⇒ 独有点**只落库只上图**；共振点由 `FILL_RESONANCE_PUSH_ENABLED=1` 放行。
  放开独有点推送的前置条件＝第九节回测质量门达标。
- **补全层不进 `_CONFIRM_LADDER`**（不动确认强度阶梯语义），共振改用独立字段
  `fill_zs_resonance` + 消息前缀`【补全·共振】`。
- ⚠️ **补全点不做降频**（每根都判）：`segpoint_replay` 对中枢点用笔指纹降频，
  但补全点**做不到**可靠降频 —— 它的判据是**面积比**，而面积依赖 `_macd_map` 的
  **覆盖补齐**（未被覆盖的 K 线使面积**低估**，补齐后即变），这与「段划分/笔结构/K 线数」
  **全都无关**，任何结构指纹都刻不住。两轮尝试均失败：`(笔指纹, 末笔K线数)` 在 refined
  口径**仍漏 1 条**；`_seg_sig`（段划分+段内K线数）**反而漏 7 条**。
  成本由引擎侧 **`_seg_macd_area` 完整值缓存**兜住（🔴 **只缓存 `missed == 0` 的结果**，
  不完整的面积是被低估的；段面积算完整后不再变，跨根复用安全；切笔引擎时清空）。

### 实测（面板同款实时数据，生产口径 refined，每标的 4999 根）
| 标的/周期 | 中枢点(严苛) | 补全点 | 共振 | 补全独有 | 比值 |
|---|---|---|---|---|---|
| BTCUSDT 15m | 15 | 51 | 6 | 45 | 3.4× |
| ETHUSDT 15m | 11 | 51 | 8 | 43 | 4.6× |
| BNBUSDT 15m | 14 | 50 | 9 | 41 | 3.6× |
| BTCUSDT 5m  | 9  | 51 | 4 | 47 | 5.7× |
| ETHUSDT 1h  | 10 | 60 | 7 | 53 | 6.0× |
| **合计** | **59** | **263** | **34** | **229** | **4.5×** |
- 与探测脚本（计划 §2.1：59 / 265 / 34）偏离 **−0.8%**，共振占比 **13%** 一致。
- 补全点面积比中位 **≈0.38**（后段力度只有前段约 1/3）⇒ 是明显衰竭，非阈值附近擦边。

### 回归锁
- 新增 `tests/test_segment_fill_points.py`（17 例）：裁决器方向/阈值/可重复比较/
  虚拟段与退化段过滤/`end_px` 价位口径/共振同侧同锚段/坏输入不抛。
- 新增 `tests/test_fill_points_engine.py`（11 例）：门控独立（关严苛不关补全）/
  替身**不带 `seg_zs_list`** 也能出点（证明不碰中枢）/ 备忘懒建与隔离 /
  切笔引擎清缓存 / 真机端到端 / **开关补全层不改严苛六点结果**。
- 新增 `tests/test_fill_points_pipeline.py`（17 例）：注册表三张、侧别识别、
  推送三档与失败放行、**暂定槽位/去重/族键三处隔离**（含"互不误撤"双向断言）、
  同根多锚定段全部处理、缓存互不污染、严苛层抽出后行为等价。
- 更新 `tests/test_chartapi_segpoints.py`：`_replay_without_fp` 的源码手术仍只需改
  **1 处**（`if fp != prev_fp:`）；`test_kinds_are_theme_segment_kinds` 允许补全层
  标签前缀为「补全」。
- 同步既有测试的**结构性断言**（新增图层/抽出共享实现体必然触发的 3 处）：
  · `chartapi/history.py::CANON_KINDS` 补 `seg_fill_buy`/`seg_fill_sell`
    （与 `theme.SIGNAL_LABEL` 同步，`test_chartapi_structures` 有锁）；
  · `tests/test_seg_point_staleness.py`：源码顺序锁/豁免反向锁改用
    `_lifecycle_src()` 取**共享实现体** `_run_seg_point_lifecycle`
    —— 锁薄壳会锁到空气；
  · `tests/test_seg_endpoint_tail.py`：引导线跨度锁**排除补全点**
    （补全点锚在"相邻同向段对"上，锚定段可以是很早的历史段 ⇒ 跨度天然很大，
    与该锁要验证的「段点 tail 端点口径」无关）。

### 备注（Notes）
- `.env` 同步五个开关；**改完须重启进程**才生效（`load_dotenv(override=True)`）。
- 回测质量门（计划第九节）**尚未执行** ⇒ 独有点推送保持默认关闭。

---

## R6 · [2026-10-05] 版本号体系（R 号）+ 面板右上角徽标

### 新增（Added）
- **`version_info.py`（新模块）**：修订号（R 号）的**单一来源**。
  口径：**`R{序号}` + 日期**；锚点＝ **2026-10-03**（`CHANGELOG.md` 建立之日）；
  **每一次"值得留痕的行为 / 口径 / 工程改动" = 一号**，逐次递增、不跳号；
  **2026-10-03 之前**的历史只留 `git log`（近 200 条，多为 docs/style 细碎提交），
  **不编号** —— 回填那些既无从考证，也会把"值得引用"的语义淹没。
- **面板右上角版本徽标**（`panels/common.render_version_badge()`，挂 `.wv-badge` 类）：
  形如 `🔖 R6 · 10-05 · 4e9c6c4d`，放在顶部栏**最右列**。顶部栏**常驻、不随 Tab 切换**
  ⇒ 视觉上即"界面右上角"，且**无需 `position: fixed`**，天然避开遮挡内容的老问题。
  悬停 `title` 给完整口径：R 号 + 标题 + 日期 + 完整指纹 + 关键文件最晚修改 + 编号锚点。
- 「⚙ 设置 → 关于」补一行**版本明细**（徽标一行放不下 R 号以外的信息）。
- `CHANGELOG.md` 全部小节补上 R 号标题，并在文件头写明编号口径与维护纪律。

### 设计依据（Notes）
- 🔴 **R 号与代码指纹必须同时显示，二者不可互相替代**：
  | 显示项 | 回答的问题 | 维护方式 |
  |---|---|---|
  | `R6` | 这是**哪一批**改动（语义） | 人工维护 |
  | `4e9c6c4d` | 进程里跑的**到底是不是**这份代码 | 自动（按关键文件 mtime） |
  改了代码忘重启时 **R 号不变、指纹与磁盘不一致** ⇒ **只看 R 号会误以为"已生效"**
  （2026-09-28「图上有、推送没有」事故正是此形态）。
- 徽标对异常**全降级**（`version_info` 读失败 ⇒ "版本未知"；指纹取不到 ⇒ `unknown`）——
  纯展示项**绝不能把面板搞挂**。
- 维护纪律：改动时**必须同步两处** —— ① `version_info.py` 的三个常量；② 本文件顶部
  新增同号小节。漏任一处，`tests/test_version_info.py` 即红。

### 回归锁
- `tests/test_version_info.py`（17 例）：编号自洽（正整数 / ISO 日期 / 锚点不晚于当前）/
  ★**`version_info.REVISION` == 本文件最大 R 号** / 当前节标题与日期一致 /
  ★**编号连续无跳号**（防手滑写成 R9）/ 徽标文案形状 / 指纹降级不抛 /
  顶部栏渲染契约（源码级 + CSS 类存在）。
- `tests/test_panel_header.py` 新增**真渲染**断言（`AppTest`）：徽标必须**真的出现在渲染
  产物里** —— 源码级断言挡不住"函数写了却没被调用 / 被条件短路"。

---

## R5 · [2026-10-05] 运维加固：托盘退出语义 + pid 失效兜底

### 变更（Changed）
- 🔴 **托盘「退出托盘」→「退出托盘（并停止全部进程）」**（用户口径变更）。
  旧实现只退托盘自身、**不停服务**（原注释「停止是独立动作，避免误杀」）。实测后果：
  服务仍在后台跑 + `data/monitor.lock` 仍被旧监控持有 ⇒ 之后双击 `一键启动.bat`
  **被锁拒绝启动** ⇒ 用户看到「重启了却一直跑旧代码」（`code_fingerprint` 反复告警）。
  现改为：**先停光全部（看门狗 → 面板 → 图表服务 → 监控，＋ 面板轻窗口
  `panel_window.close_panel`），再退出托盘**。菜单文案同步写明后果。

### 修复（Fixed）
- 🔴 **`runtime/*.pid` 可能指向「已死 pid」** ⇒ 托盘「停止全部进程」**停不掉真进程**。
  机制：`launch_*` 在 `Popen` 之后**立刻**落 pid（`_record_pid`），而子进程若因
  **单实例锁被占**当场 `sys.exit(1)`，这个 pid 就死了（实测 `monitor.pid`=968 / 5848 已死，
  真监控 5316 / 3168 仍在跑）。旧 `stop_pid` 判「不活」即返回 False ⇒
  日志实况「停止全部：已停 看门狗、面板、图表服务」**唯独监控没停**；
  托盘还会**误报「监控未运行」**。
  - 新增 `process_ctl.find_pids_by_marker(marker, base_dir)`：按**命令行参数的 basename**
    （去 `.py`）精确匹配 —— **不做子串匹配**（否则会误杀"把 `main.py` 写进 `-c` 脚本正文"
    的诊断进程）；并要求**归属本项目**（`cwd == base` **或** exe 落在 `base` / 项目 venv 之下）。
  - `stop_pid` 目标改为 **`pid 文件（若活）` ∪ `marker 兜底扫出的全部`**；新增 `_terminate()`。
  - `tray._alive` 同步启用兜底（否则托盘状态仍误报）。
  - ⚠️ 排查中发现：**`pythonw.exe` 跳板的 `cwd` 是 `%TEMP%`**（不是项目根），且 venv 经
    junction 落在 `G://Mig//venvs//...`（`base` 之外）⇒ 只按 `cwd` 过滤会**漏掉跳板**、
    留下半个进程。最终判据＝`cwd==base` **或** `exe` 在 `base`/项目 venv 之下。

### 实测
- 四组服务均能**成对扫到**（venv 跳板 + 真实解释器）：
  monitor`[3168,12284]` · chartapi`[5756,14644]` · panel`[1144,4960]` · watchdog`[3568,10744]`。
- 停掉旧监控后，看门狗在 ~30s 内自动拉起新监控，日志打出
  `代码指纹: 4e9c6c4dd691`（＝磁盘指纹）⇒ 全栈换新。
- 佐证：`data/segpoints/BTCUSDT_15m_kb.json` 19:00:53 重算，**段二卖 14 → 2**。

### 回归锁
- `tests/test_startup_silent_tray.py`：原「退出托盘 ≠ 停止服务」用例**按新口径改写**
  （`test_quit_stops_all_services_then_exits`），并新增 3 条 —— 兜底扫描**排除自身** /
  **不做子串匹配** / **pid 文件失效时仍能停掉真进程**。
  ⚠️ 测试内必须打桩 `tray._panel_window`，否则 `_stop_all` 会**真把用户的面板窗口关掉**。

### 备注（Notes）
- 顺手清掉 `process_ctl.py` / `tray.py` / `tests/test_startup_silent_tray.py` 的 8 条**既有**
  ruff 告警（SIM105/SIM102/W291/C416/C420），三文件全绿。
- 文档：`docs/memory/20-运维与启动.md` 新增 §1.4b「托盘的两个停止入口」+ 排查表两行。

---

## R4 · [2026-10-05] 段二类买卖点收窄（A + B）

### 新增（Added）
- **`SEG_BP2_SAME_ZS_ONCE`（默认 True）**：**同一中枢内二类点只报一次**（对齐一类点早就有的
  `_seg1_state` 闸）。同中枢 + 换锚定段时，仅当**回调段极值更极端**（二卖看更高点、
  二买看更低点）才放行；换新中枢则重置。⚠️ **同一锚定段重复查询一律放行**（幂等）——
  `panels.data` 回放与 `main.py` 实时链路每根各查一次，闸门若在第二次翻脸会出现
  「同一根 K 线两种结论」。实现：引擎 `_seg2_state`（与 `_seg1_state` 同构）。
- **`SEG_BP2_REQUIRE_SEG1_EXIST`（默认 True）**：**该中枢下从未报出同类一类点 ⇒ 二类不成立**。
  用户原话「二卖必须要以一卖为前提」的**字面读法**；与既有的
  `SEG_BP2_REQUIRE_SEG1_ALIVE`（「存在但已作废」）互补，管的是「**根本不存在**」。
  两种"查不到"必须区分：引擎**没有该表**（`__new__` 直构替身）⇒ **不否决**；
  有表但**无该中枢记录** ⇒ **否决**。实现：`second_point(seg1_exist_fn=...)` +
  引擎 `_seg1_exist_for_zs`。
- `segment_points.SegPointResult.zs_start_dt`：**中枢稳定标识**（＝中枢首段 `start_dt`，
  与引擎 `_zs_identity` 同算法）。🔴 **不可**用 `zs_zd/zs_zg` 当键——箱体可能被重绘。

### 修复（Fixed）
- 🔴 **二类点从来没有「同中枢不重报」闸** ⇒ 实测（实时 5000 根 BTCUSDT 15m）
  **同一个中枢 `[77164.06, 77504.01]` 被反复报出 72 次二卖**，图上最终留下 **14 个**标记
  （全部 broken），同锚定段还能堆多条（靠既有「作废重报」追加）。
  ⚠️ 既有的 `SEG_BP2_REQUIRE_SEG1_ALIVE` **拦不住**：它是「一卖**已报出且当前被穿越**」的
  **否决**条件，不是**去重**；该中枢没报过一卖时它返回 False（不否决）⇒ 照样报。

### 实测（实时 5000 根 BTCUSDT 15m，生产口径 `refined`）
| 口径 | 总点 | **二卖** | 二买 | 一卖 | 三类 |
|---|---|---|---|---|---|
| **A+B（新默认）** | 31 | **2** | 0 | 7 | 22 |
| 只开 A | 40 | 6 | 5 | 7 | 22 |
| 只开 B | 31 | **2** | 0 | 7 | 22 |
| 都关（旧） | 50 | **14** | 7 | 7 | 22 |
- ⇒ **一卖、三类在所有档位完全不变**（只约束第二类，符合设计）。
- ⚠️ **已知副作用**：该窗口**一买 = 0**（无底背驰）⇒ B 开启后**二买全部归零**（7→0）。
  这是 B 的**必然结果**（前提不存在），非 bug，已报用户知悉。

### 回归锁
- 新增 `tests/test_seg2_dedup_and_exist.py`（18 例）：B 纯函数层（含异常不否决、与
  `seg1_broken_fn` 独立性、三类不受影响）/ B 引擎层（无表不否决、空表否决、换中枢）/
  A 同中枢去重（首报放行 / 同极端拦截 / 更极端放行 / 换中枢 / **幂等** / 开关关回退 /
  三类不受牵连）。

### 备注（Notes）
- `.env` 同步两个开关 =1；**改完须重启进程才生效**。
- 顺手修正 `docs/00-规范与口径/段级买卖点实现方案_2026-09-19.md` 的 **4 处过期表述**
  （价位列仍写"取极值"、二类行缺新门、"只认已确认段"、已知限制说"滞后/图表未做"），
  并新增 **§2.3「与中枢级别的关联」**（判定只用段中枢这一层；`upgraded` 标记与高级别
  中枢层**都不参与判定**，后者只喂共振角标）。

---

## R3 · [2026-10-04] 段背驰「中枢连接段」口径（治本）

### 新增（Added）
- **`SEG_SEG_CONNECTION`（默认 True，生产口径）**：段背驰的「离开段」改取**中枢连接段**。
  用户口径原话：「进入段应该是中枢A的离开段的起点到中枢A的下一个中枢B的进入段终点的
  全距离，不管中间有多少段，全部算成是进入段……我们给这种结构起个新的名字叫
  **中枢连接段**，背驰应该是中枢连接段 vs 中枢的离开段。」
  - 连接段(A→B) ＝ `[A.leave_idx .. B.enter_idx]` 的**全部段，不分方向、一段不落**；
  - **力度＝整块区间**：把连接段当一个整体段，按其方向过滤 MACD 柱累加（含反向段内部的同向柱）；
  - **不等第三个中枢**（"错报总比滞后好"）：无相邻中枢对 ⇒ 从末中枢的确定离开段起
    **持续吸收**到最后一个可用段；
  - **不做"连接段 vs 连接段"**：那需 ≥3 个中枢 ⇒ 双中枢趋势背驰永远识别不出（已否决）。
- **`segment_zs.connection_span(zss, j)` / `connection_segments(...)`**：连接段区间的
  **单一来源**纯函数（`[zss[j].leave_idx, zss[j+1].enter_idx]`）。
- **`ChanlunEngine._make_connection_seg(...)`**：多段合并成鸭子类型替身，零改动复用
  `_seg_macd_area` / `_seg_tail_area` / `_seg_volume` / `_seg_div_level` / 形态门
  / `segment_points.first_point` 的全部下游口径。
- **`ChanlunEngine._seg_connection_leave(...)`**：两情形构造（相邻中枢对走完 / 未形成则持续吸收）。
- 回归锁 `tests/test_seg_connection.py`（26 例）：`connection_span` 边界与退化 /
  ★`end_px` 取侧 / 构造失败必须回退 / 两情形 / 三开关默认与互相独立性 / 整块力度口径。

### 修复（Fixed）
- 🔴 **`end_px` 取错侧**（连接段替身）：原实现取 `last.end_px`（末段端点价），但连接段是
  **多段合并体**，其组成段方向交替（实测 `[10..16]`＝UDUDUDU、`[64..69]`＝UDUDUD），
  末段自己朝哪一侧**与连接段方向无关** ⇒ 5 个连接段里 **3 个取错**（如 `中枢[3]→[4]`
  dir=up 但 end_px=77504.01 < high 79890.00，差 2400）。改为取**方向侧的全区间极值**。
  影响面：`end_px` 是**信号锚定价位**（图上标记价、`point_broken` 破位基准）⇒ 取错侧会让
  "作废"提前/滞后触发；形态门用 `high/low`、力度用 `bi_indices` 故**矩阵计数未暴露**该缺陷。
- 🔴 **构造不出连接段时不得判"无信号"，必须回退旧口径**：翻默认当天
  `test_segment_divergence.py::test_enter_segment_skips_break_kind` 立刻变红 ——
  替身 `SegmentZS(...)` 不给 `leave_idx`（＝None）。若不回退：① 历史"单中枢+替身"
  用例集体变红；② 真实场景里"中枢尚未离开"会被误判成"无背驰"⇒ **漏报**，比旧行为更差。
  语义：**连接段是增强、不是替代**。

### 实测（BTCUSDT 末 5000 根 15m，三开关矩阵）
| GGDD | REF_ALL | CONN | 卖(顶) | 买(底) |
|---|---|---|---|---|
| F | F | F | 62 | 58 |
| F | F | **T** | **49** | **92** |
| F | T | F | 31 | 58 |
| F | T | **T** | **49** | **92** |
| T | F | F | 31 | 58 |
| T | F | **T** | **49** | **92** |
| T | T | F | 0 | 58 |
| T | T | **T** | **49** | **92** |
- `CONN=True` 三行**数值完全相同**（恒 49/92）⇒ 印证「形态① gg/dd」与「形态② 参照集」
  在连接段模式下**恒通过**（连接段 `high/low` 已是整块区间极值）。
- **段一卖 62→49（−21%）、段一买 58→92（+59%）** —— 买侧反而**增加**：连接段完整后
  不再误判"力度衰竭"，更多真实底背驰被识别。
- 连接段区间实测：中枢[0]→[1] 跨 **7 段**、[4]→[5] 跨 **6 段**；[1]→[2]/[2]→[3]/[3]→[4]
  退化为**单段**（离开段兼任进入段）。

### 备注（Notes）
- `.env` 同步 `SEG_SEG_CONNECTION=1`；`SEG_SEG_BREAK_USE_GGDD` / `SEG_SEG_REF_ALL_DIRS`
  **保留默认 True**（非连接段路径的护栏，且各自修的是独立缺陷）。**改完须重启面板/chartapi
  才生效**（常驻进程仍载旧代码）。
- ⚠️ `leave_provisional` 语义未变；生产 `SEG_MODE=race` 下末段恒为虚线段 ⇒
  情形 2 的连接段几乎都是暂定的（即时性优先，**有意为之**）。
- **★ 即时性保证实证**（用户 2026-10-04 确认「虚拟段参与离开段的判断，也要参与背驰力度的
  判断，这是必然的，这是即时性的保证」）：BTC 末 5000 根逐根统计 —— 两种门槛下
  **"虚拟段作离开段"占比都是 100%**（旧口径 58/58、**新口径 141/141**）⇒ 新口径不但
  保住该保证，还把可用样本翻倍。回归锁 `test_seg_connection.py` 新增两例
  （活段必被吸收 + 事后模式反例）。
- **测试修复**：`test_seg_point_trigger.py::test_leave_seg_may_be_provisional_when_tentative_on`
  的夹具（09-08~09-25 上涨段，1600 根）在新门槛下段背驰 **31→0** ⇒ 契约样本消失而红。
  该用例锁的是「虚拟段能否当离开段」这条**与门槛正交的独立契约** ⇒ 改为**用例内显式关闭**
  三个新门槛取样本（`monkeypatch`，自动还原），契约与新门槛**分开测**。

---

## R2 · [2026-10-04] 段二类买卖点前提门（一类有效性）

### 新增（Added）
- **`SEG_BP2_REQUIRE_SEG1_ALIVE`（默认 True）**：二类买卖点**必须以一类的有效性为前提**。
  用户口径原话：「二卖必须要以一卖为前提，加入限定，如果一类买卖点被作废了，同一个中枢的
  二类买卖点也不允许成立，直到下一个中枢刷新。但三类买卖点不受影响。」
  - 「同一个中枢」＝**一类候选/二类候选各自所属的那个中枢**（`_zs_before(候选段)` 同口径）；
  - 「作废」＝二类产出那一刻一类**当前**处于 broken 态（两态、可恢复，非 ever-broken）；
  - **只约束第二类**：一买/一卖、三买/三卖**不受影响**。
  - 实现：`segment_points.second_point(seg1_broken_fn=...)` 形态门后新前提门；
    引擎 `chanlun_engine._seg1_broken_for_zs` 提供回调，`_seg_points_impl` 注入（仅第二类）。
- 新增引擎状态 `_seg1_by_zs`：**按中枢分桶**登记已报出的一类点锚定价位，供前提门查询。
- 回归锁 `tests/test_seg2_require_seg1_alive.py`（14 例）：纯函数钩子 / 三步判据 /
  换中枢不否决 / 两类态可逆 / 三类不受影响 / 开关语义 / **按中枢分桶**（防单记录覆盖）。

### 修复（Fixed）
- **前提门若用 `_seg1_state`（末段中枢键）会恒不触发**：该表键是 `zss[-1]`，与二类候选的
  `_zs_before(候选段)` 口径不同 —— 实测（BTCUSDT 15m 离线 5000 根）**0/97 命中**，
  门形同装饰。改用按中枢分桶的 `_seg1_by_zs` 后生效。
- **`_invalidate_bi_dependent_caches` 补入 `_seg1_state` / `_seg1_by_zs`**（2026-10-02 审查
  C-7 同源项）：热切笔引擎后旧口径的登记残留会让前提门按旧结构误判。

### 实测（真实数据，生产口径 `BI_ENGINE=refined`、⑤开、`segment_formed`）
| 标的/窗口（末 5000 根 15m） | `seg_sell2` OFF→ON | `seg_buy2` OFF→ON |
|---|---|---|
| BTCUSDT（至 2026-09-30） | **6 → 2**（−4） | 9 → 8（−1） |
| ETHUSDT（至 2026-09-30） | 27 → 26（−1） | 0 → 0 |
| BNBUSDT（至 2026-09-30） | 16 → 15（−1） | 0 → 0 |
BTC 的 4 个被移除点**正是尾段（09-23/09-26/09-28/09-30）密集喷发**那批（对应用户贴图报障）；
ETH/BNB 几乎不动 ⇒ 门是**精准手术刀**，不做无差别削减。其余四类点数**零变化**。

### 备注（Notes）
- `.env` 同步 `SEG_BP2_REQUIRE_SEG1_ALIVE=1`；**改完须重启面板/chartapi 才生效**（常驻进程仍载旧代码）。
- 回归：`pytest tests -k "seg or chanlun_engine or point"` **506 passed / 2 skipped / 0 failed**。

---

## R1 · [2026-10-03] 测试套件修复

### 修复（Fixed）
- **`scripts/memory_audit.py` 在 Windows GBK 控制台崩溃**：报告文案含 ✅/🔴/⚠️/❌，`print`
  触发 `UnicodeEncodeError` 使进程以退出码 1 崩溃，连带 `test_memory_facts::test_cli_exit_code_matches_audit`
  （CLI 退出码契约）假失败。修复：`main()` 起始 `sys.stdout/stderr.reconfigure(encoding="utf-8",
  errors="replace")`。既是测试修复，也是真实跨平台健壮性修复。
- **`tests/test_chartapi_no_streamlit.py` 跨用例泄漏 `sys.modules`**：该文件为验证「无 streamlit
  也能导入」用 `_purge()` 删掉 `sys.modules` 里的 `streamlit/panels/chartapi/segpoint_replay` 且
  从不还原，导致同进程后续 `test_panel_header` 的 `AppTest` 拿到被重新导入、与其模块顶部已绑定的
  `AppTest/panels` **不同的 streamlit 实例** → `ScriptRunContext/ThreadState` 对不上 → 抬头渲染中断、
  `panel_header` 在整套里假失败（单跑却过）。修复：加 autouse fixture，用例前后快照并还原这些模块。
- 结果：`pytest tests -m "not network"`（CI 门禁）恢复 100% 绿、0 失败。
  提交：`5e38139`。

### 经验沉淀（Lessons）
1. **测试隔离 > 测试断言**：一个用例改全局（`sys.modules`、`os.environ`、单例、缓存）却不清理，
   会让**别的**用例假失败——症状是"单跑过、整套挂"。定位法：按收集顺序**二分**前置用例
   （本次从 900+ 用例里二分定位到 `test_chartapi_no_streamlit` 一个文件）。凡是动过进程级全局的
   用例，必须 try/finally 或 fixture 还原。
2. **Streamlit `AppTest` 依赖 `sys.modules['streamlit']` 的实例一致性**：purge 后重新 import 会产生
   第二个 streamlit 实例，其 `contextvars`（`_thread_state`）与旧实例的 `AppTest` 不互通 →
   `ThreadState.get()` 抛 `LookupError`。测 UI 无关代码时，别把 streamlit 从 `sys.modules` 删干净不还原。
3. **Windows 码页是隐性炸弹**：任何往 stdout/stderr 打印非 ASCII（emoji/中文）的**脚本/CLI**，
   入口都应 `reconfigure(encoding="utf-8", errors="replace")`，否则 GBK 终端下直接崩，且崩在
   CI/测试里表现为"退出码不对"这种难懂的假错。
4. **管道会掩盖命令退出码**：`ruff check . | tail` 判的是 `tail` 的退出码，不是 ruff 的——
   据此误判过"ruff 全绿"。核门禁要 `ruff check .; echo $?` 或 `&&` 串联，别接管道看尾巴。
5. **联网用例要显式隔离**：`@pytest.mark.network` + 默认门禁 `-m "not network"` 是对的；本地跑
   裸 `pytest tests` 会把联网用例（真拉行情、慢、易超时）也带进来，看着像"失败"实为跑错门禁。

### 已知遗留（非本次范围）
- ~~`ruff check .` 仍有 16 项 pre-existing `SIM` 告警~~ **已清**（同日 `ef4f581`）：`scripts/` 里
  6× `SIM115`（裸 `open()` 改 `with`/`_read_text` 助手）+ 10× `B023`（闭包把循环变量绑成关键字
  默认参，同迭代内调用、不改行为）。现 `ruff check .` 全绿。

## R95 · [2026-12-12] 时间分层架构（段划分主线收口）

### 架构（用户拍板）
- **过去的走势 vs 当下的走势分开理解**：
  · 确认段（过去）= strict 特征序列，正确性第一，可回溯；
  · 虚拟段（当下）= race 三笔成段 + anchor_extreme 钳极值，及时性第一；
  · 两者通过 seg_list 分层自然联动（背驰进入段取确认段、离开段取虚拟段）。

### 实现
- `segment.derive_layered`：确认段 strict + 虚拟段 race 拼接；
- `config.SEG_LAYERED`（默认 0）+ 引擎 `seg_layered` 实例级覆盖；
- 买卖点回溯：锚定段被 strict 重划 → 作废（voided=1）+ 异步 strict 回放对账标回溯（traceback=1）；
- `storage` migration v21：signals 加 `voided`/`traceback` 两列；
- 测试：`test_traceback.py` 端到端 + v20→v21 断言更新。

### 验证
- 分层后非极值段 22~35 → 0~4，虚拟段非极值恒 0，末段滞后 0（及时）；
- 买卖点回溯：报出 16 → 作废 8 → 回溯标记 3；
- pytest / CI 全绿。

### 上线
- 生产已切 `SEG_LAYERED=1`；版本 1.11.52-r95。

## R96 · [2026-12-12] 修复：图表加载卡住（q 作用域 bug）

### 报障
K线已画出，但一直停在"正在拉取 …"加载界面，MACD/笔/段/买卖点标记全不显示。

### 根因
R92 把段点（segpoints）改成"首屏异步补拉"时，异步补拉代码引用了 `q` 变量，
而 `q` 是 `const` 声明在 `try` 块内的（作用域只到 try 块结束）。异步补拉在 try 块
**外**执行 → `ReferenceError: q is not defined`，load 函数在 `candle.setData`（K线）
之后、`applyLayers`/`updateMacd`/`hideMsg` 之前中断：
- K线画了（在异常点之前）；
- MACD/标记没画、loading 不消失（在异常点之后）。

该 bug 自 R92 起存在，R95 切分层后用户首次打开图表页暴露。

### 修复
- `q` 提升到 `try` 块外声明（与 `let kl, st, ...` 同级）；
- 构建标记 `20261212a`，`chart.js?v=20261212a`（缓存破坏，强制 App 加载新 JS）。

### 验证
- jsdom 喂真实 ZECUSDT 分层数据跑 load 全流程：修复前 `ReferenceError: q is not defined`，
  修复后 `chartmsg class= hide`（loading 正常隐藏）；
- 版本 1.11.53-r96。

## R97 · [2026-12-12] 段划分重写：71/67/78 课完整终结状态机

### 背景（用户点破）
> 向上段1、向下段2，向上笔 a 破坏段2起点（a 包含段2全部范围）。
> a 属于段2？还是按"包含段2全部成为段1延续"处理？

原文 71 课：**a 是「中间地带」，既不属于段2的特征序列，也不属于段1**。
系统旧实现把 a 塞进段2的特征序列做包含 — 违反「左右不跨界」，是此前所有
补丁（判据C / 端点锚定 / 假顶回补）的总根。

### 重写内容（照 chan-lun `xd.py` 的 `_segment_end` / `_candidate_end`）

新增四个纯函数（`segment.py`）：

| 函数 | 原文 | 内容 |
|---|---|---|
| `_eigen_append_std` | 67课 | 特征序列**顺序**包含，方向**动态**（跟随元素走势，非固定段方向） |
| `_has_fx_elem` | 67课 | 三元素顶/底分型判定 |
| `_candidate_end` | 71课两种情况 + 78课逆时间传递 | 假设转折点是否成立 |
| `_scan_termination_fx79` | 67/71/78课 | 扫描段终结（破坏笔分界 + 左右不跨界） |

四条原文要求：
1. **破坏笔分界**：`left = features[-1]`（转折点前最后一个标准特征元素），
   从破坏笔起重新累积 `right`；
2. **情况一**（无缺口）：右特征序列转向 + 破第一笔结束位置 → 段终结；
3. **情况二**（有缺口）：第二特征序列出现反向分型 → 段终结；
4. **逆时间传递**（78课）：后继段破坏本段时可同时确认（递归深度 ≤3）。

### 分层架构配套
- `derive_layered` 边界间隙修复：strict 确认段末笔 → race 虚拟段首笔的 1~2 笔空档，
  延长最后确认段吸收；交界价格/时间强制对齐。

### 验证

| 指标 | 旧 race | 新状态机 |
|---|---|---|
| 段数（BTC 4h） | 77 | **52** |
| 「古怪线段」（段内极值超端点） | 22 | **2** |
| 中间孤儿笔 | 0 | **0** |
| 首尾价不连续 | 0 | **0** |
| 偶数笔段 | 0 | **0** |

41 数据集回测：信号 238→152（-36%），成功率 12.2%→9.2%，
平均净收益 -0.4%→-0.5%，**最大回撤 79.4%→63.9%**。
段划分结构正确性大幅提升，买卖点负期望与段划分无关（独立问题）。

### 上线
生产 `SEG_LAYERED=1`（确认段=新状态机，虚拟段=race 及时），版本 1.11.54-r97。

### R97 补丁（2026-12-12 20:00）：段起点击穿兜底

**发现**：用当前实时数据（BTC 15m 4999 根，2026-10-21~12-12）跑新状态机，
只产出 **1 个 provisional 段** —— 因为首段顶就在第一笔（bi0 高 84876），
特征序列无法形成顶分型；随后价格跌破段起点（bi7 起 gate 全部失败），
`_candidate_end` 再无候选 → 整段行情被吞成一个活段。

**根因**：`_candidate_end` 的前置检查 `first.high <= left.high → None` 在
「顶就在第一个反向笔」时必然拒绝（缺 e0 元素，凑不出三分型）。

**修复**（78 课「线段被线段破坏」的落地，非补丁）：
`_scan_termination_fx79` 在 `endings` 为空时兜底 —— 若反向笔起点已越过段起点
（gate 失败）且段已成 ≥3 笔，则段终结于**段内同向极值笔**，返回 `("destroy", i)`。
缠论语义：上涨段被后续下跌跌破起点，说明它更早之前已结束，终结于其最高点。

**验证（当前实时数据）**：

| 数据集 | race | 新状态机 |
|---|---|---|
| BTC 15m | 78 段 / broadening 27 | **50 段 / broadening 3** |
| BTC 4h | - | 56 段 / broadening 2 |
| ETH 15m | - | 60 段 / broadening 5 |
| HYPE 15m | - | 54 段 / broadening 5 |
| ZEC 15m | - | 60 段 / broadening 3 |
| SOXL 15m | - | 43 段 / broadening 7 |

中间孤儿 0 / 首尾价不连续 0（全部数据集）。

**另发现**：`scripts/qjt_backtest._load_bars` 返回的是**陈旧数据**
（BTC 15m 末根 2026-11-15，比实时晚近一个月），此前 A/B 用的是陈旧数据。
以 `chartapi.service.get_bars` 为准。

### R97 补丁2（2026-12-12 23:30）：原文回归用例

新增 `tests/test_seg_original_text.py`（8 项，脱网纯函数）：

| 用例 | 原文 | 验证点 |
|---|---|---|
| `test_81_rule_5_above_7_is_three_segments` | 81 课 | 5>7 → 三段 |
| `test_81_rule_5_below_7_is_one_segment` | 81 课 | 5<7 → 一段 |
| `test_81_rule_5_equal_7_is_one_segment` | 81 课 | 5=7 → 一段 |
| `test_71_middle_zone_third_pen_breaks_extreme_forms_new_segment` | 71 课 | 第三笔破第一笔极值 → 新段成立 |
| `test_71_middle_zone_third_pen_not_breaking_extreme_keeps_old_segment` | 71 课 | 第三笔未破 → 旧段延续 |
| `test_78_odd_segment_endpoint_not_internal_extreme` | 78 课 | 古怪线段（BTC 15m 段38 真实笔序列） |
| `test_69_completed_segments_never_revised` ×2 | 69 课 | 已完成段不可推翻（截断重算逐字一致） |

### R97 补丁3：确认「已完成的段不可推翻」（69 课）

原文（69 课《月线分段与上海大势分析、预判》）：
> 「这样分型是否随时可以修改？答案是否定的。**一旦图形完成，就不可能修改了。
>   分型可修改，证明图形还没有完成。**」

因此 78 课的「线段破坏可逆时间传递」是**校验规则**（违反即说明当时划错），
不是「允许事后修订已完成段」的授权。**当前实现已符合，无需改代码**；
分层架构的「确认段不可改 / 虚拟段可改」正好对应原文的「图形完成 / 未完成」。

## R98 · [2026-12-13] 审计修复 P1/P2/P3

### P1：第 2 层与第 3 层高等级中枢完全相同（缺陷，已修）
- **现象**：`high_level_zs_list`(L2) 与 `higher_level_zs_list`(L3) 返回同一时间、同一箱体的中枢；
- **原文依据（第 20 课「走势级别延续定理二」）**：
  「更大级别缠中说禅走势中枢产生，当且仅当围绕**连续两个同级别**缠中说禅走势中枢
    产生的波动区间产生重叠。」⇒ 第 N+1 层只能来自 ≥2 个第 N 层中枢；
- **根因**：L3 用「禁用同级合并的原始单位（l2_raw）」做升层输入 —— 那些单位其实就是
  L2 本体，等于把同级合并在两层各做一次，`SEG_HIGH_MERGE_SAME_LEVEL=1` 时两边得到同一个包络；
- **修复**：`_promote_layers(l2, ...)`（改由 L2 扩展），删除 `l2_raw` 分支；
- **验证**：merge=True → L2=1 / L3=**0**（1 个中枢不能扩展，符合定理二）；
  merge=False → L2=2 / L3=**1**（两个重叠 → 扩展，符合定理二）。

### P2：`trendsHigh` 恒为空（非缺陷，已澄清）
- **原文依据（第 17 课中枢定义）**：中枢「被至少**三个**连续次级别走势类型所重叠」；
- 该字段要求 ≥3 个**已完成**走势类型，当前各标的最多 2 个 ⇒ 为空是正常结果；
- 该字段已被 `trendsByLevel` 取代，且前端从未用于渲染 ⇒ 移除前端死数据，文档澄清。

### P3：`qjt_backtest._load_bars` 缓存永不失效（缺陷，已修）
- **现象**：磁盘缓存命中后直接返回，实测末根比实时晚近一个月，
  导致段划分 A/B 全部跑在陈旧数据上；
- **修复**：新增 `QJT_CACHE_MAX_AGE_HOURS`（默认 6h）+ 末根 K 线新鲜度双重判据；
- **验证**：修复后返回 2026-10-21 ~ **2026-12-12**，与 chartapi 实时快照末根完全一致。

### 其它
- 行为约束写入 `/root/workspace/AGENTS.md` 第九节「缠论技术定义的原教旨约束」（最高优先级）；
- chart.js → `20261213a`；版本 1.11.55-r98。

## R99 · [2026-12-13] 同级别分解看图模式（38/39 课）

### 口径（用户 2026-12-13 拍板）
- 操作级别 = 段中枢级别，**次级别 = 段**；
- **与非级别分解并存、可切换**；
- **只做看图分析**，预警系统买卖点**保持原非同级别分解模式不变**。

### 原文依据
- 38 课：「在这种同级别的分解中，是**不需要中枢延伸或扩展的概念**的……只要三段……
  有价格区间的重合就构成中枢」；「**允许盘整+盘整**」；「同级别分解具有**唯一性**」。
- 39 课：「把 a 定义为 A0，则 Ai 与 Ai+2 之间就可以不断地比较力度，用盘整背驰的方法决定买卖点。」
- 20 课定理二：后 DD > 前 GG = 上涨及其延续（用于判定趋势位移）。

### 实现
| 层 | 内容 |
|---|---|
| 新模块 | `same_level.py`：`build_units`（三段重叠即锁定、不延伸、段不重复使用）/ `build_trends`（盘整=1中枢，趋势=≥2同向）/ `decompose` |
| API | `/api/structures?...&sameLevel=1` → 返回 `sameLevel {units, gaps, trends}`；默认不返回（不加重常规请求） |
| 前端 | 设置面板新增「中枢口径」两个 chip：非同级别分解 / 同级别分解；同级别视图用绿色实线框画单元，连接段留空 |
| 预警 | **完全未改** —— `segment_points`/`segment_zs` 仍走非同级别分解 |

### 验证（BTCUSDT 4h）
- 段 55 → 同级别中枢 **17** 个、连接段 **3** 处、走势类型 **17** 个；
- 6 个标的一致：中枢数 ≈ 段数/3，连接段 2~5 处；
- 走势类型当前多为「盘整」——因为相邻 3 段单元波动区间普遍重叠（20 课定理二下
  即为「形成更大级别中枢」），这是数据性质，不是缺陷。

### 回归用例
`tests/test_same_level.py` 9 项：三段重叠成中枢 / 不延伸 / 段不重复使用 /
无重叠记连接段 / 盘整+盘整不合并 / 上涨趋势 / 下跌趋势 / 末项 forming / 唯一性。

## R100 · [2026-12-13] 39 课「Ai vs Ai+2 比力度」看图标注

### 原文依据（第 39 课，逐字）
> 「把 a 定义为 A0，则 **Ai 与 Ai+2 之间**就可以不断地比较力度，用**盘整背驰**的方法决定买卖点。」
> 「只要盘整背驰，就在 **i+2 为偶数时卖出、为奇数时买入**。」
> 「想考虑 a+A 是向上的情况，显然，**Ai 当 i 为奇数时是向下的，为偶数时是向上的**。」

### 实现
| 层 | 内容 |
|---|---|
| 力度口径 | **MACD 同向柱面积**（盘整背驰的力度判据，第 24/27 课）；新增 `ChanlunEngine.seg_macd_area(seg)`，按段覆盖区间累加同向柱（不能把成员笔面积相加——每笔按自身方向取柱） |
| 比较 | `same_level.build_force_compare(segs, area_fn)`：对每条 i，比较 Ai 与 Ai+2（必然同向）；`diverged = area_j < area_i` |
| 买卖方向 | 向上段盘整背驰 → 卖；向下段 → 买（原文用奇偶表述，因 a+A 向上时偶数段必然向上；向下情形原文未展开，此处按方向镜像） |
| API | `sameLevel.force`（含 `basis` 字段标明用的是 macd 还是 amplitude 回退） |
| 前端 | **只在同级别分解视图**（`zsMode==='same'`）画标注：盘整背驰点在 A_{i+2} 终点，红=卖 / 绿=买，文字 `Ai↔Aj 盘整背驰 比值·买卖`；行情状态栏显示最近 3 条比较 |
| 预警 | **一行未改** —— 该标注不产生任何信号、不入库、不推送 |

### 验证（BTCUSDT 4h）
- 段 55 → 比较 **53** 条，盘整背驰 **28** 条（买 16 / 卖 12）；
- 前后同向段判别正确（A0↔A2 均 up、A1↔A3 均 down）；
- 回归用例：`tests/test_same_level.py` 追加 6 项（隔段同向 / 奇偶↔方向 / 背驰判定 /
  非背驰 / 买卖方向 / amplitude 回退标记）。

### 待用户确认（原文未展开）
向下情形（a+A 向下）时「i+2 奇数卖出、偶数买入」是否成立 —— 原文只写了一种情况。
当前按「段方向」定买卖（向上段背驰→卖，向下段背驰→买），与原文在向上情形下完全一致。

## R101 · [2026-12-13] 9 段升级枢「口径 A」：高级别箱体按 3 子中枢重叠

### 用户提出的关键问题
> 「口径 A 的关键在于有没有纳入离开段和进入段……缠论原文指示的升级有没有包含
>   进入段离开段？你需要研究清楚」
> 「关键问题在于升级后的中枢范围，如何判断九段升级后的 gg/dd 和 zd/zg」

### 原文研究结论
1. **进入段 / 离开段不属于中枢本体** —— 33 课：「在 a+A+b+B+c 的走势系列类型里，
   **a 和 c 并不是必然存在的**……整个走势就可以简化为**两个孤零零的中枢**。」
2. **9 段 = 3 本体 + 6 延伸** —— 33 课：「一旦出现 **6 段的延伸**，**加上形成中枢
   本身那三段**，就构成更大级别的中枢了。」
3. **代码实测符合** —— BTC 4h ZS2：本体 (5,6,7)=3 段 + 延伸 (8,9,12,13,14,15)=6 段
   = 9 段；进入段 4、离开段 16 **都在成员外**。
4. **升级箱体口径** —— 33 课「每 3 段构成一个 5 分钟的中枢」+ 17 课「至少三个连续
   次级别走势类型重叠的部分」⇒ hl_zd = max(3 子中枢 ZD)，hl_zg = min(3 子中枢 ZG)。

### 用户 2026-12-13 拍板（Q1/Q2/Q3 全部认可）
- **Q1** 高级别 ZG/ZD = max(子ZD) / min(子ZG)；GG/DD = min(子DD) / max(子GG)
- **Q2** 3 个子中枢无公共重叠 ⇒ **不认定升级**（`upgraded=False`）
- **Q3** 升级后按高级别层继续延伸（后续阶段实施）

### 实现
| 层 | 内容 |
|---|---|
| 新函数 | `segment_zs.upgrade_box(segments, zs)` — 按成员**真实顺序**每 3 个一组（实测成员下标不连续，5,6,7,8,9,12,13,14,15）；只用**前 3 组**（延伸超 5 段即锁定） |
| `SegmentZS` | 新增 `hl_zd` / `hl_zg` 字段（高级别箱体，未升级为 None） |
| `derive_segment_zs_v2` | `n_seg ≥ 9` 时计算口径 A；**无公共重叠 → `upgraded=False`** |
| API | `segZs[].hlZd` / `hlZg` |
| 回归用例 | `tests/test_same_level.py` +4 项（3 子中枢重叠 / 无重叠→None / 只用前 3 组 / 不足 9 段） |

### 效果（BTCUSDT 4h ZS2 n=9）
```
本级别箱体 [92034, 102724]  宽 10691（最初三段重叠）
高级别箱体 [101383, 102724] 宽 1341（3 个子中枢重叠）
→ 箱体收窄 8 倍，回到 17 课「重叠部分」的定义
```

### 不认定升级的实测案例
| 数据 | n | 原因 |
|---|---|---|
| ZECUSDT 15m ZS4 | 20 | 子中枢 1/2/3 无公共重叠（742.0 > 734.8） |

## R102 · [2026-12-13] Q3：升级枢在高级别层延伸 / 超长截断 + 开新中枢

### 用户 2026-12-13 拍板
- Q3：升级后按高级别层继续延伸；不触及高级别箱体 → 高级别中枢结束，后续开新本级别中枢
- 关于虚拟段（D2）：**不用关**。虚拟段可以成枢；当虚拟段变成确认段后又不成枢了，
  该中枢可以取消 —— 现状已满足（中枢缓存随段变化失效、整表重算，未成立的自然消失）。

### 实现
| 函数 | 作用 |
|---|---|
| `segment_zs.advanced_keep_count(zs, segments, upgrade_at)` | 前 9 段锁定；第 10 段起**每 3 段一个高级别单位**（33 课「每 3 段构成一个 5 分钟的中枢」），该单位 `[min low, max high]` 与 `[hl_zd, hl_zg]` 有重叠 → 并入，否则截止 |
| `segment_zs._truncate_zs(zs, segments, keep)` | 截断中枢：重算 GG/DD、edt，并**同步裁剪全部角色下标**（body/extension/leave_candidates/open）后重算 `role_audit` |
| `segment_zs._apply_advanced_keep(zss, segments)` | 对超长升级枢执行截断；被释放的段 + 到下一中枢的空档用静态扫描版在**子切片**上重建中枢（Q3「开新中枢」），并重算扩张标注 |

### 效果（ZECUSDT 15m）
```
改造前：中枢 4 个，n_seg = [14, 5, 5, 20]
改造后：中枢 5 个，n_seg = [12, 5, 5, 5, 20]
        ZS1 由 14 → 12 段（高级别箱体 [1214.60, 1225.39] 只再容纳 1 组 3 段）
        释放段 15,16 + 空档段 17,18,19 → 新建 ZS2（5 段）
```

### 修掉的两个连带问题
1. 截断后 `body_indices`/`open_indices` 仍引用被释放段 → 契约测试报「角色段必须属于成员」
2. 截断后 `role_audit` 未重算 → 与 `_role_map_of` 不一致

### 回归用例
`tests/test_same_level.py` +3 项（非升级保持全部 / 组跑出箱体则截断 / 组仍触及则续接）。

### D2（虚拟段成枢）答复记录
用户原话：「不用关，虚拟段可以成枢，当虚拟段变成确认段时又不成枢了，那虚拟段成的枢可以取消，就这样」
→ 保持 `SEG_TENTATIVE_ENABLED` 不动；「取消」由中枢随段变化整表重算天然实现。

## R103 · [2026-12-13] D3 修正：走势位移判据改用 GG/DD（20 课定理二）

### 原文依据（第 20 课，逐字）
> 「在趋势里，同级别的前后缠中说禅走势中枢是**不能有任何重叠**的，这包括**任何围绕
>   走势中枢产生的任何瞬间波动之间的重叠**。」
> 中心定理二：「**后 GG < 前 DD 等价于下跌及其延续**；**后 DD > 前 GG 等价于上涨及其延续**。」

### 缺陷
`trend_type.displacement()` 用 **ZG/ZD（箱体）** 判位移。箱体比波动区间窄得多 ——
箱体错开但波动区间仍重叠时，按原文应「形成高级别中枢」（盘整），原实现却判成趋势。

### 实测（8 标的 37 个中枢）
| 项 | 修正前 | 修正后 |
|---|---|---|
| 趋势总数 | **10** | **4** |
| 虚报 | 6 个（60%） | — |
| BTCUSDT 15m | 趋势↓6（整段历史一个下跌趋势） | 盘整2 盘整3 盘整1 |
| ETHUSDT 15m | 趋势↓7 | 盘整3 盘整4 |
| HYPEUSDT 15m | 趋势↓4 | 盘整4 |

相邻中枢位移结论不一致：29 对中 19 对（66%）。

### 实现
`displacement()` 改为与引擎 `_is_same_direction_move` **同源**，统一读 `TREND_CRITERION`：
- `"ggdd"`（默认·原文最严）：后 DD > 前 GG / 后 GG < 前 DD
- `"moderate"`：后 DD > 前 ZG / 后 GG < 前 ZD
- `"box"`（旧口径）：后 ZD > 前 ZG / 后 ZG < 前 ZD（保留对照）

### 回归用例
`tests/test_same_level.py` +4 项（箱体错开但波动重叠→位移0 / 波动清空→上移 /
镜像下移 / box 档回退）。

## R104 · [2026-12-13] Q1/Q2：走势类型连接连续化 + 定理二校验

### Q2 原文核实（用户提问：定理二的「段」和分型笔段的「段」是否一致？）
> **17 课原文**：「『缠中说禅走势分解定理二』：任何级别的任何走势类型，都**至少由三段以上
>   次级别走势类型**构成。」同课又写「必须包含**三个以上的次级别运动**」。

**结论：不一致。** 定理二的「三段」= **三个次级别走势类型**（动力学单位），
不是「线段」（形态学单位）。只在「段中枢级别」这一层，本项目用**段**近似次级别走势类型。

推论：原文原理二「任何级别任何完成的走势类型，必然包含一个以上的中枢」+
「中枢 = 至少三个连续次级别走势类型重叠」⇒ 定理二自动成立。故只校验中枢个数，
不单独硬校验段数；文案改为「次级别走势类型（段近似）」。

### Q1 实现：走势类型区间回填连接段
原文（17 课走势分解定理一）：「任何级别的任何走势，都可以分解成同级别『盘整』『下跌』
与『上涨』三种走势类型的**连接**」——「连接」要求首尾相接。

- 新增 `trend_type._connect_gaps`：第 k 个走势类型起点回填为第 k-1 个的终点，
  价格区间并入连接段两端点
- `build_trend_types` 新增可选 `segments` 参数；`chartapi.serialize` 调用时传入段序列
- 修掉一个我自己引入的错误：不能用 `zs_indices`（**中枢**下标）去索引 `segments`
  （**段**下标），实测会得到离谱极值（BTC 15m T2 曾算出 low=55130 但区间错乱）

实测（BTCUSDT 15m）：
```
Q1 前：T1 10-23→11-08 | T2 11-15→12-01 | T3 12-07→12-12   ← 两处缺口
Q1 后：T1 10-23→11-08 | T2 11-08→12-01 | T3 12-01→12-12   ← 首尾相接
```

### Q3 复核结论（未实施，因原方案有误）
`composition.partition_units` 做的是「**走势单元 → 高一级别中枢**」（上一层），
**不是**「中枢 → 走势类型」（本层）。所以不能替换 `build_trend_types`。
我的原提案建立在误解上，已如实记录，改口径需用户重新拍板。

## R105 · [2026-12-13] 路线乙：走势类型分组改 DP（禁止相邻盘整、趋势优先）

### 用户 2026-12-13 拍板
「按路线乙来替代贪心」。

**路线乙 = 非同级别分解**两个条件：
1. 中枢带延伸/扩展/升级（已达成）；
2. 走势类型分组**不允许相邻盘整** —— 依据 38 课「以前说不允许『盘整+盘整』
   是在**非同级别分解**方式下的」。

### 缺陷 D5：贪心分组违反路线乙
贪心从左吃，会把「趋势的首个中枢」提前吃进盘整，紧随其后的转身位移永远成不了趋势。

实测 BTCUSDT 15m（位移链 0 / -1 / 0 / 0 / -1）：
```
贪心：盘整[ZS1,ZS2] + 盘整[ZS3,ZS4,ZS5] + 盘整[ZS6]   ← 2 处相邻盘整
最优：盘整[ZS1] + 趋势↓[ZS2,ZS3] + 盘整[ZS4] + 趋势↓[ZS5,ZS6]  ← 0 处
```

### 实现
`trend_type._partition_optimal(views)`：对中枢序列做 DP，枚举「最后一段」所有合法切法
（长度 1 → 盘整；长度 ≥2 且段内位移全同 → 位移≠0 记趋势、=0 记盘整；位移混杂 → 非法），
评分 = `趋势数×BIG + 趋势覆盖中枢数` 最大化，再对相邻盘整扣罚分。n ≤ 10，O(n²)。

### 实测（6 个标的）
| 项 | 改造前（贪心） | 改造后（DP） |
|---|---|---|
| 相邻盘整 | **5 处** | **0 处** |
| 趋势数 | 4 个 | **8 个** |

BTCUSDT 15m 生产验证：`盘整1 趋势↓2 盘整1 趋势↓2`（相邻盘整 0）。

### 回归用例
`tests/test_trend_type.py::TestRouteYiDP` 4 项（无相邻盘整 / 全重叠合一盘整 /
单中枢盘整 / DP 确定性）。

## R106 · [2026-12-13] 撤销 Q3 截断：修复中枢嵌套（回归 20 课定理一）

### 用户实盘发现（BTCUSDT 5m 截图）
两个段中枢「黏一块」：ZS5 n=12 箱体[46067,47314]、ZS6 n=4 箱体[46407,47067]，
后者**完全落在**前者箱体内。

### 根因：Q3 截断与 20 课定理一冲突
> **20 课·走势中枢中心定理一**：「走势中枢的延伸等价于**任意区间 [dn，gn] 与 [ZD，ZG]
>   有重叠**。」

ZS6 全部 4 段都触及 ZS5 的 [ZD,ZG] ⇒ 按定理一它们**就是 ZS5 的延伸段**，不该另立中枢。

我此前的推理错误：把 33 课「中枢的延伸不能超过 5 段，出现 6 段延伸就构成更大级别的中枢」
理解成**成员截断**；原文那是**解读层面**（9 段可以重读为一个更大级别中枢），成员不切走。

### 撤销内容
- 删除 `segment_zs._apply_advanced_keep` / `_truncate_zs` / `advanced_keep_count`
- `derive_segment_zs_v2` 不再截断；成员 = 所有连续触及本级别箱体的段
- 删除对应 3 个回归用例

### 保留内容（Q3 中正确的两项）
- 3 个子中枢无公共重叠 ⇒ 不认定升级（`upgraded=False`）
- 升级后用「口径 A」算高级别箱体 `hl_zd` / `hl_zg`

### 实测
| 项 | 撤销前 | 撤销后 |
|---|---|---|
| BTCUSDT 5m 完全嵌套中枢对 | 1（ZS5⊃ZS6） | **0** |
| ZS5 段数 | 12（被截断） | **15**（段 42~44 回归延伸） |
| 中枢数（5m） | 7 | 5（ZS6 回归 ZS5） |

### 新增回归用例
`tests/test_zs_no_nesting.py` 3 项：
- 12 段全触及同一箱体 → 只产出一个中枢（不得切成两个）
- 任意相邻中枢不得「后箱体完全落在前箱体内」
- 撤销截断后仍保留 upgraded 标记 + 口径 A 高级别箱体

## R107 · [2026-12-13] 第 6 层（背驰）审计修复：DIF 回抽 + 一买反弹必触 DD

### 用户提问与研究结论
> 「中枢必然让 DIF 拉回零轴，问题就在于缠论里的拉回零轴是指这个吗？还是说是段背驰的拉回零轴？」

**原文说的就是「中枢」把黄白线拉回 0 轴**（不是段背驰）：
> 24 课：「**B 是这个大趋势的另一个中枢，这个中枢一般会把 MACD 的黄白线回拉到 0 轴附近**。」
> 33 课：「有一点是肯定的，就是**黄白线至少要穿越一次 0 轴**。」

我们的实现窗口正是中枢本体震荡区间、判据正是穿越零轴 ⇒ **口径正确**。
但因中枢震荡天然拉回 DIF，实测近乎恒真（BTC/ETH 4h 回放各 0 次差异）。

### Q1 已开：`SEG_DIV_REQUIRE_DIF_RETRACE=True`
- `.env` / `.env.example` 同步改为 True
- 严格对齐 24 课「三条件必须同时满足」，实测零影响（风险为零）

### Q2 只做 ①：一买「反弹必触 DD」（29 课）
原文：「该背驰段出现第一类买点发生反弹，显然，**该反弹一定触及最后一个中枢的 DD=min(dn)**，
否则就等于在下面又至少形成一个新的中枢，这与上中枢是最后一个矛盾。」

- 新纯函数 `segment_points.buy1_dd_validation(signal_dt, dd, bars, max_bars=60)`
  返回 `status`：`touched` / `pending` / `weak` / `no_data`
- 引擎：一买成立时 `_track_buy1_dd` 记录「最后一个中枢的 DD」；
  属性 `buy1_dd_validation` 只读计算当前状态
- API：`/api/structures` 新增 `buy1dd` 字段
- **不否决信号**（用户拍板）：未触及只标「弱反弹·存疑」，交人工判断

### D8 文档修正
`chanlun_engine._seg_div_level` 旧注释写「只读 zd/zg」，实际走
`_is_same_direction_move`（`TREND_CRITERION` 默认 `ggdd` → GG/DD）。
已改正并加警示：若照旧注释改回 zd/zg，会重新引入 D3。

### 未做（用户拍板「只做 1」）
29 课另外两条（②更大级别盘整 / ③更高级别反趋势）**不实现**。
理由：属后验分类，不影响背驰是否成立，只影响下游预期管理。

### 回归用例
`tests/test_same_level.py` +3 项（触 DD / 未触→weak / 窗口内→pending）。

## R108 · [2026-12-13] 第 7 层修复：D9 二买 0 次（根因=分型候选提前 return）

### D9 根因（实测定位）
分型触发候选（`SEG_BP_TRIGGER=fractal`，生产默认）在 `_seg_points_impl` 里
**提前 `return _cand_first`**，绕过了其后所有闸门与登记：

```
跳过「一类点同中枢不重报」闸  → 可能重复报一买
跳过「一类点按中枢登记」      → 二买前提门永远查不到该中枢的一买 → 二买/二卖 0 次
```

实测（BTCUSDT 4h 4600 根回放，修复前）：
`buy1 19 / buy3 5 / buy2 0 / sell2 0`，`_seg1_by_zs` 恒为空。

### 修复
把「price_dt 覆盖 + 三买同中枢闸 + 一买状态闸 + 按中枢登记」抽成
`ChanlunEngine._seg1_gate_and_register()`，**分型候选与结构路径都调用**，判据完全一致。

修复后实测：
| 数据 | 二买 | 二卖 | 登记桶 |
|---|---|---|---|
| BTCUSDT 4h | **3** | **4** | 3 个中枢 |
| BTCUSDT 15m | **7** | — | 3 个中枢 |
| ETHUSDT 15m | **7** | — | 4 个中枢 |

### Q2 用户拍板：去掉非原文体系
- 补全买卖点：`FILL_POINTS_ENABLED` / `FILL_REPLAY_ENABLED` /
  `FILL_POINT_PUSH_ENABLED` / `FILL_RESONANCE_PUSH_ENABLED` → **False**
- 片区背离系统：`SYS_ZONE_ENABLED` → **False**
- 分型触发候选：**保留**（详见下方思考结论）
- 生产复验：`visibility.signalsFill=False`、`visibility.zone=False`、`zones=0`

### Q3 用户拍板：优先级改「一 → 二 → 三」
原为「一 → 三 → 二」。原文 21 课按时间先二后三（二买在一买后第一段回调即成立，
三买在其后），同根K线同时满足时以更早成立的二类为先。
二/三类重合标签保留（R35 口径不变），主类型由三买改为二买。
`tests/test_seg_overlap.py` 相应更新。

### 思考题：不依赖分型触发如何保证即时性？（用户要求思考）
**结论：没有更好的替代方案，分型触发应予保留。** 理由：

1. **滞后是缠论结构决定的**：段必须 3 笔成段 + 特征序列分型确认，段确认先天晚于转折点。
   任何基于「已确认段」的买卖点都不可能即时。
2. **原文的正统即时方案是区间套（44 课）**：用次级别逐级缩小定位。但区间套同样需要
   次级别结构与确认，实时性未必优于分型触发，且计算量更大、需要多周期数据。
3. **原文承认当下判断必然可修改（69 课）**：「分型可修改，证明图形还没有完成」。
   因此「当下给出的点带候选身份」正合原文，而不是缺陷。
4. **现有实现已经是正确形态**：分型候选带 `trigger_mode='fractal'`、`provisional=True`，
   段确认后由结构路径升级或作废 —— 与 69 课逻辑一致。

替代方案对比：
| 方案 | 即时性 | 原文依据 | 成本 |
|---|---|---|---|
| 分型触发（现状） | 最好（转折后 1~2 根） | 无（工程代理） | 低 |
| 背驰段窗口（已有） | 中 | 29/27 课「进入背驰段」 | 低 |
| 次级别区间套 | 中 | 44 课（正统） | 高（多周期） |
| 笔级点先行+段级升级 | 中 | 次级别优先（合理推演） | 中 |

**建议**：保留分型触发作为**候选快速通道**，同时把「笔级点先行 + 段级确认升级」
作为后续可选项 —— 后者有原文级别的支撑（次级别先于本级别完成），可作为二阶改进。

## R109 · [2026-12-13] 修复分层交界「两段连续同向」（XRPUSDT 1m 实盘）

### 用户实盘发现
XRPUSDT 1m 图上出现两段连续同向的段（都是下跌）：
```
down 0.78340 → 0.78640   ← 下跌段却越走越高
down 0.78640 → 0.78370
```

### 根因：`derive_layered` 的边界延长
旧实现把确认段**无脑延长**到「虚拟段首笔 − 1」：
- 落点可能在**反向笔**上 ⇒ 段变成偶数笔
- 终点价越过起点 ⇒ 违反 78 课「两端一顶一底，顶肯定要高于底」
- 实测 `down bi[331,340]`：10 笔（偶数）、结束笔是 Up 笔、`0.78340 → 0.78640`
- 紧接的虚拟段也是 down ⇒ **两段连续同向**，违反 78 课「任何一段都是破坏前一段的」

### 修复：分两步，不再裸延长
1. **虚拟首段与确认末段同向** → 按缠论它们本来就是一段 ⇒ **合并**
   （合并后仍为奇数笔、端点价方向自洽）
2. **否则有空档笔** → 延长到「与段方向相同」的笔（笔交替 ⇒ 保证奇数笔）

### 验证
| 数据 | 同向相邻 | 偶数笔 | 端点方向矛盾 |
|---|---|---|---|
| XRPUSDT 1m | 0 | 0 | 0 |
| BTCUSDT 5m / 15m | 0 | 0 | 0 |
| ETHUSDT 15m | 0 | 0 | 0 |
| ZECUSDT 15m | 0 | 0 | 0 |
| SOLUSDT 1m | 0 | 0 | 0 |

生产 XRPUSDT 1m 现为：`up → down → up → down`，全部交替正常。

### 回归用例
`tests/test_seg_original_text.py::test_layered_boundary_invariants`（2 组数据）：
分层输出必须同时满足「方向交替 / 奇数笔 / 端点方向自洽」三条不变量。

## R110 · [2026-12-14] D10：实现 44 课「小背驰-大转折定理」必要条件

### 原文（第 44 课，逐字）
> 「唯一可能出现困难的，就是『**背驰级别小于当下的走势级别**』这种情况，也就是所谓的小级别
>   转折引发大级别转折。」
> 「**缠中说禅小背驰-大转折定理**：小级别顶背驰引发大级别向下的**必要条件**是该级别走势的
>   **最后一个次级别中枢出现第三类卖点**；小级别底背驰引发大级别向上的必要条件是该级别走势的
>   最后一个次级别中枢出现第三类买点。」
> 「注意，关于这种情况，**只有必要条件，而没有充分条件**。」

### 层级映射（本项目）
| 原文 | 本项目 |
|---|---|
| 「该级别」（当下走势级别） | **段中枢级别**（操作级别） |
| 「次级别中枢」 | **笔中枢**（`bi_zs` / `valid_zs_list`） |
| 「第三类卖点/买点」 | **笔级** `sell3` / `buy3` |

### 实现
- 新模块 `same_level_44.py`：纯函数 `evaluate(div_type, sub_last_zs_present,
  sub_point_type, sub_zs_after_point)` → `{expect, need, satisfied, status, message}`
  - `status`: `satisfied` / `unsatisfied` / `not_applicable` / `failed`
  - 文案固定带「**必要条件≠充分条件**」提醒，防止误用成"必然转折"
- 引擎 `ChanlunEngine.small_to_large_44()`：取段级背驰 → 找反向笔级三类点 →
  比对是否落在**最后一个笔中枢**上
- API `/api/structures` 新增 `st44` 字段
- **只读诊断**：不否决、不新增信号（用户 2026-12-14 拍板）

### 判定语义
- 顶背驰 + 笔级最后中枢出现 `sell3` → 必要条件**满足** ⇒ 可能小转大
- 顶背驰 + 未出现 → 必要条件不满足 ⇒ **小转大概率低**
  （原文：能在最后次级别中枢正常震荡的，都不可能转化成大级别转折）
- **满足 ≠ 必然转折**

### 回归用例
`tests/test_same_level.py` +5 项（顶背驰需 sell3 / 底背驰需 buy3 /
点不在最后中枢→不满足 / 类型不符→不满足 / 无背驰→不适用）。

### Q2/Q3（用户拍板）
- Q2 `qjt` **不转正**：区间套效果未明确，保持 log 模式
- Q3 `level_graph` / `nest_trigger` **保留**：便于调试与扩展

## R111 · [2026-12-14] D13 修正：笔 high/low 改用分型极值（62 课），弃 czsc 口径

### 原文（第 62 课，逐字）
> 「顶分型的最高点叫该分型的**顶**，底分型的最低点叫该分型的**底**……
>   两个**相邻的顶和底**之间构成一笔。」

⇒ 笔的 `high` = **顶价**，`low` = **底价**，即两端分型的**极值** `fx.price`。

### 旧实现（czsc 口径，2026-09-26 引入）
```python
high = max(fx_a.high, fx_b.high)   # 分型所在【合并K线】的高/低，不是极值
low  = min(fx_a.low,  fx_b.low)
```
对**底分型**而言 `fx_a.high` 是那根 K 线的高（不是底），可能越过后续顶价 ⇒
出现「笔 high > 顶价」+「相邻笔端点不接」。

当初引入理由是「与 czsc 逐字一致」，但 **czsc 为何那样写无法考证**（其核心为 Rust 二进制
`_native.abi3.so`）。按「原文优先」原则，不应让 czsc 口径凌驾于 62 课。

### 改动
```python
high = max(fx_a.price, fx_b.price)
low  = min(fx_a.low,  fx_b.low)  →  min(fx_a.price, fx_b.price)
```
**一行代码**，我们自研 `FX` 本来就有 `.price`（分型极值）。

### 量化变化（6 个数据集，改前 → 改后）

| 数据 | 笔 high/low 偏差 | 相邻笔端点不接 | 段数 | 段中枢 | 走势类型 | 趋势分布 |
|---|---|---|---|---|---|---|
| BTCUSDT 4h | 9 → **0** | 9 → **0** | 56 → 56 | 7 → 7 | 4 → 4 | 不变 |
| BTCUSDT 15m | 5 → **0** | 5 → **0** | 49 → 49 | 6 → 6 | 4 → 4 | 不变 |
| ETHUSDT 15m | 7 → **0** | 7 → **0** | 60 → 60 | 7 → 7 | 3 → 3 | 不变 |
| ZECUSDT 15m | 8 → **0** | 9 → **0** | 62 → 62 | 4 → 4 | 2 → 2 | 不变 |
| XRPUSDT 1m | 2 → **0** | 2 → **0** | 38 → 38 | 1 → 1 | 1 → 1 | 不变 |
| SOLUSDT 1m | 2 → **0** | 2 → **0** | **43 → 44** | 4 → 4 | 1 → 1 | 不变 |

**结论**：
- 笔级两条不变量（端点极值、端点相接）**全部归零**；
- 下游结构**几乎不变**（仅 SOLUSDT 1m 段数 +1），说明该 bug 之前只污染了 1~2% 的笔；
- 无任何回归（pytest / CI 全绿）。

### 回归用例
`tests/test_seg_original_text.py::test_bi_high_low_are_endpoint_extremes`：
构造多段单边行情，断言每笔 `high/low` 严格等于两端分型极值的 max/min。

## R112 · [2026-12-14] 缠论全量审计收尾

### 范围
9 层共 98 个缠论技术点逐条对照原文审计完成（K线包含 → 分型 → 笔 → 线段 → 中枢 →
走势类型 → 背驰 → 买卖点 → 级别/多级别 → 辅助）。

### 修复汇总（13 项）
| 严重度 | 项 |
|---|---|
| 严重 6 | D9 二买0次 / D3 位移判据 / D5 相邻盘整 / 中枢嵌套 / 分层同向双段 / D13 笔极值 |
| 中等 5 | D1 中枢层级重复 / D4 走势缺口 / D10 44课定理 / D6 DIF回抽 / D8 注释 |
| 轻微 4 | D2 虚拟段(保留) / D11 共振扩展(标注) / D12 盘整解读(标注) / D14 新笔(不加) |

### 非原文体系（用户裁决）
- 关闭：补全买卖点、片区背离
- 保留：分型触发候选（即时性论证见 R108）
- 维持 log：区间套 qjt

### 本轮补的文档标注
- `bi_seg_sync.py`：D11 —— 原文只明确一类点同步共振，本项目扩到三类 + ±5 根窗口
- `chartapi/serialize._annotate_zone_trends`：D12 —— 盘整组含多中枢 = 20课定理二
  「构成更大级别中枢」的解读，非原文直述

### 最终报告
`acceptance/CHANLUN-AUDIT-FINAL-2026-12-14.md`（覆盖总表 / 13 项修复明细 /
非原文体系裁决 / 14 条用户裁决归档 / 遗留项）

## R114 · [2026-12-14] 备份落点迁至 /sdcard + .env 脱敏 + 应急恢复手册

### 背景
用户要求「dsh-go 完全不能用时还能使用缠论监测」。原备份写在 `/root/chanlun-autobackups`
（dsh-go 私有存储）—— 卸载 dsh-go 会一起消失，达不到目标。

### 改动
| 文件 | 改动 |
|---|---|
| `mobile/dshgo/autobackup.sh` | 落点 `/root/chanlun-autobackups` → **`/sdcard/Download/DSH-Go/chanlun-backups`** |
| `mobile/dshgo/backup.sh` | 新增 **.env 脱敏**：检测到非空机密值（KEY/TOKEN/SECRET/PASSWORD）时置空，并在归档内写 `_备份说明.txt`（当前 .env 机密全为空 → 今天不会丢任何东西，属未来防护） |
| `docs/应急恢复手册.md` | 新增：从装 Termux 到恢复运行的完整分步操作 + 数据损失说明 + 验证清单 |

### 修掉一个会误删最新备份的缺陷
保留策略原为 `ls -1t | tail -n +8`（按 **mtime** 排序）。实测迁移备份时 `cp` 改写了 mtime，
导致**最新一份被误删**。已改为按**文件名**排序（`chanlun-backup-YYYYMMDD-HHMM` 天然字典序）。

### 实测验证（关键：备份必须真的能恢复）
```
① 备份产出：chanlun-backup-20261214-1649.tar.gz（30 MB）+ 保留 7 份 / 176 MB
② 解包到 /tmp 后：
   BASE_DIR 正确跟随解包位置、DB_PATH 随之解析
   核心模块全部可导入（segment / segment_zs / trend_type / same_level / same_level_points）
③ 功能验证：取数 4999 根 → 笔 409 → 段 45 → 段中枢 6
   历史库 16 表 / 1388 条信号可读
✅ 恢复副本可完整运行
```

### 现状
| 资产 | 位置 | 状态 |
|---|---|---|
| 代码 + 口径白皮书 + 审计 | GitHub 私有仓库 | ✅ |
| 备份包（含 DB 快照） | **/sdcard/Download/DSH-Go/chanlun-backups** | ✅ 保留 7 份 |
| 恢复路径 | `restore.sh`（已存在）+ `docs/应急恢复手册.md` | ✅ 已实测 |
| 独立宿主（Termux） | 未安装 | ⬜ 用户操作 |

## R115 · [2026-12-14] 修复分层虚拟段缺失（BNBUSDT 15m 实盘发现）

### 现象
用户截图：BNBUSDT 15m 图上**没有虚线虚拟段**，最后一段（down 460→447.46）
之后还有 16 小时行情没有任何段。接口 `seg` 里 kind 全是 `normal`/`broadening`，
无一个 `provisional`。

### 根因（两个 bug 叠加）
```
strict 末 3 段：
  up   bi[387,403] confirmed=True
  down bi[404,406] confirmed=True   ← boundary = 406
  up   bi[407,409] confirmed=False  ← 未确认，被 `if s.confirmed` 丢弃

race 末段：down bi[404,412]
```

| bug | 内容 |
|---|---|
| ① 过滤太严 | 旧实现全局跑 race 后筛 `start > boundary`。race 的段边界按全局锚定，末段常「起点早于 boundary、终点越过后半段」——本例 race 末段起点 404 ≤ boundary 406 ⇒ **整段被过滤** ⇒ 虚拟段 0 个 |
| ② 未确认段被丢 | `confirmed = [s for s in strict if s.confirmed]` 把 strict 自己产出的未确认段 `up bi[407,409]` 直接扔掉，也没补进虚拟段 |

### 修复
**从 boundary 起在「尾部切片」上重跑 race**，而不是在全局 race 结果里过滤：
- 切片内的段天然都从 boundary 之后开始 ⇒ 与确认段绝不重叠
- race 口径保证**及时性**（虚拟段的唯一目的）
- 实测该切片首段正好等于 strict 的未确认段（`up bi[407,409]`），**两条路径互证**

### 实测（8 个数据集）
| 数据集 | 段数 | 虚拟段 | 同向相邻 | 端点不接 |
|---|---|---|---|---|
| BNBUSDT 15m | 52 | **2** | 0 | 0 |
| BTCUSDT 15m | 45 | **1** | 0 | 0 |
| BTCUSDT 4h | 54 | **4** | 0 | 0 |
| ETHUSDT 15m | 53 | **1** | 0 | 0 |
| XRPUSDT 1m | 40 | **2** | 0 | 0 |
| SOLUSDT 1m | 46 | **3** | 0 | 0 |
| ZECUSDT 15m | 62 | **1** | 0 | 0 |
| HYPEUSDT 15m | 53 | **1** | 0 | 0 |

修复前：**全部数据集虚拟段 = 0**。

生产复验 BNBUSDT 15m：末段已覆盖到 12-14 16:30，后两段 `confirmed=False`（前端画虚线）。

### 回归用例
`tests/test_seg_original_text.py` +2 项：
- `test_layered_has_virtual_when_tail_has_pens`：确认段之后仍有笔时，虚拟段不得为空
- `test_virtual_does_not_overlap_confirmed`：虚拟段起点必须在 boundary 之后

## R116 · [2026-12-15] 三类分型候选补闸门 + 三卖 price_dt 漏设 + 真实滞后显示

### 背景（用户报障）
图上 `段三卖+0根` 与我实测的「三类滞后 1.5~2 天」不符。查明两层原因：
1) R36（11-15）把 `SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 关了（KORU 5m 刷屏）→ 三卖回结构确认；
2) R70（11-18）把非分型结构点 `price_dt` 覆写成「报出根」→ 回放的 `gap_bars` 恒为 0。

### 修复
- **三类分型候选补走 `_seg1_gate_and_register`**：R36 的「同中枢只报一次」此前只在
  结构路径调用，分型三类候选在之后赋值 → 绕过闸门。实测 BABABUSDT 15m 3000 根：
  打开开关会出 52 个 seg_sell3（结构口径 1 个）；补闸门后 2 个。
- **`third_point` 三卖分支补 `price_dt`**（三买有、三卖漏了 —— 买卖不对称）。
- **`anchor_dt` 字段**：R70 覆写 price_dt 前先把真实判据极值时间存进 `anchor_dt`
  （`SegPointResult.anchor_dt`）；`segpoint_replay` 的 `gap_bars` 改用 anchor_dt 算。
  → BABABUSDT 4h 三卖：`+0根` → **`+58根`**（极值 11-05 12:00 → 报出 11-15 04:00）。

### A/B 结果（`SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 开 vs 关，69 数据集 ≤3000 根）
| | 关（现状） | 开 + 闸门 |
|---|---|---|
| 三类点 | 125（卖112/买13） | 246（卖173/买73） |
| 中位滞后 | 40 / 46 根 | **7 / 5 根** |
| 卖三 H40 超额 | **+1.44%** CI[+0.34,+2.57] | +1.05% CI[−0.08,+2.13] |
| 买三 H20 超额 | −0.51% (N=13) | −0.71% (N=73) |

→ **结论：不建议直接打开**（滞后方改善显著，但分型候选超额不显著，且候选会锁住
中枢、把原本显著的结构三卖压掉）。若要「候选早 + 结构确认」，需把候选走暂定通道、
不占用 `_third_state`。

### 测试
- `tests/test_prereq_seg_point_price.py`：三买/三卖补 `price_dt` 断言。
- pytest / CI 全绿；版本 1.11.73-r116。

---

## R117 · [2026-12-15] 分层虚拟段恢复可作锚定段（二/三类虚拟段分型触发）

### 用户提醒
> 「买卖点的触发是虚拟段分型成立，且该虚拟段符合买卖点触发段条件，分型成立、
>  虚拟段成立的那根 K 线，所有买卖点都如此」

对照代码：分层模式（R95，2026-12-12 起 `SEG_LAYERED=1`）下**虚拟段 `kind` 是
`normal/broadening`（不是 `provisional`）**，而 `segment_points._usable(allow_tentative=True)`
只认 `kind=="provisional"` ⇒ `allow_tentative` 形同虚设 ⇒ **二/三类只能锚已确认段**，
要等段确认（404 后验）才报，实测滞后中位 40~46 根。一类因走 `_seg_fractal_candidate`
（直接看 `segs[-1]` 的未确认段）不受影响 → 只坏二/三类。

### 修复
`segment_points._usable`：把「未确认的分层虚拟段（`_layered_virtual`）」与
`provisional` **同口径放行**（仍要求 ≥3 笔、排除 break/single；已确认段判定不变）。

### 验证（15m，三组数据）
- 二/三类 `lag(段结束分型 → 报出)` 中位 **0.25~0.375h = 1 根**（= 用户口径「虚拟段成立当根」）；
  `lag(极值 → 报出)` 0.5~6.6h（= 引导线跨度，非延迟）。
- BABABUSDT 15m `seg_sell3`：10-29 04:45 → **10-27 19:45**（提前）；ETHUSDT 15m 10-26 21:30 → 10-25 15:15。
- 回归用例：`tests/test_seg_original_text.py::test_layered_virtual_segment_is_usable_as_tentative_anchor`。
- pytest / CI 全绿；版本 1.11.74-r117。

### 备注
- 该修复会让二/三类**更早、更多**触发（锚定段可以是虚拟段，带 `provisional` 身份），
  之前基于「确认段口径」的滞后/质量统计需按新口径重跑。
- R116 的三类分型候选闸门仍保留（`SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 维持 False）。

## R118 · [2026-12-15] 同级别/非同级别分解买卖点不再混画

### 用户反馈
> 「检查买卖点的显示正不正常，目前系统有两个模式一个是同级别分解，一个是非同级别
>  分解，这俩的买卖点不能混了」

### 复现（jsdom 真跑 chart.js，BABABUSDT 15m）
| 模式 | 标记分类 |
|---|---|
| 非同级别分解 | 段买卖点 1 · 笔买卖点 1 · 未确认段 1（无 39 课标注） |
| 同级别分解（修前） | **39课盘整背驰 17 · 段买卖点 1** · 笔买卖点 1 · 未确认段 1 |
| 同级别分解（修后） | 39课盘整背驰 17 · 笔买卖点 1 · 未确认段 1（段买卖点 0） |

原因：`buildMarkers()` 的 `segs.points` 循环未按 `zsMode` 门控；`load()` 的
`/api/segpoints` 异步补拉同样无条件发起 → 同级别分解视图里混进了非同级别口径的
段买卖点（`segment_zs` 带延伸/扩展/升级算的）。

### 修复（`frontend-mobile/chart.js`）
- `buildMarkers`：`segs.points` 仅在 `zsMode !== 'same'` 时绘制；
- `load`：同级别分解视图不再请求 `/api/segpoints`；
- `zsModeNote`：说明同级别视图只显示 39 课「Ai↔Ai+2 盘整背驰」标注、
  不显示非同级别分解的「段买卖点」。

### 口径
- 非同级别分解：段买卖点（seg_buy1..3 / seg_sell1..3 / 补全点）+ 笔买卖点；
- 同级别分解：仅 39 课 `Ai↔Ai+2` 盘整背驰标注（`slForce`）；只读看图；
- 笔买卖点（笔级背驰）与两级分解无关，两种模式仍显示（如需隐藏请另说）。

版本 1.11.75-r118。

## R119 · [2026-12-15] 移除片区背离系统与补全买卖点系统 + 交互面板优化

### 用户要求
> 「把项目里那个片区背离系统和补全买点系统去掉会影响笔、段系统的运行吗？
>  帮我研究可行性，我需要一个更简洁的项目」→「做 A，小心一点，另外看看交互面板
>  还能不能优化一下」

### 结论（先验证再动手）
- **笔/段核心零强依赖**：`segment.py` / `segment_zs.py` / `bi_*.py` / `trend_type.py` /
  `same_level.py` 无一处引用；开/关对照（BTCUSDT 15m 3000 根）段序列 2000 个快照逐根一致。
- 两系统此前已关闭（SYS_ZONE_ENABLED=False / FILL_POINTS_ENABLED=False /
  FILL_REPLAY_ENABLED=False），生产输出本就不含它们。
- 弱耦合仅 3 处：`zone_overlap/zone_confirmed` 只读标签、`point_broken` 的
  `seg_fill_*` 前缀兼容、`chartapi/kinds.py` 旧 kind 标签（保留给旧库记录）。

### 删除
| 层 | 内容 |
|---|---|
| 模块 | `zone_divergence.py`（361 行）、`segment_fill_points.py`（305 行） |
| 配置 | config.py：`SYS_ZONE_ENABLED`、`SEG_ZONE_MERGE_*`、`ZONE_MERGE_LAG_BARS`、`ZONE_*`、`FILL_*`、`CHART_SHOW_ZONE`、`CHART_SHOW_SEG_FILL`、`TREND_GATE_APPLY_FILL`、`zone_thr_mode/zone_filt_mode/zone_macd_periods`；.env 27 键 / .env.example 28 键同步 |
| 引擎 | `zone_divergence()` / `_zone_divergence_locked()` / `zone_overlap_at()`；全部 `check_fill_*` / `fill_points()` / `_fill_*`；`window_snapshot()` 去掉 zone；`_seg_points_impl` 去 zone 标签；`SIGNAL_TYPE_CN`/`SIGNAL_ALERT_COL`/`ALL_ALERT_CHANNELS`/`SIGNAL_LEVEL_CN` 去 zone/fill 条目 |
| main.py | `zone_event_payload` / `_handle_zone_events` / `_handle_fill_points` / `_fill_push_policy` / `_fill_point_results`；`_run_seg_point_lifecycle` 的 `layer/src/push_policy` 概念随之去掉（只剩严苛段点）；`_CONFIRM_LADDER` 去 zone 两档；backfill 去 fill 盘点；--scan 报告去片区；启动基线/引导/心跳调用点 |
| chartapi | `serialize_zones` / `zones` / `zoneOverlap` / `zoneConfirmed` / `signalsFill` / flags.zone；`/api/segpoints` 去 `sourceKind`；`/api/m/settings` 开关去掉 zone/fill 三项 |
| 图表 | `chart.py` 去 `_add_zone_divergence` 与 fill 标记/开关；`frontend-mobile/chart.js` 去 图层 `zone`/`fillPoints`、`zoneMarker`、`ZONE_KINDS`；桌面 `frontend/` 去 zoneLines.js 等 |
| 面板 | `panels/settings.py` 去片区体系列 + 片区参数页；`price_alert.py`/`pipeline.py`/`ops.py`/`common.py` 去 zone/fill；`settings_view.py`、`cli.py`、`bgctl.py`、`verify.py`、`code_fingerprint.py` |
| 测试 | 删 `test_fill_fractal.py`、`test_fill_side_and_extreme.py`；改 `test_engine_update_idempotent.py`（删 zone 回归）、`test_seg_roles_api.py`、`test_ui_toggles.py`（改为断言 zone/fill 开关不存在） |
| 脚本 | 删 7 个仅 zone/fill 的研究脚本；4 个通用脚本（backtest_signals / backtest_trade_rules_long / seg_backtest / probe_side_point_bi / _accept_smoke）做最小去 zone 化 |
| 保留（旧数据兼容） | storage 的 alert_settings 旧列 + 迁移；`chartapi/kinds.py` 与 `theme.py` 的旧 kind 标签；历史 signals 里的 zone_*/seg_fill_* 记录仍可读 |

### 交互面板优化（chart.js 图表设置）
- 图例改为可折叠（`<details>`），默认收起（面板不再被十几条图例撑长）；
- 图层区新增「全开 / 清空」快捷按钮；
- 同级别分解视图下「段买卖点(+N根)」chip 自动置灰禁用（该视图不显示它们）；
- 图例/文案去掉「补全点」「片区背离」；口径说明文案修正（同级别视图只显示 39 课标注）；
- `scripts/ui_accept_chart.js` 断言更新（图层计数 8、页面块数 5）→ 39/39 全过。

### 验证
- pytest 全绿；`bash scripts/ci.sh` 全绿（ruff + pytest+cov + 配置门禁）；
- UI 验收 jsdom 39/39；jsdom 双模式标记复核：非同级别=段买卖点/笔买卖点，同级别=39课标注（无段买卖点、不请求 segpoints）；
- 版本 1.11.76-r119。

## R120 · [2026-12-15] 移除多周期共振系统（resonance）

### 用户要求
> 「多周期共振也不要了」

（R119 删掉片区背离后，多周期共振的默认信号源 `RESONANCE_SOURCE=zone` 已无输入，
`resonance_events` 长期 0 条；用户拍板一并移除。）

### 删除
| 层 | 内容 |
|---|---|
| 模块 | `resonance.py`（多周期共振评估器 / ResonanceTracker / 混合信号） |
| 配置 | `RESONANCE_ALERT_COOLDOWN_SECONDS`、`RESONANCE_ESCALATE`、`RESONANCE_SOURCE`、`resonance_sources()`、`RESONANCE_RETENTION`；.env / .env.example 各删 4 键 |
| 引擎 | `window_snapshot()`（Phase 1 多周期快照）；`ALL_ALERT_CHANNELS` 去 `resonance_alert` |
| main | `_resonance_push` / `_eval_resonance` / `safe_call("resonance_eval")` / 启动补评 / 每日 `prune_resonance_events` 清理 |
| alert | `build_resonance_text` / `build_mixed_text` / `send_resonance_alert` / `send_mixed_alert` |
| storage | `resonance_events` / `resonance_state` 两表；迁移 v8/v9/v10；`save_resonance_event` / `upsert_resonance_state` / `get_resonance_state` / `list_resonance_events` / `set_resonance_alert` / `prune_resonance_events`；`alert_settings.resonance_alert` 列 |
| chartapi/面板 | `/api/m/settings` 的「多周期共振」开关；`panels/history.py` 的「共振事件」tab；`panels/monitor.py` 的共振状态卡；`panels/price_alert.py` 开关；`panels/settings.py` 文案；`bgctl.py` 字段 |
| 脚本 | 删 `scripts/backtest_trade_rules_long.py`（720 行，原含 xtf/片区两节专题）；`_accept_smoke.py` / `backtest_signals.py` / `backtest_24h_excursion.py` / `db_maintenance.py` / `sample_alert_messages.py` 最小去共振化 |

### 保留（不同概念，勿混）
- **段多级别走势共振**：`SEG_RESONANCE_ENABLED` / `SEG_RESONANCE_USE_L3`、
  `SegmentDivergenceResult.resonance`、`chanlun_engine._resonance()`、
  `segment_zs.is_multi_level_resonance`、图上的 `★共振` 角标；
- **笔段共振**：`BI_SEG_RESONANCE_ENABLED` / `BI_SEG_RESONANCE_BARS` / `bi_seg_sync`；
- 确认强度阶梯里的 `resonance` 档：它归因的是上面「段多级别共振」的 payload，
  不是多周期共振，保持不动。

### 验证
- `pytest` 全绿、`ruff` 全绿、配置门禁通过（.env.example 一致 / 无孤儿键）；
- 服务重启后 `/api/structures`、`/api/m/settings`（已无 resonance 开关）、`/api/segpoints` 正常；
- 版本 1.11.77-r120。

## R121 · [2026-12-17] 盘整背驰候选不再冒充一买/一卖（seg_cons_* 独立类型）

### 用户报障（XRPUSDT 1m 截图）
> 「这里只有一个中枢，为什么能算出来一卖呢？你的背驰到底是怎么算的？中枢是怎么计算的？」

核对结果：图里一排「段一卖(候选)」全部是**分型触发候选**（triggerMode=fractal），
`/api/segpoints` tail 回放 13 点中 11 个是 `seg_sell1`、**无一个结构确认的一卖**；
`div_level` 全部 `consolidation`（段ZS4 同向中枢链=1 → 盘整）。

### 根因
- `_seg_fractal_candidate` 只检查「末笔顶/底分型成立 + 方向 + 突破 GG/DD + 新高/新低
  + area(离开段)<area(进入段)」，`SEG_BP_FRACTAL_REQUIRE_TREND=False` **不检查级别** →
  单中枢的**盘整背驰**也被报成 `seg_sell1/seg_buy1`。结构层 `SEG_BP1_REQUIRE_TREND=True`
  本会拒绝（「严格口径要求趋势背驰」），候选层漏门。
- 「同中枢不重报」闸对新极值放行 + 图标进入段面积固定 → 每个新高分型都再报一次
  （0.7398→0.7583，背了又背）。
- 原文 27 课：「如果在第一个中枢就出现背驰，那不会是真正意义上的背驰，只能算是
  盘整背驰」；第一类买点多数由趋势背驰构成（21/27 课）。

### 修复（用户选 B）
- 单中枢（`div_level=consolidation`）分型候选改报新类型：
  `seg_cons_buy` / `seg_cons_sell`（`segment_points.SEG_CONS_BUY/SELL`）；
  趋势背驰（同向中枢链≥2）才仍是 `seg_buy1/seg_sell1` 分型候选。
- 新类型 **不算一买/一卖**：
  · 不进 `_seg1_state` / `_seg1_by_zs`（一卖登记/二类前提门查不到）；
  · `main.seg_point_event_payload` 对非六类返回 None → 不落库、不推送、不进推送生命周期；
    启动基线盘点同样跳过；
  · `point_broken` 识别 `seg_cons_*` → 图上照常标 ×（作废）。
- 展示：`chart.js` 的 `SEG_LABEL` 加「盘整背驰·买/卖」，且不加「段」前缀 →
  标记文案 `盘整背驰·卖(候选)+1根`；`chartapi/kinds.py` 同步标签/side。
- 缓存：`SEG_REPLAY_CACHE_VER` v35 → **v36**（旧缓存里这些点还是 `seg_sell1`）。
- 保留 `SEG_BP_FRACTAL_REQUIRE_TREND`（True = 连盘整背驰候选也不出）。

### 验证
- XRPUSDT 1m 3000 根回放：11 个候选全部由 `seg_sell1` → **`seg_cons_sell`**，
  无 `seg_sell1` 残留（`seg_sell3`/`seg_buy3` 结构点不受影响）；
- 新增回归测试（`tests/test_fractal_trigger.py`）：单中枢候选→seg_cons_*、
  不产信号载荷、不进一卖登记、趋势候选仍是一类、`point_broken` 支持 seg_cons_*；
- ruff / pytest 全绿；版本 1.11.78-r121。

## R122 · [2026-12-17] 段背驰进入侧取连接段 A→B（与离开侧对称，SEG_ENTER_SPAN）

### 背景（用户审计）
> 「是不是不太对称，怎么进入段只算一段，而离开段算累积呢？」

核实：**属实**。生产（`SEG_ZS_ENGINE=v2` + `SEG_SEG_CONNECTION=True`）下：
- `area_in = _seg_macd_area(zss[-1].enter_idx)` —— **单段**（中枢本体前紧邻的一段，v2
  `_make_candidate(_b, _k-1)` 的 enter）；
- `area_out = _seg_span_leave_area(span=[zs.leave_idx .. 末可用段])` —— span 内同向段
  **累加**（R30 引入、R71 只留同向段）；
- 连接段 A→B = `[A.leave_idx .. B.enter_idx]` 只在**离开侧**被消费（作为 A 的离开），
  轮到 B 的进入侧只剩 `enter_idx` 一段 —— R30 改 out 时没同步改 in。
- 与用户 2026-10-04 口径不一致：「进入段应该是中枢A的离开段的起点到中枢A的下一个
  中枢B的进入段终点的**全距离**，不管中间有多少段，全部算成是进入段……背驰应该是
  中枢连接段 vs 中枢的离开段」。（R3 原话）
- 原文 24 课 A/B/C 段都是「同向趋势」，「B 的中枢级别比 A、C 里的中枢级别都要大」
  ⇒ A/C 内部可含中枢、可多段；27 课盘整背驰「第一、三段看成两个走势类型之间的比较」。

### 修复（用户拍板「方案 A」）
- 新增 `SEG_ENTER_SPAN`（默认/生产 **True**）：段背驰**进入侧**改取连接段 A→B：
  - `enter_span = connection_span(zss, len(zss)-2)` = `[A.leave_idx .. B.enter_idx]`；
  - `area_in = _seg_span_leave_area(segs, enter_span, leave.direction)`
    —— 与 `area_out` **同一函数、同一「span 内逐段同向」口径**（反向段整段不计）；
  - 形态门「相对进入段创新高/新低」的参照同步改用**连接段全区间极值**；
  - 回退（保持单段旧口径，不漏报）：`SEG_ENTER_SPAN=False` / 无前中枢 /
    `connection_span` 不可得 / span 端点 ≠ `enter_idx` / span 首段方向 ≠ 离开方向 /
    面积算不出；
  - 新 helper `ChanlunEngine._seg_enter_side(...)`（结构侧与分型候选侧共用）。
- **分型候选** `_seg_fractal_candidate` 同步对称化：
  - `in_a` 走 `_seg_enter_side`（连接段同向段之和 / 回退单段）；
  - `out_a` 也改成「从本中枢 `leave_idx` 起到当前触发段」的同向段之和
    （= 结构侧情形2 span），无 leave/算不出时回退当前段单段；
  - 进入参照改用连接段极值 `_enter_hi/_enter_lo`；
  - 上述候选侧改动同样受 `SEG_ENTER_SPAN` 开关控制（False 时完整回退旧口径，
    便于 A/B：True=对称 20→3，False=旧 20）。
- 诊断/审计（不参与裁决）：`SegmentDivergenceResult` 新增
  `enter_segments_idx / enter_span / area_in_single`；`/api/structures` 的 `segDiv`
  透出 `enterSegment/enterSegments/enterSpan/areaIn/areaOut/areaInSingle`。
- `SEG_REPLAY_CACHE_VER` v35→v36（R121）→ **v37**（R122）。
- 配置注释纠错：`SEG_SEG_CONNECTION` 注释原写「整块区间…勿改成逐段筛选累加」，
  与 R30/R71 后的实际实现不符，已更新为「当前=逐段同向（`_seg_span_leave_area`）」。

### 验证
- 单元回归 `tests/test_seg_enter_span.py`：span=(2,4) up/down/up → `area_in`=10+7=17
  （旧单段=7）、反向段不计、极值取连接段；`SEG_ENTER_SPAN=False`/方向不符/单中枢/
  端点不符 → 回退单段；
- A/B（7 份数据 `SEG_ENTER_SPAN` True/False）：结构化背驰事件 **13→13 完全一致**
  —— 抽样事件里 A→B 连接段均为单段（`enter_span=(x,x)`，`area_in==area_in_single`）；
- 实测多段连接（BTC 4h，span `(23,25)=udu`）：进入单段 14020 → 连接段同向 41052
  （×2.93）——这类结构以前 in 被低估、ratio 偏大；
- XRPUSDT 1m 全量回放：结构背驰事件 1→1（不变）；分型候选 **20→3**（后 17 个是
  "离开段只取当前虚拟段" 造成的背了又背：out 单段 0.008 < in 0.032；改成 span 累计
  后 out 0.033 > in 0.032 → 不再误报；与结构侧一致）；
- ruff / pytest 全绿；版本 1.11.79-r122。

## R123 · [2026-12-17] 三买/三卖「回试低点」早候选（只图上；按原文 20 课重做）

### 起点
用户：KORUUSDT 5m「段三买+30根」为什么不是分型触发？—— R36 起
`SEG_THIRD_FRACTAL_TRIGGER_ENABLED=False`，三买/三卖必须等**回试段成立**（结构触发）；
用户担心「会错过三买三卖」，要求先回到原文再改。

### 原文（20 课，逐字）
> 第三类买卖点定理：一个次级别走势类型向上离开缠中说禅走势中枢，然后以一个次级别
> 走势类型回试，其低点不跌破 ZG，则构成第三类买点；一个次级别走势类型向下离开……
> 回抽，其高点不升破 ZD，则构成第三类卖点。
> 「注意，第三类买卖点比第一、二类要后知后觉……并不是任何回调回抽都是第三类
> 买卖点，必须是第一次。」

⇒ 结构确认（回试＝一个次级别走势类型＝一段）仍由 `third_point` 负责、天然「后知后觉」；
  早提示只能是**候选**。用户 2026-12-17 拍板：①按「回试低点」重做候选；②只图上标
  「三买(候选)+N根」、作废打×（不推送不落库）；③「不跌破」取等号 → 低点 ≥ ZG。

### 实现
- `_seg_fractal_third_candidate` 重写（原文 20 课 + 用户口径）：
  · 离开段 = 中枢本体后第一根方向正确且突破 ZG（三卖：跌破 ZD）的可用段，且它仍是
    **最后一根可用段**（回试还没成为独立段；回试段一成立即交结构侧 `third_point`）；
  · 回试 = 离开段终点之后的**反向笔终点**分型；且该笔须**破坏前一笔起点**
    （三买：向下笔跌破前一根向上笔起点；三卖镜像）—— 排除离开段内部的浅回调
    （旧候选把 KORU 12-16 19:00/19:40 的途中回调当回试）；
  · 低点 ≥ ZG（三卖：高点 ≤ ZD）—— 取等号；回试途中曾跌破 ZG（升破 ZD）⇒ 本轮
    形态失败（原文「必须是第一次」）→ 不再出候选；
  · 候选不写 `_third_state`（该闸门只锁**结构**三买/三卖）→ 回试继续新低（仍 ≥ ZG）
    时旧候选被打×、按新低再报（价随回试低点移动），假候选不再挤掉真三买；
  · `seg_start_dt` = 离开段终点 = 回试段起点 → 与结构三买同锚（图上同一事件）。
- `SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 默认/生产恢复 **True**（.env / .env.example）。
- **只图上**：`main._chart_only_seg_point()` → `seg_point_event_payload` 返回 None、
  `_handle_segment_points` 不进实时生命周期、启动基线跳过；`/api/segpoints` 正常回放显示。
- `SEG_REPLAY_CACHE_VER` v37 → **v38**。

### 实测
- KORUUSDT 5m（2000 根）：12-17 三买候选 **00:40（6.048，先报后打×）→ 01:15（5.969，
  +1 根，有效）**；旧结构确认在 03:45（+30 根）→ 提前约 28 根；结构三买在实时链路仍照常
  推送/落库；旧假候选 12-16 19:00/19:40 被「破坏前一笔起点」过滤；
- 噪声对照：BABABUSDT 15m 3000：三买/三卖分型候选 4 个（R36 时代未加闸实测 52 个 seg_sell3）；
  BTCUSDT 15m 3000：3 个；
- 新增 `tests/test_third_point_candidate.py`（9 项：三买/三卖镜像、低点≥ZG、回试破 ZG 失败、
  反向笔终点、破坏前笔起点、回试段成立让位、候选不锁同中枢、只图上/载荷 None、开关关）；
  旧 `test_third_buy_fractal_candidate_marks_fractal_low` 移除（已被新回归覆盖）；
- ruff / pytest 全绿；版本 1.11.80-r123。

## R124 · [2026-12-18] 三买/三卖：等第三笔成立（＝虚拟段成立），标记改「成立分型低点/高点」

### 用户指正
> 「三买候选实际是在第一次笔级回调的分型中就被触发……三买三卖不需要段成型吗？（至少虚拟段成立）」
> 「第三笔成型就是虚拟段成型这是同一时刻」

R123 的笔级候选（回试只走出一笔 + 分型就报）**不等段成型**，与 20 课「以一个次级别
走势类型回试」不符。用户 2026-12-18 拍板：三买/三卖判据 = **第三笔成立且该虚拟段回调
没有任何极值回到中枢**（低点 ≥ ZG / 高点 ≤ ZD，取等号），**由成立分型触发、标记成立
分型的低点/高点**。

### 实现
- `segment_points.third_point`：回试低点 `>= ZG`、反抽高点 `<= ZD`（原为严格 `>` / `<`；
  「不跌破/不升破」取等号，用户 2026-12-17 口径）。
- **触发不变**：回试虚拟段成立当根 = 第三笔成型当根（KORU 5m 2026-12-17 = 03:45）。
- **标记改锚（R124）**：引擎 `_seg_points_impl` 在 R70 覆写之前调用
  `_third_point_fx_anchor`：`_seg_end_fx` 取回试段终点分型（`end_fx_dt`/`end_dt` 对齐
  `fx_list`）→ 三买 `signal_price = 分型 low`、三卖 `= 分型 high`，`price_dt = 分型时间`；
  随后 R70：`price_dt = 报出根`、`anchor_dt = 分型时间` → 图上 `+N根` = 成立分型确认 → 报出。
- **停用 R123 笔级候选**：`SEG_THIRD_FRACTAL_TRIGGER_ENABLED` 默认/生产 **False**
  （.env / .env.example 同步）；候选代码保留作回退研究（开着也只图上）。
- `SEG_REPLAY_CACHE_VER` v38 → **v39**。

### 实测（KORUUSDT 5m，2000 根回放）
- 2026-12-17 三买：`seg_buy3` 标记 **03:45**、锚 **03:35**、gap **2 根**（原 30）、
  价 **5.981**（原 5.969）。
  回试段 22:55→03:35 = 三笔：下 22:55→01:15（低 5.969）／上 01:15→02:40／
  下 02:40→03:35（低 5.981，第三笔终点）；
  03:35 与 03:40 有包含关系（高同为 6.013、低 5.981<5.988）→ 底分型延到 03:45 才确立；
  **03:45 当根：分型确立 → 第三笔成立 → 虚拟段成立 → 三买报出（同根）**；
  极值→确认 03:35→03:45 = +2 根（若 03:40 无包含则 +1 根）。
- 结构三卖 12-15：标记 18:10、锚 18:05、gap 1、价 5.915（原 gap 24 / 价 5.916）。
- 新增 `tests/test_third_point_fx_anchor.py`（7 项：≥/≤ 取等号、标记用成立分型而非回试
  低点、三卖镜像、无分型回退、笔级候选默认关）；R123 候选回归保留（显式开开关时验证）；
- ruff / pytest 全绿；版本 1.11.81-r124。

## R125 · [2026-12-18] 三卖漏报修复：段中枢纳入分层虚拟段 + 三买/三卖闸门按「离开段」计第一次

### 报障（DOGEUSDT 15m 截图）
用户：「这里为什么没有三卖，符合第一次回调且没有回到中枢」。
形态核对（ZS4 下跌中枢·盘整，ZD 0.04827 / ZG 0.04979）：
  · 向下离开：12-14 06:00→12-16 15:30（0.04848→0.0426，低 0.0426 破 ZD）；
  · 第一次反抽：12-16 15:30→12-17 17:00（0.0426→0.04802，高 0.04802 < ZD）；
  → 确实符合 20 课三卖。但图上/接口没有。复核出两个实现问题：

### 根因一：段中枢 v2 推导不认「分层虚拟段」
`derive_segment_zs_v2` 的可用段 = 已确认段 ＋ `allow_tentative` 时 `kind=="provisional"` 的末段；
分层模式（`SEG_LAYERED=1`，生产）的虚拟段 kind 是 normal/broadening（不是 provisional）⇒
`allow_tentative` 形同虚设，中枢只吃已确认段、状态落后 1~2 段：
  · 向下离开段（12-14→12-16，高 0.04848 略触 zd 0.04827）停在 `open / pendingLeaveIdx=44`；
  · 反抽段（12-16→12-17，虚拟）没进状态机 ⇒ 离开段定不下来；
  · `body_end_of(zs)` 把正在离开的那段算进成员 ⇒ `third_point` 从它**之后**才开始找离开段 → 不成立。
修法（与 R117 `segment_points._usable` 同口径）：`allow_tentative` 也放行分层虚拟段
（`_layered_virtual` 且未确认、≥3 笔）。实测 DOGE 5000 根：修后 zs4 `leave=44`、`open=()`、
`segidx` 不含 44（body_end=43）。

### 根因二：三买/三卖「同一中枢只报一次」闸门过严
`_third_state` 以**中枢标识**为键：12-11 04:45 的三卖 0.04771 已报出并锁定 zs4；
之后价格回中枢（该三卖被打破）、12-14→12-16 再次向下离开、12-17 反抽不破 ZD —— 被
「同一中枢已报出过第三类买卖点，不重复」挡掉。原文 20 课「必须是第一次」＝**每次离开
之后**的第一次回抽/反抽，不是「每个中枢只能报一次」。
修法：键细化为 **「同中枢 + 同一离开段」**（离开段 = 回抽段前一段，`res.seg_idx - 1`）：
  · 同一离开段：默认不重报；但回抽/反抽段仍在延伸、本点被**更极端的价**打破
    （三卖更高 / 三买更低，仍不破 ZD/ZG）→ 按新极值重报、旧点作废打×（与一买一卖
    「被新极值打破后可再报」同口径）；
  · 新离开段（中枢延伸后再次离开）→ 重新计「第一次」。

### 实测（DOGEUSDT 15m，5000 根回放）
修后 `seg_sell3`：12-11 04:45 0.04771 → 12-12 01:45 / 04:15 / 05:15（反抽延伸 0.0478 /
0.04784 / 0.04799）→ 12-17 10:45 0.04616 → 13:00 0.04625 → **17:30 0.04802**
（成立分型 17:00 高 0.04802＝反抽段真正高点，仍 < ZD 0.04827）。
12-17 那串即「反抽段虚拟延伸、三卖点随成立分型高点 0.04616→0.04625→0.04802 上移」；
最终点落在 0.04802，旧点被新高压破（×）。

### 影响面 / 注意
- `derive_segment_zs_v2` 纳入分层虚拟段 → 所有品种段中枢状态会比以前早 1~2 段更新
  （含虚线段的中枢由 `_build` 标 tentative）；`SEG_TENTATIVE_ENABLED=False` 可整体回退。
- ruff / pytest 全绿；版本 1.11.82-r125。

## R126 · [2026-12-18] usable_indices 认「分层虚拟段」：段背驰 / 连接段与虚拟段同口径

### 背景（用户问「虚拟段机制 + 各环节如何与虚拟段互动」时审计发现）
`segment_points.usable_indices(allow_tentative=True)` 的末段放行仍写着
`kind == "provisional"`；分层模式（`SEG_LAYERED=1`）虚拟段 kind 是 normal/broadening
（不是 provisional）⇒ `allow_tentative` 形同虚设：
  · 段背驰 `confirmed_idx`、`_seg_connection_leave` 的「最后可用段」仍停在第 N 根**已确认段**；
  · 「虚拟段参与离开段/背驰力度」（`SEG_TENTATIVE_ENABLED` 的本意、R70 的「当前虚拟段」
    口径）在分层模式下没有真正生效。
（R117 修了 `_usable`、R125 修了段中枢推导的同类问题，此处是最后一处同源缺口。）

### 修复
- `segment_points.usable_indices`：末段放行条件改为与 `_usable(last, allow_tentative=True)`
  同一判据（放行未确认的分层虚拟末段；仍需 ≥3 笔、非退化段）。
- 影响面：段背驰的离开段/连接段可止于当前虚拟末段（provisional 身份、走暂定生命周期）；
  结构一买/一卖 R70 门照旧（leave 须为当前 segs[-1] 虚拟段且未确认；连接段合成对象仍按
  R70 视为非当前虚拟段）。`SEG_TENTATIVE_ENABLED=False` 一键回退只认已确认段。
- `SEG_REPLAY_CACHE_VER` v40 → **v41**；ruff / 全量 pytest 全绿；版本 1.11.83-r126。

### 附：虚拟段数量（用户问「最多几段」，2026-12-18 实测）
- 代码**无硬上限**：虚拟段 = 最后一个已确认段之后、race 在尾部重切出的所有段；
  数量取决于严格口径「确认」落后多少段。
- 当前线上抽样（12 个组合）：XRPUSDT 1m 4 段、KORUUSDT 5m 3、ZECUSDT 5m 3、多数 1~2 段。
- 历史回放取样（3000 根 15m）：BTCUSDT 15m 最大 6 段（2026-10-31 10:45）、
  ETHUSDT 15m 最大 7 段（2026-11-14 09:15）、BABABUSDT 15m 最大 6 段（2026-11-13 18:00）。
  ⇒ 你看到的 3 段属常见；出现过 4~7 段也正常。

## R127 · [2026-12-18] 放大虚拟段权限：虚拟段与确认段同等参与中枢 / 背驰 / 买卖点

### 用户口径
> 「不限制虚拟段的段数，甚至我们要放大虚拟段的权限，把虚拟段当成是正常的确认段那样参与
>   中枢、背驰等构成，产出的结果可被回溯纠正」

### 改动
- **段中枢推导**（`derive_segment_zs_v2` 与 v1）：`allow_tentative` 时**所有虚拟段**（不限
  末段）与已确认段同等参与（延伸 / 悬置 / 离开 / 成枢窗口；含虚段中枢标 `tentative`）。
  （R125 只放行末段虚拟段；此处升级为全部虚拟段。）
- **`segment_points.usable_indices`**：返回全部 `_usable(..., allow_tentative)` 的段
  （虚拟段不限末段）→ 段背驰的确认集合 / 连接段 / 离开集合与虚拟段同口径。
- **R70 一类点回填门放宽**：从「离开段对象必须就是当前最末虚拟段（`segs[-1]` 未确认）」
  改为「**背驰离开侧止于当前最后一个可用段**」（`sdiv.leave_seg_idx == 最后可用段`）：
  连接段（合成对象、span 覆盖到当前虚拟尾）也允许结构一类点；仍保留 R70 的
  「`price_dt=报出根`、`anchor_dt=真实极值`」不回填原则；背驰来自旧段时仍拒绝。
- 结果身份照旧：参与对象含虚拟段 ⇒ 中枢 `tentative` / 点 `provisional` ⇒ 走暂定推送与撤销、
  `_traceback_void_check` 回溯对账（锚定段被 strict 重划 → 回溯作废）、图上 ×/重报。
- `SEG_TENTATIVE_ENABLED=False` 仍可整体退回「只认已确认段」。
- `SEG_REPLAY_CACHE_VER` v41 → **v42**；ruff / 全量 pytest 全绿；版本 1.11.84-r127。

### 影响
全链路「虚拟段 = 正常段」：中枢、段背驰、一/二/三类买卖点（含结构一类点）都可用虚拟段
构成；数量可能增加且带 provisional，随后按暂定生命周期 / 回溯纠错。

## R128 · [2026-12-18] 虚拟段遵守 71/81 课：转折处第三笔未破第一笔结束位置 → 不成新段（待定反转）

### 背景（用户提问「末笔不创三笔的极致能成段吗」+ 选 A）
查原文：
- 65 课：「线段至少有三笔……前三笔必须有重叠的部分」「只要构成有重叠部分的前三笔，那么必然会形成一线段」；
- 71 课：「从转折点开始……第三笔破点第一笔的结束位置，那么，新的线段一定形成」；
  「第三笔完全在第一笔的范围内……这三笔就分不出是向上还是向下……1、先破第一笔的结束位置→
  新的线段显然成立；2、先破第一笔的开始位置→旧线段依然延续，新线段没有出现」；
- 81 课 5/7：「如果 5＝7 或者 5 低于 7，都是一段，如果 5 高于 7，都是３段」；
- 78 课：「线段完全不必要一波比一波高或低」（古怪线段；段内极值可超端点）。
⇒ 原文**没有**「第三笔必须创三笔极值」的硬条件；但**转折处**第三笔未破第一笔结束位置时
  三笔方向未定、不能直接定成新段（要等后续突破）。确认段（feature_seq）已按此实现；
  **虚拟段（race）**原先「三笔完成即终结、不校验攻击笔是否创新极值」（2026-09-21 有意口径）
  → 会划出「第三笔未破第一笔结束位置」的虚拟段（KORU 5m 12-17 回试段 22:55→03:35：
  下 5.969 / 上 / 下 5.981，第三笔未创新低 → R124 三买架在其上）。用户 2026-12-18 选 A。

### 改动
- `segment._derive_race`（虚拟段 / race 模式）：
  · 三笔成段新增「**第三笔必须破第一笔结束位置**」：新段 down → 第三笔终点低 < 第一笔终点低；
    新段 up → 第三笔终点高 > 第一笔终点高；
  · 未破 ⇒ 不新开段，挂「**待定反转** `turn=c`」：后续先破第一笔结束位置 → 新段自 c 成立；
    父段方向笔先破第一笔开始位置（或收复父段极值）→ 旧段延续、清待定（= 71 课两种结局）；
  · 其余 race 逻辑（①收复 ②毁坏 R10 开段校验、端点/末段钳制）不变。
- 确认段（feature_seq）不变（本就遵守 71/81/78 课；`tests/test_seg_original_text.py`）。
- `SEG_REPLAY_CACHE_VER` v42 → **v43**；ruff / 全量 pytest 全绿；版本 1.11.85-r128。

### 预期影响
- KORU 5m 2026-12-17 03:45 的 R124 三买（架在「第三笔未创新低」的虚拟回试段上）不再出现；
- 「第三笔未破第一笔结束位置」的虚拟段会晚出/不出（等突破确认），虚拟段数量减少。

