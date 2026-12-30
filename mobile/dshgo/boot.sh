#!/usr/bin/env bash
# =============================================================================
#  DSH Go 引擎启动钩子：由 dsh-go 插件 local-chanlun 在引擎启动时调用。
#  幂等：已在运行就退出；带 flock 防与手动 `chanlun start` 撞车。
#  只做「确保在跑」，不做停止。
# =============================================================================
set -uo pipefail

BASE="${CHANLUN_DIR:-/opt/chanlun}"
LOG="$BASE/logs/engine_boot.log"
mkdir -p "$BASE/logs"
exec >>"$LOG" 2>&1

echo "=== $(date '+%F %T') 引擎启动钩子 ==="

# 内存守护（2026-12-08 DSH 排障时加入；不需要就删掉下面这一行）
[ -x /root/.dsh/guards/engine-mem-guard.sh ] && bash /root/.dsh/guards/engine-mem-guard.sh start >/dev/null 2>&1 || true

# WorkBuddy 账号池守护（2026-12-10「API 已过期」排障时加入；不需要就删掉下面这一行）
[ -x /root/.dsh/guards/workbuddy-pool-guard.sh ] && bash /root/.dsh/guards/workbuddy-pool-guard.sh start >/dev/null 2>&1 || true

if [ ! -x "$BASE/.venv/bin/python" ] || [ ! -x "$BASE/mobile/dshgo/ctl.sh" ]; then
    echo "项目或 venv 不在（$BASE），跳过"
    exit 0
fi

exec 9>/tmp/chanlun-boot.lock
if ! flock -n 9; then
    echo "另一个启动流程正在跑，跳过"
    exit 0
fi

mkdir -p "$BASE/runtime"
# 默认 Streamlit 面板按需启动；用户可用 `chanlun panel auto` 恢复随服务启动
if [ ! -f "$BASE/PANEL_AUTOSTART" ]; then
    touch "$BASE/runtime/panel.off"
fi

if (exec 3<>/dev/tcp/127.0.0.1/8765) 2>/dev/null; then
    echo "监控服务已在运行，跳过"
    exit 0
fi

echo "开始启动监控服务"
bash "$BASE/mobile/dshgo/ctl.sh" start
if [ -x "$BASE/mobile/ashare_ctl.sh" ]; then
    bash "$BASE/mobile/ashare_ctl.sh" start >> "$BASE/logs/engine_boot.log" 2>&1 || true
fi

echo "=== 钩子结束 $(date '+%F %T') ==="
