#!/usr/bin/env bash
# 归档 /sdcard 公共目录里的旧明文备份到 root-only 目录（2026-11-13 验收整改）。
# 默认只打印将移动的文件；确认后加 --apply 才移动。
set -uo pipefail
SRC="/sdcard/Download/DSH-Go"
DST="/root/chanlun-autobackups/legacy-sdcard"
APPLY="${1:-}"
mkdir -p "$DST" && chmod 700 "$DST"
files=( "$SRC"/chanlun-backup-*.tar.gz )
[ -e "${files[0]}" ] || { echo "[archive] 没有旧备份"; exit 0; }
echo "[archive] 将移动 ${#files[@]} 份旧备份 → $DST"
[ "$APPLY" = "--apply" ] || { printf '%s\n' "${files[@]}"; echo "[archive] dry-run（加 --apply 执行）"; exit 0; }
moved=0
for f in "${files[@]}"; do
    mv -f "$f" "$DST"/ && moved=$((moved+1))
done
chmod 600 "$DST"/*.tar.gz 2>/dev/null || true
echo "[archive] 已移动 $moved 份到 $DST"
