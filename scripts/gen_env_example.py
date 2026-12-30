#!/usr/bin/env python3
"""I1（2026-09-11）：从 config.py 自动生成 .env.example。

用法：python scripts/gen_env_example.py [--check]
  --check  只检查 .env.example 是否缺失键，不写入（CI 用）

原理：正则扫描 config.py 里的 os.getenv / _get_int / _get_float / _get_bool 调用，
提取键名与默认值，按出现顺序生成 .env.example。

注意：本脚本是「尽力而为」的辅助工具，生成后仍需人工 review 注释与分组。
config.py 里有些键通过间接方式读取（如 os.environ[key] = ...），正则可能漏掉，
--check 模式会对比现有 .env.example 并报告差异。
"""
from __future__ import annotations

import argparse
import os
import re
import sys

# 匹配 config.py 里的环境变量读取模式
# os.getenv("KEY", "default") / os.getenv("KEY")
# _get_int("KEY", 123) / _get_float("KEY", 1.0) / _get_bool("KEY", False)
_PATTERN = re.compile(
    r'(?:os\.getenv|env_get|_get_int|_get_float|_get_bool)\(\s*'
    r'["\']([A-Z_][A-Z0-9_]*)["\']'  # key name
    r'(?:\s*,\s*([^)]+))?'            # optional default
    r'\s*\)'
)

# 跳过的键（内部/代理写回/非用户配置）
_SKIP_KEYS = {
    "http_proxy", "https_proxy",  # 小写代理变量，由 HTTP_PROXY/HTTPS_PROXY 派生
}


_ENV_HELPER_RE = re.compile(
    r"""\b_env_(?:int|float|bool|str)\(\s*["']([A-Za-z_][A-Za-z0-9_]*)["']""")


def _extract_from_text(content: str) -> list[tuple[str, str]]:
    """按出现顺序从一段源码里提取 (key, default_repr)，已去重、已清理默认值写法。"""
    seen: set[str] = set()
    result: list[tuple[str, str]] = []

    for match in _PATTERN.finditer(content):
        key = match.group(1)
        default = match.group(2)
        if key in _SKIP_KEYS or key in seen:
            continue
        seen.add(key)
        # 清理默认值表示：去掉引号、.strip()、.lower() 等调用
        if default:
            default = default.strip()
            # os.path.join("data", "monitor.db"[)] -> data/monitor.db
            # 提取正则遇到第一个 ')' 就停，故默认值可能是**被截断**的（缺右括号）
            join = re.match(r'^os\.path\.join\((.*)$', default)
            if join:
                parts = re.findall(r'["\']([^"\']*)["\']', join.group(1))
                default = "/".join(p.strip("/\\") for p in parts if p)
            # "value".strip() -> value
            default = re.sub(r'^["\'](.*)["\']\.strip\(\)$', r'\1', default)
            # "value".lower() -> value
            default = re.sub(r'^["\'](.*)["\']\.lower\(\)$', r'\1', default)
            # "value" -> value
            default = re.sub(r'^["\'](.*)["\']$', r'\1', default)
        else:
            default = ""
        result.append((key, default))

    # 2026-11-13：补充 `_env_int/_env_float/_env_bool` 这类 helper 读取的键
    # （main.py 启动参数等），否则 config_audit 会把 .env 里的新键误报成孤儿键。
    for match in _ENV_HELPER_RE.finditer(content):
        key = match.group(1)
        if key in _SKIP_KEYS or key in seen:
            continue
        seen.add(key)
        result.append((key, ""))

    return result


def extract_keys(config_path: str) -> list[tuple[str, str]]:
    """从 config.py 提取 (key, default_repr) 列表，按出现顺序去重。

    仅扫单个文件的旧行为，保留以兼容既有调用；新代码请用 extract_all_keys()。
    """
    with open(config_path, encoding="utf-8") as f:
        return _extract_from_text(f.read())


