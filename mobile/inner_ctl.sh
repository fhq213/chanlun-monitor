#!/usr/bin/env bash
# =============================================================================
#  proot Ubuntu 内的四进程启停控制（2026-11-07，手机迁移专用）
#
#  谁调用：Termux 侧的 mobile/chanlun.sh，一条命令一个 login 会话
#          proot-distro login ubuntu --bind ... -- bash .../inner_ctl.sh <cmd>
#
#  命令：start | stop | status | restart
#
#  ★ 为什么 start 会**一直不返回**（关键设计）
#  proot-distro 的 proot 主进程是 ptrace tracer，所有子进程的 syscall 都要经它
#  翻译。一旦 tracer 退出：
#    · 有的内核配置下 tracee 直接被 SIGKILL；
#    · 有的配置下 tracee 变成孤儿继续跑，但**失去 syscall 翻译**
#      （openat/stat 返回垃圾）→ 表现为「进程还在、日志刷奇怪错误、端口不通」。
#  两种情况在手机上都是灾难，且现场极难判断。所以本项目**不让 proot 会话退出**：
#  start 起完四个进程后进入 supervise 循环常驻，Termux 侧用 nohup 把它挂后台。
#  停止必须走 stop 子命令（写 .stopping 标记 → supervisor 自己退出 → 再收尸），
#  **绝不**在 Termux 侧直接 `kill` proot 主进程（那会让四个 python 死得不明不白）。
#
#  ★ 为什么 supervisor 用轮询、不用 wait
#  项目自带 proc_watchdog.py 会重启 main.py —— 重启出来的 main.py 不再是本脚本的
#  子进程，`wait` 会在旧 main.py 被杀那一刻返回，supervisor 随之退出，进而把整个
#  proot 会话带走。轮询（每 30s 探活 + 缺谁补谁）不受父子关系变化影响。
#  与 proc_watchdog 的分工：watchdog 管「main.py 心跳失联」这套业务级判定，
#  本脚本只管「进程还在不在」；两者都会补 main.py，靠 main.py 的 flock 单实例锁
#  去重（第二个会自己退出），不会真的跑出两份。
# =============================================================================
set -uo pipefail

BASE_DIR="${CHANLUN_DIR:-/opt/chanlun}"
PY="$BASE_DIR/.venv/bin/python"
LOG_DIR="$BASE_DIR/logs"
RUNTIME="$BASE_DIR/runtime"
PANEL_PORT="${CHANLUN_PANEL_PORT:-8512}"
PANEL_OFF="$RUNTIME/panel.off"
PANEL_HOST="127.0.0.1"
CHART_PORT="${CHARTAPI_PORT:-8765}"
CHART_HOST="${CHARTAPI_HOST:-127.0.0.1}"
CHECK_INTERVAL="${CHANLUN_SUPERVISE_INTERVAL:-30}"
LOG_MAX_BYTES="${CHANLUN_LOG_MAX_BYTES:-20000000}"   # 单文件 20MB 触发轮转
# 运行态文件（2026-11-12 P0 修复）
RESTART_REQ="$RUNTIME/restart.request"   # 看门狗写、本 supervisor 消费（单一重启决策）
SUP_PID="$RUNTIME/supervisor.pid"        # 本 supervisor 自己的 pid（缺 pid 文件时的自证）
SUP_LOCK="$RUNTIME/supervisor.lock"      # 常驻监督单实例锁（pid 文件缺失时也不跑两份循环）
MONITOR_EXIT="$RUNTIME/monitor.exit"     # main.py 退出时落库的退出原因（JSON 单行）

# 手机上的进程数不多，日志按 UTC 打（与项目时间语义一致，见 docs/memory）
export LANG="${LANG:-C.UTF-8}"
export LC_ALL="${LC_ALL:-C.UTF-8}"
export PYTHONUNBUFFERED=1
export TZ="${TZ:-UTC}"
# Streamlit 在无头环境的三条必需设置：
#   headless=true      → 不尝试拉起浏览器（Android 上必失败，还会刷警告）
#   file_watcher=none  → 不建 inotify watch。Android 的 inotify 配额很小，
#                        默认 watcher 会在文件多的目录上直接报 "inotify watch limit"
#   gather_usage_stats → 关掉联网统计（手机上省流量也省一次要失败的请求）
export STREAMLIT_SERVER_HEADLESS=true
export STREAMLIT_BROWSER_GATHER_USAGE_STATS=false
export STREAMLIT_SERVER_FILE_WATCHER_TYPE=none
export STREAMLIT_SERVER_RUN_ON_SAVE=false
export STREAMLIT_GLOBAL_DEVELOPMENT_MODE=false

