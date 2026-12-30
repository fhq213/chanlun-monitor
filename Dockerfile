# 缠论背驰监测 —— 容器镜像
# 默认启动可视化面板；监控进程用同一份代码 `python main.py` 跑。
#
# P2-6：拆分构建参数 INSTALL_PANEL——监控进程镜像不装 Streamlit/Plotly（数百 MB）。
# 本地受管运行时为 Python 3.13，基础镜像与之对齐，避免 czsc Rust 扩展的
# 预编译 wheel 版本不匹配。
#
# C2/S_h（2026-09-11）：安全基线加固
#   - 非 root 用户运行（UID 1000）
#   - HEALTHCHECK 调 /_stcore/health，编排层可判断服务健康
#
# 部署审查 P0-04（2026-09-28，落实记录见 docs/审查报告_2026-09-28/09-部署修复落实记录.md）：
#   旧默认 `ARG PANEL_HOST=127.0.0.1` + compose 把 8512 发布到宿主 = **必然连不上**：
#   Docker 的端口映射把宿主端口转发到容器 eth0，而 Streamlit 只听容器 loopback；
#   更糟的是容器内 healthcheck 查 127.0.0.1 会**照样报 healthy**（假绿，掩盖故障）。
#   ⇒ 容器内一律绑 0.0.0.0（见下方 ARG/ENV）；"只允许本机访问"的安全约定改由
#     **宿主侧**承担：docker-compose.yml 的 `PANEL_BIND` 默认仍是 127.0.0.1，
#     远程访问必须显式放开并前置反向代理认证（切勿裸奔）。
#   ⚠️ 本地（非容器）手工 `streamlit run web.py` **仍绑回环** —— 由
#     `.streamlit/config.toml` 的 `[server] address = "127.0.0.1"` 保证，本文件不动它。
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# 是否安装可视化面板依赖（默认装；监控进程镜像传 0）
ARG INSTALL_PANEL=1
# 面板监听地址：**容器内默认 0.0.0.0**（P0-04，理由见文件头）。
# 需要"容器内也只回环"（例如仅用 docker exec 进去调试）时显式传 PANEL_HOST=127.0.0.1。
ARG PANEL_HOST=0.0.0.0
# 两条出口同源（都取自上面同一个 ARG，避免出现"两个真相"）：
#   CHANLUN_PANEL_HOST       → CMD 的 `--server.address`（命令行优先级最高）
#   STREAMLIT_SERVER_ADDRESS → Streamlit 原生环境变量（同样压过 config.toml）
# Streamlit 取值优先级（1.63.0 `streamlit/config.py:3007-3013`）：
#   默认值 < 全局 ~/.streamlit/config.toml < 项目 .streamlit/config.toml
#   < 环境变量 STREAMLIT_* < 命令行 flag
#   ⇒ 项目里的回环默认**只在本地手工启动时生效**，容器内被上面两者覆盖（已读源码确认）。
ENV CHANLUN_PANEL_HOST=${PANEL_HOST} \
    STREAMLIT_SERVER_ADDRESS=${PANEL_HOST}

WORKDIR /app

# 依赖均有预编译 wheel，无需 build-essential 工具链（原 Dockerfile 白装一套）
#
# 审计 S1-2（2026-09-16）：改用 **.lock** 安装。
#   此前装的是 requirements-core.txt / -panel.txt —— 这两个文件在仓库里已被标注
#   DEPRECATED、且**未固定哈希**；CI 装的是 .lock、镜像装的是 .txt，
#   于是「CI 全绿但镜像行为不同」这类问题没有防线。
#   注：.lock 里 win32-setctime 已补 `; sys_platform == "win32"` 环境标记，
#   否则 Linux 镜像会白装一个 Windows 专用包。
#
# 部署审查静态复核（2026-09-28）：`.dockerignore` 里的 `*.lock` 会命中依赖锁 →
#   必须**同时**保留 `!requirements-*.lock` 例外，
#   否则下面这行 COPY 直接 file not found、构建 100% 失败（历史事故）。
#   本次修改 `.dockerignore` 后已重新逐行核对（结论见 09-部署修复落实记录.md）。
#
# 2026-09-28（依赖缺口补齐）：新增 requirements-chartapi.lock。
#   此前 `fastapi` 只在 pyproject 的 optional extra 里，三份 lock 都没有 ⇒
#   chartapi 服务用同一镜像启动会 ModuleNotFoundError（CrashLoop）。
#   本镜像要同时承载 panel(8512) 与 chartapi(8765) 两个服务，故 panel 模式下两个锁都装。
#   core 模式（纯监控进程）不需要 fastapi，保持精简。
COPY requirements-core.lock requirements-panel.lock requirements-chartapi.lock ./
RUN pip install --upgrade pip && \
    # P2-15（2026-09-17）：旧实现先装 core.lock 再（条件）装 panel.lock，
    # 而 panel.lock 自述已含 core 的传递闭包 → 白白二次解析 49 个包。
    # 改为二选一：装面板时装 panel（含 core），否则只装 core。
    if [ "$INSTALL_PANEL" = "1" ]; then pip install -r requirements-panel.lock -r requirements-chartapi.lock; \
    else pip install -r requirements-core.lock; fi

COPY . .

# 非 root 用户运行（S_h）：创建 chanlun 用户并预建 data/logs 目录
# 容器逃逸风险面缩小；编排层无法判断服务健康的问题由下方 HEALTHCHECK 解决
RUN useradd -m -u 1000 chanlun && \
    mkdir -p /app/data /app/logs && \
    chown -R chanlun:chanlun /app
USER chanlun

# 面板默认端口；监控进程为同一份代码 `python main.py`
# 8765 = chartapi（`python scripts/run_chartapi.py`，同一镜像、同一份代码）。
# EXPOSE 只是声明/文档用途，真正决定可达性的是服务监听地址 + compose 的端口映射。
EXPOSE 8512 8765

# HEALTHCHECK（S_h + 部署审查 P0-04）：两道断言，专治"假绿"。
#   1) 监听地址必须是 0.0.0.0:8512 —— /proc/net/tcp 里端口用大写十六进制，
#      8512 = 0x2140（纯数字，无大小写歧义），通配监听显示为 `00000000:2140`；
#      若有人把它改回 127.0.0.1（显示 `0100007F:2140`），探针会**明确失败**，
#      而不是照样 healthy 把故障藏起来。
#   2) 再真正请求 /_stcore/health；用空的 ProxyHandler 显式绕过 HTTP_PROXY
#      （compose 会把宿主代理注入容器，而 urllib 在 Linux 上不会对 127.0.0.1
#       自动绕过代理 → 否则会假 unhealthy）。
# ⚠️ 本探针是**面板专用**：同一镜像跑 monitor / chartapi 时必须在 compose 里各自
#    覆盖 healthcheck（见 docker-compose.yml），否则监控容器会被误报 unhealthy。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; assert any('00000000:2140' in l for l in open('/proc/net/tcp')), 'panel is not listening on 0.0.0.0:8512'; urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8512/_stcore/health', timeout=3)"

# 默认启动可视化面板（docker-compose 里另起 monitor / chartapi 服务跑另外两个进程）
# C2 + P0-04：地址由 CHANLUN_PANEL_HOST 控制，容器内默认 0.0.0.0（宿主侧暴露面由
# compose 的 PANEL_BIND 守；远程访问需配反向代理，见 README「远程访问安全」）
CMD streamlit run web.py --server.port=8512 --server.address=${CHANLUN_PANEL_HOST}
