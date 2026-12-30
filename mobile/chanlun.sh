#!/usr/bin/env bash
# =============================================================================
#  Termux 侧唯一入口：缠论监测（手机版，2026-11-07）
#
#  用法（在 Termux 里，不是 proot 里）：
#      bash ~/chanlun/mobile/chanlun.sh start      # 全部拉起（后台常驻）
#      bash ~/chanlun/mobile/chanlun.sh stop       # 全部停止
#      bash ~/chanlun/mobile/chanlun.sh status     # 看进程与端口
#      bash ~/chanlun/mobile/chanlun.sh logs panel # 跟踪某个日志
#      bash ~/chanlun/mobile/chanlun.sh doctor     # 一键自检（先跑这个）
#      bash ~/chanlun/mobile/chanlun.sh notify-start / notify-stop
#
#  为什么 Android 上必须「Termux 宿主 + proot Ubuntu」两层：
#    czsc 1.0.1 只发布 glibc 的 manylinux 轮（manylinux_2_17_aarch64），
#    而 Termux 原生 Python 跑在 Android bionic libc 上 —— 两者 ABI 不兼容，
#    `pip install czsc` 在原生 Termux 里必失败（要么找不到轮，要么编译报错）。
#    proot-distro 的 Ubuntu 提供真正的 glibc，轮子直接装，无需编译。
#
#  ⚠️ 三层路径对应关系（改一处必须三处同步，否则"文件明明在、程序说没有"）
#      Termux 宿主                     proot Ubuntu 内
#      $HOME/chanlun            <--->  /opt/chanlun          （项目本体）
#      $HOME/chanlun-bridge     <--->  /opt/chanlun-bridge   （通知队列）
# =============================================================================
set -uo pipefail

DISTRO="${CHANLUN_DISTRO:-ubuntu}"
HOST_DIR="${CHANLUN_HOST_DIR:-$HOME/chanlun}"
BRIDGE_DIR="${CHANLUN_BRIDGE_DIR:-$HOME/chanlun-bridge}"
INNER_DIR="/opt/chanlun"
INNER_BRIDGE="/opt/chanlun-bridge"
PROOT_PID_FILE="$HOST_DIR/runtime/proot.pid"
SUPERVISOR_LOG="$HOST_DIR/logs/proot_supervisor.log"

say()  { printf '[chanlun] %s\n' "$*"; }
err()  { printf '[chanlun][错误] %s\n' "$*" >&2; }

