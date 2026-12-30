# 研究/回测工具链（2026-11-14 安装）

> 这些是**研究/测试/观测工具**，不是监控运行时依赖；不装也不影响线上。
> 安装位置：`/opt/chanlun/.venv`；pyproject 可选组：`research` / `quality` / `dev`。

## 已安装

| 包 | 版本 | 用途 |
|---|---|---|
| duckdb | 2.0.0 | Parquet/SQLite 多品种多周期研究；SQL 联接回测数据 |
| quantstats | 0.0.86 | 收益 tearsheet、夏普/回撤/分布 |
| optuna | 5.0.0 | 参数搜索（背驰阈值/级别窗口/等待根数） |
| ccxt | 4.5.92 | 多交易所历史行情研究（生产数据链路仍用自建适配器） |
| hypothesis | 6.170.15 | property-based 测试：一致性/幂等/边界 |
| pytest-benchmark | 5.3.1 | 回放/引擎性能基准 |
| structlog | 26.1.0 | 结构化日志（可选，非替换现有 logger） |
| prometheus-client | 0.26.0 | 指标导出（若以后加 /metrics） |
| pydantic-settings | 2.16.3 | 配置校验（重构 config.py 时可用） |

## 常用示例

```bash
cd /opt/chanlun

# DuckDB 直接查 Parquet/CSV/SQLite
.venv/bin/python - <<'PY'
import duckdb
duckdb.sql("select count(*) from range(1000)").show()
PY

# QuantStats：给收益序列出指标
.venv/bin/python - <<'PY'
import pandas as pd, quantstats as qs
r = pd.Series([0.001, -0.002, 0.003], index=pd.date_range("2026-01-01", periods=3))
print(qs.stats.sharpe(r), qs.stats.max_drawdown(r))
PY

# Hypothesis 一致性测试骨架
.venv/bin/python -m pytest -q --benchmark-only   # 已有 benchmark 用例时
```

## 注意

- QuantStats 会带 `yfinance/matplotlib/seaborn` 等依赖；仅研究用，不接监控进程。
- CCXT 仅用于研究侧拉历史/多交易所对比；生产多源链路不要临时换成 CCXT，避免引入新的限流/字段差异。
- DuckDB 2.x API：`duckdb.sql(...).fetchall()`，不再用 `.fetchone()`（关系对象每次调用重新执行）。
- 备份工具 `restic` 未安装：需要先决定仓库位置/密码，再单独配置；不要混入本次工具链。