mkdir -p "$LOG_DIR" "$RUNTIME"

# ---------------------------------------------------------------- 基础工具
log()  { printf '%s [%s] %s\n' "$(date -u '+%Y-%m-%d %H:%M:%S')" "ctl" "$*"; }
die()  { log "ERROR $*"; exit 1; }

port_open() {  # $1=port  $2=host（回环端口，连不上是瞬时的，不需要 timeout）
    (exec 3<>"/dev/tcp/$2/$1") 2>/dev/null
}

pid_of() {  # $1 = monitor|chartapi|panel_svc|watchdog → 打印存活的 pid，否则非0退出
    local f="$RUNTIME/$1.pid" pid
    [ -f "$f" ] || return 1
    pid="$(tr -dc '0-9' < "$f" 2>/dev/null)"
    [ -n "$pid" ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    # 僵尸进程 kill -0 仍为真；必须看 stat 的 Z 状态，否则看门狗会误判“还活着”
    case "$(ps -o stat= -p "$pid" 2>/dev/null)" in
        Z*) return 1 ;;
    esac
    # P0-1（2026-11-12 验收）：monitor 再校验一遍 cmdline。pid 文件可能指向被 OS
    # 复用的无关进程（或别的 python 脚本），只看 kill -0 会把它当成"监控还在跑"
    # 而不再补拉。其余进程启动命令各不相同，按名匹配容易误伤，保持原样。
    if [ "$1" = "monitor" ]; then
        ps -o args= -p "$pid" 2>/dev/null | grep -q -- "main.py" || return 1
    fi
    printf '%s' "$pid"
}

rotate() {  # $1=文件  超大就改名（保留一份历史，手机上不做多代轮转）
    [ -f "$1" ] || return 0
    local sz
    sz="$(stat -c %s "$1" 2>/dev/null || echo 0)"
    if [ "${sz:-0}" -gt "$LOG_MAX_BYTES" ]; then
        mv -f "$1" "$1.1" 2>/dev/null || true
    fi
}

ctl_lock() {  # 串行化「巡检/单单元重启」，避免两处同时拉起同一进程
    mkdir -p "$RUNTIME"
    exec 9>>"$RUNTIME/ctl.lock"
    flock 9
}
ctl_unlock() {
    flock -u 9 2>/dev/null || true
}

# 校验"pid 真实存活 + 命令行含指定片段"（不信 pid 文件；也用于 pgrep 兜底发现的 pid）。
# 必须是 Z 状态以外的活进程 —— 僵尸 kill -0 仍为真，会把「已死」误当「还在」。
proc_alive() {  # $1=pid  $2=cmdline 片段；0=确实还活着
    local pid="$1" marker="$2"
    [ -n "$pid" ] && [ "$pid" -gt 1 ] || return 1
    kill -0 "$pid" 2>/dev/null || return 1
    case "$(ps -o stat= -p "$pid" 2>/dev/null)" in
        Z*|"") return 1 ;;
    esac
    ps -o args= -p "$pid" 2>/dev/null | grep -q -- "$marker"
}

# supervisor 自证用：把本进程 pid 落 supervisor.pid，退出时只清"自己写的"那一份。
# 外层 mobile/dshgo/ctl.sh 起 supervisor 时也会写同一个文件（同一 pid），重复写无害。
set_sup_pid() { echo "$$" > "$SUP_PID" 2>/dev/null || true; }
clear_sup_pid() {
    local p=""
    [ -f "$SUP_PID" ] || return 0
    p="$(tr -dc '0-9' < "$SUP_PID" 2>/dev/null || true)"
    [ "$p" = "$$" ] && rm -f "$SUP_PID"
    return 0
}
trap 'clear_sup_pid' EXIT

