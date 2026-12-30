#!/usr/bin/env bash
# =============================================================================
#  一键安装 —— 在 Termux 里只需跑这一条
#
#      bash ~/chanlun/mobile/install.sh
#
#  它按顺序做五件事：
#     ① 体检：Termux 原生环境 / 网络 / 剩余存储 / 项目完整性
#     ② 装 proot Ubuntu 24.04 + Python 3.12      （转调 termux_setup.sh）
#     ③ 装 77 个 Python 依赖 + 生成手机端 .env    （转调 chanlun.sh pip-setup）
#     ④ 装 4 个桌面图标（Termux:Widget 快捷方式）
#     ⑤ 自检（含通知权限自测）
#
#  幂等：中途失败、断网、手滑 Ctrl-C，原样重跑即可 —— 已完成的步骤自动跳过。
#
#  可选环境变量：
#      CHANLUN_DIR=~/chanlun        项目根目录（默认脚本所在目录的上一级）
#      CHANLUN_DISTRO=ubuntu        proot 发行版名
#      CHANLUN_SKIP_DEPS=1          跳过第③步（依赖已装好时）
#      CHANLUN_SKIP_WIDGET=1        跳过第⑤步
# =============================================================================
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOST_DIR="${CHANLUN_DIR:-$(dirname "$HERE")}"

B=$'\033[1m'; C=$'\033[1;36m'; G=$'\033[1;32m'; Y=$'\033[1;33m'; R=$'\033[1;31m'; N=$'\033[0m'
say()  { printf '\n%s[%s]%s %s\n' "$C" "$1" "$N" "$2"; }
ok()   { printf '   %s✔%s %s\n' "$G" "$N" "$*"; }
warn() { printf '   %s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '\n%s[x]%s %s\n' "$R" "$N" "$*" >&2; exit 1; }

STEP=0
step() { STEP=$((STEP+1)); say "$STEP/5" "$*"; }

# ---------------------------------------------------------------- 0. 环境体检
say "0/5" "环境体检"

case "${PREFIX:-}" in
    *com.termux*) ok "Termux 原生环境（PREFIX=$PREFIX）" ;;
    *) die "必须在 Termux 里跑（当前 PREFIX=${PREFIX:-空}）。
   若你在 proot 的 Ubuntu 里，先执行 exit 回到 Termux。" ;;
esac

[ -d "$HOST_DIR" ] || die "项目目录不存在：$HOST_DIR
   把 chanlun 整个文件夹放到 ~/，或用 CHANLUN_DIR 指定实际位置。"

MISSING=""
for f in main.py web.py config.py requirements-panel.lock requirements-chartapi.lock \
         mobile/termux_setup.sh mobile/chanlun.sh .env.example; do
    [ -e "$HOST_DIR/$f" ] || MISSING="$MISSING $f"
done
[ -z "$MISSING" ] || die "项目不完整，缺少：$MISSING
   重新解压/拷贝整个 chanlun 目录再来。"
ok "项目完整：$HOST_DIR"

# 剩余空间：proot 根文件系统约 500MB + 依赖约 1.2GB，留 4GB 才宽裕
AVAIL_KB="$(df -k "$HOME" 2>/dev/null | awk 'NR==2{print $4}')"
if [ -n "${AVAIL_KB:-}" ]; then
    AVAIL_GB=$(( AVAIL_KB / 1048576 ))
    if [ "$AVAIL_KB" -lt 4194304 ]; then
        warn "剩余空间约 ${AVAIL_GB}GB，建议 ≥4GB（proot 系统 ~500MB + 依赖 ~1.2GB）"
    else
        ok "剩余空间 ${AVAIL_GB}GB"
    fi
fi

# 网络：只测一个源，失败不阻断（后面还有镜像回退）
NET_OK=0
for u in https://pypi.tuna.tsinghua.edu.cn/simple/ https://pypi.org/simple/; do
    code="$(curl -sS -m 10 -o /dev/null -w '%{http_code}' "$u" 2>/dev/null || echo 000)"
    if [ "$code" = "200" ] || [ "$code" = "301" ] || [ "$code" = "302" ]; then
        ok "网络可达（$u）"; NET_OK=1; break
    fi
done
[ "$NET_OK" = "1" ] || warn "两个源都连不上，安装大概率会失败。先检查网络/代理再继续。"

# ---------------------------------------------------------------- 1. proot
step "安装 proot Ubuntu 24.04 + Python 3.12（首次 10-20 分钟，约 500MB）"

if bash "$HERE/termux_setup.sh"; then
    ok "proot 环境就绪"
