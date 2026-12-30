#!/usr/bin/env bash
# =============================================================================
#  缠论监测 · DSH Go（本机 Ubuntu）适配版控制入口
#
#  本机没有 Termux：DSH Go App 自带的 Ubuntu 24.04（glibc + Python 3.12 + root）
#  已经就是 mobile/README.md 里「proot Ubuntu」那一层，所以这里不再套第二层 proot，
#  直接把项目放在 /opt/chanlun，用项目的 mobile/inner_ctl.sh 管四个进程，
#  再把通知队列接到 DSH Go 的「手机操控」桥上（替换 Termux:API 的 termux-notification）。
#
#  用法：
#      chanlun start     启动（四进程 + 通知桥，后台常驻）
#      chanlun stop      全部停止
#      chanlun status    进程 / 端口 / 通知桥状态
#      chanlun logs [panel|chartapi|monitor|watchdog|sup|notify]
#      chanlun restart [monitor|chartapi|panel|quant|gallery|notify|all]
#      chanlun quant [start|stop|restart|status]
#      chanlun gallery [start|stop|restart|status]
#      chanlun doctor    自检
# =============================================================================
set -uo pipefail

BASE="${CHANLUN_DIR:-/opt/chanlun}"
PY="$BASE/.venv/bin/python"
RUNTIME="$BASE/runtime"
LOGS="$BASE/logs"
SUP_PID_FILE="$RUNTIME/supervisor.pid"
NOTIFY_PID_FILE="$RUNTIME/notify_bridge.pid"
MODE_PID_FILE="$RUNTIME/mode_manager.pid"
ASHARE_PID_FILE="$RUNTIME/ashare_monitor.pid"
SUP_LOG="$LOGS/proot_supervisor.log"
NOTIFY_LOG="$LOGS/notify_bridge.log"
MODE_LOG="$LOGS/mode_manager.log"
PANEL_PORT="${CHANLUN_PANEL_PORT:-8512}"
CHART_PORT="${CHARTAPI_PORT:-8765}"
QUANT_DIR="${CHANLUN_QUANT_DIR:-/root/workspace/chanlun-quant}"
QUANT_SERVICE="$QUANT_DIR/scripts/paper_service.sh"
GALLERY_SERVICE="$QUANT_DIR/scripts/gallery_service.sh"
SELF="${BASH_SOURCE[0]}"

say() { printf '[chanlun] %s\n' "$*"; }
err() { printf '[chanlun][错误] %s\n' "$*" >&2; }