# ---------------------------------------------------------------- 启动各进程
# 与 process_ctl.py 的 argv **逐字对齐**（含 -u / 端口参数），否则
# 面板「运维」页与托盘读同一批 runtime/*.pid 却对不上进程。
launch_monitor() {
    local old
    old="$(pid_of monitor 2>/dev/null || true)"
    if [ -n "$old" ]; then
        log "monitor 已在运行 pid=$old，跳过重复启动"
        return 0
    fi
    # P0-1（2026-11-12 验收）：pid 文件缺失/损坏时，用 argv 兜底找**真进程**，
    # 防止 supervisor 把「pid 文件丢了」当成「进程死了」再拉一份（两份抢锁，
    # 失败的那份又可能覆盖 pid 文件 → 正是 18:08 抖动链条）。
    local found
    found="$(pgrep -f -- '-u main\.py' 2>/dev/null | head -n 1)"
    if [ -n "$found" ] && proc_alive "$found" "main.py"; then
        echo "$found" > "$RUNTIME/monitor.pid"
        log "monitor 已在运行 pid=$found（cmdline 兜底发现，已补写 pid 文件）"
        return 0
    fi
    # 上一轮退出原因（main.py 在抢锁失败/收到 SIGTERM/异常退出时会写该文件。
    # SIGKILL 走不到落库路径 —— 没有记录本身就是「被强杀 137」的线索）。
    if [ -f "$MONITOR_EXIT" ]; then
        log "monitor 上一轮退出记录: $(tr -d '\n' < "$MONITOR_EXIT" 2>/dev/null | cut -c1-400)"
    fi
    rotate "$LOG_DIR/monitor_stdout.log"
    ( cd "$BASE_DIR" && exec setsid "$PY" -u main.py ) \
        >> "$LOG_DIR/monitor_stdout.log" 2>&1 &
    local pid=$!
    # P0-1：**先复核再落盘**。子进程若因单实例锁被占/配置错误秒退，这里不会写
    # 死 pid 文件；同时把 runtime/monitor.exit 与 stderr 尾巴带进 supervisor 日志，
    # 排障不必再翻 monitor_stdout.log。
    sleep 2
    if ! proc_alive "$pid" "main.py"; then
        # setsid 在少数环境会 fork（$! 是 setsid 父进程），用 cmdline 再校正一次
        local real
        real="$(pgrep -f -- '-u main\.py' 2>/dev/null | head -n 1)"
        if [ -n "$real" ] && proc_alive "$real" "main.py"; then
            echo "$real" > "$RUNTIME/monitor.pid"
            log "monitor pid=$real（setsid 派生，已按 cmdline 校正 pid 文件）"
            return 0
        fi
        local why=""
        [ -f "$MONITOR_EXIT" ] && why=" 退出记录: $(tr -d '\n' < "$MONITOR_EXIT" 2>/dev/null | cut -c1-400)"
        log "★ monitor pid=$pid 启动后 2s 内退出/非 main.py，不落 pid 文件。${why}"
        log "monitor_stdout 末尾: $(tail -n 3 "$LOG_DIR/monitor_stdout.log" 2>/dev/null | tr '\n' ' ' | cut -c1-400)"
        # 只在 pid 文件确实是这个死 pid 时才删（别误删活进程/其他实例的 pid）
        if [ "$(tr -dc '0-9' < "$RUNTIME/monitor.pid" 2>/dev/null)" = "$pid" ]; then
            rm -f "$RUNTIME/monitor.pid"
        fi
        return 0
    fi
    echo "$pid" > "$RUNTIME/monitor.pid"
    log "monitor  pid=$pid（2s 复核存活）"
}

