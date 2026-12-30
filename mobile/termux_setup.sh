#!/usr/bin/env bash
# =============================================================================
#  第 1 步（Termux 侧）：装 proot-distro + Ubuntu 24.04 + Python
#
#  在 **Termux** 里执行（不是 proot 里）：
#      bash ~/chanlun/mobile/termux_setup.sh
#
#  跑完后接着做第 2 步：
#      bash ~/chanlun/mobile/chanlun.sh doctor
#      bash ~/chanlun/mobile/pip_setup.sh        # 在 proot 内装 Python 依赖
#
#  ⚠️ 必须 Ubuntu 24.04（Python 3.12）
#  项目的锁文件里 numpy==2.5.3 要求 Python>=3.12、pandas==3.0.5 要求 >=3.11。
#  Ubuntu 22.04 自带 3.10 → 装 numpy 会直接报 "No matching distribution"。
#  本脚本会检查版本，<3.12 就明确报错，不会让你装到一半才失败。
#
#  ⚠️ Termux 必须从 F-Droid 或 GitHub Releases 装
#  Google Play 上的 Termux 早已停止更新且与 termux-api 不兼容，
#  proot-distro 在里面跑不起来。
# =============================================================================
set -uo pipefail

DISTRO="${CHANLUN_DISTRO:-ubuntu}"
APT_MIRROR="${CHANLUN_APT_MIRROR:-https://mirrors.tuna.tsinghua.edu.cn}"

say() { printf '\n\033[1;36m[%s]\033[0m %s\n' "setup" "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# Termux 判定：$PREFIX 指向 com.termux 才算（防止在 proot 里误跑本脚本）
case "${PREFIX:-}" in
    *com.termux*) ;;
    *) die "本脚本必须在 **Termux 原生环境**里跑（当前 PREFIX=${PREFIX:-空}）。
   若你正处在 proot 的 Ubuntu 里，请先 exit 回到 Termux。" ;;
esac

say "1/5  更新包索引"
pkg update -y || die "pkg update 失败（换网络或先 termux-change-repo）"

say "2/5  安装基础工具"
# termux-api 只是命令行封装；真正的通知能力来自 Termux:API 这个**独立应用**
pkg install -y proot-distro termux-api jq curl git openssh || \
    die "pkg install 失败"
say "已装：proot-distro / termux-api / jq / curl / git"

say "3/5  安装 Ubuntu 根文件系统（首次约 400-500MB，慢属正常）"
if ls "$PREFIX/var/lib/proot-distro/installed-rootfs/$DISTRO" >/dev/null 2>&1; then
    say "已存在 $DISTRO，跳过安装"
else
    proot-distro install "$DISTRO" || die "proot-distro install 失败
   常见原因：
     · GitHub Releases 下载超时 → 换网络/挂代理重试（可重复执行本脚本续装）
     · 存储不足 → 至少预留 4GB"
fi

say "4/5  在 Ubuntu 内装 Python 并换源（国内加速）"
proot-distro login "$DISTRO" -- /bin/bash -lc '
set -e
# Ubuntu 24.04 用 deb822 格式（/etc/apt/sources.list.d/ubuntu.sources），
# 22.04 用 /etc/apt/sources.list；两个都改，域名替换足够，不动格式。
MIRROR="'"$APT_MIRROR"'"
for f in /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources; do
    [ -f "$f" ] || continue
    sed -i -E "s#https?://(archive|security)\.ubuntu\.com#${MIRROR}#g" "$f"
    sed -i -E "s#https?://ports\.ubuntu\.com#${MIRROR}#g" "$f"
done
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends \
    python3 python3-venv python3-pip ca-certificates tzdata procps psmisc
echo ""
echo "=== proot 内 Python 版本 ==="
python3 -V
' || die "proot 内 apt 安装失败（看上面报错；可换 CHANLUN_APT_MIRROR=... 重跑）"

say "5/5  校验 Python 版本（必须 >= 3.12）"
PYVER="$(proot-distro login "$DISTRO" -- /usr/bin/python3 -c \
    'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null | tr -d '\r')"
say "proot 内 Python = ${PYVER:-未知}"
case "${PYVER:-0.0}" in
    3.1[2-9]|3.[2-9][0-9]) say "✔ Python 版本满足要求" ;;
    *)
        cat <<EOF

\033[1;31m✘ proot 内 Python 是 ${PYVER:-未知}，但项目锁文件要求 >= 3.12\033[0m
   （numpy==2.5.3 requires-python >=3.12）

  原因：proot-distro 装到的是 Ubuntu 22.04（Python 3.10）。
  解决（任选）：
    A. 重装新别名： proot-distro remove $DISTRO
                   proot-distro install ubuntu-24.04
                   CHANLUN_DISTRO=ubuntu-24.04 bash ~/chanlun/mobile/termux_setup.sh
    B. 手动升级 Python（不推荐，22.04 需 deadsnakes PPA）
EOF
        exit 1 ;;
esac

cat <<EOF

============================================================
 ✔ 第 1 步完成
============================================================
 下一步（按顺序）：

   1) 把项目放到 ~/chanlun（若还没放）：
        git clone <你的仓库> ~/chanlun
      ⚠️ 手机私有仓库需先在 Termux 配好 SSH key 或使用 HTTPS + token

   2) 装 Python 依赖（在 proot Ubuntu 内，约 5-15 分钟）：
        bash ~/chanlun/mobile/chanlun.sh shell   # 先进入 proot（若无此命令，用下面这行）
        # 或直接：
        proot-distro login $DISTRO --bind ~/chanlun:/opt/chanlun -- \
            /bin/bash /opt/chanlun/mobile/pip_setup.sh

   3) 自检：
        bash ~/chanlun/mobile/chanlun.sh doctor

 另外请手动装两个 APK（F-Droid 搜名字，与 Termux 同源才兼容）：
   · Termux:API   —— 系统通知栏推送必需
   · Termux:Boot  —— 开机自启必需（可选）
 装完在系统「应用管理」里给 Termux **通知权限**（Android 13+ 默认不给，
 没有权限时 termux-notification 静默失败，不报错）。
EOF