port_up() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
panel_enabled() { [ ! -f "$RUNTIME/panel.off" ]; }
pid_alive() { [ -n "${1:-}" ] && kill -0 "$1" 2>/dev/null; }
read_pid() { [ -f "$1" ] && tr -dc '0-9' < "$1" 2>/dev/null; }
ashare_archived() {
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

wait_ports() {  # $1=超时秒
    local deadline=$(( $(date +%s) + ${1:-180} ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        if port_up "$CHART_PORT" && { ! panel_enabled || port_up "$PANEL_PORT"; }; then return 0; fi
        sleep 2
    done
    return 1
}

start_notify_bridge() {
    # 单实例：先把所有旧的通知桥进程清掉（pid 文件可能因异常停止而失配），再起一个
    pkill -f -- "dshgo/notify_bridge\.py" 2>/dev/null || true
    rm -f "$NOTIFY_PID_FILE"
    # 通知桥是纯标准库脚本，用系统 python3 即可，不再依赖监控 venv；
    # 监控 venv 升级/重建/损坏时通知单元仍能独立运行。
    local python
    python="$(command -v python3 2>/dev/null || true)"
    [ -n "$python" ] || python="$PY"
    mkdir -p "$LOGS"
    mkdir -p "${CHANLUN_BRIDGE_DIR:-/opt/chanlun-bridge}/notify"
    setsid bash -c "echo \$\$ > '$NOTIFY_PID_FILE'; exec '$python' -u '$BASE/mobile/dshgo/notify_bridge.py'" \
        >> "$NOTIFY_LOG" 2>&1 < /dev/null &
    sleep 2
    if pid_alive "$(read_pid "$NOTIFY_PID_FILE")"; then
        say "通知桥已启动 pid=$(cat "$NOTIFY_PID_FILE")"
    else
        err "通知桥启动失败，看 $NOTIFY_LOG"
        return 1
    fi
}

stop_notify_bridge() {
    pkill -f -- "dshgo/notify_bridge\.py" 2>/dev/null || true
    rm -f "$NOTIFY_PID_FILE"
}

# ---------------------------------------------------------------- 量化/画廊单元
pid_file_alive() {
    local pid; pid="$(read_pid "$1")"
    pid_alive "$pid"
}

quant_running() {
    pid_file_alive "$QUANT_DIR/state/engine.pid" && return 0
    pid_file_alive "$QUANT_DIR/state/paper.supervisor.pid" && return 0
    return 1
}

start_quant() {
    [ -f "$QUANT_SERVICE" ] || { say "未找到量化服务脚本：$QUANT_SERVICE"; return 0; }
    if quant_running; then
        say "量化服务已在运行"
        return 0
    fi
    if bash "$QUANT_SERVICE" start >> "$LOGS/quant_service.log" 2>&1; then
        say "量化服务已启动"
    else
        say "⚠️ 量化服务启动失败（不影响监控/图表，见 logs/quant_service.log）"
    fi
}

stop_quant() {
    [ -f "$QUANT_SERVICE" ] || return 0
    bash "$QUANT_SERVICE" stop >> "$LOGS/quant_service.log" 2>&1 || true
}

gallery_running() {
    pid_file_alive "$QUANT_DIR/state/gallery.pid" && return 0
    pid_file_alive "$QUANT_DIR/state/gallery.supervisor.pid" && return 0
    return 1
}

start_gallery() {
    [ -f "$GALLERY_SERVICE" ] || return 0
    bash "$GALLERY_SERVICE" start >> "$LOGS/quant_service.log" 2>&1 || true
}

stop_gallery() {
    [ -f "$GALLERY_SERVICE" ] || return 0
    bash "$GALLERY_SERVICE" stop >> "$LOGS/quant_service.log" 2>&1 || true
}

cmd_quant() {
    local action="${1:-status}"
    [ -f "$QUANT_SERVICE" ] || { err "未找到量化服务脚本：$QUANT_SERVICE"; return 1; }
    case "$action" in
        start|stop|restart|status) bash "$QUANT_SERVICE" "$action" ;;
        *) echo "用法：chanlun quant [start|stop|restart|status]" >&2; return 2 ;;
    esac
}

cmd_gallery() {
    local action="${1:-status}"
    [ -f "$GALLERY_SERVICE" ] || { err "未找到画廊服务脚本：$GALLERY_SERVICE"; return 1; }
    case "$action" in
        start|stop|restart|status) bash "$GALLERY_SERVICE" "$action" ;;
        *) echo "用法：chanlun gallery [start|stop|restart|status]" >&2; return 2 ;;
    esac
}

start_ashare() {
    local f="$BASE/mobile/ashare_ctl.sh"
    [ -x "$f" ] || return 0
    if ashare_archived; then
        say "A股监控已封存（未完善方案），跳过启动"
        return 0
    fi
    local pid; pid="$(read_pid "$ASHARE_PID_FILE")"
    if pid_alive "$pid"; then return 0; fi
    bash "$f" start >> "$LOGS/ashare_monitor.log" 2>&1 || true
}

stop_ashare() {
    [ -x "$BASE/mobile/ashare_ctl.sh" ] || return 0
    bash "$BASE/mobile/ashare_ctl.sh" stop >> "$LOGS/ashare_monitor.log" 2>&1 || true
}

