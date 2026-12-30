#!/usr/bin/env bash
# 本地 CI 门禁（2026-11-13 验收整改）：无 GitHub Actions 时的同口径替代。
#
# 覆盖四类门禁（任一失败 → 非 0 退出）：
#   1. 静态检查    ruff check .
#   2. 单测+覆盖率  pytest --cov=.（fail_under 见 pyproject.toml [tool.coverage.report]）
#   3. 配置一致性  .env.example 与源码读取键一致（scripts/gen_env_example.py --check）
#   4. 配置卫生    .env 无重复键/孤儿键（scripts/config_audit.py --check）
#
# 用法：
#   bash scripts/ci.sh               # 全量门禁（手机 proot 实测约 30~60s）
#   bash scripts/ci.sh --no-cov      # 跳过覆盖率（快速回归，仍跑 pytest）
#   bash scripts/ci.sh --skip-config # 跳过配置两项（无 .env 的 CI 环境适用）
#   bash scripts/ci.sh --no-lint     # 仅排障用：跳过 ruff（正式门禁不得使用）
#   bash scripts/ci.sh --mypy        # 额外跑 mypy（历史存量多，默认不阻断）
#
# 说明：本脚本是门禁**唯一入口**；scripts/quality_gate.sh 已收敛为它的别名。
set -euo pipefail
cd "$(dirname "$0")/.."

PY=".venv/bin/python"
RUFF=".venv/bin/ruff"
if [[ ! -x "$PY" ]]; then
  echo "[ci] 找不到 $PY：请先创建项目 venv 并安装 dev 依赖" >&2
  exit 2
fi

RUN_COV=1
RUN_CONFIG=1
RUN_LINT=1
RUN_MYPY=0
for arg in "$@"; do
  case "$arg" in
    --no-cov) RUN_COV=0 ;;
    --no-lint) RUN_LINT=0 ;;
    --skip-config) RUN_CONFIG=0 ;;
    --mypy) RUN_MYPY=1 ;;
    -h|--help)
      sed -n '2,22p' "$0"
      exit 0
      ;;
    *)
      echo "[ci] 未知参数: $arg（支持 --no-cov / --no-lint / --skip-config / --mypy）" >&2
      exit 2
      ;;
  esac
done

step() { printf '\n[ci] %s\n' "$1"; }

STEP=1
TOTAL=1                                  # pytest 恒跑
if [[ "$RUN_LINT" == "1" ]]; then TOTAL=$((TOTAL + 1)); fi
if [[ "$RUN_CONFIG" == "1" ]]; then TOTAL=$((TOTAL + 2)); fi

if [[ "$RUN_LINT" == "1" ]]; then
  step "$STEP/$TOTAL ruff check"
  "$RUFF" check .
  STEP=$((STEP + 1))
else
  echo "[ci] 跳过 ruff（--no-lint，仅排障用）"
fi

step "$STEP/$TOTAL pytest"
if [[ "$RUN_COV" == "1" ]]; then
  "$PY" -m pytest -q --cov=. --cov-report=term
else
  "$PY" -m pytest -q
fi
STEP=$((STEP + 1))

if [[ "$RUN_CONFIG" == "1" ]]; then
  step "$STEP/$TOTAL .env.example 与源码读取键一致"
  "$PY" scripts/gen_env_example.py --check
  STEP=$((STEP + 1))

  step "$STEP/$TOTAL .env 无重复键/孤儿键"
  if [[ -f .env ]]; then
    "$PY" scripts/config_audit.py --check
  else
    echo "[ci] 无 .env 文件（部署机首次 cp 前可跳过）"
  fi
  STEP=$((STEP + 1))
else
  echo "[ci] 跳过配置门禁（--skip-config）"
fi

if [[ "$RUN_MYPY" == "1" ]]; then
  step "extra mypy（不参与默认门禁）"
  "$PY" -m mypy .
fi

printf '\n[ci] OK：全部门禁通过\n'