launch_chartapi() {
    local old
    old="$(pid_of chartapi 2>/dev/null || true)"
    if [ -n "$old" ] && proc_alive "$old" "run_chartapi.py"; then
        log "chartapi 已在运行 pid=$old，跳过重复启动"
        return 0
    fi
    local found
    found="$(pgrep -f -- 'run_chartapi\.py' 2>/dev/null | head -n 1)"
    if [ -n "$found" ] && proc_alive "$found" "run_chartapi.py"; then
        echo "$found" > "$RUNTIME/chartapi.pid"
        log "chartapi 已在运行 pid=$found（cmdline 兜底发现，已补写 pid 文件）"
        return 0
    fi
    rotate "$LOG_DIR/chartapi_stdout.log"
    ( cd "$BASE_DIR" && CHARTAPI_HOST="$CHART_HOST" CHARTAPI_PORT="$CHART_PORT" \
        exec setsid "$PY" -u scripts/run_chartapi.py ) \
        >> "$LOG_DIR/chartapi_stdout.log" 2>&1 &
    echo $! > "$RUNTIME/chartapi.pid"
    log "chartapi pid=$(cat "$RUNTIME/chartapi.pid")"
}

launch_panel() {
    local old
    old="$(pid_of panel_svc 2>/dev/null || true)"
    if [ -n "$old" ] && proc_alive "$old" "streamlit run web.py"; then
        log "panel 已在运行 pid=$old，跳过重复启动"
        return 0
    fi
    local found
    found="$(pgrep -f -- 'streamlit run web\.py' 2>/dev/null | head -n 1)"
    if [ -n "$found" ] && proc_alive "$found" "streamlit run web.py"; then
        echo "$found" > "$RUNTIME/panel_svc.pid"
        log "panel 已在运行 pid=$found（cmdline 兜底发现，已补写 pid 文件）"
        return 0
    fi
    rotate "$LOG_DIR/panel_stdout.log"
    ( cd "$BASE_DIR" && exec setsid "$PY" -m streamlit run web.py \
        --server.port "$PANEL_PORT" --server.address "$PANEL_HOST" ) \
        >> "$LOG_DIR/panel_stdout.log" 2>&1 &
    echo $! > "$RUNTIME/panel_svc.pid"
    log "panel    pid=$(cat "$RUNTIME/panel_svc.pid")"
}

launch_watchdog() {
    local old
    old="$(pid_of watchdog 2>/dev/null || true)"
    if [ -n "$old" ] && proc_alive "$old" "proc_watchdog.py"; then
        log "watchdog 已在运行 pid=$old，跳过重复启动"
        return 0
    fi
    local found
    found="$(pgrep -f -- 'proc_watchdog\.py' 2>/dev/null | head -n 1)"
    if [ -n "$found" ] && proc_alive "$found" "proc_watchdog.py"; then
        echo "$found" > "$RUNTIME/watchdog.pid"
        log "watchdog 已在运行 pid=$found（cmdline 兜底发现，已补写 pid 文件）"
        return 0
    fi
    # P1-10（2026-11-12 验收）：stdout 改落 watchdog_stdout.log。此前与 logging 的
    # RotatingFileHandler（watchdog.log）写同一个文件，同一行被写两遍（实测 42%
    # 重复），且本脚本的 rotate() 会与 RotatingFileHandler 争抢改名同一文件。
    rotate "$LOG_DIR/watchdog_stdout.log"
    ( cd "$BASE_DIR" && exec setsid "$PY" -u proc_watchdog.py ) \
        >> "$LOG_DIR/watchdog_stdout.log" 2>&1 &
    echo $! > "$RUNTIME/watchdog.pid"
    log "watchdog pid=$(cat "$RUNTIME/watchdog.pid")"
}

run_autobackup() {
    # 2026-11-12 验收整改：每日自动备份（root-only 目录，异步，不阻塞启动）
    [ -x "$BASE_DIR/mobile/dshgo/autobackup.sh" ] || return 0
    ( cd "$BASE_DIR" && nohup bash mobile/dshgo/autobackup.sh >> "$LOG_DIR/autobackup.log" 2>&1 & ) || true
}

# 名字 → 启动函数 的映射（supervisor 与 stop 共用一份，避免两处漂移）
panel_disabled() { [ -f "$PANEL_OFF" ]; }

names() {
    if panel_disabled; then
        printf '%s\n' monitor chartapi watchdog
    else
        printf '%s\n' monitor chartapi panel_svc watchdog
    fi
}
launch_one() {
    case "$1" in
        monitor)   launch_monitor ;;
        chartapi)  launch_chartapi ;;
        panel_svc) launch_panel ;;
        watchdog)  launch_watchdog ;;
        *) die "未知进程名: $1" ;;
    esac
}