port_up() {  # $1=port（回环，连不上是瞬时的）
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

check_env() {
    command -v proot-distro >/dev/null 2>&1 || {
        err "没装 proot-distro。先跑： bash ~/chanlun/mobile/termux_setup.sh"
        return 1
    }
    # proot-distro 的发行版目录名（ubuntu / ubuntu-24.04 视安装方式而定）
    if ! proot-distro list --installed 2>/dev/null | grep -q "^${DISTRO}\b"; then
        if ! ls "${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro/installed-rootfs/$DISTRO" >/dev/null 2>&1; then
            err "proot-distro 里没有 $DISTRO。先跑： bash ~/chanlun/mobile/termux_setup.sh"
            return 1
        fi
    fi
    [ -d "$HOST_DIR" ] || { err "项目目录不存在：$HOST_DIR"; return 1; }
    [ -f "$HOST_DIR/mobile/inner_ctl.sh" ] || {
        err "缺少 $HOST_DIR/mobile/inner_ctl.sh（项目没拷全？）"
        return 1
    }
    mkdir -p "$BRIDGE_DIR/notify" "$HOST_DIR/logs" "$HOST_DIR/runtime"
    return 0
}

# proot 里的命令统一走这里：显式 bind 两个目录 + 显式 bash（不依赖 login shell）
proot_run() {
    proot-distro login "$DISTRO" \
        --bind "$HOST_DIR:$INNER_DIR" \
        --bind "$BRIDGE_DIR:$INNER_BRIDGE" \
        -- /bin/bash "$INNER_DIR/mobile/inner_ctl.sh" "$@"
}

cmd_start() {
    check_env || return 1
    if [ -f "$PROOT_PID_FILE" ]; then
        local old
        old="$(tr -dc '0-9' < "$PROOT_PID_FILE" 2>/dev/null)"
        if [ -n "${old:-}" ] && kill -0 "$old" 2>/dev/null; then
            # 只看 pid 不够：proot 主进程可能活着而里面四进程全死了
            # （被 phantom process killer 干掉、或 supervisor 自己退了）。
            if port_up 8512; then
                say "已在运行（proot pid=$old，面板端口就绪）"
                say "看状态： bash ~/chanlun/mobile/chanlun.sh status"
            else
                say "proot 会话在（pid=$old）但面板端口 8512 不通 —— 内部进程可能已死。"
                say "  看日志： bash ~/chanlun/mobile/chanlun.sh logs sup"
                say "  强制重启： bash ~/chanlun/mobile/chanlun.sh restart"
            fi
            return 0
        fi
        rm -f "$PROOT_PID_FILE"
    fi

    # 保持 CPU 唤醒：Android 在深度休眠时会冻结 Termux 的 CPU 时间片，
    # 表现为「锁屏一小时后所有信号都停了，解锁才继续」。wake-lock 是持锁常驻。
    if command -v termux-wake-lock >/dev/null 2>&1; then
        termux-wake-lock && say "已持 wake-lock（防休眠冻结）"
    else
        say "⚠ 无 termux-wake-lock（缺 termux-api），锁屏后可能被冻结"
    fi

    mkdir -p "$(dirname "$SUPERVISOR_LOG")"
    say "拉起 proot 会话（四进程 + 常驻监督）…"
    # nohup + & ：本命令立即返回，proot 主进程在后台长存
    nohup proot-distro login "$DISTRO" \
        --bind "$HOST_DIR:$INNER_DIR" \
        --bind "$BRIDGE_DIR:$INNER_BRIDGE" \
        -- /bin/bash "$INNER_DIR/mobile/inner_ctl.sh" start \
        >> "$SUPERVISOR_LOG" 2>&1 < /dev/null &
    echo $! > "$PROOT_PID_FILE"
    say "proot 会话 pid=$(cat "$PROOT_PID_FILE")"

    say "等待面板端口（首次冷启动 proot 下 60-150 秒属正常）…"
    local i ok=0
    for i in $(seq 1 75); do
        if command -v curl >/dev/null 2>&1; then
            curl -s -o /dev/null --max-time 2 "http://127.0.0.1:8512/" && { ok=1; break; }
        else
            (exec 3<>/dev/tcp/127.0.0.1/8512) 2>/dev/null && { ok=1; break; }
        fi
        sleep 2
        if [ "$i" = "10" ] || [ "$i" = "30" ]; then
            say "…… 仍在启动（${i}0 秒），可另开一个 Termux 会话看日志："
            say "    tail -f ~/chanlun/logs/panel_stdout.log"
        fi
    done
    if [ "$ok" = "1" ]; then
        say "✔ 已就绪："
        say "   手机页（推荐）  http://127.0.0.1:8765/m/"
        say "   Streamlit 面板 http://127.0.0.1:8512/"
        # 顺手把「保活 + 通知桥」带起来。不自动带的话，锁屏被冻结后
        # 没有任何东西会把它们重新拉起来（proc_watchdog 在 proot 里，管不到外层）。
        cmd_keepalive_start
        cmd_notify_start
    else
        err "面板端口 150 秒仍不通，看日志："
        err "  tail -50 ~/chanlun/logs/panel_stdout.log"
        err "  tail -50 ~/chanlun/logs/proot_supervisor.log"
        return 1
    fi
    return 0
}

cmd_stop() {
    check_env || return 1
    say "停止四进程（在 proot 内执行 stop）…"
    proot_run stop
    # 收尾：等 proot 主进程退出；它是 nohup 出来的，正常情况下收到
    # supervisor 退出后会自然结束
    if [ -f "$PROOT_PID_FILE" ]; then
        local pid i
        pid="$(tr -dc '0-9' < "$PROOT_PID_FILE" 2>/dev/null)"
        if [ -n "${pid:-}" ]; then
            for i in $(seq 1 15); do
                kill -0 "$pid" 2>/dev/null || break
                sleep 1
            done
            if kill -0 "$pid" 2>/dev/null; then
                say "proot 主进程仍在（pid=$pid），发 TERM"
                kill -TERM "$pid" 2>/dev/null || true
                sleep 2
                kill -KILL "$pid" 2>/dev/null || true
            fi
        fi
        rm -f "$PROOT_PID_FILE"
    fi
    if command -v termux-wake-unlock >/dev/null 2>&1; then
        termux-wake-unlock 2>/dev/null || true
    fi
    say "已停止"
    return 0
}

cmd_status() {
    check_env || return 1
    if [ -f "$PROOT_PID_FILE" ]; then
        local pid
        pid="$(tr -dc '0-9' < "$PROOT_PID_FILE" 2>/dev/null)"
        if [ -n "${pid:-}" ] && kill -0 "$pid" 2>/dev/null; then
            say "proot 会话：● 运行中 pid=$pid"
        else
            say "proot 会话：○ 未运行（pid 文件陈旧，已清）"
            rm -f "$PROOT_PID_FILE"
        fi
    else
        say "proot 会话：○ 未记录 pid（可能未启动）"
    fi
    proot_run status
}

cmd_logs() {
    local which="${1:-panel}"
    case "$which" in
        panel)     tail -n 200 -f "$HOST_DIR/logs/panel_stdout.log" ;;
        chartapi)  tail -n 200 -f "$HOST_DIR/logs/chartapi_stdout.log" ;;
        monitor)   tail -n 200 -f "$HOST_DIR/logs/monitor_stdout.log" ;;
        watchdog)  tail -n 200 -f "$HOST_DIR/logs/watchdog.log" ;;
        sup)       tail -n 200 -f "$SUPERVISOR_LOG" ;;
        notify)    tail -n 200 -f "$HOST_DIR/logs/notify_bridge.log" ;;
        *)
            echo "可选：panel | chartapi | monitor | watchdog | sup | notify"
            return 2 ;;
    esac
}

