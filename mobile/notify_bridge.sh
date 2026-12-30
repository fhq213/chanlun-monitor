#!/usr/bin/env bash
# =============================================================================
#  通知桥：proot Ubuntu 写的队列文件 → Android 系统通知栏（2026-11-07）
#
#  为什么要有这一层（而不是让 Python 直接弹通知）：
#    主程序跑在 proot-distro 的 Ubuntu 里，`termux-notification` 在 Termux 宿主里。
#    跨 rootfs 直接调命令要依赖 bind mount、$PREFIX、PATH 三样同时正确，任何一样
#    变了就**静默失效**（不弹、也不报错）—— 这正是"预警到底推没推"最难排查的形态。
#    文件队列零依赖：写文件失败会有日志，队列积压条数就是桥接死活的观测指标。
#
#  队列协议（由 notifier.send_termux_notification 写入，**不要改字段名**）：
#    <queue>/<纳秒ts>.json = {title, body, priority, sound, open_url, ts}
#    原子写：先 .ts.json.tmp 再 rename —— 本脚本只认 *.json，绝不读到半截文件。
#
#  用法：  bash ~/chanlun/mobile/notify_bridge.sh          # 前台（调试）
#          bash ~/chanlun/mobile/chanlun.sh notify-start   # 后台常驻（日常）
#
#  环境变量：
#    CHANLUN_NOTIFY_DRAIN_KEEP=3   启动时只保留最新 N 条积压，其余丢弃（默认 3）
#    CHANLUN_NOTIFY_POLL=1         轮询间隔秒（默认 1）
# =============================================================================
set -uo pipefail

QUEUE="${CHANLUN_NOTIFY_DIR:-$HOME/chanlun-bridge/notify}"
DEAD="${QUEUE%/notify}/dead"
DRAIN_DIR="$DEAD/drained"
POLL="${CHANLUN_NOTIFY_POLL:-1}"
DRAIN_KEEP="${CHANLUN_NOTIFY_DRAIN_KEEP:-3}"
MAX_TRIES=3

