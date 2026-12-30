#!/usr/bin/env bash
# 质量门禁（2026-11-13 验收整改）：**已收敛到 scripts/ci.sh**，本脚本仅作兼容别名。
#
# 历史：2026-11-12 版本只跑 pytest + ruff，无覆盖率/配置门禁；
# 2026-11-13 起统一口径到 `scripts/ci.sh`（ruff + pytest --cov + 配置两项）。
#
# 用法：bash scripts/quality_gate.sh [--no-cov|--skip-config|--mypy]
set -euo pipefail
cd "$(dirname "$0")"
exec bash ./ci.sh "$@"
