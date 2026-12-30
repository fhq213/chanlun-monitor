#!/usr/bin/env bash
# =============================================================================
#  自动备份（2026-11-12 验收整改）
#  - 每天最多一次（时间戳 runtime/.last_autobackup，存在则跳过）
#  - 输出到 **/sdcard**（默认 /sdcard/Download/DSH-Go/chanlun-backups）
#    ⚠️ 2026-12-14 改：原来写 /root（dsh-go 私有存储），卸掉 dsh-go 会一起丢 →
#       达不到「dsh-go 完全不能用还能恢复」的目标。
#    安全性由 backup.sh 的 **.env 脱敏**保证（机密值置空），
#    需要明文完整包时显式指定 CHANLUN_AUTOBACKUP_DIR=/root/chanlun-autobackups
#  - 保留最近 7 份；由 inner_ctl.sh start 以 nohup 后台调用
#  用法：bash mobile/dshgo/autobackup.sh [--force]
# =============================================================================
set -uo pipefail
BASE="${CHANLUN_DIR:-/opt/chanlun}"
DST="${CHANLUN_AUTOBACKUP_DIR:-/sdcard/Download/DSH-Go/chanlun-backups}"
STAMP="$BASE/runtime/.last_autobackup"
FORCE="${1:-}"

mkdir -p "$DST" || { echo "[autobackup][错误] 无法创建 $DST" >&2; exit 1; }
chmod 700 "$DST" 2>/dev/null || true   # /sdcard 是 FUSE，静默失败属正常

now="$(date +%s)"
last=0
if [ -f "$STAMP" ]; then last="$(cat "$STAMP" 2>/dev/null || echo 0)"; fi
if [ "$FORCE" != "--force" ] && [ $((now - last)) -lt 86400 ]; then
    echo "[autobackup] 跳过：距上次备份不足 24h（$(( (now - last) / 3600 ))h）"
    exit 0
fi

echo "[autobackup] 开始备份 → $DST"
if ! CHANLUN_BACKUP_DIR="$DST" bash "$BASE/mobile/dshgo/backup.sh" >/tmp/chanlun-autobackup.out 2>&1; then
    echo "[autobackup][错误] backup.sh 失败，详见 /tmp/chanlun-autobackup.out" >&2
    tail -5 /tmp/chanlun-autobackup.out >&2 || true
    exit 1
fi

echo "$now" > "$STAMP"
chmod 600 "$DST"/chanlun-backup-*.tar.gz 2>/dev/null || true
# 只保留最近 7 份
# ⚠️ 必须按**文件名**排序，不能用 ls -t（mtime）：文件名格式 chanlun-backup-YYYYMMDD-HHMM
#    天然按时间字典序，而 mtime 会被 cp/迁移改写 —— 2026-12-14 实测曾因此误删最新一份。
ls -1 "$DST"/chanlun-backup-*.tar.gz 2>/dev/null | sort | head -n -7 | while read -r old; do
    rm -f "$old" && echo "[autobackup] 删除旧备份 $(basename "$old")"
done
echo "[autobackup] 完成：$(ls -1t "$DST"/chanlun-backup-*.tar.gz 2>/dev/null | head -1 | xargs -r basename)"