start_mode_manager() {
    mkdir -p "$RUNTIME" "$LOGS"
    local pid; pid="$(read_pid "$MODE_PID_FILE")"
    if pid_alive "$pid"; then
        say "模式守护已在运行 pid=$pid"
        return 0
    fi
    rm -f "$MODE_PID_FILE"
    [ -x "$PY" ] || return 0
    setsid bash -c "echo \$\$ > '$MODE_PID_FILE'; exec '$PY' -u '$BASE/mobile/dshgo/mode_manager.py'" \
        >> "$MODE_LOG" 2>&1 < /dev/null &
    sleep 1
    if pid_alive "$(read_pid "$MODE_PID_FILE")"; then
        say "模式守护已启动 pid=$(cat "$MODE_PID_FILE")"
    else
        say "模式守护未启动（看 $MODE_LOG）"
    fi
}

stop_mode_manager() {
    local pid; pid="$(read_pid "$MODE_PID_FILE")"
    if pid_alive "$pid"; then kill -TERM "$pid" 2>/dev/null || true; fi
    pkill -f -- "dshgo/mode_manager\.py" 2>/dev/null || true
    rm -f "$MODE_PID_FILE"
}

cmd_start() {
    [ -x "$PY" ] || { err "venv 不存在：$PY。先跑 bash $BASE/mobile/pip_setup.sh"; return 1; }
    mkdir -p "$RUNTIME" "$LOGS"
    local old; old="$(read_pid "$SUP_PID_FILE")"
    if pid_alive "$old"; then
        if port_up "$CHART_PORT" && { ! panel_enabled || port_up "$PANEL_PORT"; }; then
            say "已在运行（supervisor pid=$old）"
            start_notify_bridge
            start_mode_manager
            start_ashare
            start_quant
            start_gallery
            return 0
        fi
        # 独立性：supervisor 还在时绝不整栈重启。只请求它巡检缺失单元，
        # 健康单元（monitor/quant 等）保持不动；否则点一下 start 会打断正在交易的量化。
        say "supervisor 在（pid=$old）但端口未就绪，请求按单元补齐（不整栈停）"
        [ -d "$RUNTIME" ] && printf 'ctl start: check missing units %s\n' \
            "$(date -u '+%Y-%m-%d %H:%M:%S')" > "$RUNTIME/restart.request"
        local i ready=0
        for i in $(seq 1 60); do
            if port_up "$CHART_PORT" && { ! panel_enabled || port_up "$PANEL_PORT"; }; then
                ready=1
                break
            fi
            sleep 1
        done
        start_notify_bridge
        start_mode_manager
        start_ashare
        start_quant
        start_gallery
        if [ "$ready" = 1 ]; then
            say "✔ 已就绪"
            return 0
        fi
        err "端口仍未就绪，只看对应单元日志；可 chanlun restart chartapi"
        return 1
    fi

    if panel_enabled; then
        say "启动四进程（monitor / chartapi / panel / watchdog）…"
    else
        say "启动三进程（monitor / chartapi / watchdog；面板按需）…"
    fi
    setsid bash -c "echo \$\$ > '$SUP_PID_FILE'; exec bash '$BASE/mobile/inner_ctl.sh' start" \
        >> "$SUP_LOG" 2>&1 < /dev/null &
    local i
    for i in 1 2 3 4 5 6 7 8 9 10; do [ -s "$SUP_PID_FILE" ] && break; sleep 0.5; done
    say "supervisor pid=$(read_pid "$SUP_PID_FILE")"
    local sup_pid
    sup_pid="$(read_pid "$SUP_PID_FILE")"
    if ! pid_alive "$sup_pid"; then
        err "supervisor 启动后未能常驻（看 logs/sup.log；可能已有另一个 supervisor 持锁）"
        return 1
    fi

    if wait_ports 240; then
        say "✔ 已就绪"
        say "   手机页（推荐）   http://127.0.0.1:$CHART_PORT/m/"
        if panel_enabled; then
            say "   Streamlit 面板  http://127.0.0.1:$PANEL_PORT/"
        else
            say "   面板按需启动     chanlun panel"
        fi
        start_notify_bridge
        start_mode_manager
        start_ashare
        start_quant
        start_gallery
        return 0
    fi
    err "端口 240 秒内未就绪，看日志： chanlun logs sup / panel / chartapi"
    return 1
}

