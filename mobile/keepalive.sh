#!/usr/bin/env bash
# =============================================================================
#  保活守护（Termux 侧，2026-11-07）
#
#  为什么还需要它 —— 已经有了 proc_watchdog.py？
#    proc_watchdog 跑在 proot 里，管的是「main.py 心跳失联」。它管不了三件事：
#      ① proot 主进程整体死掉（被系统冻结→OOM→杀）—— 里面四个进程一起没了；
#      ② 通知桥（Termux 侧）被杀；
#      ③ wake-lock 丢失（Termux 重启后不会自动重新持锁）。
#    本脚本在 **Termux 宿主** 层兜这三件事。两层看门狗职责不重叠。
#
#  用法：
#      bash ~/chanlun/mobile/keepalive.sh          # 前台（调试，能看日志）
#      在 chanlun.sh start 里自动后台拉起（推荐）
#
#  环境变量：
#      CHANLUN_KEEPALIVE_INTERVAL=60   巡检间隔秒
#      CHANLUN_KEEPALIVE_NOTIFY=1      是否同时守护通知桥（0=不管）
# =============================================================================
set -uo pipefail

HOST_DIR="${CHANLUN_HOST_DIR:-$HOME/chanlun}"
BRIDGE_DIR="${CHANLUN_BRIDGE_DIR:-$HOME/chanlun-bridge}"
INTERVAL="${CHANLUN_KEEPALIVE_INTERVAL:-60}"
WATCH_NOTIFY="${CHANLUN_KEEPALIVE_NOTIFY:-1}"
PROOT_PID_FILE="$HOST_DIR/runtime/proot.pid"
BRIDGE_PID_FILE="$HOST_DIR/runtime/notify_bridge.pid"
SELF_LOG="$HOST_DIR/logs/keepalive.log"

mkdir -p "$HOST_DIR/logs" "$HOST_DIR/runtime" 2>/dev/null || true

log() { printf '%s [keepalive] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

alive_from() {  # $1=pid 文件
    local f="$1" pid
    [ -f "$f" ] || return 1
    pid="$(tr -dc '0-9' < "$f" 2>/dev/null)"
    [ -n "${pid:-}" ] || return 1
    kill -0 "$pid" 2>/dev/null
}

port_up() {  # $1=port
    (exec 3<>/dev/tcp/127.0.0.1/"$1") 2>/dev/null && return 0
    return 1
}

ensure_wake_lock() {
    command -v termux-wake-lock >/dev/null 2>&1 || return 0
    # wake-lock 是"持锁计数"语义：重复持不会报错也不会叠加伤害，直接调
    termux-wake-lock 2>/dev/null || true
}

ensure_proot() {
    if alive_from "$PROOT_PID_FILE" && port_up 8512; then
        return 0
    fi
    log "★ proot 会话或面板端口异常（pid 活=$(alive_from "$PROOT_PID_FILE" && echo 是 || echo 否) / 端口=$(port_up 8512 && echo 通 || echo 断)），重启全部"
    # 先彻底 stop 再 start，避免残留抢端口
    bash "$HOST_DIR/mobile/chanlun.sh" stop  >>"$SELF_LOG" 2>&1 || true
    sleep 2
    bash "$HOST_DIR/mobile/chanlun.sh" start >>"$SELF_LOG" 2>&1 || true
}

ensure_notify() {
    [ "$WATCH_NOTIFY" = "1" ] || return 0
    alive_from "$BRIDGE_PID_FILE" && return 0
    log "★ 通知桥不在了，重新拉起"
    bash "$HOST_DIR/mobile/chanlun.sh" notify-start >>"$SELF_LOG" 2>&1 || true
}

trap 'log "收到退出信号，收工"; exit 0' INT TERM HUP

log "保活启动  间隔=${INTERVAL}s  守护通知桥=$WATCH_NOTIFY  pid=$$"
while :; do
    ensure_wake_lock
    ensure_proot
    ensure_notify
    sleep "$INTERVAL"
done
