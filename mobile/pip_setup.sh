#!/usr/bin/env bash
# =============================================================================
#  第 2 步（proot Ubuntu 内）：建 venv + 装全部 Python 依赖 + 生成 .env
#
#  正常入口（Termux 里，一条命令搞定，自动进出 proot）：
#      bash ~/chanlun/mobile/chanlun.sh pip-setup
#
#  手动入口（已 proot-distro login 进 Ubuntu 后）：
#      bash /opt/chanlun/mobile/pip_setup.sh
#
#  ⚠️ 为什么必须 `--only-binary=:all:`
#  手机上没有 gcc/rust 工具链，任何需要源码编译的包都会失败。加上这个开关后，
#  一旦某个包没有 aarch64 预编译轮，pip 会**立刻**报出来是哪个，而不是花 10 分钟
#  尝试编译再崩。项目三份锁在本机已用 scripts/check_arm64_wheels.py 验过：
#  77/77 全部有 aarch64 + cp312 wheel。
#
#  ⚠️ 装依赖必须用 pip，不要用 apt 的 python3-xxx
#  apt 装的是 3.10/3.12 的 dist-packages（系统级），与 venv 里的解释器版本/ABI
#  未必一致，混用会出现「import 得到、但 czsc 的 so 加载失败」这类怪问题。
# =============================================================================
set -uo pipefail

BASE_DIR="${CHANLUN_DIR:-/opt/chanlun}"
VENV="$BASE_DIR/.venv"
PIP_TUNA="${CHANLUN_PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
PIP_OFFICIAL="https://pypi.org/simple"

say()  { printf '\n\033[1;36m[pip-setup]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

[ -d "$BASE_DIR" ] || die "项目目录不存在：$BASE_DIR
   Termux 侧应把 ~/chanlun 绑定到 /opt/chanlun，检查 chanlun.sh 里的 --bind"
cd "$BASE_DIR" || die "进不去 $BASE_DIR"

# ---------------------------------------------------------------- Python 版本
PY3="$(command -v python3 || true)"
[ -n "$PY3" ] || die "没有 python3，先跑 mobile/termux_setup.sh"
PYVER="$("$PY3" -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
say "系统 Python = $PYVER ($PY3)"
case "$PYVER" in
    3.1[2-9]|3.[2-9][0-9]) ;;
    *) die "Python $PYVER 不满足要求（需 >= 3.12）。
   numpy==2.5.3 requires-python >=3.12 → 请按 termux_setup.sh 末尾提示换 Ubuntu 24.04。" ;;
esac

# ---------------------------------------------------------------- venv
if [ -x "$VENV/bin/python" ]; then
    say "venv 已存在：$VENV（复用）"
else
    say "创建 venv：$VENV"
    "$PY3" -m venv "$VENV" || die "venv 创建失败（apt 缺 python3-venv？）"
fi
"$VENV/bin/python" -m pip install -q --upgrade pip setuptools wheel \
    || warn "pip 自升级失败，继续用现有版本"

# ---------------------------------------------------------------- 依赖
LOCKS=(-r requirements-panel.lock -r requirements-chartapi.lock)
[ -f requirements-panel.lock ] || die "找不到 requirements-panel.lock"

pip_try() {  # $1 = index-url
    local idx="$1"
    say "pip install（源：$idx）"
    "$VENV/bin/python" -m pip install \
        --only-binary=:all: \
        --index-url "$idx" \
        --timeout 60 --retries 2 \
        --progress-bar on \
        "${LOCKS[@]}"
}

if pip_try "$PIP_TUNA"; then
    say "✔ 依赖安装完成（清华镜像）"
elif pip_try "$PIP_OFFICIAL"; then
    say "✔ 依赖安装完成（官方 PyPI）"
else
    cat <<'EOF'

