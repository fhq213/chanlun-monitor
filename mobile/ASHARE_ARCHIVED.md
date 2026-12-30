# A 股监控：已封存（未完善方案，不启动）

- 封存时间：2026-11-14
- 状态：**停止，不再自动启动**
- 配置：`ashare_config.json` 中 `enabled=false`、`archived=true`
- 代码/数据：全部保留（`mobile/ashare_monitor.py`、`mobile/ashare_ctl.sh`、
  `ashare_config.json`、`runtime/ashare_state.json`、`logs/ashare_monitor.log`），不删除。

## 为什么封存

它目前是“能跑但未完善”的独立方案，不具备生产级条件：

1. 没有纳入主 supervisor/watchdog：进程挂了不会自动拉起；
2. 没有节假日日历：节假日照常轮询（只是无新 K 线）；
3. 通知只回通用首页，没有 A 股专属图表/深链；
4. 没有接入 LevelGraph / QJT 区间套；引擎口径与币安共用（当前 race/refined）；
5. A 股数据只有约 320 根 15m / 321 根 1d，结构稳定性未验证；
6. 不处理涨跌停/停牌/集合竞价特殊规则。

## 启动入口的封存保护

- `mobile/ashare_ctl.sh start`：检测到 archived/enabled=false，直接拒绝启动；
- `mobile/dshgo/ctl.sh start/restart`：`start_ashare` 检测到封存，跳过；
- `mobile/dshgo/boot.sh`：仍会调用 `ashare_ctl.sh start`，但同上被拒绝；
- `chanlun status` 显示：`A股监控 ○ 已封存（未完善方案，不启动）`；
- 即使直接运行 `python mobile/ashare_monitor.py`，也会因 `enabled=false` 退出。

## 将来如何恢复

1. 编辑 `ashare_config.json`：`enabled` 改 `true`、`archived` 改 `false`（或删掉 archived）；
2. `bash mobile/ashare_ctl.sh start`；
3. 先 `bash mobile/ashare_ctl.sh status` / `logs` 确认；
4. 若要长期运行，建议先补：自监督、节假日日历、A 股图表深链、独立配置/限流。

> 本封存不涉及币安监控/图表/通知；它们继续正常运行。