# ---------------------------------------------------------------- 装依赖 / 进 shell
cmd_pip_setup() {
    check_env || return 1
    if [ ! -f "$HOST_DIR/mobile/pip_setup.sh" ]; then
        err "缺少 $HOST_DIR/mobile/pip_setup.sh"
        return 1
    fi
    say "在 proot Ubuntu 内装 Python 依赖（首次 5-15 分钟，途中会打进度条）…"
    proot-distro login "$DISTRO" \
        --bind "$HOST_DIR:$INNER_DIR" \
        --bind "$BRIDGE_DIR:$INNER_BRIDGE" \
        -- /bin/bash "$INNER_DIR/mobile/pip_setup.sh"
}

cmd_shell() {
    check_env || return 1
    say "进入 proot Ubuntu（exit 或 Ctrl-D 返回 Termux）"
    proot-distro login "$DISTRO" \
        --bind "$HOST_DIR:$INNER_DIR" \
        --bind "$BRIDGE_DIR:$INNER_BRIDGE" -- /bin/bash -l
}

# ---------------------------------------------------------------- 通知桥
cmd_notify_start() {
    check_env || return 1
    local pidf="$HOST_DIR/runtime/notify_bridge.pid"
    if [ -f "$pidf" ]; then
        local old
        old="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
        if [ -n "${old:-}" ] && kill -0 "$old" 2>/dev/null; then
            say "通知桥已在运行 pid=$old"
            return 0
        fi
    fi
    if ! command -v termux-notification >/dev/null 2>&1; then
        err "缺 termux-notification：先装 Termux:API 应用 + pkg install termux-api"
        return 1
    fi
    nohup bash "$HOST_DIR/mobile/notify_bridge.sh" \
        >> "$HOST_DIR/logs/notify_bridge.log" 2>&1 < /dev/null &
    echo $! > "$pidf"
    say "通知桥 pid=$(cat "$pidf")，日志 logs/notify_bridge.log"
}

cmd_notify_stop() {
    local pidf="$HOST_DIR/runtime/notify_bridge.pid" pid
    if [ -f "$pidf" ]; then
        pid="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
        [ -n "${pid:-}" ] && kill -TERM "$pid" 2>/dev/null || true
        rm -f "$pidf"
        say "通知桥已停止"
    else
        say "通知桥未在运行"
    fi
}

# ---------------------------------------------------------------- 保活
cmd_keepalive_start() {
    check_env || return 1
    local pidf="$HOST_DIR/runtime/keepalive.pid" old
    if [ -f "$pidf" ]; then
        old="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
        if [ -n "${old:-}" ] && kill -0 "$old" 2>/dev/null; then
            say "保活守护已在运行 pid=$old"
            return 0
        fi
    fi
    nohup bash "$HOST_DIR/mobile/keepalive.sh" \
        >> "$HOST_DIR/logs/keepalive.log" 2>&1 < /dev/null &
    echo $! > "$pidf"
    say "保活守护 pid=$(cat "$pidf")（每 60s 巡检 proot 会话与通知桥）"
}

