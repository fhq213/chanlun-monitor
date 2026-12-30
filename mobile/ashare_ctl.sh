#!/usr/bin/env bash
# A 股独立监控进程控制（只监控 + 手机通知，不交易）
set -uo pipefail
BASE="${CHANLUN_DIR:-/opt/chanlun}"
PY="$BASE/.venv/bin/python"
RUNTIME="$BASE/runtime"
LOG="$BASE/logs/ashare_monitor.log"
PIDF="$RUNTIME/ashare_monitor.pid"
say() { printf '[ashare] %s\n' "$*"; }
alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
readpid() { [ -f "$PIDF" ] && tr -dc '0-9' < "$PIDF" 2>/dev/null; }
archived() {
    # 封存状态：ashare_config.json 里 archived=true 或 enabled=false ⇒ 永不启动
    [ -f "$BASE/ashare_config.json" ] || return 1
    "$PY" - "$BASE/ashare_config.json" 2>/dev/null <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        d = json.load(f)
except Exception:
    sys.exit(1)
sys.exit(0 if (d.get("archived") or not d.get("enabled", True)) else 1)
PYEOF
}
start() {
    if archived; then
        say "已封存（未完善方案，不启动）。如需恢复：改 ashare_config.json archived=false / enabled=true"
        return 0
    fi
    local pid; pid="$(readpid)"; if alive "$pid"; then say "已在运行 pid=$pid"; return 0; fi
    mkdir -p "$RUNTIME" "$BASE/logs"; rm -f "$PIDF"
    setsid bash -c "echo \$\$ > '$PIDF'; exec '$PY' -u '$BASE/mobile/ashare_monitor.py'" \
        >> "$LOG" 2>&1 < /dev/null &
    sleep 3
    if alive "$(readpid)"; then say "已启动 pid=$(cat "$PIDF")"; else say "启动失败，看 $LOG"; return 1; fi
}
stop() {
    local pid; pid="$(readpid)"
    if alive "$pid"; then kill -TERM "$pid" 2>/dev/null || true; fi
    pkill -f -- "mobile/ashare_monitor\.py" 2>/dev/null || true
    rm -f "$PIDF"; say "已停止"
}
status() {
    local pid; pid="$(readpid)"
    if archived; then
        say "已封存（未完善方案，不启动）"
    elif alive "$pid"; then
        say "运行中 pid=$pid"
    else
        say "未运行"
    fi
    echo "配置: $BASE/ashare_config.json"
    echo "日志: $LOG"
}
case "${1:-start}" in
    start) start ;;
    stop) stop ;;
    restart) stop; sleep 1; start ;;
    status) status ;;
    logs) tail -n 200 -f "$LOG" ;;
    *) echo "用法: $0 start|stop|restart|status|logs" >&2; exit 2 ;;
esac