cmd_stop() {
    say "停止四进程…"
    mkdir -p "$RUNTIME"
    # 先停量化，避免监控停后量化引擎继续交易（各单元仍可单独启停）。
    stop_quant
    # 先立停止旗子再动 supervisor：supervisor 每 30s 才醒一次，若先删旗子它会
    # 把刚杀掉的进程重新拉起来（本机实测过一次竞态）。
    : > "$RUNTIME/.stopping"
    local pid; pid="$(read_pid "$SUP_PID_FILE")"
    if pid_alive "$pid"; then
        kill -TERM "$pid" 2>/dev/null || true
        for _ in $(seq 1 15); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
        kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$SUP_PID_FILE"
    if [ -f "$BASE/mobile/inner_ctl.sh" ]; then
        bash "$BASE/mobile/inner_ctl.sh" stop >/dev/null 2>&1 || true
    fi
    # 兜底：清掉可能漏网的进程（与 inner_ctl 的匹配口径一致）
    pkill -f -- "-u main\.py"           2>/dev/null || true
    pkill -f -- "run_chartapi\.py"      2>/dev/null || true
    pkill -f -- "streamlit run web\.py" 2>/dev/null || true
    pkill -f -- "proc_watchdog\.py"     2>/dev/null || true
    for _ in $(seq 1 20); do
        port_up "$PANEL_PORT" || port_up "$CHART_PORT" || break
        sleep 1
    done
    rm -f "$RUNTIME/.stopping" "$RUNTIME/monitor.pid" "$RUNTIME/chartapi.pid" \
          "$RUNTIME/panel_svc.pid" "$RUNTIME/watchdog.pid"
    stop_notify_bridge
    stop_gallery
    if [ "${CHANLUN_KEEP_MODE_MANAGER:-0}" != "1" ]; then
        stop_mode_manager
        stop_ashare
    fi
    say "已停止"
}

cmd_restart() {
    local unit="${1:-all}"
    case "$unit" in
        all)
            cmd_stop
            sleep 2
            cmd_start
            ;;
        monitor|chartapi|watchdog)
            bash "$BASE/mobile/inner_ctl.sh" restart-unit "$unit"
            if [ "$unit" = chartapi ]; then
                local i
                for i in $(seq 1 30); do
                    port_up "$CHART_PORT" && break
                    sleep 1
                done
                if port_up "$CHART_PORT"; then say "chartapi 已重启并就绪"; else
                    err "chartapi 30s 内未就绪，看 logs/chartapi_stdout.log"; return 1
                fi
            fi
            ;;
        panel|panel_svc)
            bash "$BASE/mobile/inner_ctl.sh" restart-unit panel_svc
            ;;
        quant)
            bash "$QUANT_SERVICE" restart
            ;;
        gallery)
            bash "$GALLERY_SERVICE" restart
            ;;
        notify)
            stop_notify_bridge
            sleep 1
            start_notify_bridge
            ;;
        mode)
            stop_mode_manager
            start_mode_manager
            ;;
        *)
            err "未知单元：$unit（可选 all|monitor|chartapi|panel|quant|gallery|notify|mode）"
            return 2
            ;;
    esac
}