wait_port() {  # $1=port $2=host $3=超时秒
    local deadline=$(( $(date +%s) + ${3:-120} ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        port_open "$1" "$2" && return 0
        sleep 2
    done
    return 1
}

wait_port_closed() {  # $1=port $2=host $3=超时秒
    local deadline=$(( $(date +%s) + ${3:-45} ))
    while [ "$(date +%s)" -lt "$deadline" ]; do
        port_open "$1" "$2" || return 0
        sleep 2
    done
    return 1
}

# ---------------------------------------------------------------- 停止
kill_one() {  # $1=name；先 TERM，5 秒不退再 KILL
    local name="$1" pid
    if ! pid="$(pid_of "$name")"; then
        rm -f "$RUNTIME/$name.pid"
        return 0
    fi
    log "停止 $name (pid=$pid)"
    if [ "$pid" -gt 1 ]; then           # 绝不对 pid<=1 发组信号（自杀/杀 proot 本体）
        kill -TERM "$pid" 2>/dev/null || true
        # setsid 起的是**新会话首进程**，pid == 会话首进程，负号即整组
        kill -TERM -- "-$pid" 2>/dev/null || true
    fi
    for _ in 1 2 3 4 5; do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        log "$name 未响应 TERM，发 KILL"
        [ "$pid" -gt 1 ] && kill -KILL -- "-$pid" 2>/dev/null || true
        kill -KILL "$pid" 2>/dev/null || true
    fi
    rm -f "$RUNTIME/$name.pid"
}

cmd_stop() {
    # ① 先立"正在停"的旗子：supervisor 每轮都会看它，看到就自己退出，
    #    否则它会把我们刚杀的进程又拉起来（无限拉锯）。
    touch "$RUNTIME/.stopping"
    log "开始停止全部进程"
    # 倒序停：面板/看门狗先走，最后停监控，避免期间触发一堆"失联"告警
    kill_one panel_svc
    kill_one watchdog
    kill_one chartapi
    kill_one monitor
    # ② 兜底：清掉可能存在的野进程（上一版脚本残留 / 面板按钮拉起的）。
    #    ⚠️ 只能用 argv 里**真实出现**的片段匹配：Popen 的 argv 是相对路径
    #    `python -u main.py`（cwd=项目目录），不含 /opt/chanlun，
    #    写成 "…$BASE_DIR.*main.py" 是匹配不到的（踩过）。
    pkill -f -- "-u main\.py"           2>/dev/null || true
    pkill -f -- "run_chartapi\.py"      2>/dev/null || true
    pkill -f -- "streamlit run web\.py" 2>/dev/null || true
    pkill -f -- "proc_watchdog\.py"     2>/dev/null || true
    wait_port_closed "$PANEL_PORT" "$PANEL_HOST" 20 || true
    # 停止期间残留的重启请求必须清掉，否则下次 start 进 supervise 会立刻多巡检一轮
    # （虽无害，但日志上像是"刚起就被要求重启"）。
    rm -f "$RUNTIME/.stopping" "$RESTART_REQ"
    log "已停止"
    return 0
}

# ---------------------------------------------------------------- 状态
cmd_status() {
    local rc=0
    echo "---------------------------------------------"
    echo " 项目目录 : $BASE_DIR"
    echo " Python   : $PY"
    if [ -x "$PY" ]; then
        echo " 版本     : $("$PY" -V 2>&1)"
    else
        echo " ★ venv 缺失：先跑 mobile/pip_setup.sh"
    fi
    echo "---------------------------------------------"
    local name pid
    for name in $(names); do
        if pid="$(pid_of "$name")"; then
            printf '  %-10s ● 运行中  pid=%s\n' "$name" "$pid"
        else
            printf '  %-10s ○ 未运行\n' "$name"
            rc=1
        fi
    done
    echo "---------------------------------------------"
    if panel_disabled; then
        if port_open "$PANEL_PORT" "$PANEL_HOST"; then
            echo "  面板     ● 按需运行中 http://$PANEL_HOST:$PANEL_PORT/"
        else
            echo "  面板     ○ 按需启动（chanlun panel）"
        fi
    elif port_open "$PANEL_PORT" "$PANEL_HOST"; then
        echo "  面板     ● http://$PANEL_HOST:$PANEL_PORT/"
    else
        echo "  面板     ○ 端口 $PANEL_PORT 未监听"
        rc=1
    fi
    if port_open "$CHART_PORT" "$CHART_HOST"; then
        echo "  图表服务 ● http://$CHART_HOST:$CHART_PORT/"
    else
        echo "  图表服务 ○ 端口 $CHART_PORT 未监听"
        rc=1
    fi
    echo "---------------------------------------------"
    local n
    n=$(find "$RUNTIME" -maxdepth 1 -name '*.pid' 2>/dev/null | wc -l | tr -d ' ')
    echo "  pid 文件 : ${n:-0} 个（$RUNTIME）"
    echo "  停止标记 : $([ -f "$RUNTIME/.stopping" ] && echo 有 || echo 无)"
    return "$rc"
}

# ---------------------------------------------------------------- 常驻
# P0-1（2026-11-12 验收修复）：**唯一重启决策者**。
# proc_watchdog 检测到 monitor 异常时不再自己 spawn，而是写 runtime/restart.request；
# 本循环每 5s 醒来一次（原来 30s 只 sleep 一整段），看到请求就立刻巡检一轮并把
# 请求归档。巡检只补"缺谁"，不整栈重启 —— 避免看门狗每判一次异常就全栈弹一次。
# 为什么不让看门狗直接调 `inner_ctl.sh start`：start 在"有进程缺失"时会先
# cmd_stop 全栈停掉再起（含它自己），等于一次全栈重启 + 掉告警，还会短暂出现
# 第二个 supervisor；写请求文件能保证拉起动作只由本进程执行且可合并。
supervise() {
    exec 8>>"$SUP_LOCK"
    if ! flock -n 8; then
        log "已有 supervisor 持有运行锁，本进程不进入监督循环"
        return 3
    fi
    trap 'log "supervisor 收到退出信号，收尸"; cmd_stop; exit 0' INT TERM HUP
    set_sup_pid
    log "supervisor 启动（每 ${CHECK_INTERVAL}s 巡检；停止请用 stop 子命令）"
    local step=5
    [ "$CHECK_INTERVAL" -lt "$step" ] && step="$CHECK_INTERVAL"
    [ "$step" -gt 0 ] 2>/dev/null || step=5
    local waited=0
    while :; do
        sleep "$step"
        waited=$((waited + step))
        if [ -f "$RUNTIME/.stopping" ]; then
            log "检测到停止标记，supervisor 退出（进程由 stop 收尸）"
            return 0
        fi
        # 看门狗的重启请求（单一控制面）：归档后立即巡检，不必等下一个整周期。
        if [ -f "$RESTART_REQ" ]; then
            log "收到重启请求（由 supervisor 统一执行）: $(tr -d '\n' < "$RESTART_REQ" 2>/dev/null | cut -c1-400)"
            rm -f "$RESTART_REQ"
            waited="$CHECK_INTERVAL"
        fi
        [ "$waited" -lt "$CHECK_INTERVAL" ] && continue
        waited=0
        local name
        ctl_lock
        for name in $(names); do
            if ! pid_of "$name" >/dev/null 2>&1; then
                log "★ $name 不在了，重新拉起"
                launch_one "$name"
            fi
        done
        ctl_unlock
        # 端口兜底：进程活着但端口不通（proot 卡死 / DB 锁死）→ 记一笔，
        # 由 proc_watchdog 的业务级判定去处理，这里**不**贸然杀（会丢现场）
        panel_disabled || port_open "$PANEL_PORT" "$PANEL_HOST" || log "⚠ 面板端口 $PANEL_PORT 不通（进程在）"
        port_open "$CHART_PORT" "$CHART_HOST" || log "⚠ 图表端口 $CHART_PORT 不通（进程在）"
    done
}

# ---------------------------------------------------------------- 入口
cmd_start() {
    if [ ! -x "$PY" ]; then
        die "venv 不存在：$PY。先执行 mobile/pip_setup.sh"
    fi
    local other
    other="$(tr -dc '0-9' < "$SUP_PID" 2>/dev/null || true)"
    if [ -n "$other" ] && [ "$other" != "$$" ] && proc_alive "$other" "inner_ctl.sh"; then
        log "已有 supervisor 在运行 pid=$other，不重复启动"
        return 0
    fi
    rm -f "$RUNTIME/.stopping" "$RESTART_REQ"
    if cmd_status >/dev/null 2>&1; then
        # 单元都在但 supervisor 不在（例如旧 supervisor 被强杀/异常退出）：
        # 接管已有进程并进入监督，不能直接 return，否则系统会失去守护者。
        log "四个进程与端口都已就绪，接管监督（不重复拉起）"
        set_sup_pid
        supervise
        return 0
    fi
    # 独立性：只补缺失的单元，保留仍健康的 monitor/chartapi/panel/watchdog；
    # 不再因一个单元缺失而把全栈停掉。启动函数自带 pid/argv 兜底发现，避免重复拉起。
    log "补起缺失单元（保留已运行的健康进程）"
    # P0-1：从「即将拉起子进程」起就自证 supervisor pid（外层 ctl.sh 通常已写过
    # 同一 pid；直接调本脚本的场景靠这里补齐），看门狗据此判断该走 restart.request
    # 还是退回直接拉起。
    set_sup_pid
    log "=========== 启动四进程 ==========="
    launch_monitor
    sleep 3
    launch_chartapi
    if panel_disabled; then
        log "面板按需启动（chanlun panel），本次不拉起"
    else
        launch_panel
    fi
    launch_watchdog
    run_autobackup

    log "等待端口就绪（首次冷启动 proot 下可能 60-90 秒）"
    if panel_disabled; then
        :
    elif wait_port "$PANEL_PORT" "$PANEL_HOST" 150; then
        log "✔ 面板就绪 http://$PANEL_HOST:$PANEL_PORT/"
    else
        log "⚠ 面板端口 $PANEL_PORT 150s 内未就绪，见 logs/panel_stdout.log"
    fi
    if wait_port "$CHART_PORT" "$CHART_HOST" 120; then
        log "✔ 图表服务就绪 http://$CHART_HOST:$CHART_PORT/"
    else
        log "⚠ 图表端口 $CHART_PORT 120s 内未就绪，见 logs/chartapi_stdout.log"
    fi
    log "=========== 启动完成，进入常驻监督 ==========="
    supervise
}

cmd_restart_unit() {
    local name="${1:-}"
    case "$name" in
        monitor|chartapi|watchdog) ;;
        panel|panel_svc) name=panel_svc ;;
        *) die "用法：inner_ctl.sh restart-unit <monitor|chartapi|panel_svc|watchdog>" ;;
    esac
    if [ ! -x "$PY" ]; then
        die "venv 不存在：$PY"
    fi
    if [ "$name" = panel_svc ] && panel_disabled; then
        log "面板为按需启动，不在 supervisor 管理范围"
        return 0
    fi
    rm -f "$RUNTIME/.stopping"
    ctl_lock
    log "单独重启 $name"
    kill_one "$name"
    sleep 1
    launch_one "$name"
    ctl_unlock
    if pid_of "$name" >/dev/null 2>&1; then
        log "✔ $name 已重启 pid=$(pid_of "$name")"
        return 0
    fi
    log "✘ $name 重启后未存活，查看对应日志"
    return 1
}

case "${1:-}" in
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    status)  cmd_status ;;
    restart) cmd_stop; sleep 2; cmd_start ;;
    restart-unit) cmd_restart_unit "${2:-}" ;;
    *)
        cat <<'USAGE'
用法: inner_ctl.sh <start|stop|status|restart|restart-unit 名称>

  start    起四个进程并常驻监督（前台，不返回；由 Termux 侧 nohup 挂后台）
  stop     停四个进程（写停止标记让 supervisor 先退出）
  status   打印进程/端口状态（0=全活，非0=有缺失）
  restart  停后再起
  restart-unit 只重启一个单元：monitor | chartapi | panel_svc | watchdog
USAGE
        exit 2 ;;
esac