# 审计 S1-4（2026-09-16）：旧实现**只扫 config.py**，于是在别处直接 os.getenv 的键会被漏判。
# 实测 proc_watchdog.py:247/252 直接用 os.getenv 读 WATCHDOG_WEBHOOK_URL /
# WATCHDOG_WEBHOOK_TYPE，--check 却把它们报成「多出的废弃键」→ 会诱导误删仍在生效的配置。
# 现改为扫描全项目源码（排除虚拟环境 / 测试 / 文档 / 运行时目录 / 本文件自身），消除假阳性。
_SCAN_SKIP_DIRS = {
    ".venv", ".venv_onG_bak", ".git", "__pycache__",
    ".mypy_cache", ".ruff_cache", ".pytest_cache",
    "tests", "docs", "data", "logs",
}


def _iter_source_files(root: str) -> list[str]:
    self_path = os.path.abspath(__file__)
    out: list[str] = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in _SCAN_SKIP_DIRS]
        for f in fns:
            if not f.endswith(".py"):
                continue
            p = os.path.join(dp, f)
            if os.path.abspath(p) != self_path:   # 本文件的正则字面量会自我匹配
                out.append(p)
    return sorted(out)


def extract_all_keys(root: str) -> list[tuple[str, str]]:
    """扫描全项目源码，返回 (key, default_repr) 并集；config.py 优先以保持既有顺序。"""
    files = _iter_source_files(root)
    cfg = os.path.join(root, "config.py")
    if cfg in files:
        files.remove(cfg)
        files.insert(0, cfg)

    seen: set[str] = set()
    result: list[tuple[str, str]] = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError:
            continue
        for key, default in _extract_from_text(text):
            if key in seen:
                continue
            seen.add(key)
            result.append((key, default))
    return result


# ---------------------------------------------------------------- 常量名默认值解析
# 缺陷（2026-10-01 发现）：config.py 里有一批键的默认值是**模块常量**而非字面量，如
#   SEG_ENDPOINT_MODE_DEFAULT: str = "tail"
#   SEG_ENDPOINT_MODE = os.getenv("SEG_ENDPOINT_MODE", SEG_ENDPOINT_MODE_DEFAULT)
# 正则只能拿到标识符 `SEG_ENDPOINT_MODE_DEFAULT`，于是 .env.example 被写成
#   SEG_ENDPOINT_MODE=SEG_ENDPOINT_MODE_DEFAULT
# 照抄进 .env 后：字符串型键会静默变成一个无意义的字面量（如 "seg_endpoint_mode_default"），
# 整型键（SEG_TAIL_MIN_LEN）会让 `_get_int` 解析失败 ⇒ 属"部署陷阱"，必须解析成真实值。
_CONST_NAME_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')
# 只认「简单字面量」赋值：NAME[: type] = "x" / 42 / 0.5 / True / False
_CONST_DEF_RE = re.compile(
    r'^([A-Z][A-Z0-9_]*)\s*(?::[^=\n]+)?=\s*(.+?)\s*$', re.MULTILINE)


def _literal_of(rhs: str) -> str | None:
    """把一条赋值右侧化简为可写入 .env 的字面量；无法化简返回 None。"""
    rhs = rhs.strip().rstrip(".")          # 容忍行尾句号
    m = re.fullmatch(r'["\']([^"\']*)["\']', rhs)
    if m:
        return m.group(1)
    if re.fullmatch(r'-?\d+(\.\d+)?', rhs):
        return rhs
    if rhs in ("True", "False"):
        return rhs
    return None


def resolve_const_defaults(keys: list[tuple[str, str]],
                           cfg_text: str) -> list[tuple[str, str]]:
    """把**常量名**形式的默认值解析成它在 config.py 里的字面量。

    只处理"默认值是一个全大写标识符"的项，其余原样返回（保守，不猜）。
    解析不到字面量时保留原值，由人工 review 兜底。
    """
    consts: dict[str, str] = {}
    for m in _CONST_DEF_RE.finditer(cfg_text):
        lit = _literal_of(m.group(2))
        if lit is not None:
            consts.setdefault(m.group(1), lit)

    out: list[tuple[str, str]] = []
    for key, default in keys:
        if default and _CONST_NAME_RE.match(default) and default in consts:
            out.append((key, consts[default]))
        else:
            out.append((key, default))
    return out