cmd_status() {
    local rc=0
    echo "============================================="
    echo " 项目目录 : $BASE"
    echo " Python   : $($PY -V 2>&1)"
    echo "============================================="
    local pid; pid="$(read_pid "$SUP_PID_FILE")"
    if pid_alive "$pid"; then echo " supervisor  ● 运行中 pid=$pid"; else echo " supervisor  ○ 未运行"; rc=1; fi
    local name f p
    for name in monitor chartapi panel_svc watchdog; do
        if [ "$name" = "panel_svc" ] && ! panel_enabled; then continue; fi
        f="$RUNTIME/$name.pid"; p="$(read_pid "$f")"
        if pid_alive "$p"; then printf ' %-11s ● 运行中 pid=%s\n' "$name" "$p"
        else printf ' %-11s ○ 未运行\n' "$name"; rc=1; fi
    done
    echo "---------------------------------------------"
    if ! panel_enabled; then
        if port_up "$PANEL_PORT"; then echo " 面板     ● 按需运行中 http://127.0.0.1:$PANEL_PORT/";
        else echo " 面板     ○ 按需启动（chanlun panel）"; fi
    elif port_up "$PANEL_PORT"; then echo " 面板     ● http://127.0.0.1:$PANEL_PORT/"; else echo " 面板     ○ 端口 $PANEL_PORT 未监听"; rc=1; fi
    if port_up "$CHART_PORT"; then echo " 图表服务 ● http://127.0.0.1:$CHART_PORT/"; else echo " 图表服务 ○ 端口 $CHART_PORT 未监听"; rc=1; fi
    echo "---------------------------------------------"
    pid="$(read_pid "$NOTIFY_PID_FILE")"
    if pid_alive "$pid"; then echo " 通知桥   ● 运行中 pid=$pid"; else echo " 通知桥   ○ 未运行"; rc=1; fi
    if [ -f "$QUANT_SERVICE" ]; then
        if quant_running; then
            echo " 量化服务 ● 运行中 engine=$(read_pid "$QUANT_DIR/state/engine.pid" 2>/dev/null || echo -)"
        else
            echo " 量化服务 ○ 未运行（chanlun quant start）"
        fi
        if gallery_running || (command -v curl >/dev/null 2>&1 && curl -s -m 2 -o /dev/null "http://127.0.0.1:8779/trades/"); then
            echo " 交易画廊 ● 运行中 http://127.0.0.1:8779/trades/"
        else
            echo " 交易画廊 ○ 未运行（chanlun gallery start）"
        fi
    fi
    echo " 队列待发 : $(ls /opt/chanlun-bridge/notify 2>/dev/null | grep -c '\.json$') 条"
    pid="$(read_pid "$MODE_PID_FILE")"
    if pid_alive "$pid"; then echo " 模式守护 ● 运行中 pid=$pid"; else echo " 模式守护 ○ 未运行"; fi
    if [ -f "$RUNTIME/mode.json" ]; then
        "$PY" -c "import json;d=json.load(open('$RUNTIME/mode.json'));print(' 当前模式 : %s（futures_ok=%s spot_ok=%s）' % (d.get('mode'),d.get('futures_ok'),d.get('spot_ok')))" 2>/dev/null || true
    fi
    if ashare_archived; then
        echo " A股监控  ○ 已封存（未完善方案，不启动）"
    else
        pid="$(read_pid "$ASHARE_PID_FILE")"
        if pid_alive "$pid"; then echo " A股监控  ● 运行中 pid=$pid"; else echo " A股监控  ○ 未运行（ashare_ctl.sh start）"; fi
    fi
    echo "============================================="
    return "$rc"
}

cmd_panel() {
    local action="${1:-start}"
    case "$action" in
      start|on)
        mkdir -p "$RUNTIME" "$LOGS"
        [ -x "$PY" ] || { err "venv 不存在：$PY"; return 1; }
        if port_up "$PANEL_PORT"; then
            say "面板已在运行 http://127.0.0.1:$PANEL_PORT/"
            return 0
        fi
        # 按需启动：保持 panel.off 标记，supervisor 不会接管/重启它
        : > "$RUNTIME/panel.off"
        ( cd "$BASE" && exec setsid env \
            STREAMLIT_SERVER_HEADLESS=true \
            STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
            STREAMLIT_SERVER_FILE_WATCHER_TYPE=none \
            STREAMLIT_SERVER_RUN_ON_SAVE=false \
            "$PY" -m streamlit run web.py \
            --server.port "$PANEL_PORT" --server.address 127.0.0.1 ) \
            >> "$LOGS/panel_stdout.log" 2>&1 < /dev/null &
        echo $! > "$RUNTIME/panel_svc.pid"
        local i
        for i in $(seq 1 60); do port_up "$PANEL_PORT" && break; sleep 1; done
        if port_up "$PANEL_PORT"; then
            say "面板已启动（按需，不常驻）：http://127.0.0.1:$PANEL_PORT/"
        else
            err "面板 60 秒内未就绪，看 logs/panel_stdout.log"
            return 1
        fi
        ;;
      stop|off)
        pkill -f -- "streamlit run web\.py" 2>/dev/null || true
        rm -f "$RUNTIME/panel_svc.pid"
        say "面板已停止（按需模式）"
        ;;
      auto)
        rm -f "$RUNTIME/panel.off"
        say "已恢复：面板随服务启动（下次 start/restart 生效）"
        ;;
      *)
        echo "用法：chanlun panel [start|stop|auto]" >&2
        return 2
        ;;
    esac
}

