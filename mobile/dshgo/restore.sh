#!/usr/bin/env bash
# =============================================================================
#  恢复：从 backup.sh 的压缩包还原到 /opt/chanlun，缺依赖时自动重装并启动
#
#      bash /opt/chanlun/mobile/dshgo/restore.sh /sdcard/Download/DSH-Go/chanlun-backup-xxx.tar.gz
# =============================================================================
set -uo pipefail

BASE="${CHANLUN_DIR:-/opt/chanlun}"
PKG="${1:-}"
say() { printf '[restore] %s\n' "$*"; }
die() { printf '[restore][错误] %s\n' "$*" >&2; exit 1; }

[ -n "$PKG" ] || die "用法: restore.sh <备份包.tar.gz>"
[ -f "$PKG" ] || die "找不到备份包：$PKG"

CTL="$BASE/mobile/dshgo/ctl.sh"
if [ -x /usr/local/bin/chanlun ]; then CTL=/usr/local/bin/chanlun; fi

if [ -f "$BASE/mobile/dshgo/ctl.sh" ]; then
    say "先停掉正在跑的进程"
    bash "$BASE/mobile/dshgo/ctl.sh" stop >/dev/null 2>&1 || true
fi

say "解包到 $(dirname "$BASE")"
tar -C "$(dirname "$BASE")" -xzf "$PKG" || die "解包失败"
chmod +x "$BASE/mobile"/*.sh "$BASE/mobile/dshgo"/*.sh 2>/dev/null || true

if [ ! -x "$BASE/.venv/bin/python" ]; then
    say "缺 .venv，开始装依赖（需要联网，5-15 分钟）"
    bash "$BASE/mobile/pip_setup.sh" || die "依赖安装失败"
fi

mkdir -p /opt/chanlun-bridge/notify
ln -sf "$BASE/mobile/dshgo/ctl.sh" /usr/local/bin/chanlun

# 恢复 dsh-go 原生插件（胶囊 / 状态条 / 原生面板 / 引擎启动自启）
PLUGIN_SRC="$BASE/mobile/dshgo/dsh-go-plugin"
PLUGIN_DST="${DSH_HOME:-$HOME/.dsh}/dsh-go/plugins/local-chanlun"
if [ -d "$PLUGIN_SRC" ] && command -v dsh >/dev/null 2>&1; then
    say "恢复 dsh-go 插件 local-chanlun"
    mkdir -p "$(dirname "$PLUGIN_DST")"
    cp -a "$PLUGIN_SRC/." "$PLUGIN_DST/"
    dsh plugin --profile web add "$PLUGIN_DST" >/dev/null 2>&1 || say "插件重新注册失败，可手动执行 dsh plugin --profile web add $PLUGIN_DST"
fi

say "启动"
bash "$BASE/mobile/dshgo/ctl.sh" start