# 关键键的人话说明（生成时打印在键上方）。语义复杂的键只看名字猜不出用途，
# 详细注释仍以 config.py 为准。
_KEY_COMMENTS: dict[str, str] = {
    "SYMBOL_UNIVERSE": (
        "标的检索域：auto=跟随 MARKET_TYPE | usdt_perp=全部 USDT-M 永续 | "
        "usdc_perp | perp_all=USDT+USDC 永续 | spot_usdt | spot_all=现货全量\n"
        "面板与监控能选哪些标的、走现货还是合约端点，都由本键决定"),
    "SPOT_QUOTE_ASSETS": "universe=auto 时的计价币白名单（逗号分隔，空=不过滤）",
    "SYMBOL_SNAPSHOT": "标的列表离线快照：exchangeInfo 拉取失败（断网/无代理）时的兜底",
    "SYMBOL_LIST_TTL_SECONDS": "面板标的列表缓存时长（秒），列表变化很慢，默认 6 小时",
    "SYMBOL_ALIASES": (
        "标的中文/简称词表（相对路径按项目根解析）：留空即用仓库自带的 "
        "resources/symbol_aliases.json，可指向自己维护的那份"),
    "WATCHLIST_MAX": "面板「自选」最多几个（搜索框留空时排在热门前面，<=0 不限）",
    "ALERT_SCOPE": (
        "预警品种范围：auto＝「🎯 价格预警 → 预警品种」自动并入「监控交易对」里"
        "启用的标的\n"
        "strict＝只认那一栏手填值（监控中但没填的标的不会推送）"),
    "TURNOVER_TTL_SECONDS": (
        "24h 成交额表缓存时长（秒）：一次全市场 ticker/24hr 请求，只用于搜索结果同分"
        "并列时排序 + 留空时的兜底顺序，不参与信号计算\n"
        "默认 10 分钟；<=0 关闭这一层（搜索退回代码序）。刷新失败会沿用旧表"),
    "MARKET_TYPE": "市场类型 spot/futures（universe 显式指定永续时被覆盖）",
    "MAX_MONITOR_SYMBOLS": (
        "同时监控的交易对上限（默认 10）：面板/CLI 添加前校验、存储层拒绝超限新增、"
        "监控进程读取时再截断一次"),
    "ZONE_THR_MODE": (
        "片区阈值来源：auto＝按窗口 |DIF| 分位数自适应；fixed＝直接用 ZONE_ABS_THR。\n"
        "留空＝沿用旧推断（ZONE_ABS_THR>0 即 fixed，否则 auto），老 .env 不用改"),
    "ZONE_ABS_THR": (
        "片区阈值（与 |DIF| 比大小的绝对值）。fixed 模式下**可以填 0** = 零轴版："
        "任何非零 DIF 都算片区，片区退化为按 DIF 正负号分段"),
    "ZONE_FILT_MODE": (
        "入池过滤值来源：auto＝阈值×ZONE_FILT_MULT；fixed＝直接用 ZONE_DIF_FILTER"
        "（可为 0 = 不过滤）；留空＝沿用旧推断"),
    "ZONE_THR_FLOOR": (
        "自适应阈值的下限，默认 0 = 不设人为下限"
        "（旧实现硬编码 1e-9，导致阈值永远调不到 0）"),
    "ZONE_MACD_FAST": (
        "片区引擎专用 MACD 快线周期；留空/删掉本行＝跟随全局 MACD_FAST。"
        "下限 1 是 EMA 定义域，只影响片区 DIF，不影响笔背驰面积口径"),
    "ZONE_MACD_SLOW": (
        "片区引擎专用 MACD 慢线周期；留空/删掉本行＝跟随全局 MACD_SLOW。"
        "与快线相等时 DIF 恒为 0 → 不出片区（可做对照实验）"),
    "MONITOR_SYNC_SECONDS": (
        "监控列表热加载轮询间隔（秒）：面板增删改监控交易对后，进程自行建/销引擎"
        "并按周期重组 WS 订阅\n"
        "<=0 关闭热加载，改动要重启监控进程才生效"),
    "MONITOR_INIT_RETRY_SECONDS": "某标的建引擎失败后的重试退避秒数（避免反复为一个坏代码打网络）",
    "ENGINE_LOCK": (
        "引擎结构锁兜底开关：1＝WS 线程写结构与心跳线程读结构互斥（默认）；\n"
        "0＝退回加锁前的行为。怀疑死锁时改这一项重启即可应急，不改任何判据/阈值/推送口径"),
    "CHART_COMPUTE_BARS": (
        "**计算口径**：喂给缠论引擎的K线根数（以“现在”为锚取最后 N 根）。\n"
        "缩放 / 加载深度不改变任何信号，与监控进程推送口径一致"),
    "CHART_MAX_LOAD_BARS": "**视图口径**：向左缩放可自动加载的历史深度上限（到顶提示“已是最早历史”）",
    "CHART_LOAD_STEP_BARS": "每次触到左缘追加的历史根数",
    "CHART_MAX_RENDER_BARS": "单次渲染最多发给浏览器的K线根数（超出按整数倍聚合，防卡）",
    "CHART_LIVE_BARS": "实时轮询每次拉取的最新根数（含未收盘那根，只画不入引擎）",
    "LOOKBACK_DEFAULT": "历史遗留：初始视窗根数兜底（「图表K线数量」滑块已下线）",
    # ---- 按需嵌套监测（2026-10-01 落地，P0–P2；**默认关**）----
    "NEST_ENABLED": (
        "按需嵌套监测总闸（**默认关**）：高周期段背驰时，把该段的**时间范围**切片到"
        "次级别独立重跑，做「次级别确认 / 回锚复核」。实测 4h 触发率极低（≈0.14 次/标的·年）、"
        "1h 可用（≈0.4–0.7 次/月）"),
    "NEST_TRIGGER_BARS": "去抖：连续 N 根收盘都满足条件才激活（避免单根抖动反复激活）",
    "NEST_SUB_STEPS": "默认下钻几档（自适应：直到切片内出现段中枢为止）",
    "NEST_MIN_SUB_INTERVAL": "下钻下限周期（到此即止，不再往 5m/1m 走）",
    "NEST_MAX_ACTIVE": "同时在跑的嵌套监测上限（防品种×周期爆炸）",
    "NEST_ACTIVATE_PER_MIN": "每分钟最多激活几次（限流，保护行情进程）",
    "NEST_WRITE_ENABLED": "嵌套结果是否**落库**（关＝只算不落，避免污染 signals）",
    "NEST_POINT_ENABLED": "嵌套是否产出**买卖点**（关＝只做背驰复核）",
    "NEST_SLICE_PRE_BARS": "切片前**预热**根数（起点前多取，保证结构/指标冷启动正确）",
    "NEST_SLICE_MIN_BARS": "切片最少根数（不足则放弃本次下钻）",
    "NEST_SLICE_MIN_ZS": "切片内至少几个段中枢才算「找到了结构」（自适应下钻的停止条件）",
    # ---- 本轮补注（2026-10-01）----
    "ALERT_LOUD_SOURCES": (
        "允许把暂定信号从静默提升为**响铃**的确认来源（逗号分隔，取最强一档）。\n"
        "2026-10-01 拍板：**已移除 resonance**（回测显著负向 t=−3.65）⇒ 该档降为只归因、不点亮\n"
        "回滚：把 resonance 加回本行即恢复旧行为（无需改代码）。⚠️ 改后须重启进程"),
    "SEG_POINT_STALE_BARS": ("段暂定点「过期」根数：已越界且距当下超过 N 根 ⇒ 不登记不推送（0=关，默认 2）。**段级六类买卖点同等适用**（用户 2026-10-03 拍板，不设类型豁免）"),
    "SEG_TENT_SAME_ANCHOR_MERGE": (
        "族内同锚定段暂定事件合并：1（默认）＝同一锚定段且价位差 ≤ `SEG_TENT_REANCHOR_TOL_PCT` "
        "时视为**同一事件的呈现切换**（不补发撤销、不重复推送）；0＝回退旧的「价位一变即撤旧推新」。"
        "2026-10-10 修复用户报障：段背驰与段一卖两条链路互顶，导致段一卖每 4h 收盘重报一次（5 天 29 次）"),
    "SEG_TENT_REANCHOR_TOL_PCT": (
        "上项的价位容差（%）。相对差 = |新价-锚价|/锚价×100；默认 0.5"
        "（实测两条链路端点口径差 0.25%，而末段真延伸出的显著新端点仍会「撤旧推新」）"),
    "SEG_POINT_MAX_AGE_BARS": (
        "段暂定点「超龄」根数：距**信号根**（段端点 end_dt，与图上标记同源）超过 N 根"
        " ⇒ 不登记不推送（0=关，默认 6）。⚠️ 与 `SEG_POINT_STALE_BARS` **互补**："
        "后者只拦「已越界」的点，本项**不看是否越界** —— 卖点信号价天然高于现价，"
        "价格回落时永远不会升破锚定价，旧门槛前提永不成立（实测 5 天重推 29 次）"),
    "SEG_ZS_EXPAND_NONDESTRUCTIVE": (
        "中枢扩张判据：1（默认）＝**非破坏式标注**（返回副本、不改箱体不合并）；"
        "0＝回退旧的合并式实现（应急）"),
    "TELEGRAM_ENABLED": "Telegram 推送总开关（**默认关**；只用钉钉/webhook 时保持 0）",
    "DATA_BAR_VALIDATE": "K 线异常值校验（丢行而非静默入库），0=关",
    "DATA_GAP_DETECT": "K 线缺口检测（记 gap_count / last_gap），0=关",
    "CHART_SHOW_BI_DIV": (
        "图上是否画**笔级背驰**标记。⚠️ 与 `signals` 共用绘制函数但是**双门 AND** ⇒ "
        "关它会连带关掉笔级买卖点标记（二者需分别判）"),
}