cmd_logs() {
    case "${1:-panel}" in
        panel)     tail -n 200 -f "$LOGS/panel_stdout.log" ;;
        chartapi)  tail -n 200 -f "$LOGS/chartapi_stdout.log" ;;
        monitor)   tail -n 200 -f "$LOGS/monitor_stdout.log" ;;
        watchdog)  tail -n 200 -f "$LOGS/watchdog.log" ;;
        sup)       tail -n 200 -f "$SUP_LOG" ;;
        notify)    tail -n 200 -f "$NOTIFY_LOG" ;;
        mode)      tail -n 200 -f "$MODE_LOG" ;;
        *) echo "可选：panel | chartapi | monitor | watchdog | sup | notify | mode"; return 2 ;;
    esac
}

cmd_doctor() {
    echo "================ 环境自检 ================"
    local ok=0
    chk() { local desc="$1"; shift; if "$@" >/dev/null 2>&1; then printf '  ✔ %s\n' "$desc"; else printf '  ✘ %s\n' "$desc"; ok=1; fi; }
    chk "项目目录" test -d "$BASE"
    chk ".venv" test -x "$PY"
    chk "czsc 可导入" "$PY" -c "import czsc"
    chk "streamlit 可导入" "$PY" -c "import streamlit"
    chk "fastapi 可导入" "$PY" -c "import fastapi"
    chk "websocket 可导入" "$PY" -c "import websocket"
    chk ".env 存在" test -f "$BASE/.env"
    chk "chartapi 端口" bash -c "(exec 3<>/dev/tcp/127.0.0.1/$CHART_PORT)"
    panel_enabled && chk "面板端口" bash -c "(exec 3<>/dev/tcp/127.0.0.1/$PANEL_PORT)"
    chk "DSH 手机桥配置" test -f /var/lib/dsh-app/phone/bridge.json
    echo ""
    if [ "$ok" = 0 ]; then echo "✔ 全部就绪"; else echo "✘ 有缺失项，看上面"; fi
    return "$ok"
}

case "${1:-}" in
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    restart) cmd_restart "${2:-all}" ;;
    status)  cmd_status ;;
    logs)    cmd_logs "${2:-panel}" ;;
    panel)   cmd_panel "${2:-start}" ;;
    quant)   cmd_quant "${2:-status}" ;;
    gallery) cmd_gallery "${2:-status}" ;;
    ashare)  bash "$BASE/mobile/ashare_ctl.sh" "${2:-status}" ;;
    doctor)  cmd_doctor ;;
    *)
        cat <<'USAGE'
用法: chanlun <命令>

  start     启动四进程 + 通知桥（后台常驻）
  stop      全部停止
  restart [单元]  重启全部，或只重启 monitor|chartapi|panel|quant|gallery|notify|mode
  quant [动作]     量化服务 start|stop|restart|status（独立于 chartapi）
  gallery [动作]   交易画廊 start|stop|restart|status
  status    进程 / 端口 / 通知桥 / 量化 / 画廊状态
  logs [名字]  跟踪日志：panel|chartapi|monitor|watchdog|sup|notify
  doctor    自检

  手机页： http://127.0.0.1:8765/m/
  面板：   http://127.0.0.1:8512/
USAGE
        exit 2 ;;
esac