cmd_keepalive_stop() {
    local pidf="$HOST_DIR/runtime/keepalive.pid" pid
    if [ -f "$pidf" ]; then
        pid="$(tr -dc '0-9' < "$pidf" 2>/dev/null)"
        [ -n "${pid:-}" ] && kill -TERM "$pid" 2>/dev/null || true
        rm -f "$pidf"
        say "保活守护已停止"
    else
        say "保活守护未在运行"
    fi
}

# ---------------------------------------------------------------- 自检
cmd_doctor() {
    echo "================ 环境自检 ================"
    echo "宿主目录 : $HOST_DIR"
    echo "桥接目录 : $BRIDGE_DIR"
    echo "发行版   : $DISTRO"
    echo ""
    local ok=0
    chk() {  # chk "描述" 命令...
        local desc="$1"; shift
        if "$@" >/dev/null 2>&1; then
            printf '  ✔ %s\n' "$desc"
        else
            printf '  ✘ %s\n' "$desc"; ok=1
        fi
        return 0
    }
    chk "proot-distro 已安装" command -v proot-distro
    chk "已安装 $DISTRO" bash -c "ls '${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro/installed-rootfs/$DISTRO' >/dev/null 2>&1"
    chk "项目目录存在" test -d "$HOST_DIR"
    chk "inner_ctl.sh 存在" test -f "$HOST_DIR/mobile/inner_ctl.sh"
    chk "项目 .venv 存在" test -x "$HOST_DIR/.venv/bin/python"
    chk "czsc 可导入" bash -c "'$HOST_DIR/.venv/bin/python' -c 'import czsc'"
    chk "streamlit 可用" bash -c "'$HOST_DIR/.venv/bin/python' -c 'import streamlit'"
    chk "fastapi 可用" bash -c "'$HOST_DIR/.venv/bin/python' -c 'import fastapi'"
    chk "termux-api 命令" command -v termux-notification
    chk "termux-wake-lock 命令" command -v termux-wake-lock
    chk "jq（通知桥需要）" command -v jq
    chk "curl" command -v curl
    echo ""
    if [ "$ok" = "0" ]; then
        echo "✔ 全部就绪"
    else
        echo "✘ 有缺失，按上面 ✘ 项去补（见 mobile/README.md 第 2 步）"
    fi
    # 通知权限（Android 13+ 必须单独授权，否则弹不出来且没有任何报错）
    if command -v termux-notification >/dev/null 2>&1; then
        echo ""
        echo "—— 通知权限自测（10 秒内应弹一条通知）——"
        termux-notification --title "缠论自检" --content "看到这条说明通知链路通了" \
            --priority high --sound 2>/dev/null \
            && echo "  已发出；没看到 → 去系统设置里给 Termux 打开通知权限" \
            || echo "  发送失败，检查 Termux:API 是否安装"
    fi
    return "$ok"
}

case "${1:-}" in
    start)        cmd_start ;;
    stop)         cmd_stop ;;
    restart)      cmd_stop; sleep 2; cmd_start ;;
    status)       cmd_status ;;
    logs)         cmd_logs "${2:-panel}" ;;
    pip-setup)    cmd_pip_setup ;;
    shell)        cmd_shell ;;
    notify-start) cmd_notify_start ;;
    notify-stop)  cmd_notify_stop ;;
    keepalive-start) cmd_keepalive_start ;;
    keepalive-stop)  cmd_keepalive_stop ;;
    doctor)       cmd_doctor ;;
    *)
        cat <<'USAGE'
用法: bash ~/chanlun/mobile/chanlun.sh <命令>

  doctor         一键自检（**第一次先跑这个**）
  start          启动四进程（后台常驻，自动持 wake-lock）
  stop           停止全部
  restart        重启
  status         进程与端口状态
  logs [名字]    跟踪日志：panel|chartapi|monitor|watchdog|sup|notify
  pip-setup      在 proot 内装 Python 依赖（第 2 步）
  shell          进入 proot Ubuntu 的交互 shell（排查用）
  notify-start   启动系统通知栏桥接
  notify-stop    停止通知桥接
  keepalive-start 启动保活守护（巡检 proot 会话与通知桥）
  keepalive-stop  停止保活守护

手机页（推荐）： http://127.0.0.1:8765/m/
面板地址：       http://127.0.0.1:8512/
USAGE
        exit 2 ;;
esac