def generate_env_example(keys: list[tuple[str, str]]) -> str:
    """生成 .env.example 内容。"""
    lines = [
        "# 缠论背驰监测 —— 环境变量示例",
        "# I1（2026-09-11）：本文件由 scripts/gen_env_example.py 从 config.py 自动生成。",
        "# 人工维护请改 config.py 里的 os.getenv/_get_* 调用，然后重跑本脚本。",
        "# 复制为 .env 并按需修改：cp .env.example .env",
        "",
    ]

    # 简单分组（按键名前缀启发式）
    groups: dict[str, list[tuple[str, str]]] = {}
    for key, default in keys:
        if key.startswith("BINANCE_") or key.startswith("ALLTICK_") or key in (
            "MARKET_TYPE", "DATA_PROVIDER", "SYMBOL", "INTERVAL",
            "SYMBOL_UNIVERSE", "SPOT_QUOTE_ASSETS", "SYMBOL_SNAPSHOT",
            "SYMBOL_LIST_TTL_SECONDS", "SYMBOL_ALIASES", "WATCHLIST_MAX",
            "TURNOVER_TTL_SECONDS",
        ):
            g = "数据源"
        elif key.startswith("NEST_"):
            g = "按需嵌套监测"
        elif (key.startswith("MACD_") or key.startswith("DIV_") or key.startswith("TREND_")
              or key.startswith("MIN_") or key.startswith("ZONE_")
              or key.startswith("SEG_") or key.startswith("BI_")
              or key.startswith("SYS_") or key.startswith("MAX_BI_")
              or key.startswith("RESONANCE_")
              or key in ("BUY_SIGNAL_WINDOW",)):
            g = "缠论/背驰参数"
        elif key.startswith("CHART_") or key.startswith("CHARTAPI_") or key.startswith("LOOKBACK_"):
            g = "图表显示"
        elif key.startswith("HEALTH_") or key.startswith("WECOM_") or key.startswith("WATCHDOG_"):
            g = "健康监控告警"
        elif (key.startswith("TELEGRAM_") or key.startswith("DINGTALK_")
              or key.startswith("PUSH_") or key == "ALERT_SCOPE"):
            g = "推送渠道"
        elif (key.startswith("WS_") or key.startswith("STALE_") or key.startswith("RESYNC_")
              or key.startswith("MAX_REPAIR") or key.startswith("CLOSE_SAFETY")
              or key.startswith("DATA_BAR_") or key.startswith("DATA_GAP_")):
            g = "WebSocket/数据修复"
        elif key.startswith("HTTP_PROXY") or key.startswith("HTTPS_PROXY") or key.startswith("TELEGRAM_PROXY"):
            g = "代理"
        elif (key.startswith("LOG_") or key.startswith("DB_")
              or key.startswith("SIGNAL_RETENTION") or key.endswith("_RETENTION")):
            g = "日志/存储"
        elif (key.startswith("HEARTBEAT") or key.startswith("MONITOR_")
              or key.startswith("LIVENESS") or key.startswith("ALIVE_")
              or key.startswith("ENGINE_") or key == "MAX_MONITOR_SYMBOLS"):
            g = "监控进程/心跳"
        elif key.startswith("DEFAULT_") or key.startswith("MAX_MONITOR") or key.startswith("HISTORY_LIMIT") or key.startswith("MAX_BARS"):
            g = "默认值/容量"
        elif key.startswith("ALERT_"):
            g = "告警冷却"
        else:
            g = "其他"
        groups.setdefault(g, []).append((key, default))

    all_keys = {k for k, _ in keys}
    for group_name in ["数据源", "缠论/背驰参数", "按需嵌套监测", "图表显示", "WebSocket/数据修复",
                       "监控进程/心跳", "健康监控告警", "推送渠道", "告警冷却",
                       "代理", "日志/存储", "默认值/容量", "其他"]:
        if group_name not in groups:
            continue
        lines.append(f"# ===== {group_name} =====")
        for key, default in groups[group_name]:
            comment = _KEY_COMMENTS.get(key)
            if comment:
                for ln in comment.split("\n"):
                    lines.append(f"# {ln}")
            # 默认值是"另一个键名"（如 ZONE_MACD_FAST 默认跟随 MACD_FAST）时不能照抄：
            # `ZONE_MACD_FAST=MACD_FAST` 既解析不了，也让人以为是坏配置。
            # 这类键的正确表达是**留空 = 跟随那个键**，并在注释里点明。
            if default in all_keys:
                lines.append(f"# ↑ 留空即跟随 {default}")
                lines.append(f"{key}=")
            elif default:
                lines.append(f"{key}={default}")
            else:
                lines.append(f"{key}=")
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="扫描全项目源码生成 .env.example")
    parser.add_argument("--check", action="store_true",
                        help="只检查缺失键，不写入（CI 用，退出码 1 表示有缺失）")
    args = parser.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    env_example_path = os.path.join(root, ".env.example")

    keys = extract_all_keys(root)
    # 把「默认值＝模块常量名」的项解析回真实字面量（见 resolve_const_defaults 的说明）
    cfg_path = os.path.join(root, "config.py")
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            keys = resolve_const_defaults(keys, f.read())
    print(f"[INFO] 扫描全项目源码，提取到 {len(keys)} 个环境变量键")

    if args.check:
        # 对比现有 .env.example
        if not os.path.exists(env_example_path):
            print("[ERROR] .env.example 不存在")
            return 1
        with open(env_example_path, encoding="utf-8") as f:
            existing = f.read()
        existing_keys = set(re.findall(r'^([A-Z_][A-Z0-9_]*)=', existing, re.MULTILINE))
        extracted_keys = {k for k, _ in keys}
        missing = extracted_keys - existing_keys
        extra = existing_keys - extracted_keys
        if missing:
            print(f"[WARN] .env.example 缺失 {len(missing)} 个键: {sorted(missing)}")
        if extra:
            print(f"[INFO] .env.example 多出 {len(extra)} 个键（可能已废弃）: {sorted(extra)}")
        if missing:
            return 1
        print("[OK] .env.example 键集合与源码实际读取的键一致")
        return 0

    content = generate_env_example(keys)
    with open(env_example_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"[OK] 已生成 {env_example_path}（{len(keys)} 键）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