✘ 依赖安装失败。
  若报错是 "Could not find a version that satisfies ... (from versions: none)"，
  说明该包在**你的 Python 版本**上确实没有 aarch64 轮 —— 把包名记下来，
  到电脑上跑 scripts/check_arm64_wheels.py --py <手机上的版本> 复查。

  若报错是网络超时：换个源重试，例如
      CHANLUN_PIP_INDEX=https://mirrors.aliyun.com/pypi/simple bash mobile/pip_setup.sh
EOF
    exit 1
fi

# ---------------------------------------------------------------- 导入自检
say "导入自检"
"$VENV/bin/python" - <<'PY'
import sys
print("Python", sys.version.split()[0], "|", sys.platform, sys.machine if hasattr(sys, "machine") else "")
mods = ["numpy", "pandas", "pyarrow", "czsc", "streamlit", "plotly",
        "fastapi", "uvicorn", "psutil", "websocket", "telegram", "requests"]
bad = []
for m in mods:
    try:
        __import__(m)
    except Exception as e:                       # noqa: BLE001
        bad.append(f"{m}: {type(e).__name__}: {e}")
if bad:
    print("✘ 以下模块导入失败：")
    for b in bad:
        print("   ", b)
    sys.exit(1)
print("✔ 全部核心模块可导入")
PY
[ $? -eq 0 ] || die "导入自检失败（看上面哪一行）"

# ---------------------------------------------------------------- .env
if [ -f "$BASE_DIR/.env" ]; then
    say ".env 已存在，只补齐手机端必需的开关（不改其它行）"
    need_env() {  # $1=key  $2=value
        if ! grep -qE "^\s*$1\s*=" "$BASE_DIR/.env"; then
            printf '%s=%s\n' "$1" "$2" >> "$BASE_DIR/.env"
            say "  已追加 $1=$2"
        fi
    }
    need_env TERMUX_NOTIFY_ENABLED True
    need_env TERMUX_NOTIFY_DIR /opt/chanlun-bridge/notify
    need_env TERMUX_NOTIFY_OPEN_URL http://127.0.0.1:8765/m/
else
    say "生成 .env（以 .env.example 为底 + 手机覆盖段）"
    if [ -f "$BASE_DIR/.env.example" ]; then
        cp "$BASE_DIR/.env.example" "$BASE_DIR/.env"
    else
        : > "$BASE_DIR/.env"
    fi
    cat >> "$BASE_DIR/.env" <<'EOF'

# ============================================================
# 手机（Termux + proot Ubuntu）覆盖段 —— 由 mobile/pip_setup.sh 追加
# 同一键在文件里**后出现的生效**（config.py 用 load_dotenv(override=True)）
# ============================================================
# 系统通知栏推送（不走钉钉/Telegram）
TERMUX_NOTIFY_ENABLED=True
TERMUX_NOTIFY_DIR=/opt/chanlun-bridge/notify
# 手机页（轻、秒开）：要 Streamlit 全功能面板就改成 http://127.0.0.1:8512
TERMUX_NOTIFY_OPEN_URL=http://127.0.0.1:8765/m/
TERMUX_NOTIFY_MAX_QUEUE=200
# 手机上不要外部 IM 推送：留空即禁用（配了就会往外发）
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
DINGTALK_WEBHOOK_URL=
DINGTALK_SECRET=
DINGTALK_KEYWORD=
# 启动基线：进程启动前已经存在的信号不补推（避免一开机炸屏）
ALERT_STARTUP_BASELINE=True
EOF
    say "已生成 $BASE_DIR/.env"
    warn "若电脑上 .env 有调参（SEG_* / 阈值等），建议整份拷到手机覆盖，"
    warn "再把上面「手机覆盖段」追加到末尾。"
fi

cat <<EOF

============================================================
 ✔ 第 2 步完成
============================================================
 回到 Termux（exit 或 Ctrl-D），然后：

   bash ~/chanlun/mobile/chanlun.sh doctor     # 自检应全 ✔
   bash ~/chanlun/mobile/chanlun.sh start      # 启动
   手机浏览器打开 http://127.0.0.1:8512/

 想用系统通知栏：
   bash ~/chanlun/mobile/chanlun.sh notify-start
EOF
