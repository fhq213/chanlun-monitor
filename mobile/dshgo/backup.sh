#!/usr/bin/env bash
# =============================================================================
#  备份：项目源码 + .env（机密值已脱敏）+ 数据库快照 → /sdcard/Download/DSH-Go/chanlun-backup-<时间>.tar.gz
#  （不含 .venv：依赖可重装；如要连依赖一起备，见 --with-venv，约 1.1GB）
# =============================================================================
set -uo pipefail

BASE="${CHANLUN_DIR:-/opt/chanlun}"
DST_DIR="${CHANLUN_BACKUP_DIR:-/sdcard/Download/DSH-Go}"
TS="$(date +%Y%m%d-%H%M)"
WITH_VENV=0
[ "${1:-}" = "--with-venv" ] && WITH_VENV=1

say() { printf '[backup] %s\n' "$*"; }
die() { printf '[backup][错误] %s\n' "$*" >&2; exit 1; }

[ -d "$BASE" ] || die "项目目录不存在：$BASE"
mkdir -p "$DST_DIR" || die "写不了 $DST_DIR"

STAGE="$(mktemp -d /tmp/chanlun-backup.XXXXXX)" || die "mktemp 失败"
trap 'rm -rf "$STAGE"' EXIT

say "复制项目文件到暂存区（不含 .venv / logs / runtime / __pycache__）"
tar -C "$(dirname "$BASE")" \
    --exclude="$(basename "$BASE")/.venv" \
    --exclude="$(basename "$BASE")/logs" \
    --exclude="$(basename "$BASE")/runtime" \
    --exclude="$(basename "$BASE")/data/monitor.db-shm" \
    --exclude="$(basename "$BASE")/data/monitor.db-wal" \
    --exclude="__pycache__" \
    -cf - "$(basename "$BASE")" | tar -C "$STAGE" -xf - || die "复制失败"

# ── .env 脱敏（2026-12-14）────────────────────────────────────────────────
# /sdcard 是公共存储，其他 App 可能读得到。机密值一律置空，恢复后需重新填写。
# 当前 .env 的 KEY/TOKEN/SECRET 全为空 → 本节是**未来防护**，今天不会丢任何东西。
_ENVF="$STAGE/chanlun/.env"
if [ -f "$_ENVF" ]; then
    if grep -qE "^[A-Z_]*(KEY|TOKEN|SECRET|PASSWORD|PASS)[A-Z_]*=.+[^[:space:]]" "$_ENVF"; then
        say "检测到 .env 含非空机密值 → 备份中置空（恢复后需重新填写）"
        "$BASE/.venv/bin/python" - "$_ENVF" <<'PYENV' || say "⚠️ .env 脱敏失败，已跳过（备份仍可用）"
import re, sys
p = sys.argv[1]
pat = re.compile(r"^([A-Z_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASS)[A-Z_]*)=(\S.*)$", re.M)
src = open(p, encoding="utf-8", errors="replace").read()
out, n = pat.subn(lambda m: m.group(1) + "=", src)
open(p, "w", encoding="utf-8").write(out)
print(f"  已置空 {n} 项机密")
PYENV
        cat > "$STAGE/chanlun/_备份说明.txt" <<'TXT'
【重要】本备份中的 .env 机密项已置空（API Key / Token / Secret）。
恢复后需要重新填写这些值，否则依赖它们的推送通道不可用。

如需含明文的完整备份，请指定私有目录：
    CHANLUN_BACKUP_DIR=/root/chanlun-autobackups bash mobile/dshgo/backup.sh
TXT
    fi
fi

if [ "$WITH_VENV" = "1" ]; then
    say "包含 .venv（较大，请耐心）"
    cp -a "$BASE/.venv" "$STAGE/chanlun/.venv" || die "复制 .venv 失败"
fi

# 数据库用 SQLite 在线备份 API 取一致快照（WAL 会自动并进去）
if [ -f "$BASE/data/monitor.db" ]; then
    say "备份数据库快照"
    "$BASE/.venv/bin/python" - "$BASE/data/monitor.db" "$STAGE/chanlun/data/monitor.db" <<'PY' || die "数据库快照失败"
import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
src.close(); dst.close()
PY
fi

OUT="$DST_DIR/chanlun-backup-$TS.tar.gz"
say "打包 → $OUT"
tar -C "$STAGE" -czf "$OUT" chanlun || die "打包失败"
say "✔ 完成：$OUT（$(du -h "$OUT" | cut -f1)）"
say "恢复：bash $BASE/mobile/dshgo/restore.sh $OUT"
