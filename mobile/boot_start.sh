#!/data/data/com.termux/files/usr/bin/sh
# =============================================================================
#  开机自启（Termux:Boot 用，2026-11-07）
#
#  安装：
#      mkdir -p ~/.termux/boot
#      cp ~/chanlun/mobile/boot_start.sh ~/.termux/boot/chanlun.sh
#      chmod +x ~/.termux/boot/chanlun.sh
#
#  ⚠️ 需要 Termux:Boot 这个独立应用（F-Droid 装），且**至少手动启动一次**它，
#     否则 Android 不会给 Termux 注册开机广播。装好后重启手机验证。
#
#  ⚠️ 本脚本的 shebang 必须是 Termux 的 sh 绝对路径
#     （Termux:Boot 执行时不走 /system/bin/sh，也不用 PATH 查找）。
#
#  ⚠️ OriginOS / iQOO 的额外设置见 mobile/README.md「保活」一节 ——
#     光有 Termux:Boot 不够，系统会在息屏后把 Termux 冻结。
# =============================================================================
set -u

LOG="$HOME/chanlun/logs/boot.log"
mkdir -p "$HOME/chanlun/logs" 2>/dev/null || true

{
    echo "=============================================="
    echo "开自启 @ $(date '+%Y-%m-%d %H:%M:%S')"
} >> "$LOG" 2>&1

# 开机瞬间存储可能还没就绪，等一会儿再起（Termux:Boot 触发很早）
sleep 20

# ① 持 wake-lock（防息屏冻结）
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock >>"$LOG" 2>&1

# ② 起四进程（chanlun.sh 内部自己会等端口）
bash "$HOME/chanlun/mobile/chanlun.sh" start >> "$LOG" 2>&1

# ③ 起通知桥
bash "$HOME/chanlun/mobile/chanlun.sh" notify-start >> "$LOG" 2>&1

# ④ 起保活（后台，不阻塞 Home 键，**不要**让 Termux:API 的脚本次进程存活太久）
nohup bash "$HOME/chanlun/mobile/keepalive.sh" >> "$HOME/chanlun/logs/keepalive.log" 2>&1 &
echo "$!" > "$HOME/chanlun/runtime/keepalive.pid" 2>/dev/null || true

echo "开机自启完成 @ $(date '+%Y-%m-%d %H:%M:%S')" >> "$LOG" 2>&1