else
    die "termux_setup.sh 失败 —— 看上面的报错。
   常见原因：GitHub 下载根文件系统超时（换网络重跑即可续装）、存储不足。"
fi

# ---------------------------------------------------------------- 2. 依赖
step "安装 Python 依赖（首次 5-15 分钟，77 个包）"

if [ "${CHANLUN_SKIP_DEPS:-0}" = "1" ]; then
    warn "CHANLUN_SKIP_DEPS=1，跳过"
else
    if bash "$HERE/chanlun.sh" pip-setup; then
        ok "依赖装好，.env 已生成"
    else
        die "依赖安装失败 —— 看上面报错。
   可换源重试（不改任何其它东西）：
      CHANLUN_PIP_INDEX=https://mirrors.aliyun.com/pypi/simple bash ~/chanlun/mobile/chanlun.sh pip-setup"
    fi
fi

# ---------------------------------------------------------------- 3. 桌面图标
step "安装桌面图标（Termux:Widget）"

if [ "${CHANLUN_SKIP_WIDGET:-0}" = "1" ]; then
    warn "CHANLUN_SKIP_WIDGET=1，跳过"
else
    SC_DIR="$HOME/.shortcuts"
    mkdir -p "$SC_DIR" || warn "无法创建 $SC_DIR"
    if [ -d "$SC_DIR" ]; then
        write_shortcut() {  # $1=文件名  $2=脚本体
            printf '%s\n' "$2" > "$SC_DIR/$1"
            chmod 700 "$SC_DIR/$1"
        }

        write_shortcut "① 启动监控.sh" '#!/data/data/com.termux/files/usr/bin/bash
cd "$HOME/chanlun" || { termux-toast "找不到 ~/chanlun"; exit 1; }
termux-wake-lock
bash mobile/chanlun.sh start
termux-toast "监控已启动"' 

        write_shortcut "② 停止监控.sh" '#!/data/data/com.termux/files/usr/bin/bash
cd "$HOME/chanlun" || exit 1
bash mobile/chanlun.sh stop
termux-wake-unlock
termux-toast "监控已停止"'

        write_shortcut "③ 看运行状态.sh" '#!/data/data/com.termux/files/usr/bin/bash
cd "$HOME/chanlun" || exit 1
bash mobile/chanlun.sh status'

        # ④ 手机页 = chartapi 的 /m 静态页（**首选入口**：轻、秒开、无 Streamlit 开销）
        # ⑤ 面板   = Streamlit 全功能页（重，手机 CPU 上首屏要几秒，留作兜底）
        write_shortcut "④ 打开手机页.sh" '#!/data/data/com.termux/files/usr/bin/bash
cd "$HOME/chanlun" || exit 1
bash mobile/chanlun.sh start >/dev/null 2>&1
# 等 chartapi 把 K 线缓存预热完（首次约 3~5s，之后秒开）
for i in $(seq 1 20); do
  curl -s -o /dev/null --max-time 2 http://127.0.0.1:8765/api/health && break
  sleep 1
done
termux-open-url "http://127.0.0.1:8765/m/"'

        write_shortcut "⑤ 打开面板(全功能).sh" '#!/data/data/com.termux/files/usr/bin/bash
cd "$HOME/chanlun" || exit 1
bash mobile/chanlun.sh start >/dev/null 2>&1
sleep 3
termux-open-url "http://127.0.0.1:8512/"'

        ok "已写入 5 个图标脚本到 $SC_DIR"
        if [ -d "$HOME/.termux" ] || command -v termux-open >/dev/null 2>&1; then
            warn "长按桌面 → 小部件 → Termux:Widget → 选脚本，即可生成可点的图标"
        fi
    fi
fi

# ---------------------------------------------------------------- 5. 自检
step "自检"

bash "$HERE/chanlun.sh" doctor || warn "自检有未通过项，看上面明细"

# ---------------------------------------------------------------- 收尾
cat <<'EOF'

============================================================
 安装结束
============================================================
 下一步（就这三件）：

   1) 桌面长按 → 小部件 → Termux:Widget → 选「① 启动监控」
      点一下就开始跑（也可以先跑 ③ 看状态）

   2) 看行情/信号：点「④ 打开手机页」  →  http://127.0.0.1:8765/m/
      （想用 Streamlit 全功能面板则点「⑤」，地址 http://127.0.0.1:8512/）

   3) 想让它开机自启：再装 Termux:Boot，见 mobile/README.md 第 6 节

 常用命令：
   bash ~/chanlun/mobile/chanlun.sh status      看进程与端口
   bash ~/chanlun/mobile/chanlun.sh logs panel  跟面板日志
   bash ~/chanlun/mobile/chanlun.sh stop        全部停止

EOF