log() { printf '%s [bridge] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

command -v termux-notification >/dev/null 2>&1 || {
    log "✘ 缺 termux-notification。需要：① 安装 Termux:API 应用（F-Droid）
       ② Termux 里执行 pkg install termux-api"
    exit 1
}
if ! command -v jq >/dev/null 2>&1; then
    log "✘ 缺 jq。Termux 里执行： pkg install jq"
    exit 1
fi

mkdir -p "$QUEUE" "$DEAD" "$DRAIN_DIR" 2>/dev/null || true

# ---------------------------------------------------------------- 启动排水
# 桥接被杀/手机重启期间，Python 侧仍会往队列写（最多 TERMUX_NOTIFY_MAX_QUEUE 条）。
# 若启动时原样全弹，用户会看到几十条历史通知同时涌出 —— 正是"一打开就炸屏"的来源。
# 策略：只保留最新 DRAIN_KEEP 条，其余**移入 dead/drained/**（不硬删）。
# 为什么不 rm：信号被静默丢弃后无法追溯"到底有没有推过"，而 dead/ 里留着原文，
# 事后能查「这条究竟是被排水丢的、还是弹窗失败的」。顺带避免某些环境里
# rm 被安全策略改道后"删了但没删"的假象。
drain_backlog() {
    local files=() n keep f
    # ⚠️ 不要用 `ls -1 | while read` 收集路径：在 Windows/Git Bash 下 ls 会输出
    # CRLF，read -r 把 \r 一起读进数组元素 → 后续 mv/rm 全部 "No such file"，
    # 而错误被 2>/dev/null 吞掉，表现成"日志说移走了、文件还在"。glob 不产生 \r，
    # 且 bash 的 glob 结果本身按 LC_COLLATE 排序（纯数字文件名即时间序）。
    for f in "$QUEUE"/*.json; do
        [ -e "$f" ] || continue
        files+=("$f")
    done
    n=${#files[@]}
    [ "$n" -eq 0 ] && return 0
    keep="$DRAIN_KEEP"
    [ "$keep" -lt 0 ] && keep=0
    if [ "$n" -le "$keep" ]; then
        log "队列有 $n 条待发（≤ $keep），直接发送"
        return 0
    fi
    # dead/ 只增不减会吃满存储：每次启动若已超 1000 条就整体清一次
    local deadn
    deadn=$(ls -1 "$DRAIN_DIR"/*.json 2>/dev/null | wc -l | tr -cd '0-9')
    if [ "${deadn:-0}" -gt 1000 ]; then
        rm -f "$DRAIN_DIR"/*.json 2>/dev/null || true
        log "dead/drained 超过 1000 条，已清空"
    fi
    local drop=$(( n - keep ))
    log "启动排水：$drop 条旧积压移入 dead/drained/，保留最新 $keep 条"
    local i
    for (( i = 0; i < drop; i++ )); do
        mv -f "${files[$i]}" "$DRAIN_DIR/" 2>/dev/null \
            || rm -f "${files[$i]}" 2>/dev/null || true
    done
    return 0
}

# ---------------------------------------------------------------- 单条投递
notify_id_of() {  # 纳秒 ts → Android 通知 id（int32 安全）
    local ts="$1"
    printf '%s' "${ts: -9}" | sed 's/^0*//' | { read -r v; echo "${v:-1}"; }
}

send_one() {  # $1 = 文件路径；成功返回 0
    local f="$1" title body prio sound url nid
    title="$(jq -r '.title // "缠论信号"' "$f" 2>/dev/null)" || return 1
    body="$(jq -r '.body // ""' "$f" 2>/dev/null)" || return 1
    prio="$(jq -r '.priority // "high"' "$f" 2>/dev/null)"
    sound="$(jq -r '.sound // true' "$f" 2>/dev/null)"
    url="$(jq -r '.open_url // ""' "$f" 2>/dev/null)"
    nid="$(notify_id_of "$(basename "$f" .json)")"

    [ -n "$body" ] || { log "空正文，丢弃 $f"; return 0; }
    case "$prio" in high|normal|low) ;; *) prio="high" ;; esac

    # 点击通知的动作。⚠️ --action 的值会被 termux-api 交给 shell 执行，
    # 所以 URL 必须白名单 + 转义：绝不让队列里的任意字符串变成命令。
    local action=""
    case "$url" in
        http://127.0.0.1:*|http://localhost:*|https://127.0.0.1:*)
            action="termux-open-url '$(printf '%s' "$url" | sed "s/'/'\\\\''/g")'"
            ;;
    esac

    local args=(--title "$title" --content "$body" --priority "$prio"
                --id "$nid" --group chanlun)
    [ "$sound" = "true" ] && args+=(--sound)
    [ -n "$action" ] && args+=(--action "$action")

    if termux-notification "${args[@]}" 2>/dev/null; then
        return 0
    fi
    return 1
}

process_file() {
    local f="$1" tries=0
    while [ "$tries" -lt "$MAX_TRIES" ]; do
        if send_one "$f"; then
            rm -f "$f" 2>/dev/null || true
            log "已弹窗： $(basename "$f")"
            return 0
        fi
        tries=$(( tries + 1 ))
        sleep 1
    done
    log "✘ 投递失败 3 次，移入 dead/： $(basename "$f")"
    mv -f "$f" "$DEAD/" 2>/dev/null || rm -f "$f" 2>/dev/null || true
    return 1
}

# ---------------------------------------------------------------- 主循环
drain_backlog
log "通知桥就绪  队列=$QUEUE  轮询=${POLL}s  pid=$$"

trap 'log "收到退出信号，收工"; exit 0' INT TERM HUP

while :; do
    found=0
    for f in "$QUEUE"/*.json; do
        [ -e "$f" ] || continue
        found=1
        process_file "$f"
    done
    [ "$found" = "0" ] && sleep "$POLL"
done
