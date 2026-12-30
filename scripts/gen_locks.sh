#!/usr/bin/env bash
# I6（2026-09-11）：从 .in 文件生成 .lock 锁文件。
# 用法：bash scripts/gen_locks.sh
#
# 2026-10-02（F-5 / 阶段 2.4）：**统一生成器 + 补齐第四份锁**
#   · 此前 core/panel/dev 三份用 `uv pip compile`（见 DEPLOY.md:114），
#     而 chartapi 用 `pip-compile --no-index` —— 两个生成器解析策略不同，
#     当前恰好零冲突纯属巧合，换机器重生成就可能漂移。
#   · 本脚本此前**根本不生成 chartapi.lock**（只有 3/4），那份锁是手工生成的
#     ⇒ 它是事实上的"孤儿锁"，改 `.in` 不会同步。
#   ⇒ 现在四份锁**一个入口、一个生成器**；生成后务必跑
#        python scripts/check_locks.py --strict
#      确认四锁在公共包上版本仍一致（CI 也会跑）。
#
# 前置：uv（推荐，与 DEPLOY.md 一致）或 pip-tools（回退）
#
# 生成四个锁文件：
#   requirements-core.lock       （监控进程镜像用）
#   requirements-panel.lock      （面板镜像用，含 core 传递闭包）
#   requirements-dev.lock        （本地开发 + CI 用，含 panel + 测试工具）
#   requirements-chartapi.lock   （图表数据服务用，含 core 闭包 + fastapi/uvicorn）
set -euo pipefail

cd "$(dirname "$0")/.."

# 选生成器：优先 uv（与 DEPLOY.md 同源），回退 pip-compile
if command -v uv &> /dev/null; then
    COMPILE="uv pip compile"
    echo "[generator] uv pip compile"
elif command -v pip-compile &> /dev/null; then
    COMPILE="pip-compile"
    echo "[generator] pip-compile（uv 未安装；与 DEPLOY.md 的官方口径不同，仅回退）"
else
    echo "[ERROR] neither uv nor pip-compile found."
    echo "        Install with: pip install uv   (recommended)"
    echo "                 or:  pip install pip-tools"
    exit 1
fi

# ⚠️ 不传 --no-index/chartapi 专用参数：四份锁必须走**同一套解析策略**，
#    否则就回到了 F-5 要修的那个问题。
echo "[1/4] Compiling requirements-core.lock ..."
$COMPILE requirements-core.in -o requirements-core.lock --quiet --strip-extras

echo "[2/4] Compiling requirements-panel.lock ..."
$COMPILE requirements-panel.in -o requirements-panel.lock --quiet --strip-extras

echo "[3/4] Compiling requirements-dev.lock ..."
$COMPILE requirements-dev.in -o requirements-dev.lock --quiet --strip-extras

echo "[4/4] Compiling requirements-chartapi.lock ..."
$COMPILE requirements-chartapi.in -o requirements-chartapi.lock --quiet --strip-extras

echo ""
echo "[OK] All lock files generated:"
ls -la requirements-*.lock

echo ""
echo "[verify] 跨锁版本一致性："
if python scripts/check_locks.py --strict; then
    echo "[OK] 四锁零冲突。"
else
    echo "[FAIL] 锁之间存在版本冲突 —— 不要提交，先排查（见 check_locks.py 输出）。"
    exit 1
fi
