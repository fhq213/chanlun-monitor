"""全局配置。

所有敏感值均从环境变量读取，禁止硬编码。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse

from dotenv import dotenv_values, load_dotenv

from intervals import SUPPORTED_INTERVALS  # 周期唯一数据源

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# override=True：.env 中的值优先于已存在的系统环境变量（F4）。
# 否则沙箱/系统代理（HTTP_PROXY 等）会覆盖 .env 里用户显式设置的代理，
# 导致「配置不生效」。未设置的项仍回落到系统环境变量。
load_dotenv(os.path.join(BASE_DIR, ".env"), override=True)

# 代理归一（F4 续 · 修复「面板 UI 无法加载」）：
# 沙箱/系统常注入一个不可达的 HTTPS_PROXY（如 127.0.0.1:61814，返回 502），
# 而用户只在 .env 显式写了 HTTP_PROXY。config.HTTP_PROXY 的 `or` 链会先取
# HTTPS_PROXY → 用了坏代理 → 国内直连币安合约端点失败 → 面板「加载失败」。
# 修复：只要 .env 显式配置了任一代理键，就把它同时写入 http/https 四种大小写，
# 确保 requests 对 http 与 https URL 都走用户代理，.env 的显式意图不被系统变量覆盖。
_env_vals = dotenv_values(os.path.join(BASE_DIR, ".env"))
_env_proxy = (
    _env_vals.get("HTTP_PROXY")
    or _env_vals.get("HTTPS_PROXY")
    or _env_vals.get("http_proxy")
    or _env_vals.get("https_proxy")
    or ""
).strip()
if _env_proxy:
    for _pk in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        os.environ[_pk] = _env_proxy


def _get_int(key: str, default: int) -> int:
    try:
        return int(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _get_float(key: str, default: float) -> float:
    try:
        return float(os.getenv(key, default))
    except (TypeError, ValueError):
        return default


def _get_bool(key: str, default: bool = False) -> bool:
    return os.getenv(key, "1" if default else "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# ---------------------------------------------------------------- 数据源
BINANCE_REST_URL: str = os.getenv(
    "BINANCE_REST_URL", "https://data-api.binance.vision"
).rstrip("/")
BINANCE_WS_URL: str = os.getenv(
    "BINANCE_WS_URL", "wss://stream.binance.com:443"
).rstrip("/")
# 备用 WS 端点：仅对 WS_REDUNDANT_INTERVALS 生效，与主端点各开一条连接，
# 同一收盘K线先到先喂，另一条由 HybridKlineFeed 去重。
BINANCE_WS_ALT_URL: str = os.getenv(
    "BINANCE_WS_ALT_URL", "wss://data-stream.binance.vision:9443"
).rstrip("/")
# 合约（USDⓈ-M 永续）端点：SOXLUSDT 等 TradFi 永续在合约市场，不在现货。
# 国内需代理/可达镜像；默认走官方 fapi/fstream。
BINANCE_FUTURES_REST_URL: str = os.getenv(
    "BINANCE_FUTURES_REST_URL", "https://fapi.binance.com"
).rstrip("/")
BINANCE_FUTURES_WS_URL: str = os.getenv(
    "BINANCE_FUTURES_WS_URL", "wss://fstream.binance.com/ws"
).rstrip("/")
BINANCE_FUTURES_WS_ALT_URL: str = os.getenv(
    "BINANCE_FUTURES_WS_ALT_URL", "wss://fstream.binance.com/ws"
).rstrip("/")
BINANCE_API_KEY: str = os.getenv("BINANCE_API_KEY", "").strip()
BINANCE_API_SECRET: str = os.getenv("BINANCE_API_SECRET", "").strip()

# 市场类型：spot=现货（默认，走 /api/v3 + data-stream）；futures=合约（走 /fapi/v1 + fstream）。
# 监控 SOXLUSDT 等 TradFi 永续时须设为 futures。
MARKET_TYPE: str = os.getenv("MARKET_TYPE", "spot").strip().lower()

# 计价币白名单（universe=auto 时沿用，与历史 fetch_symbols 默认值完全一致）
SPOT_QUOTE_ASSETS: tuple[str, ...] = tuple(
    x.strip().upper()
    for x in os.getenv(
        "SPOT_QUOTE_ASSETS", "USDT,FDUSD,USDC,TUSD,BTC"
    ).split(",") if x.strip()
)

# ---------------------------------------------------------- 标的检索域（universe）
# 决定「面板/监控能选哪些标的」，并派生走现货还是合约端点。
#   auto        跟随 MARKET_TYPE（默认，保持既有部署行为不变）
#   usdt_perp   USDT 本位永续（USDS-M）——**切到全量永续只需把本项设为 usdt_perp**
#   usdc_perp   USDC 本位永续
#   perp_all    全部 USDⓈ-M 永续（USDT + USDC）
#   spot_usdt   现货 USDT 交易对
#   spot_all    现货全部交易对（不再按计价币白名单过滤）
SYMBOL_UNIVERSE: str = os.getenv("SYMBOL_UNIVERSE", "auto").strip().lower()

_PERP_UNIVERSES = ("usdt_perp", "usdc_perp", "perp_all")
_UNIVERSE_QUOTES: dict[str, tuple[str, ...]] = {
    "usdt_perp": ("USDT",),
    "usdc_perp": ("USDC",),
    "perp_all": ("USDT", "USDC"),
    "spot_usdt": ("USDT",),
    "spot_all": (),          # 空 = 不按计价币过滤
}
VALID_UNIVERSES = ("auto",) + tuple(_PERP_UNIVERSES) + ("spot_usdt", "spot_all")


def universe_flags(universe: str | None = None) -> tuple[bool, tuple[str, ...]]:
    """解析检索域 → (是否永续, 允许的计价币元组；空元组=不过滤)。

    纯函数、可传参，供 data_feed 与测试在不改全局配置的情况下复用。
    """
    u = (universe if universe is not None else SYMBOL_UNIVERSE).strip().lower()
    if u == "auto":
        return (MARKET_TYPE == "futures"), SPOT_QUOTE_ASSETS
    return (u in _PERP_UNIVERSES), _UNIVERSE_QUOTES.get(u, ())


def universe_is_perp() -> bool:
    """当前检索域是否为永续合约（auto 时按 MARKET_TYPE 判定）。"""
    return universe_flags()[0]


def universe_quote_assets() -> tuple[str, ...]:
    """当前检索域允许的计价币；返回空元组表示不过滤。"""
    return universe_flags()[1]


def universe_label(universe: str | None = None) -> str:
    """检索域的可读描述，供面板顶部/错误页/CLI/启动横幅统一展示。

    auto 时标注「跟随 MARKET_TYPE」，避免用户切了全量永续却仍看到 spot 而误判列表未生效。
    """
    u = (SYMBOL_UNIVERSE if universe is None else universe).strip().lower()
    perp, _quotes = universe_flags(u)
    market = "USDⓈ-M 永续" if perp else "现货"
    if u == "auto":
        return f"{market}（universe=auto · 跟随 MARKET_TYPE={MARKET_TYPE}）"
    return f"{market} · universe={u}"


def is_futures() -> bool:
    """当前是否合约市场模式（universe 为永续时恒为 True，否则回退 MARKET_TYPE）。"""
    return universe_is_perp()


def rest_base() -> str:
    """当前市场对应的 REST 基地址。"""
    return BINANCE_FUTURES_REST_URL if is_futures() else BINANCE_REST_URL


def ws_base() -> str:
    """当前市场对应的 WebSocket 基地址（不含 /ws 前缀的路径处理见 data_feed）。"""
    return BINANCE_FUTURES_WS_URL if is_futures() else BINANCE_WS_URL


def ws_base_alt() -> str:
    """备用 WebSocket 基地址（与 ws_base 不同端点时用于双通道冗余）。"""
    return BINANCE_FUTURES_WS_ALT_URL if is_futures() else BINANCE_WS_ALT_URL


def klines_path() -> str:
    """K线 REST 路径：现货 /api/v3/klines，合约 /fapi/v1/klines。"""
    return "/fapi/v1/klines" if is_futures() else "/api/v3/klines"

# ---------------------------------------------------------------- AllTick 数据源
# 备用/补充数据源 https://alltick.co：外汇/加密货币/商品/指数走 quote-b-api，
# 股票走 quote-stock-b-api（需另购对应套餐；本 key 为 -c-app「加密货币 App」套餐）。
ALLTICK_API_TOKEN: str = os.getenv("ALLTICK_API_TOKEN", "").strip()
ALLTICK_REST_URL: str = os.getenv(
    "ALLTICK_REST_URL", "https://quote.alltick.co"
).rstrip("/")

# 数据源选择：binance（默认，走币安）| alltick（走 AllTick）。
# 注意：AllTick 的加密货币目录**没有 SOXLUSDT**，且缺少 3m/6h 两个周期。
DATA_PROVIDER: str = os.getenv("DATA_PROVIDER", "binance").strip().lower()

# AllTick K线周期 → kline_type 映射（1=1m,2=5m,3=15m,4=30m,5=1h,6=2h,7=4h,8=1d,9=1w,10=1M）
ALLTICK_INTERVAL_TO_TYPE: dict[str, int] = {
    "1m": 1, "5m": 2, "15m": 3, "30m": 4, "1h": 5,
    "2h": 6, "4h": 7, "1d": 8, "1w": 9, "1M": 10,
}


def is_alltick() -> bool:
    """当前是否使用 AllTick 数据源。"""
    return DATA_PROVIDER == "alltick"

# ---------------------------------------------------------------- 监控目标
# 默认监控币对（用户要求从 BTCUSDT 改为 SOXLUSDT，三倍做多半导体 ETF）
SYMBOL: str = os.getenv("SYMBOL", "SOXLUSDT").upper()
INTERVAL: str = os.getenv("INTERVAL", "1h")
HISTORY_LIMIT: int = _get_int("HISTORY_LIMIT", 500)
MAX_BARS: int = _get_int("MAX_BARS", 5000)  # 内存保留上限：须 ≥ CHART_COMPUTE_BARS，且决定 max_bi_num

# ---------------------------------------------------------------- 笔引擎（自研 / czsc 双轨，2026-09-26）
# **本开关是「随时回退 czsc」的唯一入口**（用户要求）：
#   "czsc"    = 用 czsc 1.0.1 的 bi_list（**默认**，与改造前行为完全一致）
#   "refined" = 用自研三层笔系统（bi_include/bi_fx/bi_build）替换 bi_list
# 回退方式：把值改回 "czsc"（或删掉这个环境变量）—— 无需回滚代码。
# 口径来源：docs/00-规范与口径/自研笔系统_三层递进逻辑规范_2026-09-26.md
# ⚠️ refined 模式当前为**全量重算**（每根新K线重跑三层，实测 5000 根 0.03s）；
#    增量更新（尾窗复用）属改造计划 S3，尚未实现 —— 届时替换 _refined_bis 内部即可。
BI_ENGINE: str = (os.getenv("BI_ENGINE", "czsc") or "czsc").strip().lower()
if BI_ENGINE not in ("czsc", "refined"):
    BI_ENGINE = "czsc"          # 值非法时**安全回退**，不抛异常（避免拖垮启动）

# 同时监控的交易对上限（用户要求最多 10 个）。
# 三处共同把关：存储层 upsert 拒绝超限新增（storage.upsert_monitor_symbol）、
# 面板/CLI 添加前校验并禁用按钮、监控进程读取时再截断一次（防手工改库绕过）。
# 也可用环境变量 MONITOR_SYMBOLS 一次性指定初始列表（逗号分隔）。
MAX_MONITOR_SYMBOLS: int = _get_int("MAX_MONITOR_SYMBOLS", 10)
# 每个交易对最多同时监控的K线周期数（多周期共振 Phase 0，2026-09-16）。
# monitor_intervals 表的行数硬闸门（storage.upsert_monitor_interval）。
MAX_INTERVALS_PER_SYMBOL: int = _get_int("MAX_INTERVALS_PER_SYMBOL", 3)
MONITOR_SYMBOLS: str = os.getenv("MONITOR_SYMBOLS", "").upper().strip()

# 监控列表**热加载**：监控进程每隔 N 秒比对 monitor_symbols 表签名，有变化就
# 自动新建/销毁引擎并按周期重组 WebSocket 订阅——面板增删改无需重启进程。
# 数据缺口由既有的心跳对账（reconcile）补齐。<=0 关闭热加载（退回"改完需重启"）。
MONITOR_SYNC_SECONDS: int = _get_int("MONITOR_SYNC_SECONDS", 5)
# 某标的初始化失败（网络/代码不存在）后的重试退避秒数，避免热加载每 5 秒反复打网络。
MONITOR_INIT_RETRY_SECONDS: int = _get_int("MONITOR_INIT_RETRY_SECONDS", 120)

# ---------------------------------------------------------------------------
# 按需嵌套监测（P0，2026-10-01）：大级别进入段背驰 ⇒ **自动激活**次级别监测。
# 方案见 docs/03-方案与实施/按需嵌套监测_落实计划_2026-10-01.md
#
# 落地点＝**复用热加载**：往 monitor_intervals 插一行 `(symbol, sub_iv)`（source='auto_nest'），
# `sync_monitor_targets()` 会在 MONITOR_SYNC_SECONDS 内自动建引擎 + 重组 WS 订阅。
# 本组开关**默认全关**（NEST_ENABLED=False）⇒ 上线零行为变化；本阶段**不接任何推送**。
# ---------------------------------------------------------------------------
# 总开关。关 = 完全不评估、不激活（连 check_segment_divergence 都不多看一次）。
NEST_ENABLED: bool = _get_bool("NEST_ENABLED", False)
# 嵌套深度：1 = 只激活一级次周期（15m 不会再触发 5m）。
# 用户 2026-10-01 拍板「不再向更低级别寻找」⇒ 默认且建议恒为 1；>1 未实现（会告警并当 1 处理）。
NEST_MAX_DEPTH: int = _get_int("NEST_MAX_DEPTH", 1)
# 次级周期下钻**档数上限**（在 `SUPPORTED_INTERVALS` 上向下走几档）。
# 🔴 **0 = 不限**（默认）：一直向下取到 `NEST_MIN_SUB_INTERVAL` 下限为止 ——
#   对应用户 2026-10-01 晚口径「**直到找到背驰段的中枢结构，不限级别，最多到 5 分钟**」。
# 停止条件由 `analyze_auto` 实现：逐档下降，取第一个「切片内出现 ≥1 个段中枢」的周期
#   （`NEST_SLICE_MIN_ZS`）⇒ 档数本身**不该**成为限制。
# ⚠️ 历史上曾固定为 4（由"4H→15m"的例子导出的经验值）⇒ 会把 **4h 截断在 15m、到不了 5m**。
NEST_SUB_STEPS: int = _get_int("NEST_SUB_STEPS", 0)
# 次级周期**下限**（含）：自适应下钻不越过此周期。
# 🔴 **2026-10-01 晚用户口径：放宽到 1 分钟**（15m → 5m → **1m**，当晚两次放宽）。
#   用户原话：「直到找到背驰段的中枢结构，这是**不限级别**的，现在要加上限制**最多 1 分钟**」。
# 效果：1h → `['30m','15m','5m','3m','1m']` · 4h → `['2h','1h','30m','15m','5m','3m','1m']`。
# ⚠️ 代价：越细噪音越大、切片根数按比例翻倍（1h 段切到 1m ≈ 3000–4000 根）。
#   但自适应下钻是「**逐档试、命中即停**」⇒ 粗档能命中时**不会**走到 1m，成本可控；
#   只有一路试到底才会付出最细档的代价。
NEST_MIN_SUB_INTERVAL: str = os.getenv("NEST_MIN_SUB_INTERVAL", "1m").strip()
# 切片**向前预热**根数（P1）。必须 > `panels.data._SEG_REPLAY_WARMUP`(500)，
# 否则切片起点的假笔/假分型会污染结构（缠论笔需要前后包含处理上下文）。
NEST_SLICE_PRE_BARS: int = _get_int("NEST_SLICE_PRE_BARS", 900)
# 切片可用最小根数（P1）：低于此值直接判 `unknown`（宁漏不误），不做任何结论。
NEST_SLICE_MIN_BARS: int = _get_int("NEST_SLICE_MIN_BARS", 60)
# 自适应下钻时，判定「该周期可用」所需的最少**段中枢**数（P1）。
# 1 = 用户 2026-10-01 拍板口径「直到找到至少一个段中枢为止」。
NEST_SLICE_MIN_ZS: int = _get_int("NEST_SLICE_MIN_ZS", 1)
# **去抖**：需连续 N 根收盘都判定为「段背驰」才触发激活。
# 为什么必须要：段背驰随**虚拟段重锚**会反复出现/消失，一出现就激活会反复拉历史+重建引擎。
NEST_TRIGGER_BARS: int = _get_int("NEST_TRIGGER_BARS", 3)
# 同时存在的自动激活上限（**独立额度**，不占 MAX_INTERVALS_PER_SYMBOL 的手动额度）。
NEST_MAX_ACTIVE: int = _get_int("NEST_MAX_ACTIVE", 20)
# 限速：每分钟最多激活几个，避免多品种在同一根大周期收盘同时激活（短时拉 N 份历史）。
NEST_ACTIVATE_PER_MIN: int = _get_int("NEST_ACTIVATE_PER_MIN", 2)
# 是否允许自动激活写入监控表（关 = 只判定 + 记日志，不真去插行；用于先观察"激活频率"）。
NEST_WRITE_ENABLED: bool = _get_bool("NEST_WRITE_ENABLED", True)
# P2（2026-10-01）：是否记录**嵌套暂定点** —— 回锚复核通过（P 级别仍有背驰）
# ＋ 次级别切片给出「≥1 个段中枢 + 同向段级点」时，落库一条 `source='nest'` 的记录。
# ⚠️ **只落库，不推送、不登记暂定槽位**（`_tent_*` 键不含 src，同锚点会与段一买争抢，
#    且会撞上未修的 P1-2 永久漏报）—— 目的是**先产出「坐实率 / 撤销率」**，
#    再按计划 §11.6 红线决定是否接推送。
NEST_POINT_ENABLED: bool = _get_bool("NEST_POINT_ENABLED", False)
# **按需拉取**（2026-10-01 晚新增，默认开）：自适应下钻时，若某候选周期**不在监控列表**里
# （没有现成引擎），就**现拉一小段历史**来算 —— 否则「4h 发现背驰就自动放大找中枢」
# 根本走不动（`bars_of` 原先只认已监控周期，而生产只有 15m/1h/4h ⇒ `1m` 下限形同虚设）。
# 关 = 退回「只用已监控周期」的旧行为（则实际深度受监控列表限制）。
# ⚠️ 拉取走网络（秒级）⇒ 必须配合 `nest_trigger` 的**后台线程**使用，不得移回收盘线程。
NEST_AUTOFETCH_ENABLED: bool = _get_bool("NEST_AUTOFETCH_ENABLED", True)
# 估算「base 段典型跨度」用几根 base K 线 —— 决定按需拉取多少根次级别。
# 实测段长中位 55–73 根 ⇒ 默认 90 留余量。只影响**拉取量**，不影响任何判定口径。
NEST_SEG_SPAN_BARS: int = _get_int("NEST_SEG_SPAN_BARS", 90)
# 次级别「等到的点」是否**必须是段级一类买卖点**（默认**是**）。
# 用户 2026-10-01 口径：「下探到「命中中枢」的那一档后，**等该级别走出「一类」买卖点**，
# 出现后回锚复核 P 级别是否仍背驰」——一类 ≡ 背驰点。
# 关（0）= 宽口径：任意同向段级点（含二类/三类）都算数。
NEST_REQUIRE_FIRST_POINT: bool = _get_bool("NEST_REQUIRE_FIRST_POINT", True)

# ------------------------------------- Phase 2：级别 / 区间套（2026-11-10）
# LEVEL_HIERARCHY_JSON：interval → 父级别 interval。默认只映射当前常用组合；
# 父级别未监控时 nested=False（不自动拉网络，log 阶段零副作用）。
LEVEL_HIERARCHY_JSON: str = os.getenv(
    "LEVEL_HIERARCHY_JSON",
    '{"5m":"15m","15m":"4h","30m":"4h","1h":"4h","4h":"1d"}',
).strip()
try:
    LEVEL_HIERARCHY: dict[str, str] = {
        str(k): str(v) for k, v in json.loads(LEVEL_HIERARCHY_JSON).items()
    }
except Exception:
    LEVEL_HIERARCHY = {}


def level_parent(interval: str) -> str | None:
    """取某周期的父级别周期；未配置返回 None（区间套不参与）。"""
    return LEVEL_HIERARCHY.get(str(interval or "").strip())


# NESTED_GATE_MODE：区间套接入方式（Phase 2 默认 log）。
#   off   = 不算；
#   log   = 只计算 payload/日志，**不改变买卖点数量**；
#   block = 预留（后续校准后再接；当前实现仍不拦截）。
NESTED_GATE_MODE: str = (
    os.getenv("NESTED_GATE_MODE", "log") or "log").strip().lower()
NESTED_GATE_MODES: tuple[str, ...] = ("off", "log", "block")

# ------------------------------------- Phase 1：LevelGraph（2026-11-14）
# 级别图骨架（只读/payload/log，不改变推送）：把「组合周期」放到一个显式级别阶梯里，
# 记录相邻级别的 K 线归属（bar_map）与可用性，为后续区间套 QJT 提供数据基础。
# LEVEL_GRAPH_ENABLED=0 可整体关闭（行为与 R22 完全一致）。
LEVEL_GRAPH_ENABLED: bool = _get_bool("LEVEL_GRAPH_ENABLED", True)
# LEVEL_CHAIN_JSON：级别阶梯（高 → 低）。操作级别 = 当前监控组合的 interval；
# 父级 = 阶梯上一档，子级 = 下一档。默认包含当前监控的 4h/30m/15m。
# 想跳过 30m（例如 4h→1h→15m→5m）可直接改成 ["1d","4h","1h","15m","5m"]。
LEVEL_CHAIN_JSON: str = os.getenv(
    "LEVEL_CHAIN_JSON",
    '["1d","4h","1h","30m","15m","5m"]',
).strip()
try:
    _level_chain_raw = json.loads(LEVEL_CHAIN_JSON)
    if not isinstance(_level_chain_raw, list):
        raise ValueError("LEVEL_CHAIN_JSON 必须是 JSON 数组")
    _level_chain = []
    for _iv in _level_chain_raw:
        _iv = str(_iv or "").strip()
        if _iv in SUPPORTED_INTERVALS and _iv not in _level_chain:
            _level_chain.append(_iv)
    LEVEL_CHAIN: tuple[str, ...] = tuple(_level_chain)
except Exception:
    LEVEL_CHAIN = ("1d", "4h", "1h", "30m", "15m", "5m")


def level_chain_index(interval: str) -> int | None:
    """组合周期在级别阶梯中的下标；未配置返回 None（LevelGraph 会标注 unlisted）。"""
    iv = str(interval or "").strip()
    try:
        return LEVEL_CHAIN.index(iv)
    except ValueError:
        return None


def level_chain_parent(interval: str) -> str | None:
    """阶梯上一档（父级别周期）；到顶或未登记返回 None。"""
    i = level_chain_index(interval)
    return LEVEL_CHAIN[i - 1] if i is not None and i > 0 else None


def level_chain_child(interval: str) -> str | None:
    """阶梯下一档（子级别周期）；到底或未登记返回 None。"""
    i = level_chain_index(interval)
    return LEVEL_CHAIN[i + 1] if i is not None and i + 1 < len(LEVEL_CHAIN) else None


# ------------------------------------- Phase 2：区间套 QJT（2026-11-14）
# QJT_ENABLED=0 可整体关闭；QJT_MODE=log 时只算/只记日志，**不改变推送**。
QJT_ENABLED: bool = _get_bool("QJT_ENABLED", True)
QJT_MODE: str = (os.getenv("QJT_MODE", "log") or "log").strip().lower()
QJT_MODES: tuple[str, ...] = ("off", "log")
# pending 候选最多等几根父级 K 线（超时→failed，只记日志；Phase 3 用于统计滞后）
QJT_MAX_WAIT_BARS: int = _get_int("QJT_MAX_WAIT_BARS", 6)
# 子级末段无点时，回看子级历史（有界回放）找已出现的一类点；Phase 3 验收发现
# 父级信号报出时子级一类点常已在前几根出现，只看切片末端会误判 pending。
QJT_HISTORICAL_SCAN: bool = _get_bool("QJT_HISTORICAL_SCAN", True)
QJT_SCAN_LEVELS: int = _get_int("QJT_SCAN_LEVELS", 3)


# 引擎结构锁兜底开关（P0-2，2026-09-15，见 docs/legacy/obsolete/项目全面检视报告_2026-09-15.md §12）。
# WS 线程 update() 写结构与心跳线程判据读结构原本没有互斥，会偶发用旧结构判信号；
# chanlun_engine 现给每个引擎一把 RLock 把它们串行化。
# 1（默认）= 加锁；0 = 取锁点全部退化成空上下文，即**加锁前的原行为**。
# 万一出现死锁/性能异常，运维改这一个值重启即可，不必回滚代码。
# ⚠️ 只影响「结构锁」：背驰段状态机那把锁始终生效；两种取值下判据、阈值、
#    推送口径完全相同（锁只解决"读到中间态"，不参与任何计算）。
ENGINE_LOCK: bool = _get_bool("ENGINE_LOCK", True)
# P2-23：建引擎所需最小已收盘K线数（原 engine_factory.MIN_BARS 硬编码 50）
ENGINE_MIN_BARS: int = _get_int("ENGINE_MIN_BARS", 50)
# P2-23：MACD 映射有界化参数（原 chanlun_engine._cap_macd_map 硬编码 2×MAX_BARS、下限 1000）
ENGINE_MACD_MAP_FACTOR: int = _get_int("ENGINE_MACD_MAP_FACTOR", 2)
ENGINE_MACD_MAP_MIN: int = _get_int("ENGINE_MACD_MAP_MIN", 1000)

# ---------------------------------------------------------------- 背驰前置修复诊断（task-14，2026-11-13）
# DIAG_WINDOW_BARS：engine.status()["diag"] 滚动统计的根数（近 N 根）。
#   统计内容包括：笔级/段级背驰出现的根数、被各道门拦截的**原因分布**（趋势前提/
#   突破/创新极值/面积/进入段…）、段级买卖点各类型命中数，以及当前口径快照。
#   ⚠️ 只读诊断：不参与任何判定、不改变信号/推送。
DIAG_WINDOW_BARS: int = _get_int("DIAG_WINDOW_BARS", 500)

# PREREQ_LOOSE_DIV：**背驰前置宽松档**（默认关，**只影响本进程**，不改默认推送）。
#   背景：理论验收发现「趋势背驰→一买/一卖」在生产配置下长期零输出；为了先把
#   「背驰引擎本身是否还能产出」验证清楚，提供一键组合档（见文件末尾 preset）：
#     TREND_CRITERION       ggdd → box       （趋势链：本体不挨着即算趋势）
#     SEG_SEG_BREAK_USE_GGDD True → False    （离开段突破基准：GG/DD → ZG/ZD）
#     SEG_SEG_REF_ALL_DIRS   True → False    （创新极值参照：任意方向 → 仅同向段）
#     TREND_GATE_ENABLED     True → False    （走势必完美门控，只影响推送不检测）
#   ⚠️ 语义是"放宽"不是"修正"：是否切默认必须由 Lead/用户拍板；本开关默认 0。
PREREQ_LOOSE_DIV: bool = _get_bool("PREREQ_LOOSE_DIV", False)

# 面板图表 K 线默认加载量（历史遗留；「图表K线数量」滑块已由缩放自动加载取代，
# 该值现仅作为**初始视窗根数**的兜底，其余 Tab 取数仍可用）
# 首屏初始视窗根数（P2-16：由 5000 降至 2500，冷启动/每次刷新少背一半 payload；
# 更老历史靠 chart_bridge._widen_window 向左翻时再按需扩窗，不影响信号）
LOOKBACK_DEFAULT: int = _get_int("LOOKBACK_DEFAULT", 2500)
LOOKBACK_MAX: int = _get_int("LOOKBACK_MAX", 5000)

# ------------------------------------------- 图表：计算与视图解耦（2026-09-14）
# ① 计算口径：喂给缠论引擎的K线根数（以「现在」为锚，取最后 N 根）。
#    缩放 / 加载深度**不改变**任何信号——更老历史只作视觉背景。
#    与监控进程（main.py）的推送口径完全一致，改这个键才会改信号。
CHART_COMPUTE_BARS: int = _get_int("CHART_COMPUTE_BARS", 5000)
# ② 视图口径：向左缩放时可自动加载的历史深度上限（触顶提示「已是最早历史」）
CHART_MAX_LOAD_BARS: int = _get_int("CHART_MAX_LOAD_BARS", 20000)
# ③ 每次触到左缘自动追加的历史根数
CHART_LOAD_STEP_BARS: int = _get_int("CHART_LOAD_STEP_BARS", 1000)
# ④ 单次渲染最多发给浏览器的K线根数（超出则按整数倍聚合，防止卡死）
#    P2-16：默认由 5000 降至 2500——首屏 payload 减半，聚合只裁更老历史，
#    不裁近 2500 根；向左翻时由 _widen_window 再扩窗，依旧可见更早K线。
CHART_MAX_RENDER_BARS: int = _get_int("CHART_MAX_RENDER_BARS", 2500)
# ⑤ 实时轮询每次拉取的最新K线根数（含未收盘那根；只画不入引擎，权重极低）
CHART_LIVE_BARS: int = _get_int("CHART_LIVE_BARS", 3)

# ------------------------------------------- 图表后端（档2 改造，2026-09-25）
#   "lightweight" = 内嵌 chartapi 前端（TradingView Lightweight Charts）—— **P6 起为默认**：
#                   缩放/平移由前端自理、实时经 WebSocket；轻量后端下**面板定时刷新自动关闭**
#                   （图表自己会实时更新），因此面板 rerun 不会重建 iframe → 视图不跳。
#                   ⚠️ 需 chartapi 在跑：**启动器菜单 [2]/[3] 会自动带起**（`process_ctl.launch_chartapi`，
#                   也可用 [9] 单独启动）。真的不可达时面板会自动回退 Plotly 渲染并在图下方提示，
#                   故设为默认是安全的（但**静默降级**容易被忽略，见 2026-09-26 用户反馈）。
#   "plotly"      = 现有 Plotly 渲染（**回滚开关**，行为与改造前一致）。
# 详见 docs/01-架构与设计/改造旧系统_档2_实施与交接方案_2026-09-25.md
CHART_BACKEND: str = (os.getenv("CHART_BACKEND", "lightweight") or "lightweight").strip().lower()
# 内嵌时前端地址：**浏览器**要能访问到（同机 127.0.0.1；跨机/局域网请填主机内网 IP）
CHARTAPI_URL: str = os.getenv("CHARTAPI_URL", "http://127.0.0.1:8765").rstrip("/")
# 内嵌 iframe 高度（像素）
CHART_EMBED_HEIGHT: int = _get_int("CHART_EMBED_HEIGHT", 780)

# -------------------------------------------------------- 图表叠加层显示开关
# 缠论自动画图各元素的集中开关与参数（.env 可覆盖，改后刷新面板生效）。
# ⚠️ 2026-09-21 默认口径变更（方向二）：默认只显示【段系统】绘制，笔/片区
# 系统图层默认关闭、需在面板图表设置里手动打开。DEFAULT_SYSTEM 改回
# "bi"/"all" 可恢复旧口径（详见下方「默认系统」区）。
CHART_SHOW_FX: bool = _get_bool("CHART_SHOW_FX", False)       # 顶底分型标记
CHART_SHOW_BI: bool = _get_bool("CHART_SHOW_BI", False)       # 笔
CHART_SHOW_BI_NUM: bool = _get_bool("CHART_SHOW_BI_NUM", False)  # 每笔标注序号（沟通用，默认关）
# 「次级别笔」（2026-09-25，用户报障「一笔吞掉整片震荡」后新增）：
#   czsc 的 `BI.fake_bis` —— 「笔的内部分型连接得到的近似次级别笔」。因为本系统成笔要求
#   「顶底分型不共用K线」+ 无包含K线数 ≥ min_bi_len(6)，密集震荡区里相邻分型大多只隔 1~5 根
#   → 谁都成不了笔 → 整片被**一笔吞掉**（实测 BTCUSDT 15m 有一笔跨 104 根、内含 32 个分型）。
#   打开本层即可看到那些被吞掉的摆动（实测 416 笔 → 1688 个次级别笔）。
#   **纯显示层**：只读引擎现成字段，不参与信号/段/中枢判定。默认关。
#   ⚠️ **只在 `BI_ENGINE=czsc` 时有数据** —— 该层取自 czsc 的 `BI.fake_bis`，
#      自研笔（`refined`）没有这个属性 ⇒ 打开会是空层（属预期，非故障）。
#      用户 2026-09-26 决定不补（"不参与段的决策就不用补"）。
CHART_SHOW_FAKE_BI: bool = _get_bool("CHART_SHOW_FAKE_BI", False)
CHART_SHOW_ZS: bool = _get_bool("CHART_SHOW_ZS", False)       # 笔中枢
CHART_SHOW_SIGNALS: bool = _get_bool("CHART_SHOW_SIGNALS", False)  # 笔级买卖点（buy*/sell*）
# 「笔级背驰」的**视觉标记**（面板图 = 「顶/底背驰段」三角；新版图 = 整段深紫区间带）。
#   用户 2026-09-29 口径：**图上不再显示笔级背驰**。理由：背驰段是「持续状态」，
#   每根K线重复报出 → 图上会被整段区间带/连续三角铺满；且它与买卖点混在同一图层，
#   想关背驰只能连买卖点一起关（无独立出口）。故**拆出独立开关并默认关闭**。
#   ⚠️ **纯渲染层**：笔级背驰的计算、去重、窗口状态机、入库全部保留
#      （其推送通道 div_alert 本就关闭）；段级买卖点/段背驰依赖它，不受影响。
#   需要恢复显示时：`.env` 写 `CHART_SHOW_BI_DIV=1`（无需改代码）。
CHART_SHOW_BI_DIV: bool = _get_bool("CHART_SHOW_BI_DIV", False)
# 缠论画图：笔的幅度阈值（**百分数**）。
#   0（默认）= 不额外过滤，完全交由 czsc 内置规则（已含包含关系合并）判定笔；
#   设 0.5 表示「笔两端分型价差须 ≥ 中位价的 0.5%」，可过滤窄幅震荡里噪音造成的极短笔。
#   注意：这是**纯显示层裁剪**，不影响监控进程的背驰/买卖点判定。
CHART_BI_MIN_AMP_PCT: float = _get_float("CHART_BI_MIN_AMP_PCT", 0.0)

# 改进二（2026-09-11）：K线图表买卖点标记去重阈值（K线根数）。
# 同一类型（如三卖）的相邻两个信号，若间距 < 该值 → 图表只画前一个，
# 后者不绘制（解决短时间重启在同一区间重复落标）。0 = 关闭去重。
# 仅作用于**图表显示**；消息推送不受此限（每次满足条件都推）。
CHART_MARKER_DEDUP_BARS: int = _get_int("CHART_MARKER_DEDUP_BARS", 20)

# CHART_KEEP_BROKEN_POINTS（2026-09-23 引入 / **2026-09-27 用户拍板改为默认开启**）：
# 段级买卖点「已作废」点在图上的保留策略。
#   **默认 True**（用户原话）：「同段出现过的所有买卖点**都保留**，**那些被打穿的
#   就留下取消的痕迹**，那些没有被打穿的就正常留存」。
#   ⇒ 同一锚定段报出的**每一条**都留在图上；**打穿过的一律永久 ×**，不因价格回到
#   锚定侧而消失（ever-broken，对齐回测审计口径）；没打穿过的正常显示。
#   False = 旧的"当前态"口径：价格回到锚定侧 × 即消失。
# ⚠️ 只影响**图表显示**：实时推送仍按口径 B 走「撤销 → 重建」通知 —— 两条链路不冲突，
#    推送告诉你"又建立了"，图上留痕"曾被否证过"。
# ⚠️ **2026-09-29 移除面板图表上方的同名开关**：该开关在默认 lightweight 后端下根本不生效
#    （前端未把参数传给 chartapi），形同假控件；现固定为 ever-broken（即本默认值 True），
#    不再暴露切换。`keep_broken=True` 仍由 Plotly 回退路径与 chartapi 默认沿用。
CHART_KEEP_BROKEN_POINTS: bool = _get_bool("CHART_KEEP_BROKEN_POINTS", True)

# CHART_SEG_MARK_AT（2026-09-26 引入 / 2026-09-27 用户拍板定稿）：段级买卖点标记的**横坐标口径**。
#   "vertex" = 段的**极值顶点分型**（`Segment.end_dt` = 段内**同向极值笔**的终点）。
#              向上段取「创本段新高的那条向上笔」的终点（＝顶分型）；
#              向下段取「创本段新低的那条向下笔」的终点（＝底分型）。
#              —— **默认**。用户 2026-09-27 口径：「段的卖点一定是在向上段背离后不停向上
#              创（本段）新高的过程中形成的顶分型，所以一定会在**向上笔**过程中形成」。
#              实测（BTC/ETH/BNB 15m，107 条段点）落点方向 **107/107 正确**
#              （卖点落在向上笔、买点落在向下笔）。
#   "end"    = 段的**结束时刻**（`Segment.end_fx_dt` = **末笔**终点分型）。
#              该时刻 == 该段诞生那根 == 首次报出那根 ⇒"标记与报出同根"。
#              ⚠️ 但末笔可能是**反向笔**（provisional 活段允许偶数笔，`segment.py:35/56/913`）
#                 ⇒ 实测 4/107 个落点掉进反向笔（卖点画在下降笔里，用户 2026-09-27 报障）。
#                 故**不再作默认**，保留用于对照。
#   "price"  = 旧口径（2026-09-22 为消「虚空标记」而做）：落点同 "vertex"，
#              但允许前端/Plotly 侧 `_snap_marker_time` 回贴。**保留用于完全回滚。**
# ⚠️ 价格分量（极值价）**三种口径完全一致**；本开关只改横坐标。
# ⚠️ 2026-09-27 段端点口径切换后（`SEG_ENDPOINT_MODE=tail`，**默认**）：
#    · `end_dt` **就是**「段终点」（末笔/虚拟笔终点）⇒ `vertex` 档与 `end` 档**同根**；
#    · 段点**价位**改为段终点价（`segment_points` 三处取 `end_px`），不再是段内极值；
#    · 于是「标记落点 ↔ 报出根」引导线跨度由中位 **10 根**降为 **1 根**。
CHART_SEG_MARK_AT_DEFAULT: str = "vertex"
CHART_SEG_MARK_AT: str = (os.getenv("CHART_SEG_MARK_AT", CHART_SEG_MARK_AT_DEFAULT)
                          or CHART_SEG_MARK_AT_DEFAULT).strip().lower()
CHART_SEG_MARK_ATS: tuple[str, ...] = (CHART_SEG_MARK_AT_DEFAULT, "end", "price")


def seg_mark_field() -> str:
    """段点落点取 `Segment` 的哪个时间字段 —— **单一来源**。

    两条 API 通道（`/api/segpoints`、`/api/signals`）与面板实时行共用本函数，
    避免各处各写一份判断而分叉（2026-09-26 实测漏改过一条通道）。

    "vertex" / "price" → 信号价（判据极值）出现的时间：`segpoint_replay` 用
                         `r.price_dt`（一类点=leave_seg.start_dt；二/三类=段 ext_dt）；
    "end"              → `end_fx_dt`（末笔终点分型，价格取信号价，可能不同根）
    """
    return "end_fx_dt" if str(CHART_SEG_MARK_AT).strip().lower() == "end" else "end_dt"


def seg_mark_uses_report_line() -> bool:
    """是否「标记落点 → 报出根」连引导线、并禁用前端 `snapMarkerTime` 回贴。

    `price` 是唯一"旧行为"档（回贴、不连线）；`vertex` / `end` 都要。
    """
    return str(CHART_SEG_MARK_AT).strip().lower() != "price"


# CHART_SEG_MARK_GUIDE（2026-09-26）：仅 `CHART_SEG_MARK_AT="end"` 档生效 —— 那时标记落在
# 「段的结束时刻」，而它的价位（段极值）出现在更早的 K 线上，不连线就退回「虚空标记」观感。
# `vertex` / `price` 档下落点**就是**价格出现处（同根），无需引导线。默认 True。
CHART_SEG_MARK_GUIDE: bool = _get_bool("CHART_SEG_MARK_GUIDE", True)

# ------------------------------------- 段端点口径（2026-09-27 用户拍板「全部都改」）
# SEG_ENDPOINT_MODE —— `Segment.end_dt / end_px`（段的端点）取哪一个笔端点：
#   "tail"    = **末笔（虚拟笔）终点** —— **默认**。用户口径（2026-09-27 两张示意图）：
#               「买卖点都应该锚定在**产生买卖点段的终点**而不是最高点」。效果：
#               · 段线（红线）画到虚拟笔终点；
#               · 买卖点标记落在虚拟笔终点（= 段的成立分型）；
#               · 买卖点**价位** = 虚拟笔终点的价；
#               · 「标记 → 报出根」引导线跨度由中位 **10 根**降为 **1 根**（分型确认）。
#   "extreme" = 区间内**同向极值笔**终点 —— **旧口径（一键回退用）**：保证
#               「段线斜率 ≡ 段方向」，但标记会落在段内最高/最低点，与报出根相距中位 10 根。
#
# ⚠️ 两档**只换端点**，不换成段规则：笔数、段数、`bi_indices`、`confirmed`、`kind` 都不变
#    （依据见 `docs/03-方案与实施/段端点口径改造方案_2026-09-27.md` §5.1）。
# ⚠️ 但**中枢 / 段背驰 / 段买卖点的数量与时点会变**（`segment_zs` 有 6 处读 `end_px`；
#    `_seg_tail_area` 用 `end_dt` 作尾部起点）—— 翻档后须重启监控+面板+chartapi。
# ⚠️ 与 `SEG_ANCHOR_EXTREME=1`（端点钳到段内极值）**互斥**：同为真时按 tail 处理并告警。
SEG_ENDPOINT_MODE_DEFAULT: str = "tail"
SEG_ENDPOINT_MODE: str = (os.getenv("SEG_ENDPOINT_MODE", SEG_ENDPOINT_MODE_DEFAULT)
                          or SEG_ENDPOINT_MODE_DEFAULT).strip().lower()
# 合法值**单一来源**（validate_config 与引擎侧共用，别各写一份 —— 见 SEG_MODE 的教训）
SEG_ENDPOINT_MODES: tuple[str, ...] = (SEG_ENDPOINT_MODE_DEFAULT, "extreme")

# SEG_STRUCT_ENDPOINT_MODE（2026-11-10 Phase 1）：**结构端点**口径。
#   "tail"    = 兼容现状：段中枢/背驰也用末笔终点（end_px/end_dt）；
#   "extreme" = 结构计算用区间内同向极值笔终点（ext_px/ext_dt），
#               买卖点价位/标记仍用末笔终点（end_px/end_dt）。
# 默认 tail 保证行为不变；验证后再切 extreme。
SEG_STRUCT_ENDPOINT_MODE: str = (
    os.getenv("SEG_STRUCT_ENDPOINT_MODE", "tail") or "tail").strip().lower()
SEG_STRUCT_ENDPOINT_MODES: tuple[str, ...] = ("tail", "extreme")


def seg_end_at_tail() -> bool:
    """段端点是否取「末笔（虚拟笔）终点」—— **单一来源**（段划分/展示/信号共用）。

    ⚠️ 读的是模块全局 `SEG_ENDPOINT_MODE`（不是闭包快照）⇒ 测试 monkeypatch 该全局即生效。
    """
    return str(SEG_ENDPOINT_MODE).strip().lower() != "extreme"


# ------------------------------------- 段开段校验（R10，2026-10-11 用户拍板「采纳 v3」）
# SEG_OPEN_VERIFY —— race 状态机在「三笔完成」开新段前，是否校验**新段自己的起点**：
#   新段起点 = 该段首笔（反向笔 c）的终点价；要求紧随的**回调笔 c+1 不得反超新段起点**
#   （新段为 down：high(c+1) < high(c)；新段为 up 镜像：low(c+1) > low(c)）。
#
# 为什么需要它（2026-10-11 用户报障 SOXLBUSDT 15m「连续三段同向」）：
#   原实现在开段后用 `i = c + 3` **盲跳该段自己的两根骨架笔**（回调笔 c+1、攻击笔 c+2），
#   这两笔从不进入 ①②③ 判定 ⇒ 可以造出「一开段就被价格否证」的段：
#   SOXL 15m `down 114.87→117.63`（净 **+2.76**），即「下跌段的终点比起点还高」。
#   加本校验后，该情形不新开段、由父段继续（价格未证明反转成立）。
#
# ⚠️ 本开关与「攻击笔是否创新极值」那条 2026-09-21 拍板口径**正交**（≠ 收紧成段）：
#   它**不看**攻击笔，只看回调笔；实测 46 个标的/周期 —— 方向冲突 **13→0**、
#   段数 **−7.4%**（远小于"要求攻击笔创新极值"的 −46.5%）。
# ⚠️ 关闭 = 回到旧行为（一键回退用）。
# SEG_FEATURE_SEQ_STRICT（2026-12-11）：**严格 67 课档**（仅 feature_seq 模式生效）。
#   打开后关掉两处非原文的自定义判据，只保留「特征序列分型」终结：
#     · 判据 B「紧毁坏笔」——反向笔击穿段结构起点即终结（实测会产生终点不在
#       段极值的段：BTC 4h 段 64133→62429→64818→62670）；
#     · 规则①「假段吞并」与「毁坏笔单笔段」——67 课无此规则。
#   默认 0 = 完全维持现生产行为；教学/视频/对拍时可用
#   `SEG_MODE=feature_seq SEG_FEATURE_SEQ_STRICT=1` 得到「终点=特征序列分型极值」的段。
SEG_FEATURE_SEQ_STRICT: bool = _get_bool("SEG_FEATURE_SEQ_STRICT", False)

SEG_OPEN_VERIFY_DEFAULT: bool = True
SEG_OPEN_VERIFY: bool = _get_bool("SEG_OPEN_VERIFY", SEG_OPEN_VERIFY_DEFAULT)


def seg_open_verify() -> bool:
    """开段前是否校验「回调笔不得反超新段起点」（**单一来源**，段划分侧唯一读点）。

    ⚠️ 读的是模块全局 `SEG_OPEN_VERIFY`（不是闭包快照）⇒ 测试 monkeypatch 该全局即生效。
    """
    return bool(SEG_OPEN_VERIFY)


# SEG_TAIL_MIN_LEN —— 活段（末段）末笔的**成笔最少无包含K线**门槛（2026-09-27 用户拍板）。
#   一笔必须由「一顶一底」两个分型构成，且两分型之间（含包含处理后）至少一根独立 K 线
#   ⇔ 无包含K线 >= 5（= `bi_build` 规则 P2 的 `MIN_GAP=4`，再加端点自身 1 根）。
#   末段吃"剩余全部笔"，其末笔常是"某分型刚成立、右边只接了一根 K 线"的**残段** ——
#   它不是笔，段的成立不能建在它上面（否则段端点 / 段级买卖点会锚在一个本不该存在的位置；
#   2026-09-27 用户点破：实测两例末笔无包含K线仅 2~3 根、间距 gap=1，远低于门槛 4）。
#   不达标 ⇒ 段末端回退到最后一根合格笔；退到不足 3 笔 ⇒ 该活段**不成立**（宁可不报）。
#   ⚠️ <=1 表示**关闭该门槛**（回到旧行为，一键回退用）。
SEG_TAIL_MIN_LEN_DEFAULT: int = 5
SEG_TAIL_MIN_LEN: int = _get_int("SEG_TAIL_MIN_LEN", SEG_TAIL_MIN_LEN_DEFAULT)


def seg_tail_min_len() -> int:
    """活段末笔的成笔最少无包含K线（**单一来源**；`<=1` 表示关闭门槛）。

    ⚠️ 读的是模块全局 `SEG_TAIL_MIN_LEN`（不是闭包快照）⇒ 测试 monkeypatch 该全局即生效。
    """
    try:
        return int(SEG_TAIL_MIN_LEN)
    except (TypeError, ValueError):
        return SEG_TAIL_MIN_LEN_DEFAULT


# ------------------------------------- 段级买卖点「逐根回放」（chartapi 专用，2026-09-25）
# 段级历史买卖点**不在 SQLite 里**（面板 panels/monitor.py 会把 DB 的 seg_* 行剔除，
# 改用回放计算）。chartapi 要显示它们就必须自己回放，而全量回放很贵（实测 5000 根 ~22s），
# 故采用**双档**：先回放尾部若干根秒出近端结果，再由后台线程补全量。
#
#   尾部回放根数（含回放自身的 500 根预热）。
#   实测成本（BTCUSDT 15m）：1200 根 0.87s / 4 点；1500 根 ~1.2s；2000 根 2.97s / 9 点。
#   调到 0 表示禁用尾部档（首次直接等全量）。只影响"第一次看到段点要等多久"，不影响最终点数。
CHART_SEGPOINT_TAIL_BARS: int = _get_int("CHART_SEGPOINT_TAIL_BARS", 1500)
#   后台预热浅开关：True = 请求尾部时顺带在后台跑全量（跑完自动替换）。False = 只看尾部。
CHART_SEGPOINT_WARM: bool = _get_bool("CHART_SEGPOINT_WARM", True)
#   全量结果落盘（data/segpoints/*.json）：进程重启后指纹一致即 0 秒命中，不必重付 22s。
CHART_SEGPOINT_DISK_CACHE: bool = _get_bool("CHART_SEGPOINT_DISK_CACHE", True)

# 段点回放缓存的**口径版本**（单一来源，两条链路共用）。
# ⚠️ 凡是改动**回放结果**的逻辑，**必须 +1** —— 磁盘缓存（chartapi）与会话缓存（面板）
#    的键都只看「根数 + 末根时间」，K 线不变就会继续供旧结果。
#    实测踩过：2026-09-27 落点冻结改完，面板看到的还是旧位置，要等下一根收盘才刷出来。
#   v2：回放记录**冻结首次报出位置**（不再被"端点重锚"覆盖成段最终端点）。
#   v3：回放记录新增 `rep_dt`（报出根）→ 前端引导线改连「报出根」。
#   v4：落点口径改为 **"vertex"**（段内同向极值笔终点 = 顶/底分型），不再是末笔终点。
#   v5：**段划分收紧** —— 活段（provisional）不允许偶数笔（首尾必须同向）；
#       末段在偶数笔时只取到上一条同向笔。`bi_indices[1]` 因此可能 < 末笔下标。
#   v6：**作废标记两态可逆**（口径 B：「买卖点允许反复取消又建立」）—— 价格回到
#       锚定侧时 `broken` 翻回 False（原为单向冻结），并记 `ever_broken`/`revived_count`。
#   v7：**段端点口径切到 tail（末笔/虚拟笔终点）** —— 段线末端、段点落点、段点价位全变，
#       回放结果必须整体重算（`SEG_ENDPOINT_MODE`，见上方开关段）。
#   v8：**活段末笔必须"真正成立"**（成笔最少K线门槛 `segment.BI_MIN_LEN=5`）——
#       末笔是残段（分型刚成立就接一根K线）时，段末端回退到最后一根合格笔；
#       退到不足 3 笔则该活段**不成立**。段数/段端点/段点全可能变。
#   v9：**段级点作废取消 `locked` 豁免**（用户 2026-09-27 口径 #1：「锚定段此后
#       创新极值时，已 locked 的段级点作废重报」）—— 取代 2026-09-22 的"段已坐实
#       ⇒ 锁定、不再判作废"；作废/恢复/**重报**的集合与时点全变。
#   v10：**图上作废口径默认改为 ever-broken**（`CHART_KEEP_BROKEN_POINTS` 默认 True）——
#       同段报出的**每一条**都留在图上，**打穿过即永久 ×**（不再因价格回到锚定侧而消失）。
#       ⚠️ `keep_broken` 虽已纳入缓存键，但开关**默认值**变了 ⇒ 必须 bump 让旧缓存失效。
#   v35：2026-12-15 段点 `gap_bars` 改按真实极值时间 `anchor_dt` 计算（此前 R70 把
#        结构点 price_dt 覆写成报出根 → gap 恒为 0）；旧缓存里的 gap_bars 全是 0，必须 bump。
SEG_REPLAY_CACHE_VER: str = "v43"  # v21: 2026-11-15 三买/三卖只认回试段，不做每个分型候选

# =============================================== 多技术分析体系 · 统一管理（2026-09-18）
# 三套体系：A 缠论（分型/笔/笔中枢/背驰段/买卖点/多周期共振）、B 片区 DIF 背离、
# C 段体系（线段/段中枢/段趋势背驰/段盘整背驰）。详见
# docs/00-规范与口径/段体系与多体系统一管理方案_2026-09-18.md 第二部分。
#
# ── 默认系统（2026-09-21 方向二/三）──────────────────────────────────────
# DEFAULT_SYSTEM 决定「新装/未保存设置时」的默认口径，可取：
#   "segment"（默认）= 图表只画段系统 + 预警只开段系统两路通道；
#   "bi"             = 只开笔系统（图表笔层 + 预警笔级通道）；
#   "all"            = 全开（旧口径）。
# 它只影响**默认值**——面板里手动改过的图表开关（session_state）与预警通道
# （alert_settings 表）永远优先；已有存库设置的用户不受影响。
DEFAULT_SYSTEM: str = os.getenv("DEFAULT_SYSTEM", "segment").strip().lower()

# 体系总开关：控制该体系「计算 + 信号判定 + 告警推送」是否执行；关闭 = 引擎不跑该体系
# 纯计算（段体系关闭时不 derive_segments）、不产生信号、不推告警。
# ⚠️ 与下面的 CHART_SHOW_* 显示开关**正交**：显示开关只裁剪渲染，计算与告警照常。
# 默认：缠论/片区保持现状开启；段体系保守关闭（零侵入现有笔级信号）。
# 依赖：段体系依赖缠论笔结构——SYS_CHANLUN_ENABLED=0 时节段体系运行时级联停用（不改配置）。
SYS_CHANLUN_ENABLED: bool = _get_bool("SYS_CHANLUN_ENABLED", True)
SYS_SEGMENT_ENABLED: bool = _get_bool("SYS_SEGMENT_ENABLED", False)
# 体系「图上显示」总闸（纯渲染层，写 session_state 后立即生效；关闭不动计算/告警）。
# 渲染优先级 = SYS_<NAME>_ENABLED AND CHART_SHOW_<NAME> AND 元素级开关。
# 2026-09-21 方向二：段体系默认显示（DEFAULT_SYSTEM=segment 时）；
# 旧的 False 默认仅当 DEFAULT_SYSTEM != segment 时保持。
CHART_SHOW_CHANLUN: bool = _get_bool(
    "CHART_SHOW_CHANLUN", DEFAULT_SYSTEM != "segment")   # 缠论体系图层总闸
CHART_SHOW_SEGMENT: bool = _get_bool(
    "CHART_SHOW_SEGMENT", DEFAULT_SYSTEM == "segment")   # 段体系图层总闸

# ------------------------------------------------------- 段体系（Segment）参数
# 定义：线段（65/67/404 课）→ 段中枢（17-20 课）→ 线段背驰（背驰总论）。
# 全部默认保守；SYS_SEGMENT_ENABLED=0 时本区参数不生效。
SEG_MIN_BI: int = _get_int("SEG_MIN_BI", 3)               # 线段最少笔数（硬性 >=3，不允许 1/2）
# 端点锚定（决策①，2026-09-18 已锁定）：False = 严格首/末笔端点（不回溯段内极值），当前主口径。
SEG_ANCHOR_EXTREME: bool = _get_bool("SEG_ANCHOR_EXTREME", False)
# 主判据：feature_seq = 67 课特征序列（标准）；pen_break = 65 课笔破坏（简化对照，仅对拍用）；
# race = 三案竞试·m1 优先（m3 兜底）（2026-09-20 用户新成段规则：方法一连续创新极值
#        + 方法三区间消化失败；与 feature_seq 并存供 A/B 对拍）。
#        2026-09-21 口径调整（用户确认）：旧「最早者胜」改为「m1 优先」。
SEG_MODE: str = os.getenv("SEG_MODE", "feature_seq").strip().lower()
# 段划分模式合法值（单一来源，2026-09-21 收敛）：segment.derive_segments 与
# validate_config 均引用此元组，改模式只改这里。此前三处各自维护、曾漏 "race"
# 导致合法配置被 validate_config 误报（见 validate_config 的 SEG_MODE 分支）。
SEG_MODES: tuple[str, ...] = ("feature_seq", "pen_break", "race")
# SEG_LAYERED（2026-12-12 时间分层架构）：分层段划分总闸。
#   True = 确认段（过去）用 strict 特征序列（正确），虚拟段（当下）用 race 三笔成段
#          + anchor_extreme 钳极值（及时），两者拼接（见 segment.derive_layered）。
#   默认 False = 维持单一口径（SEG_MODE），生产零变化。
SEG_LAYERED: bool = _get_bool("SEG_LAYERED", False)
SEG_ZS_MIN_SEG: int = _get_int("SEG_ZS_MIN_SEG", 3)       # 段中枢最少段数（硬性 >=3）
# 段中枢「升级」所需的段数：连续段数达此值后段中枢才从「潜在」升为「确认」。
# 2026-09-18 从 segment_zs.UPGRADE_SEG_COUNT 硬编码上提到此处（此前不可调）。
SEG_ZS_UPGRADE_AT: int = _get_int("SEG_ZS_UPGRADE_AT", 9)
# ---- 段中枢的**结构条件**（2026-09-22 用户口径定稿）----
# 有效中枢 = **前置进入段 + 连续三段公共重叠区**；**离开段不参与成立判定** —— 它只是
# 后置标签 `exited` + 可选的筛选开关 SEG_ZS_EXITED_ONLY（上一版「必须先被离开才算成立」
# 属倒果为因，已废除）。时序公理：中枢在第三段走完那一刻即成立。
# SEG_ZS_REQUIRE_ENTER=0 可放行「从第 0 段开始」（= 旧行为）。
SEG_ZS_REQUIRE_ENTER: bool = _get_bool("SEG_ZS_REQUIRE_ENTER", True)
# SEG_ZS_REJECT_DATA_EDGE —— **尾部守卫**（用户 2026-09-22 拍板**默认开**）：
# 形成中枢的**第三段恰为最后一个可用段**时不认定（数据到此为止，重叠区还没被后续行情
# 检验过，下一段可能立刻打穿它）。它不是「必须被离开」——中枢延伸多段但尚未离开不归它管；
# 只要后面再出现一段（不论是否离开箱体）就自然放行。置 0 = 不设这道拦截。
SEG_ZS_REJECT_DATA_EDGE: bool = _get_bool("SEG_ZS_REJECT_DATA_EDGE", True)
# SEG_ZS_EXITED_ONLY —— **筛选开关**（默认关＝显示全部已形成的中枢）：
# 打开后只返回「已走出离开段」的中枢。⚠️ 它是**筛选**不是生成条件——打开它不会让
# 其他中枢生成不出来（上一版曾把「必须被离开」写成生成条件，属倒果为因，已废除）。
SEG_ZS_EXITED_ONLY: bool = _get_bool("SEG_ZS_EXITED_ONLY", False)
# SEG_ZS_STATE_MACHINE —— **中枢构建状态机版**（2026-09-24 用户口径「四结构」）：
#   True  —— 走 derive_segment_zs_v2：段身份按结局判定（穿越型段=离开段，不再被
#            「触及即延伸」吞并）、中枢成立＝进入段+三段重叠+被确认的延伸段、
#            候选期离开段可回退（踩回本体即复活）、新中枢确认时前面所有未确认候选
#            **作废**、方向标签=进入段方向、离开段极值不并入旧枢波动范围。
#   False —— v1 静态扫描（触及即延伸，回退/对照用）。
# ⚠️ 切换后段背驰/买卖点的时点与数量会整体变化，须跑 41 数据集对拍；改默认须同步 .env。
SEG_ZS_STATE_MACHINE: bool = _get_bool("SEG_ZS_STATE_MACHINE", True)

# SEG_ZS_ENGINE（2026-11-15，v3 旁路）：
#   "v2"（默认）—— 现有四结构状态机；生产行为不变。
#   "v3"        —— 新口径：初始体 → 向前找进入段 → 向后等离开段；段使用账本。
#                  v3 尚未切默认，先用于对拍；切换前必须跑 v2/v3 差异报告与全套门禁。
SEG_ZS_ENGINE: str = (os.getenv("SEG_ZS_ENGINE", "v2") or "v2").strip().lower()
if SEG_ZS_ENGINE not in ("v2", "v3"):
    SEG_ZS_ENGINE = "v2"
# SEG_ZS_ENTER_MUST_OVERLAP —— **进入段必须与中枢本体重叠**（2026-10-04 用户口径）：
#   条件⑤：进入段 a 的 `[low,high]` 必须与本体重叠区 `[zd,zg]` **有交集**；
#   找不到与之重叠的进入段 ⇒ **该中枢不成立**（窗口右移一位继续找，不锁死区域）。
#   进入段**不计入本体、不计入 dd/gg**（这条与上式独立，恒成立）。
#   进入段是「上一中枢的离开段」时**同样严格要求**，不设豁免。
#   ⚠️ 本开关**覆盖 2026-09-24 的"不要求进入段触及箱体"**（当时的理由是"进入段是
#   上一中枢的离开段，本来就可能离得很远"；用户 2026-10-04 复核后改为严格要求）。
#   实测影响（默认 True）：BTC 15m ZS0/ZS4、ETH 15m ZS1、BNB 15m ZS2 共 4 个中枢
#   因此不成立（如 ZS0 进入段 9 ∈ [68902.22, 70000] 与本体 [76643.72, 78828.15] 无交集）。
#   置 0 = 回退到 2026-09-24 行为（只要存在前一段即可）。
SEG_ZS_ENTER_MUST_OVERLAP: bool = _get_bool("SEG_ZS_ENTER_MUST_OVERLAP", True)
# ⚠️ 2026-10-03（用户拍板）**已删除** `SEG_ZS_TOUCH_DRAWN` 开关。
#   原意（2026-09-22）：让「段与箱体是否触及」改用**绘制区间**
#   `[min(start_px,end_px), max(start_px,end_px)]`，以避免「图上仍压着箱体的段
#   被判成离开段」＝『一段既是构成段又是离开段』的非法形态。
#   **废止理由**（两条，互相独立）：
#     ① 2026-09-27 `SEG_ENDPOINT_MODE=tail` 后端点即成员笔端点，**必落在段内**
#        ⇒ 绘制区间与 `[low,high]` **恒等**，开关自 09-27 起已退化为无操作
#        （`segment_zs.py` 旧 438 行自承）。
#     ② 2026-10-03 离开段口径修订后，「既是构成段又是离开段」这个矛盾
#        **从结构上被消掉**：离开段**必须与 [zd,zg] 有交集**（它起于中枢内），
#        且**本身就是中枢的最后一根延伸段**、**必然是成员**。
#        ⇒ 用「触及」来间接排除离开段已无必要，该开关失去存在理由。
#   现行口径：**触及恒按段内真极值 `[low, high]`**（v1 / v2 / 高级别延伸三处一致）。
#   ⚠️ 连带影响：`SEG_ENDPOINT_MODE=extreme` 回退档下端点可能被拉出段内，
#      此时触及判定**不再**回看绘制端点（与 09-27 前的 `touch_drawn=1` 行为不同）。
#      翻该档前须重跑段体系对拍。
# SEG_ZS_CANONICAL_CONNECTOR —— **规范共用段**（用户 2026-09-22 拍板，默认**开**）：
# 缠论 a+A+b+B+c 的连接方式：上一中枢的**离开段**同时是下一中枢的**进入段**（过渡段），
# 下一中枢的本体从其**下一段**开始。开=下一候选窗口从离开段**之后**起（k=j+1）；
# 关=旧行为（k=j，下一中枢本体第一段与上一离开段是同一段，两枢间无过渡段）。
# 这是「段ZS2 不该存在」那类结构问题的根因修正。
SEG_ZS_CANONICAL_CONNECTOR: bool = _get_bool("SEG_ZS_CANONICAL_CONNECTOR", True)
# ---- 高级别中枢（双层模型，2026-09-22 三项口径定稿 §三/§五）----
# SEG_HIGH_EXTEND_BY_SEGMENT —— **口径 1**：升级中枢（n≥9）的高级箱 [dd,gg] 是否按「段触及」
# 向后延伸吸收（巨枢化）。开=后面任意段触及 [dd,gg] 即吸收、高级箱随之长大（雪球后果）；
# 关=不做高级别延伸，每个高级枢箱体固定在其来源中枢的 [dd,gg]。仅影响高级别叠加层，不动本级别中枢。
# ⚠️ 口径沿革：09-22 拍板开 → 09-23 一度默认关（因与口径2叠加成全域巨枢、高级别趋势失效，
#    实测 BTCUSDT 15m 塌缩为 1 枢 trend=(1,None)）→ **2026-09-23 用户二次拍板：恢复默认开**。
# 用户口径（2026-09-23）：巨枢化**一律保留**——扩张合并型 / 本级别长延伸型 / 高级别延伸雪球型
# 三类都保留，不做任何防巨枢改动。故此处默认 True。
# 已知副作用：个别数据集高级别趋势会退化为单枢（trend=(1,None)）→ 共振 ★ 标识相应减少，
# 这是接受巨枢化的代价，不是缺陷。如需临时分离高级枢做诊断，置 0 并重启进程。
SEG_HIGH_EXTEND_BY_SEGMENT: bool = _get_bool("SEG_HIGH_EXTEND_BY_SEGMENT", True)
# SEG_HIGH_EXTEND_GROWS_BOX —— 口径 1 延伸时**高级箱是否随吸收长大**（2026-09-23 用户口径）：
#   False（默认）—— **箱体在高级枢形成的那一刻锁定**：延伸只把 edt / 成员段向后接长，
#     不放大 [dd,gg]。依据：普通中枢的箱体在形成时确定，延伸不改变它；只有「扩张/合并」
#     才重新确定一次范围 → 对应口径 2 的合并（取先产生者箱体）。
#   True —— 旧雪球行为：边吸收边把 dd/gg 往外推，越大越容易吸收下一段 → 全域巨枢。
#     41 集实测：高级枢 47→35、单枢最多吞掉的本级中枢 115→147、**高级趋势命中 9/41→0/41**。
# ⚠️ 只影响高级别叠加层，不动本级别中枢。置 1 即回到「巨枢化」对照口径。
SEG_HIGH_EXTEND_GROWS_BOX: bool = _get_bool("SEG_HIGH_EXTEND_GROWS_BOX", False)
# SEG_HIGH_FROM_EXPANSION —— **扩张对升格为高级别中枢**（2026-09-24 用户口径）：
#   相邻两个本级别中枢的波动范围 [dd,gg] 有重叠 ＝ 中枢扩张 → 这一对升格为一个高级别
#   中枢，与 n≥9 升级枢、同级合并枢**同权**参与高级别合并 / 高级别趋势判定。
#   用户原话：「离开段只离开中枢本体不离开极值，这样产生的中枢必然与前中枢形成扩张……
#   扩张升级的中枢也要生效，但是是与其它同级别的升级中枢生效」；
#   「组成这些扩张升级中枢的本体依旧保留生效」——本级别中枢全保留，本开关只叠加高级层。
#   箱体口径与既有合并一致：取**先产生者（前枢）**的 [dd,gg]，不取包络。
SEG_HIGH_FROM_EXPANSION: bool = _get_bool("SEG_HIGH_FROM_EXPANSION", True)
# SEG_HIGH_SAME_LEVEL_ENVELOPE —— **同级合并是否取包络**（2026-09-24 用户裁决 B 补充）：
#   True（默认）—— 合并的是**同级**中枢 → dd/gg **继续取包络**并继续升级（高级枢越并越大）；
#   False        —— 旧口径「锚定先产生者、绝不放大」（回退/对照用）。
#   口径要点（用户原话）：「扩张对取包络得到 a；a 之后再合并，**前提是 a 合并的是更低级的
#   中枢**才只取 a 的 dd/gg；如果合并的是与 a 一个级别的中枢，就继续取包络继续升级」。
#   → 本级别中枢之间的扩张（同级）取包络形成 a；a 与更低级别的普通中枢合并时不放大；
#     a 与另一个**高级**中枢合并（同级）继续取包络。
SEG_HIGH_SAME_LEVEL_ENVELOPE: bool = _get_bool("SEG_HIGH_SAME_LEVEL_ENVELOPE", True)
# SEG_HIGH_LAYERED —— **分层高级别中枢（增加第三层）**（2026-09-24 用户裁决）：
#   True（默认）—— 同级合并后的单位**升到第 3 层**，第 2 层只保留级别齐整的单位
#     （升级枢 / 扩张对 / 未升级 run 升格），避免「大小不一的高级单位混在同一层做趋势判定」。
#     ⚠️ **只到第 3 层**（用户补充口径）：第 3 层内部**不再合并、允许重叠**。
#   False —— 单层（旧行为，全部高级单位都在第 2 层）；引擎的 high_level_zs_list 语义回退。
SEG_HIGH_LAYERED: bool = _get_bool("SEG_HIGH_LAYERED", True)
# SEG_HIGH_MERGE_SAME_LEVEL —— **口径 2**：高级别中枢「同级合并 + 升级锚定」。开=升级中枢只与
# 升级中枢合并、未升级只与未升级合并（合并后达 SEG_ZS_UPGRADE_AT 段则升格为高级枢）；两个升级
# 中枢发生扩张（[dd,gg] 重合）时合并为一个高级枢，但箱体**取先产生者**的 [dd,gg]（不取包络）。
# 关=不合并（仅升格抽取，旧行为）。理解 X：本级别中枢全部保留，合并只叠加高级层。默认**开**。
SEG_HIGH_MERGE_SAME_LEVEL: bool = _get_bool("SEG_HIGH_MERGE_SAME_LEVEL", True)
# SEG_RESONANCE_ENABLED —— **多级别走势共振**（2026-09-23 用户需求）：默认**开**。
# 开 = 引擎计算「本级别（段中枢）走势类型」与「高级别（升级中枢）走势类型」，当两者
#     同为趋势、移动方向一致、且信号自身方向与该方向一致时，对趋势背驰 / 段级买卖点
#     打「共振加强」特别标识（图上角标 + 推送文案前缀 + 结果对象 resonance 字段）。
# 关 = 不计算共振、信号不带共振标识（走势类型角标仍显示）。
# 级别口径：本级别=seg_zs_list（比箱体 zd/zg），高级别=high_level_zs_list（比 dd/gg），
# 两层各自独立数「依次同向不重叠中枢」，绝不跨级混用中枢。
SEG_RESONANCE_ENABLED: bool = _get_bool("SEG_RESONANCE_ENABLED", True)
# SEG_RESONANCE_USE_L3 —— **第 3 层参与共振**（2026-09-24 用户裁决「让第 3 层也进入判定」）：
#   开（默认）—— 第 2 层**不构成趋势共振**时，用第 3 层的趋势再判一次（同向且与信号方向一致 → ★）；
#   关 —— 只用第 2 层（旧行为）。
# 说明：第 3 层是「同级合并升级」出的更大级别单位，用于补上第 2 层被合并后趋势链变稀的空档。
SEG_RESONANCE_USE_L3: bool = _get_bool("SEG_RESONANCE_USE_L3", True)
# ---- 段信号「静态范围」推送过滤（2026-09-23；只按周期/类型收窄，不延迟、不隐藏，无损即时性）----
# 监测系统即时性第一：不做"存活 N 根再推"那类延迟过滤（那是交易系统思路）。只保留静态白名单——
# 你本就不关心的周期/类型直接不收，关心的仍秒推。
# PUSH_INTERVAL_WHITELIST —— 周期白名单（逗号分隔，如 "15m,30m,1h"）：仅白名单内周期的段信号
#   才推送。空 = 不限（全部推送）。回测：1h 明显优于 1m（PF 0.96 vs 0.52）。
PUSH_INTERVAL_WHITELIST: str = os.getenv("PUSH_INTERVAL_WHITELIST", "").strip()
# PUSH_SEGLIST_WHITELIST —— 信号类型白名单（逗号分隔，如 "seg_sell1,seg_buy2"）：仅白名单内
#   类型才推送。空 = 不限。回测：seg_sell1 最强（PF 1.99），弱类（seg_buy1/sell2/sell3）可屏蔽。
PUSH_SEGLIST_WHITELIST: str = os.getenv("PUSH_SEGLIST_WHITELIST", "").strip()
# ALERT_PROVISIONAL_SILENT —— 暂定(预判)信号的"轻提示"（2026-09-23 用户方案A，默认开）：
#   开 = 暂定点**即时推**但用 Telegram 静默通知（disable_notification，无提示音/震动，只落消息），
#   确认/片区共窗/多级别共振的信号才正常响铃。既保住"第一时间收到苗头"，又让注意力流向高可信信号。
#   关 = 暂定与确认同等响铃（旧行为）。
ALERT_PROVISIONAL_SILENT: bool = _get_bool("ALERT_PROVISIONAL_SILENT", True)
# ALERT_LOUD_SOURCES —— **哪些「确认来源」允许把暂定信号从静默提升为响铃**（2026-10-01 强度阶梯改造）。
#   有序阶梯见 `main._CONFIRM_LADDER`（取**最强**一档）；本项是「可响集合」，
#   不在集合内的来源**只归因、不点亮**（仍静默）。
#   🔴 **2026-10-01 用户拍板：已把 `resonance` 移除**（原默认值与改造前逐字等价、含它）。
#   原因：回测已证 resonance **显著负向**（245 笔均R −0.264、t=−3.65），
#   留在集合里等价于「**让最差的一档响得最响**」（差距分析 §S10b 同源问题）。
#   移除后它**仍计入 `confirm_source` 归因**（在 `_CONFIRM_LADDER` 内保留），
#   只是**不再点亮响铃** ⇒ 该档降为静默轻提示。
#   ⚠️ **回滚**：把 `resonance` 加回本项（或 `.env`）即完全恢复旧行为，**无需改代码**。
#   `zone_confirmed` 与 `nest` 虽在阶梯内（会计入 confirm_source 归因），但**不在本集合**：
#   前者改造前「写了 payload 却从未被读」、后者尚未接入 ⇒ 二者只归因不点亮。
ALERT_LOUD_SOURCES: str = os.getenv(
    "ALERT_LOUD_SOURCES", "bi_seg_sync,tentative").strip()
# 虚线段是否参与成枢：**复用** SEG_TENTATIVE_ENABLED（当下模式总开关，生产=1），
# 不另设开关——与段背驰/段买卖点的 usable_indices(allow_tentative=...) 同源。
# 段级「趋势背驰」的趋势前提：需要至少 N 个同向已确认段中枢。
# 与笔级 TREND_MIN_ZS_COUNT 同语义；2026-09-18 从 chanlun_engine 的 n_same >= 2 上提。
SEG_TREND_MIN_ZS: int = _get_int("SEG_TREND_MIN_ZS", 2)
# 线段背驰力度（决策②，2026-09-18 已锁定：三要素综合，主 MACD 面积）。
SEG_DIV_AREA_RATIO: float = _get_float("SEG_DIV_AREA_RATIO", 1.0)  # 离开段/进入段 MACD 面积比阈值（< 即背驰）
SEG_DIV_USE_VOLUME: bool = _get_bool("SEG_DIV_USE_VOLUME", True)   # 成交量作辅助确认（缺量时自动退回 MACD+价格）

# Phase 3：背驰多因子评分（shadow-first）。
#   DIV_SCORE_MODE: off | shadow | gate
#   shadow = 只写 payload/日志，不改变 has_divergence / 买卖点；
#   gate   = 预留给校准后使用（当前实现不拦截）。
DIV_SCORE_MODE: str = (os.getenv("DIV_SCORE_MODE", "shadow") or "shadow").strip().lower()
DIV_SCORE_THRESHOLD: float = _get_float("DIV_SCORE_THRESHOLD", 0.60)
DIV_SCORE_WEIGHTS_JSON: str = os.getenv(
    "DIV_SCORE_WEIGHTS_JSON",
    '{"area":0.55,"height":0.15,"volume":0.10,"trend":0.10,"nested":0.10}',
).strip()
try:
    DIV_SCORE_WEIGHTS: dict[str, float] = {
        str(k): float(v) for k, v in json.loads(DIV_SCORE_WEIGHTS_JSON).items()
    }
except Exception:
    DIV_SCORE_WEIGHTS = {}
DIV_SCORE_MODES: tuple[str, ...] = ("off", "shadow", "gate")
# SEG_SEG_BREAK_USE_GGDD（2026-10-04 用户口径，默认**开**）：段背驰「形态① 离开段
#   突破中枢」的**判定基准**取哪个箱沿 ——
#     · True （默认）＝突破**全波动区间** `gg`（向上）/ `dd`（向下）。
#       用户原话：「创新高＝中枢离开段（最后的延伸段）突破当前中枢的 gg/dd」。
#       语义：中枢的定义是「反复重叠」；只破箱体 `zg` 而没过中枢内部历史最高 `gg`，
#       行情仍在**中枢体内**晃（属延伸段），根本不算离开，更谈不上背驰。
#       实测（末 5000 根 15m，旧→新）：BTC 120→63 / ETH 188→26 / BNB 110→110。
#     · False（回退）＝旧的「突破箱体 `zd`/`zg`」口径。
#   ⚠️ 本开关**只管形态①**；力度（形态③）与参照集（形态②）不受影响。
#   ⚠️ `SegmentZS.__post_init__` 保证 gg/dd 恒非 None（未显式给时兜底为 zg/zd）
#      ⇒ 直接构造的测试替身（不给 gg/dd）在本开关下**自动等价于旧口径**，
#      旧夹具不会因翻默认而集体变红（这也是与「回退档」同一语义）。
SEG_SEG_BREAK_USE_GGDD: bool = _get_bool("SEG_SEG_BREAK_USE_GGDD", True)
# SEG_SEG_REF_ALL_DIRS（2026-10-04 用户口径，默认**开**）：段背驰「形态② 创新高/新低」
#   的**参照集**是否**按方向过滤** ——
#     · True （默认）＝并入「中枢之后**任意方向段**」的极值（向上取各段高点、向下取
#       各段低点）。用户原话（针对截图两根段一卖）：「明明没有创新高」——真实近期最高
#       81951 是**向下段**的高点（该下跌段的起点价），旧口径按方向过滤把它跳掉了。
#     · False（回退）＝旧的「只并入**同向段**极值」。
#   实测（末 5000 根 15m，同向→任意方向）：BTC 120→89 / ETH 188→139 / BNB 110→110。
#   ⚠️ 与 `SEG_SEG_BREAK_USE_GGDD`（形态① 突破基准）**互相独立**，可分别回退。
SEG_SEG_REF_ALL_DIRS: bool = _get_bool("SEG_SEG_REF_ALL_DIRS", True)
# SEG_SEG_CONNECTION（2026-10-04 用户口径，**默认开** —— 生产口径）：
#   段背驰的「离开段」改取**中枢连接段**：
#     连接段(A→B) ＝ A 的离开段（含）→ B 的进入段（含）之间的**全部段，不分方向、一段不落**。
#   用户原话：「进入段应该是中枢A的离开段的起点到中枢A的下一个中枢B的进入段终点的
#   全距离，不管中间有多少段，全部算成是进入段……我们给这种结构起个新的名字叫
#   **中枢连接段**，背驰应该是中枢连接段 vs 中枢的离开段。」
#
#   为什么需要（实测 BTCUSDT 15m 末 5000 根）：
#     · 旧实现取"最后一条可用段"当离开段，常抓到**延伸中的半活段** ⇒ 力度天然偏小
#       ⇒ **必然误判背驰**。截图报障（09-21 两根段一卖）即此：取 seg[66]（area 4362）
#       而中枢认定的离开段 seg[64]（area 7405，比进入段 5979 更强、**不背驰**）。
#     · 中枢 A 的离开段**不一定是单段**：离开后可能折返（未回到 A 的 [dd,gg]、不算回中枢）
#       → 再上冲 → 再折返，跨好几段才形成中枢 B。实测 中枢[0]→[1] 跨 **7 段**
#       （[10]up 64610 → … → [16]up 79500，一个连续离开），逐段力度合计 26404，
#       旧口径只取 [10] 的 3751（差 7 倍）。
#
#   口径要点：**不等第三个中枢**（"错报总比滞后好"）——
#     有相邻中枢对 ⇒ 取 `[zss[-2].leave_idx, zss[-1].enter_idx]`（连接段已走完）；
#     B 未形成   ⇒ 从 `zss[-1].leave_idx` 起**持续吸收**到末段（会反复报点，用户接受）。
#     **不做"连接段 vs 连接段"**：那需 ≥3 个中枢 ⇒ 双中枢趋势背驰永远识别不出（已否决）。
#
#   ⚠️ 力度口径演进（2026-12-17 审计补注）：2026-10-04 初版为「整块区间」（连接段当
#     整体段、按方向过滤全部 bars，含反向段内部的同向柱）；**R30/R71 已改为逐段同向**：
#     `_seg_span_leave_area` 对 span 内**方向与进入段相同的段**逐段累加（反向段整段
#     不计，原因见该函数 docstring：旧整块口径把折返段里"恰好同向"的柱也计入离开力度
#     ⇒ ratio 偏大、背驰被误判掉）。**当前实现以逐段同向为准**；本条旧注释此前失同步。
#
#   ⚠️ **本开关开启时「形态① gg/dd」与「形态② 参照集」两道门恒通过**：连接段的
#     `high/low` 已是整块区间极值，天然越过 `gg`、天然含块内所有新高 ⇒
#     三开关矩阵里 `CONN=True` 三行数值完全相同（恒 卖49/买92）。
#     这两个旧开关因此**不是为连接段服务的**，而是当前非连接段路径（`CONN=False`）
#     与连接段构造失败时的护栏，**保留默认开**。
#   ⚠️ 实测（末 5000 根 15m，off→on）：段一卖 62→49（−21%）、段一买 58→92（**+59%**）
#     —— 买侧反而**增加**：连接段完整后不再误判"力度衰竭"，更多真实底背驰被识别。
SEG_SEG_CONNECTION: bool = _get_bool("SEG_SEG_CONNECTION", True)
# SEG_ENTER_SPAN（2026-12-17 用户拍板「方案 A」，默认**开**）：让段背驰的**进入侧**
#   与离开侧**对称** —— 不再只取 `zss[-1].enter_idx` 单段，而是取连接段 A→B：
#     `connection_span(zss, len-2)` = [A.leave_idx .. B.enter_idx]，力度 = span 内
#     **与离开方向同向**的段面积之和（`_seg_span_leave_area`，与 area_out 同一函数）。
#   依据：24 课 A/B/C 段都是「同向趋势」（B 的中枢级别比 A、C 里的中枢级别大 ⇒ A/C
#   可含中枢、可多段）；27 课「第一、三段看成两个走势类型之间的比较」；用户
#   2026-10-04 口径「进入段应该是中枢A的离开段的起点到中枢A的下一个中枢B的进入段
#   终点的**全距离**，不管中间有多少段，全部算成是进入段」。
#   回退：无前中枢 / 无 connection_span / 端点或方向对不上 ⇒ 退回单段 enter（旧口径）。
#   ⚠️ 形态门「相对进入段创新高/新低」的参照同步改用连接段极值；分型候选同步。
#   ⚠️ False = 旧口径（仅 enter_idx 单段），供 A/B 回放对照。
SEG_ENTER_SPAN: bool = _get_bool("SEG_ENTER_SPAN", True)
# DIF 回抽 0 轴前置门（2026-09-24，合规审查 P0#2 / 24/25 课）：缠论用 MACD 判背驰
# 要求「黄白线先回抽 0 轴」——进入段与离开段之间的中枢震荡区，DIF 至少穿越 0 轴
# （或 |DIF| 极小）。默认**关**：先做 A/B 对照实验再决定是否落地（对齐趋势判据
# ggdd 的「先对拍、再翻默认」流程）。开启后假背驰率下降、但信号数也随之下降
# （可能增加漏报），故默认不静默改变生产口径。
SEG_DIV_REQUIRE_DIF_RETRACE: bool = _get_bool("SEG_DIV_REQUIRE_DIF_RETRACE", False)
# 「回抽 0 轴」的容差（绝对值，跨品种不可比，默认 0 = 只认「穿越零轴」这一种）。
# >0 时把 min(|DIF|) < MACD_ZERO_TOL 也算作回抽（工程近似，见
# docs/缠论实现程度评估与改进方案 P0 节）。⚠️ 绝对阈值跨品种不可比，需按品种调。
MACD_ZERO_TOL: float = _get_float("MACD_ZERO_TOL", 0.0)
# 段体系元素级「图上显示」开关（可选精细；随 CHART_SHOW_SEGMENT 总闸联动）。
CHART_SHOW_SEG: bool = _get_bool("CHART_SHOW_SEG", False)                       # 线段
CHART_SHOW_SEG_ZS: bool = _get_bool("CHART_SHOW_SEG_ZS", False)                 # 段中枢
CHART_SHOW_SEG_TREND_DIV: bool = _get_bool("CHART_SHOW_SEG_TREND_DIV", False)   # 段趋势背驰
CHART_SHOW_SEG_CONS_DIV: bool = _get_bool("CHART_SHOW_SEG_CONS_DIV", False)     # 段盘整背驰
# P2-2（2026-09-19 段系统审计）：段级六买卖点图上标记开关（段信号此前只
# 推送/落库、图上无标识，与笔级体验不一致）。默认关（随段体系保守策略）。
CHART_SHOW_SEG_BP: bool = _get_bool("CHART_SHOW_SEG_BP", False)  # 段买卖点标记
# 段背驰**窗口**区间带（2026-09-22 窗口/点分层）：窗口是持续态，用区间带表达
# 「何时进入背驰、何时离开」；点（一买/一卖）才用标记。默认开——它是「窗口只上图
# 不推送」政策下窗口唯一的可见出口。
CHART_SHOW_SEG_WIN: bool = _get_bool("CHART_SHOW_SEG_WIN", True)

# SEG_EXT_IN_AREA（P3，2026-09-22 用户拍板**默认开启**）：段背驰的**力度**是否计入
# 「尾部延伸」——即离开段结构端点之后、尚未成笔的那段行情：
#   · area_out：延伸段的同向 MACD 柱面积（口径与段内完全一致，只多一段区间）；
#   · height_out：段高改用「结构极值 ∪ 尾部极值」。
# 动机：端点锚在**已确认分型**上，急速单边时力度会被低估，导致「趋势明明在加速、
# 却仍显示背驰窗口」。纳入延伸后力度口径与最新行情一致（也更容易让窗口关闭）。
# ⚠️ 只影响**力度**：形态门（突破中枢/创新极值）与信号锚定价仍用**结构**口径
#    ——锚点必须是笔端点（点的作废判据与图上标记都依赖它）。
# 置 0 回到「只看段内笔」的旧口径。
SEG_EXT_IN_AREA: bool = _get_bool("SEG_EXT_IN_AREA", True)

# 面板默认打开的交易对（用户要求 SOXLUSDT；可被 DEFAULT_SYMBOL 覆盖）
DEFAULT_SYMBOL: str = os.getenv("DEFAULT_SYMBOL", "SOXLUSDT").upper()
# 默认预警品种（逗号分隔）。用户要求预警品种必须包含 SOXLUSDT。
DEFAULT_ALERT_SYMBOLS: str = os.getenv("DEFAULT_ALERT_SYMBOLS", "SOXLUSDT,BTCUSDT")
# 预警品种范围：auto＝「预警品种」自动并入「监控交易对」里启用的标的（默认）；
# strict＝只认手填品种（老语义）。选 auto 是因为这两栏长期割裂：实时链路不看品种栏、
# 心跳链路只看它，手填一个不在监控列表里的代码就会让所有信号静默。
# 无论哪种模式，两边都为空时都会兜底回退 DEFAULT_ALERT_SYMBOLS（含 DEFAULT_SYMBOL）。
ALERT_SCOPE: str = os.getenv("ALERT_SCOPE", "auto").strip().lower()

# 支持的K线周期（**唯一数据源在 intervals.py**，此处仅做再导出以兼容既有调用方）
# M4（2026-09-11）：删除原 `SUPPORTED_INTERVALS = SUPPORTED_INTERVALS` 自赋值坏味道。
# 新代码请直接 `from intervals import SUPPORTED_INTERVALS`；
# 本文件顶部已 `from intervals import SUPPORTED_INTERVALS`，无需再赋值。

# ---------------------------------------------------------------- MACD / 背驰
MACD_FAST: int = _get_int("MACD_FAST", 12)
MACD_SLOW: int = _get_int("MACD_SLOW", 26)
MACD_SIGNAL: int = _get_int("MACD_SIGNAL", 9)
MACD_HIST_MULT: float = _get_float("MACD_HIST_MULT", 2.0)  # 国内口径 MACD柱=(DIF-DEA)*2

# I1/M5/E4（2026-09-11）：已删除废弃旋钮 AREA_MODE / AREA_DECAY_RATIO。
#   - AREA_MODE：力度口径已固定为「只统计与段方向相同的柱」，见 chanlun_engine.bi_macd_area()
#   - AREA_DECAY_RATIO：已由 DIV_AREA_RATIO 取代（语义从「一次性衰竭」改为「背驰段持续状态阈值」）
# 如 .env 或容器编排里仍残留这两个键，validate_config() 会打 WARNING 提示清理。

# -------------------------------------------------- 背驰段（2026-09-10 需求重写）
# 趋势前提：已确认（已成型）中枢数量达到该值，行情才算处于趋势、才参与背驰段判断；
# 不足该数量一律不判（原实现允许单中枢盘整背驰，已按需求移除）。
TREND_MIN_ZS_COUNT: int = _get_int("TREND_MIN_ZS_COUNT", 2)
# TREND_CRITERION —— **趋势/依次同向判据的松紧档位**（2026-09-23 P0-1，合规审查第 1 条硬伤）。
# 三档（上涨为例，下跌镜像；原文＝《教你炒股票》第 20 课）：
#   "box"（松·旧现状）—— 后 ZD > 前 ZG：**本体不挨着**即算趋势。偏松，把扩张误计入趋势链。
#   "moderate"（中·折中）—— 后 DD > 前 ZG：波动**不入侵**前一中枢本体即算趋势。
#       ⚠️ 无原文直接依据：第 20 课定理二第三句把「本体不挨着但 GG/DD 重叠」判为
#       **形成高级别走势中枢**（非趋势），故本档比原文松。留作备用/对照。
#   "ggdd"（严·**当前默认**）—— 后 DD > 前 GG：连波动区间（GG/DD）都不重叠才算趋势。
#       原文第 20 课开篇「不能有任何重叠，这包括任何围绕中枢产生的任何瞬间波动之间的重叠」
#       + 定理二第一句「后DD>前GG 等价于上涨及其延续」。
# ⚠️ 只作用于趋势链（_is_same_direction_move / _count_same_direction_zs）。
#    **不再影响中枢扩张**：2026-09-29 P1-1 起扩张改为**非破坏式标注**
#    （`_mark_expanded_zs`，GG/DD 口径），判定一律基于真实箱体。
# 影响面：笔级趋势前提 + 段级 div_level（趋势/盘整背驰）＋多级别共振★；换档须跑 41 数据集对拍。
TREND_CRITERION: str = os.getenv("TREND_CRITERION", "ggdd").strip().lower()

# ---------------------------------------------------------------- 中枢扩张口径（2026-09-29 P1-1）
# 背景：原文第 20 课「两个都完全走出来的同级别中枢，其震荡高低点 GG/DD 有瞬间重合
# → 扩张为高一级别中枢」，且**原低级别中枢仍在**（层级关系，**非替换**）。
# 旧实现 `chanlun_engine._merge_expanded_zs` 是**破坏式合并**（删原中枢、箱体取包络）：
#   ① 与原文"原中枢仍在"冲突；② 是"巨枢"的根因 —— 合并撑大箱体后，依次趋势的中枢
#   会被并成万点巨枢（段级实测过 16k），于是才需要"用箱体口径收紧"来兜底。
# 实测（2026-09-29，5 数据集 / 118 个有效中枢）：旧口径下箱体重叠 **0 次**（= 恒为空操作），
#   而按原文 GG/DD 口径有 **94%** 的相邻对构成扩张 ⇒ **标注**才是正确的表达。
#   True （默认）—— **非破坏式**：判定用真实箱体，扩张只打标记
#                    （`bi_zs.ZS.expanded` / `.expands_next`，由 `_mark_expanded_zs` 产出副本）
#   False         —— 回退旧的破坏式合并（应急用；会放大"离开中枢"的难度）
SEG_ZS_EXPAND_NONDESTRUCTIVE: bool = _get_bool("SEG_ZS_EXPAND_NONDESTRUCTIVE", True)
# 背驰段面积比阈值：ratio = 离开段力度 / 进入段力度
#   ratio <  DIV_AREA_RATIO → 进入 / 保持背驰段（离开段力度更弱）
#   ratio >= DIV_AREA_RATIO → 脱离背驰段（离开段力度追平或反超进入段）
# 默认 1.0：即标准缠论口径「离开段力度 < 进入段力度」即构成背驰段，
# 不再要求额外的衰减百分比（原 AREA_DECAY_RATIO=0.8 的口径已废弃）。
DIV_AREA_RATIO: float = _get_float("DIV_AREA_RATIO", 1.0)
MIN_BI_COUNT: int = _get_int("MIN_BI_COUNT", 5)
MIN_ZS_BI_COUNT: int = _get_int("MIN_ZS_BI_COUNT", 3)  # 有效中枢至少包含的笔数

# ---------------------------------------------------------------- 笔中枢延伸上限 / 9 段升级（task-14，2026-11-13）
# 背景：笔中枢此前沿用 czsc 口径「只要不整笔脱离箱体就一直吞」——实测出现 30 笔
# 巨枢（BTC 15m/4h），GG/DD 被撑到极宽，叠加 TREND_CRITERION=ggdd 后「末尾依次同向
# 不重叠中枢链 >= 2」近乎恒假 ⇒ 一买/一卖结构性沉默（理论验收 P1-1）。
# 修法（与 segment_zs.UPGRADE_SEG_COUNT=9 同口径，课堂出处项目内标注 U4 待核）：
#   延伸达到 N 笔后再来一笔**不再吞入**：原中枢原样保留（成员/箱体/级别不变）并标
#   `upgraded=True`，该笔另起新中枢（详见 bi_zs.build_zs 文档）。
#   效果：3/5/9 笔行为完全不变；>=10 笔开始分块，趋势链才可能成立。
#   BI_ZS_UPGRADE_AT=0 → **关闭**（回到修复前 czsc 逐行等价口径，可一键回退）。
BI_ZS_UPGRADE_AT: int = _get_int("BI_ZS_UPGRADE_AT", 9)
# BI_ZS_MAX_EXTEND：硬延伸上限（可选）。>0 时优先于 BI_ZS_UPGRADE_AT 作为分块阈值，
#   供「不想等 9 段、先按 5 段分块」的实验档使用；0/负数 = 不额外限制。
BI_ZS_MAX_EXTEND: int = _get_int("BI_ZS_MAX_EXTEND", 0)

# czsc 分析器保留的最大笔数（max_bi_num）。czsc 1.0.1 默认仅 50 笔，且只保留
# 这些笔所需的最近 K 线（实测 999 根仅留 537 根），导致前 ~46% K 线无缠论结构、
# 图表只画后半段。0 = 按 K 线数量自动推算（len(bars)//4），保证全量覆盖；
# 也可显式设固定值。czsc 笔数会随数据自然饱和，设大不会凭空多产笔。
MAX_BI_NUM: int = _get_int("MAX_BI_NUM", 0)

# MACD 预热：slow+signal 之前的柱不可靠
MACD_WARMUP: int = MACD_SLOW + MACD_SIGNAL

# 段体系背驰推送冷却（2026-09-18 全栈审查 P1-1：段信号接上告警链路时一并补上，
# 口径与片区一致：0 = 不额外冷却，交给 ALERT_COOLDOWN_SECONDS 统一管）
SEG_ALERT_COOLDOWN_SECONDS: int = _get_int("SEG_ALERT_COOLDOWN_SECONDS", 0)

# ---- 段级六买卖点（2026-09-19）：段一买/二买/三买 + 段一卖/二卖/三卖 ----
# 总开关：在 SYS_SEGMENT_ENABLED=1 的前提下是否计算并推送段级买卖点。
# 默认开（段体系默认关闭，因此零侵入现有笔级信号）。
SEG_BP_ENABLED: bool = _get_bool("SEG_BP_ENABLED", True)
# 第一类严格口径：True = 只认**趋势背驰**产生的买卖点（缠论原文「趋势末端」），
# 盘整背驰不判买卖点；False（默认）= 盘整背驰同样成立（缠论实务共识 + 漏报优先）。
# 走势必完美推送门控（2026-11-08）：段级买卖点推送前用走势类型/必完美规则复核。
#   block = 不通过则仅入库不推送；log = 只记录“本应拦截”但照推（灰度用）。
#   只作用于严苛段级六类买卖点（seg_buy*/seg_sell*）。
TREND_GATE_ENABLED: bool = _get_bool("TREND_GATE_ENABLED", True)
TREND_GATE_MODE: str = os.getenv("TREND_GATE_MODE", "block").strip().lower()
# strict=True 时要求“已完成/已背驰”才放行（信号更少更严）；默认只做方向上下文过滤。
TREND_GATE_STRICT: bool = _get_bool("TREND_GATE_STRICT", False)

SEG_BP1_REQUIRE_TREND: bool = _get_bool("SEG_BP1_REQUIRE_TREND", True)
# SEG_BP_FRACTAL_REQUIRE_TREND（2026-11-18 R67）：
#   分型候选是否也强制趋势级别。用户要求「虚拟段成立那一刻的分型触发」，
#   而虚拟段刚成立时后面还没有足够的中枢链去确认 trend；若这里用 True，
#   分型候选会被趋势门挡到结构确认之后（实测 +19/+23/+58 根）。
#   默认 False：分型候选允许先以 provisional 报出，后续由结构确认/撤销负责。
#   ⚠️ 只影响 `_seg_fractal_candidate`，不影响正式一买/一卖的 SEG_BP1_REQUIRE_TREND。
SEG_BP_FRACTAL_REQUIRE_TREND: bool = _get_bool(
    "SEG_BP_FRACTAL_REQUIRE_TREND", False)
# 第二类是否要求「一买/一卖候选自身力度衰竭」（area(候选) < area(进入段)）。
# True（默认）= 严格缠论；面积不可得时自动退回形态判定（见 segment_points）。
SEG_BP2_REQUIRE_DIV: bool = _get_bool("SEG_BP2_REQUIRE_DIV", False)
# SEG_BP2_REQUIRE_SEG1_ALIVE（2026-10-04 用户口径）：
#   **二类买卖点必须以一类的「有效性」为前提** —— 二卖依赖的那个一卖候选若**当前
#   处于作废态**（价格已越过它的锚定价位），则**同一个中枢下的二类点不允许成立**，
#   直到**下一个中枢刷新**（＝一卖所在中枢换人）才恢复。
#   语义（用户原话）：「二卖必须要以一卖为前提，加入限定，如果一类买卖点被作废了，
#     同一个中枢的二类买卖点也不允许成立，直到下一个中枢刷新。但三类买卖点不受影响。」
#   · 判据的「中枢」＝**一卖候选自身所属的那个中枢**（即 `second_point` 里
#     `_zs_before(候选段)` 找到的中枢），不是当前末段中枢；
#   · 「作废」＝**二卖产出那一刻**一卖当前是 broken 态（两态、可恢复：价格回到锚定
#     侧即解封），与既有「买卖点允许反复取消又建立」口径一致（非 ever-broken 永久否决）；
#   · **只约束第二类**：一买/一卖、三买/三卖**均不受影响**。
#   实现见 `chanlun_engine._seg_points_impl`（注入 `seg1_broken_fn` 回调）与
#   `segment_points.second_point`。
SEG_BP2_REQUIRE_SEG1_ALIVE: bool = _get_bool("SEG_BP2_REQUIRE_SEG1_ALIVE", True)
# SEG_BP2_REQUIRE_SEG1_EXIST（2026-10-05 用户口径 B，**默认开**）：
#   「二卖必须要以一卖为前提」的**字面读法** —— **该中枢下若从未报出过同类一类点，
#   二类点一律不成立**。
#   与 `SEG_BP2_REQUIRE_SEG1_ALIVE` 互补：那条管「一卖**存在但已作废**」，本条管
#   「一卖**根本不存在**」。两门可分别开关。
#   ⚠️ 与三段方向的形态前提不同：`second_point` 的形态门只要求「候选段具备一卖形态
#      （升破 ZG + 相对进入段创新高 + 力度衰竭）」，**并不要求真有一卖被报出过**——
#      本条把这个缺口补上（用户报障：BTC 15m 上一中枢被反复报二卖 72 次）。
#   ⚠️ 只约束第二类：一买/一卖、三买/三卖不受影响。
#   实现：`segment_points.second_point` 的 `seg1_exist_fn` 回调 +
#        `chanlun_engine._seg1_exist_for_zs`。
SEG_BP2_REQUIRE_SEG1_EXIST: bool = _get_bool("SEG_BP2_REQUIRE_SEG1_EXIST", True)
# SEG_BP2_SAME_ZS_ONCE（2026-10-05 用户口径 A，**默认开**）：
#   **同一中枢内二类点只报一次**（对齐一类点的「同中枢不重报」闸 `_seg1_state`）。
#   判据：键 = (点类型, 中枢稳定标识)；若同一中枢内已报过二类点，且本次候选的
#   **回调段极值**未更极端（二卖看更高点、二买看更低点）⇒ **不重报**；
#   换新中枢、或回调段创新极值 ⇒ 放行。
#   ⚠️ 必须有的例外：**同一个锚定段**（`seg_start_dt` 相同）重复查询一律放行——
#     `panels.data` 回放与 `main.py` 实时链路每根各查一次，闸门若在第二次翻脸
#     会出现「同一根两种结论」。
#   实现：`chanlun_engine._seg2_state`（与 `_seg1_state` 同构）。
SEG_BP2_SAME_ZS_ONCE: bool = _get_bool("SEG_BP2_SAME_ZS_ONCE", True)
# 段级买卖点推送冷却（秒）：0 = 每个信号都推（与段背驰/片区背离同口径）；
# >0 = 同一 point_type 在该秒数内只推一次。去重主判据是「锚定段 start_dt」。
SEG_BP_ALERT_COOLDOWN_SECONDS: int = _get_int("SEG_BP_ALERT_COOLDOWN_SECONDS", 0)

# ---- 当下标注 / 暂定（2026-09-19，对齐 TradingView「虚线接活价 + 当下打点」）----
# 默认全关 = 完全维持「404 后验、事后确认」的现有行为，零侵入、零回归。
# SEG_TENTATIVE_ENABLED：开启后
#   · 画图：末段/末笔用虚线延伸到当前 live 价（进行中的暂定笔段，会随走势重绘）；
#   · 判定：允许未确认的末段 provisional 参与段背驰/段买卖点作为离开段/锚定段，
#     使信号在段「还没结束」的当下即产出（结果标 provisional=True）。
#   ⚠️ 未来函数：暂定点可能随价格创新极值而移动或消失（重绘），TradingView 同理。
SEG_TENTATIVE_ENABLED: bool = _get_bool("SEG_TENTATIVE_ENABLED", False)
# SEG_TENTATIVE_PUSH_ENABLED：在 SEG_TENTATIVE_ENABLED=1 前提下，暂定点是否**即时推送**，
#   并在该暂定信号随后消失/被结构否证时补发一条「已撤销」通知、确认时补发「已确认」升级。
#   2026-09-23 用户改判默认**开**：本系统是监测系统、即时性第一——苗头要第一时间报，
#   哪怕之后被撤回。配合 ALERT_PROVISIONAL_SILENT 用"静默轻提示"避免骚扰（早报但不响铃），
#   确认/共窗/共振才响铃。置 0 = 回到"暂定点只上图不推送、仅确认后推"的旧行为。
SEG_TENTATIVE_PUSH_ENABLED: bool = _get_bool("SEG_TENTATIVE_PUSH_ENABLED", True)

# ---- 段买卖点的**触发档位**（2026-09-26 用户拍板加档）----
# 段端点的等待链：① 分型成立 →(实测中位 1 根)→ ② 段成型(3笔齐) →(实测中位 8~11 根)→ ③ 反向笔走完
#   · "reversed_bi"（**默认**）= 等 ③：锚定段之后**走完一根反向笔**才允许出信号（原语义，最稳）；
#   · "segment_formed"          = 到 ② 就出：**段一成型即判即报**（提前 8~11 根）。
#   · "fractal"（R31）= 顶/底分型确认的下一根 K 出「临时候选」；结构确认后才升级为
#       正式信号。候选走 main 的暂定生命周期：即时推送、可能被撤销、确认时补「已确认」。
# 为什么默认仍是 reversed_bi：更早 ⇒ 更容易被后续行情重锚/否证。实测代价：
#   点量 +42~56%，且新增点里多数锚定段最终会消失（= 大概率补发「已撤销」）。
#   早触发的点仍走"暂定"通道（不落库、不记账、带撤销/确认升级），所以风险可控。
#   2026-09-26 用户拍板启用 `segment_formed`（`.env` 显式打开，见下），
#   理由：实测 37/37 个段点「段成型」与「第 3 笔终点分型成立」**同根**
#   （`scripts/probe_fx_timing.py`）⇒ 新档就是"分型确立当根就报"，
#   旧档在其后还要再等一根反向笔（中位 9 根、最长 38 根）。
# ⚠️ 只影响**虚线段**（provisional）信号的触发时机；已确认段的信号不受影响；
#    也不改变笔/段的划分（中枢/背驰/历史信号因此都不受影响）。
SEG_BP_TRIGGER_DEFAULT: str = "reversed_bi"
SEG_BP_TRIGGER: str = (os.getenv("SEG_BP_TRIGGER", SEG_BP_TRIGGER_DEFAULT)
                       or SEG_BP_TRIGGER_DEFAULT).strip().lower()
# 合法值**单一来源**（validate_config 与引擎判断都引用这里，别各写一份 —— 见 SEG_MODE 的教训）
SEG_BP_TRIGGERS: tuple[str, ...] = (SEG_BP_TRIGGER_DEFAULT, "segment_formed", "fractal")

# SEG_THIRD_FRACTAL_TRIGGER_ENABLED（R123 2026-12-17 的「笔级回试低点候选」；**R124 起默认/生产 False**）：
#   2026-12-18 用户口径（R124）：三买/三卖判据 = **第三笔成立（回试虚拟段成立）** +
#   回调没有任何极值回到中枢（低点 ≥ ZG / 高点 ≤ ZD），**由成立分型触发、标记成立
#   分型的低点/高点**。→ 由结构 `third_point` 触发（回试段成立当根），标记由引擎
#   `_third_point_fx_anchor` 改成「成立分型极值」（KORU 5m 2026-12-17 三买：成立分型
#   03:35 低 5.981 → 报出 03:45 = +2 根；不再用回试段最低 5.969/01:15 的 +30 根）。
#   R123 的笔级候选（回试只走出一笔 + 分型就报，不等第三笔/段成型）与 20 课
#   「以一个次级别走势类型回试」不符（用户 2026-12-18 指出）⇒ 默认/生产关闭；
#   保留该开关仅供回退/研究（True = 重新启用 R123 笔级候选，只图上）。
#   False（默认/生产）= 三买/三卖只由结构触发。
SEG_THIRD_FRACTAL_TRIGGER_ENABLED: bool = _get_bool(
    "SEG_THIRD_FRACTAL_TRIGGER_ENABLED", False)

# ---- 笔级信号「暂定生命周期」（2026-09-29 用户拍板，**对齐段系统**）----
# 背景（实测）：笔级买卖点 **100% 都锚在末笔上**，而末笔恒为「未确认（provisional）」
#   ⇒ 笔级信号天生就是「暂定」性质的，但旧实现把它当确认信号推（落库 + 记账），
#     后续锚定笔被重新划分（实测 29.8%）时**不会有任何跟进**（推了就没下文）。
# 目标行为（与段级一致）：
#   · 暂定 → **即时推送**（静默），**不落库、不占确认去重键**；
#   · 该笔被后续确认 → 推「已确认」升级并清暂定槽；
#   · 价格打穿锚定价位 → 推「已作废」；
#   · 锚定笔被重新划分/信号消失 → 推「已撤销（结构否证）」；
#   · 价格回到锚定侧 → 解除封锁，允许同一点**反复取消又建立**。
# ⚠️ **纯推送层语义**：不改变笔/中枢/背驰的划分与判定结果集（只多一个身份字段）。
# ⚠️ 槽位与段级**严格隔离**：笔级用 `bi_buy`/`bi_sell` 独立槽 + `bi_bp` 来源标记，
#    否则会覆盖并误撤段级的暂定点（见 `main._TENT_SIDES_BI`）。
BI_POINT_TENTATIVE_ENABLED: bool = _get_bool("BI_POINT_TENTATIVE_ENABLED", True)
BI_POINT_TENTATIVE_PUSH_ENABLED: bool = _get_bool("BI_POINT_TENTATIVE_PUSH_ENABLED", True)

# ---- 「窗口 / 点」分层（2026-09-22）----
# 背景：背驰段是**窗口**（持续态，由力度比定义），一买/一卖是窗口内的**点**
# （锚定在某个价位上、宣称「此处是转折点」）。两者的失效依据不同：
#   · 窗口：力度追平 / 结构否证 / 换段 —— **破极值不关闭**（创新极值+力度衰竭
#     正是背驰的成立条件）；
#   · 点：价格越过它锚定的价位 —— 这才是「破极值⇒作废」的正确落点。
#
# SEG_POINT_PUSH_ENABLED：点触发 / 点作废是否推送。用户 2026-09-22 拍板
#   「只推点触发 + 点作废、窗口只上图不推送」→ **默认开**。
#   ⚠️ 它只影响「点」（一买/一卖）与段级买卖点的暂定推送；窗口事件
#   （seg_win_*）**刻意不挂任何推送通道**，改这里也不会让窗口开始推送。
#   置 0 可一键回到「段级买卖点暂定不推送」的旧行为。
SEG_POINT_PUSH_ENABLED: bool = _get_bool("SEG_POINT_PUSH_ENABLED", True)

# SEG_POINT_REQUIRE_EXTREME_SEG：买卖点只允许「极值成段」（末笔创本段极值）作锚定段。
#   口径（2026-10-16 用户拍板）：**产出时判定**（非极值期间不产出新点；已产出的点不受
#   身份翻转影响，不撤销不抹除）；非极值段仍参与背驰力度比较（进入段/参照段不门控）。
#   ⚠️ 默认 False（保持现状）；对拍评审通过后置 1 启用，改后须重启监控/图表服务。
SEG_POINT_REQUIRE_EXTREME_SEG: bool = _get_bool("SEG_POINT_REQUIRE_EXTREME_SEG", False)

# SEG_POINT_BREAK_TOL_PCT：点作废的越界容差（%）。用户 2026-09-22 选**零容差**——
#   即只要价格越过锚定价位（买点看新低、卖点看新高）就判作废。容差仅作防抖余地。
SEG_POINT_BREAK_TOL_PCT: float = _get_float("SEG_POINT_BREAK_TOL_PCT", 0.0)

# SEG_POINT_STALE_BARS：**越界信号的「新鲜度」门槛**（2026-09-28 用户口径）。
#   用户原话：「不是不再推『注定要撤』的信号 —— 如果这个信号距离当下时间不超过两根
#   预警周期的K线（≤2），则可补推送。」
#   ⇒ 只对**暂定信号**生效，且仅在它**已越界**（锚定价被越过）时判断：
#        · 距现在 ≤ 本值 根该周期K线 → **照常登记 + 推送**（新鲜的，可能只是插针）
#        · 距现在 >  本值 根           → **不登记、不推送**（过期；推了下一轮必被撤销）
#   单位＝该品种自身周期（4h 的 2 根 = 8 小时；15m 的 2 根 = 30 分钟）。
#   **0 = 关闭该门槛**，回到"一律推"的旧行为（显式可回退）。
#   🔴 **适用范围＝段级六类买卖点「同等」拦截**（用户 2026-10-03 拍板，O-10）：
#       seg_buy1/2/3 + seg_sell1/2/3 一律适用，**不设类型豁免**。
#       曾被讨论过的「三类点豁免」（理由：三类点锚在回试不破 ZG 的低点，价格在 ZG
#       附近穿越是常态，用「越界即注定要撤」的尺子可能误杀）**已被用户否决**。
#       ⇒ 拦截条件里**不得**出现 point_type 白名单；
#         反向锁见 `tests/test_seg_point_staleness.py::test_gate_condition_has_no_type_exemption`。
SEG_POINT_STALE_BARS: int = _get_int("SEG_POINT_STALE_BARS", 2)

# SEG_POINT_MAX_AGE_BARS：**暂定点超龄静默**（2026-10-10 用户报障修复，方案 B）。
#   与 SEG_POINT_STALE_BARS 的分工（两者互补，不是替代）：
#     · STALE_BARS   —— 只拦「**已越界**（锚定价被反向越过）**且**过期」的点；
#     · MAX_AGE_BARS —— **不看是否越界**，只按「信号根到当下的时间距离」拦。
#   为什么必须补后者（实测）：
#     一/二/三类**卖点**的信号价天然**高于**当前价（背驰点已过、价格回落）。
#     回落过程中价格**永远不会升破锚定价** ⇒ STALE_BARS 的「已越界」前提永不成立
#     ⇒ 实测 BTCUSDT 4h 段一卖于 2026-10-05 19:11 触发后，**5 天内每 4h 收盘都重推
#     一次**（累计 29 次），到 10-10 20:00 仍在推「信号价 86999.11 / 当前价 82879.71」
#     （相差 4.74%）。用户报障原话：「为什么会差这么远」。
#   ⇒ 暂定点距其**信号根**（段端点 end_dt，与图上标记落点同源）超过本值根该周期K线时，
#      **不登记、不推送**。已确认信号、图表渲染、去重状态一律不受影响（只砍推送噪音）。
#   单位＝该品种自身周期（4h 的 6 根 = 24 小时；15m 的 6 根 = 90 分钟）。
#   0 = 关闭该门槛（回到「一律推」的旧行为，显式可回退）。
#   🔴 适用范围＝段级六类买卖点**同等**拦截，不设 point_type 白名单（同 STALE_BARS 纪律）。
SEG_POINT_MAX_AGE_BARS: int = _get_int("SEG_POINT_MAX_AGE_BARS", 6)

# SEG_TENT_SAME_ANCHOR_MERGE：**族内同锚定段的暂定事件合并**（2026-10-10 报障修复，方案 A）。
#   现象：BTCUSDT 4h 的「段顶背驰」(seg_top, 价 87220.0) 与「段一卖」(seg_sell1,
#   价 86999.11) 是**同一事件**的两条链路（窗口门控点关系），共用同一个暂定槽位，
#   却对同一锚定段给出**不同的端点价位** ⇒ tent_key 的价位段不同 ⇒ 每轮 4h 收盘
#   两条链路互相判「结构否证/端点重锚（stale）」，各补发一次撤销、各重建一次
#   —— 实测每轮固定产生「撤销 A→建 A→撤销 B→建 B」四条噪音。
#   ⇒ 开关打开时：若新旧事件的**锚定段相同**（族规范键 `side:anchor` 相等）且
#      **价位相对差 ≤ SEG_TENT_REANCHOR_TOL_PCT**，判定为「同一事件的呈现切换」：
#        · **不补发撤销**（`_tent_retract_stale` 直接返回 None）；
#        · **不重复推送**（`_tent_register` 返回 fresh=False，且**不顶替**槽位）。
#      槽位保持**首次登记**的价位（锚定价不动）⇒ 后续累计漂移一旦超过容差，
#      仍会正常「撤旧推新」——规则②（端点重锚应撤旧推新）语义完整保留。
#   置 0 可一键回退到旧的「价位一变即撤旧推新」行为。
SEG_TENT_SAME_ANCHOR_MERGE: bool = _get_bool("SEG_TENT_SAME_ANCHOR_MERGE", True)

# SEG_TENT_REANCHOR_TOL_PCT：上位合并的**价位容差**（%）。相对差 = |新价-锚价|/锚价×100。
#   默认 0.5 —— 实测两条链路的端点口径差约 0.25%（87220.0 vs 86999.11），0.5 足以覆盖；
#   而末段真延伸出的显著新端点（>0.5%）仍会触发「撤旧推新」，保住规则②的语义。
SEG_TENT_REANCHOR_TOL_PCT: float = _get_float("SEG_TENT_REANCHOR_TOL_PCT", 0.5)

# ── 去重状态跨重启持久化（2026-10-02，六维度审查 M-3 / 阶段 1.1）──────────────
# `MonitorContext` 的去重容器此前 100% 只在内存 ⇒ 重启后归零，同一事件重新产出
# （10-01～10-02 实测 4 次）。这里把它落到 `runtime/dedup/*.json`。
# ⚠️ 失败一律降级为「不回填」：去重归零只会重复推送，绝不会漏推 —— 方向必须偏向后者。
DEDUP_STATE_ENABLED: bool = _get_int("DEDUP_STATE_ENABLED", 1) != 0
# 快照最长可回填的年龄（小时）。超过则按空状态启动。
# 0 = 永不因年龄失效（只受文件是否存在影响）。
DEDUP_STATE_MAX_AGE_HOURS: float = float(
    os.getenv("DEDUP_STATE_MAX_AGE_HOURS", "168") or 168)

# DEDUP_TENTATIVE_MAX_AGE_HOURS：暂定槽位（`tentative_live`）的**存盘最长保留年龄**（小时）。
#   2026-10-17 幽灵撤销修复：暂定点是「当下结构」的产物，锚点过旧的槽位在磁盘里毫无价值
#   —— 实测快照存着 10 天前的锚点，重启回填后第一轮检测必然判「已撤销」，批量推取消
#   （用户报障「一打开监控系统就收到一堆取消预警」）。
#   本值只影响**存盘过滤**（`dedup_state.snapshot`），不影响运行期槽位；<=0 表示不过滤。
#   ⚠️ 重启**不回填**暂定槽位（A，见 `dedup_state.restore`），故本值只用于清理磁盘残留。
DEDUP_TENTATIVE_MAX_AGE_HOURS: float = float(
    os.getenv("DEDUP_TENTATIVE_MAX_AGE_HOURS", "24") or 24)

# ALERT_STARTUP_BASELINE：**启动基线**（2026-10-17 用户口径「摒弃历史信号」）。
#   True（默认）= 启动时把**已经存在**的当下信号（笔/段背驰、笔/段买卖点、补全点）
#   记入去重状态，**不推送**（只记账，不落库、不碰图表）；启动后**新收盘** K 线
#   产生的新锚点不在基线里 ⇒ 正常推送（这就是"包含监控开启瞬间"）。
#   ⚠️ **暂定（provisional）信号不进基线**（用户 2026-10-17「刚确认的也推」）：
#      启动时是暂定、启动后确认（同一锚点）时，走「暂定→确认」升级并推送。
#   False = 旧行为（启动后可能把历史累积的当下信号补推一遍）。
ALERT_STARTUP_BASELINE: bool = _get_bool("ALERT_STARTUP_BASELINE", True)

# ALERT_STARTUP_QUIET_SECONDS：**启动静默期**（2026-11-09 用户报障「要么不推、要么一下好多条」）。
#   进程启动/模式切换后，磁盘/引擎里已存在的**暂定**信号往往同时好几个；启动基线
#   按旧口径不记录暂定点 ⇒ 心跳会立刻把它们全部推出去，表现为一次 4~6 条。
#   本值 >0 时：启动后的前 N 秒内，**暂定**点/背驰只跳过推送与登记（不产生暂定槽位），
#   不落库不记账；等它们后续被确认时仍会正常推「已确认」，不会漏掉真信号。
#   0 = 关闭静默（恢复旧行为）。
ALERT_STARTUP_QUIET_SECONDS: int = _get_int("ALERT_STARTUP_QUIET_SECONDS", 180)

# ── 笔段共振（2026-09-29 用户拍板口径）──────────────────────────────────────
# 「笔段共振」= **同一张图**（同 symbol+interval）上，**段级信号**与**笔级信号**
#   在时间上紧邻、且**方向相同**。级别语义上这是「本级别（段） vs 次级别代理（笔）」
#   的同向 —— 正是缠论里最有价值的那类共振。两侧都取本图的信号（用户口径，非跨周期）。
# 判定窗口 `BI_SEG_RESONANCE_BARS`（默认 5 根）：
#   · 段级信号触发根 与 最近一次笔级信号触发根 相距 ≤ 本值 → 参与判定
#   · 同向 → `sync`（笔段共振；按**强确认**处理：暂定也正常响铃）
#   · 反向 → `conflict`（方向冲突；**仅警示、不抑制推送** —— 两条都是真实信号）
# 实测依据（`_scratch/probe_bi_seg_sync.py`，11 组合 8800 根）：
#   严格同根仅 **1 例**、±5 根内同向 **4 例**、±5 根内反向 **5 例**（反向反而不少）；
#   段级天然滞后于笔级，两者多数相隔 >8 根（同向 <-8:12 / >8:24）⇒ 窗口不宜再放大。
BI_SEG_RESONANCE_ENABLED: bool = _get_bool("BI_SEG_RESONANCE_ENABLED", True)
BI_SEG_RESONANCE_BARS: int = _get_int("BI_SEG_RESONANCE_BARS", 5)

# SEG_DIV_PUSH_ENABLED：段背驰（seg_top/seg_bot）是否推送。**默认关**。
# 理由：窗口/点分层后「段背驰」就是**窗口**，用户 2026-09-22 拍板「窗口只上图不推送」。
# 生产配置（SEG_MODE=race + SEG_TENTATIVE_ENABLED=1）下离开段恒为未确认 → 走暂定分支、
# 本开关根本不参与；但在 feature_seq / 关暂定等配置下离开段可为已确认 → 会走到这条
# 确认推送路径，届时必须受本开关约束，否则「窗口不推送」形同虚设。
# 置 1 可恢复旧的「确认段背驰推送」行为。
SEG_DIV_PUSH_ENABLED: bool = _get_bool("SEG_DIV_PUSH_ENABLED", False)

# ---- 参数任意可调（2026-09-17）：把原先"藏在代码里的下限"全部搬到这里 ----
# 背景：片区阈值/过滤值原本有两个人为下限——`compute()` 见 thr<=0 直接返回空结果、
_WARNED_ONCE: set[str] = set()


def _warn_once(key: str, msg: str, *args) -> None:
    """参数越界只告警一次——这些解析函数每根K线都会被调用，刷屏会埋掉真报错。"""
    if key in _WARNED_ONCE:
        return
    _WARNED_ONCE.add(key)
    from logger import get_logger
    get_logger("config").warning(msg, *args)


def macd_periods() -> tuple[int, int, int]:
    """全局 MACD 的 (fast, slow, signal)，夹到 ≥1。

    EMA 长度为 0 在数学上无定义，且引擎里
    `2.0 / (period + 1)` 在 period=-1 时直接 ZeroDivisionError —— 一处非法配置会让
    **全部标的**的引擎构造失败。故在读取侧就夹住，避免单点崩溃扩散成全线停摆。
    """
    fast = int(MACD_FAST or 1)
    slow = int(MACD_SLOW or 1)
    signal = int(MACD_SIGNAL or 1)
    if fast < 1 or slow < 1 or signal < 1:
        _warn_once("macd", "MACD_FAST/SLOW/SIGNAL 必须 ≥1（EMA 长度无 0 定义，"
                           "且 period=-1 会让 2.0/(period+1) 除零），"
                           "已夹到 1：当前 fast=%s slow=%s signal=%s",
                   fast, slow, signal)
        fast, slow, signal = max(1, fast), max(1, slow), max(1, signal)
    return fast, slow, signal


# ---------------------------------------------------------------- 告警
ALERT_COOLDOWN_SECONDS: int = _get_int("ALERT_COOLDOWN_SECONDS", 3600)

# ---------------------------------------------------------------- 微信监控告警
# 企业微信群机器人 Webhook：服务运行监控的第二推送通道（区别于 Telegram 信号推送）。
# 获取方式：企业微信建群 → 群设置 → 添加「群机器人」→ 复制 webhook URL（含 key=）。
# 留空则禁用微信健康告警（仅记日志，不推送）。
WECOM_WEBHOOK_URL: str = os.getenv("WECOM_WEBHOOK_URL", "").strip()
# 健康检查阈值与规则（由 main.py 心跳线程定期采集并判触发）
HEALTH_CPU_THRESHOLD: float = _get_float("HEALTH_CPU_THRESHOLD", 80.0)   # CPU 使用率 % 阈值
HEALTH_CPU_CONSECUTIVE: int = _get_int("HEALTH_CPU_CONSECUTIVE", 2)      # 连续超阈值次数才告警
HEALTH_MEM_MB_THRESHOLD: float = _get_float("HEALTH_MEM_MB_THRESHOLD", 1024.0)  # 内存 RSS MB 阈值
HEALTH_MEM_CONSECUTIVE: int = _get_int("HEALTH_MEM_CONSECUTIVE", 2)      # 连续超阈值次数才告警
HEALTH_ALERT_COOLDOWN: int = _get_int("HEALTH_ALERT_COOLDOWN", 1800)     # 告警冷却秒数（默认 30 分钟）
# 定期存活汇总（可选）：每 N 个心跳周期推一次「系统正常运行」摘要，0=关闭
HEALTH_SUMMARY_EVERY: int = _get_int("HEALTH_SUMMARY_EVERY", 0)

# 买点信号窗口（对齐通达信选股 COUNT(信号,20)）：最近 N 根K线内出现的买点都算有效。
# 实时监控用「当根触发 + 同一笔去重」，此窗口用于 --scan 回放统计口径。
BUY_SIGNAL_WINDOW: int = _get_int("BUY_SIGNAL_WINDOW", 20)

# ---------------------------------------------------------------- 钉钉预警通道（2026-09-11）
# 钉钉群自定义机器人 webhook：买卖点/背驰预警的**并行独立通道**，
# 与 Telegram 同时推送、互不影响（配了 URL 即启用；留空则该通道静默禁用，
# 只记一次日志，绝不影响 Telegram 与 webhook 通道）。
# 获取：钉钉群 → 群设置 → 机器人 → 添加「自定义」机器人 → 复制 Webhook。
# ⚠️ URL 里的 access_token 即凭据，只放 .env，禁止写进源码或提交仓库。
DINGTALK_WEBHOOK_URL: str = os.getenv("DINGTALK_WEBHOOK_URL", "").strip()
# 机器人安全设置若选「加签」，把 SEC 开头的密钥填这里；
# 选「IP 白名单」或「自定义关键词」则留空（留空=不做签名，零副作用）。
DINGTALK_SECRET: str = os.getenv("DINGTALK_SECRET", "").strip()
# 机器人安全设置若选「自定义关键词」，把那个词填这里：发送时若正文不含它，
# 会自动补到首行（否则钉钉以 errcode=310000「关键词不匹配」拒收）。
# 选 IP 白名单或加签时留空即可。
DINGTALK_KEYWORD: str = os.getenv("DINGTALK_KEYWORD", "").strip()

# ---------------------------------------------------------------- 手机本地通知（2026-11-07）
# 目标：在 Android 手机上跑本项目时，不走钉钉/Telegram，直接弹**系统通知栏**
# （像闹钟/微信那样带横幅 + 提示音）。用户口径："只需要走本机的通知栏"。
#
# 链路：
#   main.py 告警 → notifier.send_termux_notification() 写队列 JSON
#     → Termux 侧 notify_bridge.sh 轮询 → termux-notification 弹系统通知
#
# 为什么不在 proot Ubuntu 里直接 subprocess 调 termux-notification：
#   proot 与 Termux 宿主是两套 rootfs，直接调依赖 bind mount 与 $PREFIX 环境，
#   脆弱且无现场可查；文件队列跨边界零依赖，队列积压即桥接死活的观测点。
#
# 默认 False = 零行为变化（PC 上不写队列、不产生任何文件）。
TERMUX_NOTIFY_ENABLED: bool = _get_bool("TERMUX_NOTIFY_ENABLED", False)
# 队列目录：**proot Ubuntu 内视角**的路径。部署脚本把它 bind mount 到
# Termux 的 ~/chanlun-bridge/notify，桥接脚本在 Termux 侧读同一份文件。
TERMUX_NOTIFY_DIR: str = (
    os.getenv("TERMUX_NOTIFY_DIR", "").strip() or "/opt/chanlun-bridge/notify")
# 点击通知后打开哪个页面（面板默认 8512）。留空 = 点击仅清除通知。
TERMUX_NOTIFY_OPEN_URL: str = (
    os.getenv("TERMUX_NOTIFY_OPEN_URL", "").strip() or "http://127.0.0.1:8512")
# 队列积压上限：桥接脚本没跑时（Termux 被杀）避免无限写盘；超出丢弃**最旧**的。
TERMUX_NOTIFY_MAX_QUEUE: int = _get_int("TERMUX_NOTIFY_MAX_QUEUE", 200)


# ---------------------------------------------------------------- Telegram
# Bot Token / Chat ID 仅从环境变量读取，缺省为空。
# 源码不再内联任何 Token（密钥入源码一旦外流即泄露凭证）。
# 留空时「信息推送」与「价格预警」自动降级为「不推送」，绝不抛异常中断主流程。
#
# 🔴 `TELEGRAM_ENABLED`（2026-10-01 用户口径）：**默认关闭**。
# 背景：本机 Telegram 需走 `TELEGRAM_PROXY`（本地代理），代理未开时每次推送都会
# 连打三轮 `httpx.ConnectError` 再落一条 ERROR —— 纯噪音，而**钉钉通道一直正常**。
# 用户明确：「默认关闭 telegram 的信息通知开关，保留钉钉」。
#
# ⚠️ 作用范围＝**默认通道**（`token is None` 的实例，即 main 的信号推送）。
#   显式传 token 的调用方（面板手动测试推送 / 价格预警自发配置 / verify 自检）
#   **不受本开关影响** —— 那是用户主动触发的行为，不是"自动信息通知"。
# 恢复方式：`.env` 置 `TELEGRAM_ENABLED=1` 并**重启进程**。
TELEGRAM_ENABLED: bool = _get_bool("TELEGRAM_ENABLED", False)
TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# P2-7：代理拆成两条独立通道，不再共用一条 `or` 链。
# 原实现把 TELEGRAM_PROXY 放在 HTTP_PROXY 取值链的第一位，导致「只配了 Telegram
# 代理」时币安 REST 请求也被强行走它——变量名说 Telegram，实际影响全局。
DATA_PROXY: str
# 数据源代理：.env 里**显式配置**的 HTTP_PROXY 优先（显式留空 = 免代理直连），
# 仅当 .env 完全没写 HTTP_PROXY 时才回落系统环境变量。
# 修复：此前用 os.getenv(...) 的 or 链，.env 里 HTTP_PROXY= 留空会被系统注入的
# HTTPS_PROXY（如 Clash/沙箱全局代理）接走，导致「免代理直连」实际仍走代理。
_env_http_proxy = _env_vals.get("HTTP_PROXY")
if _env_http_proxy is None:
    DATA_PROXY = (
        os.getenv("HTTP_PROXY", "")
        or os.getenv("http_proxy", "")
        or os.getenv("HTTPS_PROXY", "")
        or os.getenv("https_proxy", "")
    ).strip()
else:
    DATA_PROXY = _env_http_proxy.strip()
# 数据源（币安 REST / WebSocket）用；兼容既有调用方 config.HTTP_PROXY
HTTP_PROXY: str = DATA_PROXY
# 推送（Telegram）用；未单独配置时回退到数据源代理
TELEGRAM_PROXY: str = os.getenv("TELEGRAM_PROXY", "").strip() or DATA_PROXY


def http_proxies() -> dict:
    """全项目**唯一**的 requests 代理字典构造入口（P1-D，2026-09-17 审计修复）。

    此前代理策略散成 4 份：
      1. `data_feed._proxies()`（有正确实现，无代理时返回显式 None 禁用）；
      2. `notifier._post_json()`（**完全不传 proxies** → 走 requests 的 trust_env，
         被系统环境变量里的代理劫持，与数据源行为不一致）；
      3. `alert.py` 的 `TELEGRAM_PROXY`（httpx 专用，语义不同，保留）；
      4. `data_feed` 的 WS 代理（websockets 库，语义不同，保留）。
    第 1、2 份都是 requests，理应同策略。这里提为唯一实现。

    ⚠️ 无代理时必须返回 `{"http": None, "https": None}` 而**不是** None：
    requests 的 trust_env 会在 proxies=None 时自动从系统环境变量（如 Clash 全局
    代理注入的 HTTPS_PROXY）捡代理，把「免代理直连」静默劫持成走代理（实测复现）。
    """
    if HTTP_PROXY:
        return {"http": HTTP_PROXY, "https": HTTP_PROXY}
    return {"http": None, "https": None}

# ---------------------------------------------------------------- 运行
HEARTBEAT_SECONDS: int = _get_int("HEARTBEAT_SECONDS", 300)
# 后台运行监测：监控进程心跳超过该秒数未刷新，面板判定为「失联/已停止」
MONITOR_STALE_SECONDS: int = _get_int("MONITOR_STALE_SECONDS", 900)  # 默认 15 分钟
# 实时存活指示：监控进程每 LIVENESS_PING_SECONDS 刷新一次心跳时间戳，
# 面板据此用 ALIVE_STALE_SECONDS（远小于 MONITOR_STALE_SECONDS）在秒级粒度判断
# 「系统是否仍活跃」，让顶部状态条持续跳动、随时确认进程存活（独立于 5 分钟对账心跳）。
LIVENESS_PING_SECONDS: int = _get_int("LIVENESS_PING_SECONDS", 10)
ALIVE_STALE_SECONDS: int = _get_int("ALIVE_STALE_SECONDS", 30)  # 3 个 ping 周期
# WATCHDOG_SUSPEND_SECONDS / MONITOR_SUSPEND_SECONDS（2026-11-20 R81）：
#   用「wall clock 与 monotonic 的推进差」检测**整个环境被挂起**（安卓休眠/内存回收）。
#   实测 2026-11-20 01:42–06:46 冻结 5h04m：所有进程日志空白、看门狗也被冻住。
#   检测到后：看门狗记事件 + 告警 + 写 resume 标记；监控进程下个心跳**强制对账**。
WATCHDOG_SUSPEND_SECONDS: int = _get_int("WATCHDOG_SUSPEND_SECONDS", 120)
MONITOR_SUSPEND_SECONDS: int = _get_int("MONITOR_SUSPEND_SECONDS", 120)
# P2-22：看门狗自身心跳的失联阈值（秒）。看门狗默认 15s 轮询一次，90s ≈ 6 个周期，
# 面板据此点亮/熄灭「看门狗」指示灯（看门狗死掉时监控进程可能仍正常，须单独可见）。
WATCHDOG_STALE_SECONDS: int = _get_int("WATCHDOG_STALE_SECONDS", 90)
# 心跳「异常古老」阈值（秒）：last_heartbeat 超过该值，视为历史残留/测试污染而非
# 「刚崩溃的进程」，看门狗据此跳过、不误报重启（默认 7 天）。
STALE_HEARTBEAT_MAX_SECONDS: int = _get_int("STALE_HEARTBEAT_MAX_SECONDS", 604800)
WS_IDLE_TIMEOUT: int = _get_int("WS_IDLE_TIMEOUT", 180)      # 超时未收消息判定掉线
WS_MAX_LIFETIME: int = _get_int("WS_MAX_LIFETIME", 82800)    # 23小时主动重连
WS_RECONNECT_DELAY: int = _get_int("WS_RECONNECT_DELAY", 5)  # 重连基础间隔（秒）
# 这些周期同时连主/备两个 WS 端点，先到先喂（逗号分隔；留空关闭）
WS_REDUNDANT_INTERVALS: str = os.getenv("WS_REDUNDANT_INTERVALS", "5m,15m").strip()

# 断线自动重连（增强）：指数退避 + 上限 + 降级
WS_RECONNECT_MAX_DELAY: int = _get_int("WS_RECONNECT_MAX_DELAY", 60)   # 退避上限（秒）
WS_RECONNECT_MAX_ATTEMPTS: int = _get_int("WS_RECONNECT_MAX_ATTEMPTS", 0)  # 0=无限重试
# 连续重连失败超过该次数后，降级为 REST 轮询兜底（仍每 WS_RECONNECT_DELAY*退避 拉一次历史）
# P1-7：默认由 10 降为 3。原值配合指数退避（封顶 60s）意味着 WS 断开后要
# **约 10 分钟**才开始 REST 补数，期间收盘的K线只能等 5 分钟一次的心跳对账，
# 大概率漏信号。降到 3 后兜底窗口约 1 分钟内。
WS_REST_FALLBACK_AFTER: int = _get_int("WS_REST_FALLBACK_AFTER", 3)
# P2-23：原散落在 data_feed 热路径的魔法数字上提，便于运维调参与审阅。
WS_PING_INTERVAL: int = _get_int("WS_PING_INTERVAL", 20)      # WS 心跳 ping 间隔（秒）
WS_PING_TIMEOUT: int = _get_int("WS_PING_TIMEOUT", 10)        # 无 pong 判超时（秒）
WS_WATCHDOG_INTERVAL: int = _get_int("WS_WATCHDOG_INTERVAL", 30)  # 连接健康巡检间隔（秒）
# 指数退避的指数封顶（2^n 的 n 上限），避免退避过长
WS_BACKOFF_EXP_CAP: int = _get_int("WS_BACKOFF_EXP_CAP", 6)

# ---------------------------------------------------------------- 数据源模式（方案 D，2026-11-12）
# 背景：本机网络上 fstream 的 @kline 推送长期静默（连接成功但无消息），原路径靠
# 「闲置 180s → 判死 → REST 补K线 → 重连」空转，信号最坏延迟 180s。
# DATA_FEED_MODE=ws    ：币安 WebSocket 实时订阅（原行为，默认）
# DATA_FEED_MODE=sched ：按K线收盘时刻用 REST 定时拉取（对齐 UTC 周期边界，
#   收盘 + close_safety_margin + SCHED_FETCH_DELAY_MS 后取数），不再重连空转。
DATA_FEED_MODE: str = (os.getenv("DATA_FEED_MODE", "ws") or "").strip().lower() or "ws"
# sched 模式：收盘后额外等待（毫秒），与 close_safety_margin_ms 共同决定取数时刻
SCHED_FETCH_DELAY_MS: int = _get_int("SCHED_FETCH_DELAY_MS", 2000)
# sched 模式：单次取数失败的重试间隔（秒）/次数；失败不丢根，下个收盘时刻按缺口补齐
SCHED_FETCH_RETRY_SECONDS: int = _get_int("SCHED_FETCH_RETRY_SECONDS", 5)
SCHED_FETCH_MAX_RETRIES: int = _get_int("SCHED_FETCH_MAX_RETRIES", 2)

# ---- JIT（Just-in-Time 准时抓取，2026-11-12）----
# 方案 D 原来「收盘 + 安全边界(5s) + 延迟(2s)」才取数（≈收盘后 7s）。JIT 改为：
# 收盘后 ~250ms 就拉，用「服务器时间 + K线 closeTime」判断是否收盘，没收盘每 150ms
# 重试（最多 2.5s），把兜底延迟压到 ~0.5–1.5s。仍保留 CLOSE_SAFETY_MARGIN_MS 供
# 旧路径/其他调用方使用，JIT 路径单独用 JIT_CLOSE_TOLERANCE_MS 判收盘。
JIT_FETCH_DELAY_MS: int = _get_int("JIT_FETCH_DELAY_MS", 250)
JIT_CLOSE_TOLERANCE_MS: int = _get_int("JIT_CLOSE_TOLERANCE_MS", 150)
JIT_RETRY_INTERVAL_MS: int = _get_int("JIT_RETRY_INTERVAL_MS", 150)
JIT_MAX_WAIT_MS: int = _get_int("JIT_MAX_WAIT_MS", 2500)
# 混合模式（hybrid）：币安 WS 标的收盘后的宽限期（毫秒）。WS 正常时收盘帧通常
# 0.2~1s 内到达；若 JIT 在 250ms 就抢先 REST 拉取，会在每个收盘边界对全部标的
# 发起一批 2~8s 的 REST 请求，反而拖慢 WS 和信号。宽限期内先等 WS，宽限期后
# 仍未喂到才用 REST 兜底。跨所（OKX）标的没有 WS，仍按 JIT_FETCH_DELAY_MS 立即拉。
JIT_WS_GRACE_MS: int = _get_int("JIT_WS_GRACE_MS", 1500)
CLOCK_REFRESH_SECONDS: int = _get_int("CLOCK_REFRESH_SECONDS", 600)

# ---- 跨交易所 K线数据源（第 3 点，2026-11-12）----
# 背景：币安期货 fapi 在本机网络被 451、fstream 静默；OKX 有同一批标的的 USDT 永续
# （SOXLUSDT/KORUUSDT/ZHONGJIUSDT 等），REST 实测可达。这里按「币安风格符号 →
# OKX instId」做映射，命中的标的 K 线一律从 OKX 拉（与币安现货监控并存）。
# 映射可用 CROSS_EXCHANGE_SYMBOLS 覆盖（JSON 字符串，值为空表示不启用该符号）。
CROSS_EXCHANGE_ENABLED: bool = _get_bool("CROSS_EXCHANGE_ENABLED", True)
OKX_REST_URL: str = os.getenv("OKX_REST_URL", "https://www.okx.com").rstrip("/")
OKX_KEEPALIVE_SECONDS: int = _get_int("OKX_KEEPALIVE_SECONDS", 30)
_CROSS_EXCHANGE_DEFAULT = (
    '{"SOXLUSDT":"SOXL-USDT-SWAP",'
    '"KORUUSDT":"KORU-USDT-SWAP",'
    '"ZHONGJIUSDT":"ZHONGJI-USDT-SWAP"}'
)


def _parse_cross_map(raw: str) -> dict[str, str]:
    """解析 CROSS_EXCHANGE_SYMBOLS（JSON），非法值退化为空表而不是启动失败。"""
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            return {}
        return {str(k).strip().upper(): str(v).strip()
                for k, v in data.items() if str(v).strip()}
    except Exception:  # noqa: BLE001
        return {}


CROSS_EXCHANGE_SYMBOLS: dict[str, str] = _parse_cross_map(
    os.getenv("CROSS_EXCHANGE_SYMBOLS", _CROSS_EXCHANGE_DEFAULT))

# ---- OKX 期货全市场通道（2026-11-12 扩展，第 3 点）----
# 目标：不止 3 个写死标的，而是能列出/拉取 OKX 全部 USDT 永续（~528 个 live）。
# OKX_FULL_MARKET=1（默认）：自动解析任意 OKX USDT 永续标的；现货模式下只有
#   「币安现货不存在」的标的会动态路由到 OKX（BTCUSDT 等仍走币安现货，避免价格口径突变）。
# OKX_FUTURES_MARKET=1（默认关）：把 OKX 当作**期货全市场数据源**——标的列表/24h成交额/
#   K线全部走 OKX（含 BTCUSDT 等），适合「只做 OKX 期货」的部署；切换前请调整监控清单
#   （币安现货专属标的如 BABABUSDT 在 OKX 不存在）。
OKX_FULL_MARKET: bool = _get_bool("OKX_FULL_MARKET", True)
OKX_FUTURES_MARKET: bool = _get_bool("OKX_FUTURES_MARKET", False)
OKX_INSTRUMENTS_TTL: int = _get_int("OKX_INSTRUMENTS_TTL", 1800)
# OKX_INSTRUMENTS_FAIL_TTL（2026-11-20 R79，日志审计）：
#   OKX 不可达时 `/api/v5/public/instruments` 每次都要等 15s 超时再回退快照；
#   实测 293 次失败 + 626 次换源告警，每次取数都被拖慢 8~15s。
#   失败后本值秒内不再重试网络，直接用快照（0 = 关闭退避）。
OKX_INSTRUMENTS_FAIL_TTL: int = _get_int("OKX_INSTRUMENTS_FAIL_TTL", 120)
# 快照 universe 键（与币安快照分开存，互不覆盖）
OKX_UNIVERSE_KEY: str = "okx_usdt_perp"

# ---- 多源行情自动换源（2026-11-12）----
# 主源（币安 vision / OKX）失败时，按标的优先级尝试 Gate/Bitget/KuCoin/HTX 等免费公开源。
# MULTI_SOURCE_ENABLED=0 即完全回到原双源行为（无新增请求）。
MULTI_SOURCE_ENABLED: bool = _get_bool("MULTI_SOURCE_ENABLED", True)
MULTI_SOURCE_FAIL_COOLDOWN: int = _get_int("MULTI_SOURCE_FAIL_COOLDOWN", 120)
# MULTI_SOURCE_PRIMARY_SKIP_SECONDS（2026-11-20 R79，日志审计）：
#   某标的在主源（binance / okx）失败后，本值秒内**直接走备用源**，不再先等主源超时。
#   实测 KORU/SOXL/ZHONGJI 每次取数都先打 OKX 再超时 8~15s（626 次换源、293 次列表失败）。
#   0 = 关闭该负缓存（回到每次都先试主源）。
#   ⚠️ 备用源也失败时**立即清除**该缓存并回退尝试主源，避免把"临时故障"变成永久绕过。
MULTI_SOURCE_PRIMARY_SKIP_SECONDS: int = _get_int(
    "MULTI_SOURCE_PRIMARY_SKIP_SECONDS", 900)
# R84：负缓存是否持久化到 runtime/primary_skip.json（进程重启后仍生效，
# 避免冷启动重新为已知不可用主源的标的付超时）。
MULTI_SOURCE_PRIMARY_SKIP_PERSIST: bool = _get_bool(
    "MULTI_SOURCE_PRIMARY_SKIP_PERSIST", True)
# R84：币安现货 exchangeInfo 失败退避（秒）。失败时每次路由判定都要等 20s 超时。
BINANCE_SPOT_FAIL_TTL: int = _get_int("BINANCE_SPOT_FAIL_TTL", 120)
MULTI_SOURCE_MAX_COOLDOWN: int = _get_int("MULTI_SOURCE_MAX_COOLDOWN", 900)
MULTI_SOURCE_CROSS_CHECK: bool = _get_bool("MULTI_SOURCE_CROSS_CHECK", True)
MULTI_SOURCE_CROSS_CHECK_SECONDS: int = _get_int("MULTI_SOURCE_CROSS_CHECK_SECONDS", 600)
MULTI_SOURCE_CROSS_DEVIATION: float = _get_float("MULTI_SOURCE_CROSS_DEVIATION", 0.005)


def _parse_priority_map(raw: str) -> dict[str, list[str]]:
    """解析 MULTI_SOURCE_PRIORITY（JSON：{"*": [...], "BTCUSDT": [...]}）。"""
    try:
        data = json.loads(raw or "{}")
        if not isinstance(data, dict):
            return {}
        out: dict[str, list[str]] = {}
        for k, v in data.items():
            if isinstance(v, (list, tuple)) and v:
                key = "*" if str(k).strip() == "*" else str(k).strip().upper()
                out[key] = [str(x).strip().lower() for x in v if str(x).strip()]
        return out
    except Exception:  # noqa: BLE001
        return {}


MULTI_SOURCE_PRIORITY: dict[str, list[str]] = _parse_priority_map(
    os.getenv("MULTI_SOURCE_PRIORITY", "").strip())

# TLS：默认严格校验证书。仅当自签代理等调试场景才置 1，启动时会打醒目告警。
# （原实现无条件 ssl.CERT_NONE，等于向链路中间人敞开——可注入假K线制造假信号）
WS_SKIP_TLS_VERIFY: bool = _get_bool("WS_SKIP_TLS_VERIFY", False)

# 断流 / 缺口自愈（原 P0-1：断线期间收盘的K线会永久丢失且无任何提示）
# 最后一根K线滞后超过 N 个周期即判定断流并告警
STALE_BAR_MULTIPLIER: float = _get_float("STALE_BAR_MULTIPLIER", 2.0)
# 滞后超过 N 个周期则不再逐根补齐，直接全量重建引擎（避免结构被污染）
RESYNC_REBUILD_MULTIPLIER: float = _get_float("RESYNC_REBUILD_MULTIPLIER", 5.0)
# 单次对账最多补齐多少根；超过说明缺口太大，交给全量重建
MAX_REPAIR_BARS: int = _get_int("MAX_REPAIR_BARS", 200)
# K线收盘安全边界（毫秒）：防本机时钟偏快时把尚未收盘的K线当成已收盘吃进引擎
# （吃进去后，WS 送来的同 dt 正式收盘价会被判为"重复"丢弃，该K线价格就永久错了）。
# L7：由 data_feed 模块内写死的常量上提为可配置项，便于按部署环境调整；
# 实际取值还会按周期收紧，见 data_feed.close_safety_margin_ms()。
CLOSE_SAFETY_MARGIN_MS: int = _get_int("CLOSE_SAFETY_MARGIN_MS", 5000)

# ---------------------------------------------------------------- K线异常值校验（验收 F3）
# 背景（2026-09-29 代码级验收）：`data_feed.convert_to_raw_bars` 此前只捕获**类型转换**
# 异常，价格 0 / 负价 / NaN / high<low / 成交量为负 一律照收。NaN 尤其危险 ——
# float("nan") 能静默通过转换，之后所有比较恒为 False，会让笔/中枢/背驰判定**悄悄失真**
# 且不报错（NaN 污染是"无声失败"，比崩掉更难排查）。
# 默认**丢弃**明确非法的行（这些取值在任何市场都不可能合法），并记诊断日志。
DATA_BAR_VALIDATE: bool = _get_bool("DATA_BAR_VALIDATE", True)
# 只告警不丢弃（灰度/排查用）：置 1 后非法行照常进入引擎，仅 warning。
DATA_BAR_VALIDATE_LOG_ONLY: bool = _get_bool("DATA_BAR_VALIDATE_LOG_ONLY", False)
# ---------------------------------------------------------------- K线时序缺口检测（验收 F4）
# 引擎 `update()` 此前**不校验 dt 连续性**：断流期间的K线被静默拼成"连续"序列，
# 缺口完全不可见（后面几根会被当成相邻周期，笔/段/MACD 全部基于错误的时间轴）。
# 检测是**纯可观测性**，不改变任何判定行为。
DATA_GAP_DETECT: bool = _get_bool("DATA_GAP_DETECT", True)
# 缺口达到几根才记 WARNING（默认 1 = 任何缺口都记）；小于该值只记 debug。
DATA_GAP_LOG_MIN_BARS: int = _get_int("DATA_GAP_LOG_MIN_BARS", 1)

# ---------------------------------------------------------------- 路径解析（后台服务化）
# 审计/方案 2026-09-16：`LOG_DIR="logs"` 与 `DB_PATH="data/monitor.db"` 原先都是
# **相对当前工作目录**的，于是「用哪个 cwd 拉起进程」决定了日志与库落在哪。
# 实测：从别的目录启动时 `storage._db_path()` 仍返回 `data\monitor.db`
#      → 会在那个目录**新建一个空库**，而不是用项目里已有的库。
# 对前台手工运行（cwd=项目目录）无感，但对「计划任务 / 服务 / systemd」是致命的：
# Windows 计划任务的默认 cwd 是 C:\Windows\System32，会在那里建 data/logs 或直接失败。
# 现统一：**相对路径一律相对 BASE_DIR 解析**；绝对路径（含测试注入的临时库）原样保留。
def _resolve_under_base(path: str) -> str:
    """相对路径 → 相对 BASE_DIR；绝对路径原样返回。"""
    return path if os.path.isabs(path) else os.path.join(BASE_DIR, path)


# 日志目录与库路径（相对 BASE_DIR）
LOG_DIR: str = _resolve_under_base(os.getenv("LOG_DIR", "logs"))
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

# ---------------------------------------------------------------- 数据持久化
# 监控进程写入、可视化面板读取的 SQLite 路径
DB_PATH: str = _resolve_under_base(
    os.getenv("DB_PATH", os.path.join("data", "monitor.db")))

# 标的列表快照：exchangeInfo 拉取失败（断网/无代理）时的离线兜底，避免
# 「拉取失败只剩一个交易对」。每次成功拉取后覆盖写入。
# 同样按 BASE_DIR 解析（与 SYMBOL_ALIASES 一致），保证后台常驻时能找到同一份快照。
SYMBOL_SNAPSHOT: str = _resolve_under_base(os.getenv(
    "SYMBOL_SNAPSHOT", os.path.join("data", "symbols_snapshot.json")))
# 面板标的列表缓存时长（秒）：列表变化很慢，默认 6 小时；面板可手动「↻ 刷新」。
SYMBOL_LIST_TTL_SECONDS: int = _get_int("SYMBOL_LIST_TTL_SECONDS", 21600)

# 标的中文/简称词表（关键字检索的第二索引层，币安接口不提供中文名）。
# 随仓库发布、可直接追加条目；也可整份换成自己的文件。相对路径按项目根解析，
# 这样从任意工作目录启动面板/监控都能找到同一份词表。
SYMBOL_ALIASES: str = os.path.join(
    BASE_DIR,
    os.getenv("SYMBOL_ALIASES", "").strip()
    or os.path.join("resources", "symbol_aliases.json"),
)

# 面板「自选」（storage.watchlist）最多多少个，默认 50；<=0 表示不限。
# 只影响搜索框留空时的那段候选列表长度（自选排在热门前面），与计算/推送无关。
WATCHLIST_MAX: int = _get_int("WATCHLIST_MAX", 50)

# 24h 成交额表（`ticker/24hr` 一次拉全市场）的缓存时长（秒），默认 600＝10 分钟；
# <=0 关闭该层。只用于两件事：搜索结果**同分级并列时**按成交额降序破平手、
# 以及搜索框留空时把「最活跃的前 50 个」当兜底。**不参与任何信号计算与推送判定**。
# 该请求权重高（全市场一次），故：单进程共享缓存、只试一次不重试、失败沿用上一张表。
TURNOVER_TTL_SECONDS: int = _get_int("TURNOVER_TTL_SECONDS", 600)

# 信号保留策略（P2-8）：signals 表只增不删，长期运行会持续膨胀。
# 每次进程启动做一次清理，保留最近 N 条；<=0 表示不清理。
SIGNAL_RETENTION: int = _get_int("SIGNAL_RETENTION", 5000)

# 审计保留策略（审计 S2-2，2026-09-16）：audit_log 此前**只增不删且无索引**，
# 长期运行无限膨胀、面板「运维」按 action 过滤时全表扫。
# 保留最近 N 条（<=0 表示不清理），与 signals 同风格、同周期清理。
AUDIT_RETENTION: int = _get_int("AUDIT_RETENTION", 2000)


# I1（2026-09-11）：废弃环境变量键告警。
# .env / docker-compose / CI 里可能仍残留已删除的旋钮，用户照着调却不生效。
# validate_config() 启动时检查并打 WARNING，提示清理。
_DEPRECATED_KEYS: dict[str, str] = {
    "AREA_MODE": "已废弃，力度口径固定为「只统计与段方向相同的柱」，本键不再生效",
    "AREA_DECAY_RATIO": "已废弃，由 DIV_AREA_RATIO 取代（语义从一次性衰竭改为背驰段持续状态阈值）",
}


def _warn_deprecated_env() -> list[str]:
    """检查环境变量中是否残留已废弃的键，返回警告列表。"""
    warns: list[str] = []
    for key, msg in _DEPRECATED_KEYS.items():
        if key in os.environ:
            warns.append(f"★ 环境变量 {key} 已废弃：{msg}（当前值将被忽略，请从 .env / compose 中删除）")
    return warns


def validate_config() -> list[str]:
    """校验配置，返回警告列表；配置致命错误直接抛出 ValueError。

    - 周期不支持 / REST 域名缺失 → 致命
    - Telegram 未配置或 Token 格式非法 → 仅警告（推送自动禁用）
    - 废弃环境变量键残留 → 仅警告（I1，2026-09-11）
    """
    warnings: list[str] = []

    # I1：先检查废弃键，让用户在启动日志里就能看到清理提示
    warnings.extend(_warn_deprecated_env())

    if WS_SKIP_TLS_VERIFY:
        warnings.append(
            "★ WS_SKIP_TLS_VERIFY=1：WebSocket 已关闭 TLS 证书校验，"
            "存在中间人注入假行情的风险，仅供调试，请勿用于生产"
        )

    # 全局 MACD 周期：<1 会让引擎的 2.0/(period+1) 除零，构造期即崩全部标的。
    # 读取侧 macd_periods() 会夹到 1，这里只负责把「配置写错了」说出来。
    if MACD_FAST < 1 or MACD_SLOW < 1 or MACD_SIGNAL < 1:
        warnings.append(
            f"★ MACD_FAST/SLOW/SIGNAL={MACD_FAST}/{MACD_SLOW}/{MACD_SIGNAL} 含 <1 的值，"
            "已夹到 1（EMA 长度无 0 定义）；请修正 .env 后重启"
        )
    if MACD_FAST >= MACD_SLOW:
        warnings.append(
            f"MACD_FAST({MACD_FAST}) ≥ MACD_SLOW({MACD_SLOW})，DIF 将恒为非正值，"
            "背驰判定会显著失真；常规应 fast < slow"
        )

    if INTERVAL not in SUPPORTED_INTERVALS:
        raise ValueError(
            f"不支持的K线周期: {INTERVAL}，可选值: {', '.join(SUPPORTED_INTERVALS)}"
        )
    if not BINANCE_REST_URL:
        raise ValueError("BINANCE_REST_URL 未配置")
    if MARKET_TYPE not in ("spot", "futures"):
        raise ValueError(f"MARKET_TYPE 非法: {MARKET_TYPE}，可选 spot / futures")
    if SEG_STRUCT_ENDPOINT_MODE not in SEG_STRUCT_ENDPOINT_MODES:
        warnings.append(
            f"SEG_STRUCT_ENDPOINT_MODE={SEG_STRUCT_ENDPOINT_MODE!r} 无法识别"
            f"（可选 {', '.join(SEG_STRUCT_ENDPOINT_MODES)}），已按 tail 处理")
    if SYMBOL_UNIVERSE not in VALID_UNIVERSES:
        raise ValueError(
            f"SYMBOL_UNIVERSE 非法: {SYMBOL_UNIVERSE}，"
            f"可选 {', '.join(VALID_UNIVERSES)}"
        )
    if ALERT_SCOPE not in ("auto", "strict"):
        warnings.append(
            f"ALERT_SCOPE 值 {ALERT_SCOPE!r} 无法识别（可选 auto / strict），"
            "已按 auto 处理：监控列表会并入预警品种范围"
        )
    if SYMBOL_UNIVERSE != "auto":
        # universe 优先级高于 MARKET_TYPE（端点由检索域派生），两者不一致时给出提示
        if universe_is_perp() and MARKET_TYPE != "futures":
            warnings.append(
                f"SYMBOL_UNIVERSE={SYMBOL_UNIVERSE} 为永续域，REST/WS 将走合约端点"
                f"（已覆盖 MARKET_TYPE={MARKET_TYPE}）"
            )
        elif not universe_is_perp() and MARKET_TYPE == "futures":
            warnings.append(
                f"SYMBOL_UNIVERSE={SYMBOL_UNIVERSE} 为现货域，REST/WS 将走现货端点"
                f"（已覆盖 MARKET_TYPE={MARKET_TYPE}）"
            )
    if not SYMBOL:
        raise ValueError("SYMBOL 未配置")

    if is_alltick():
        if not ALLTICK_API_TOKEN:
            raise ValueError("DATA_PROVIDER=alltick 但 ALLTICK_API_TOKEN 未配置")
        if INTERVAL not in ALLTICK_INTERVAL_TO_TYPE:
            raise ValueError(
                f"AllTick 不支持K线周期 {INTERVAL}，可选: "
                f"{', '.join(sorted(ALLTICK_INTERVAL_TO_TYPE))}"
            )

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        warnings.append("Telegram 未配置（token 或 chat_id 为空），推送功能已禁用")
    elif ":" not in TELEGRAM_BOT_TOKEN:
        warnings.append(
            "Telegram Bot Token 格式非法（应形如 123456789:AAHxxx，缺少冒号），推送可能失败"
        )

    # P1-3（2026-09-19 段系统审计）：SEG_* 此前完全无启动期校验，而
    # derive_segments/derive_segment_zs 对非法值是**运行期 raise**——
    # chart.py 有 try 兜住、main.py 有 safe_call 兜住，结果是段体系
    # 整套**静默失效**，只在日志里一行 warning。拼错一个字母
    # （SEG_MODE=featureseq）即触发。对照 MACD_FAST/INTERVAL 均有
    # 启动校验，这里补齐；只警告不 raise（段体系默认关闭，不该让
    # 笔级用户因没用的旋钮非法而拒启动）。
    if SEG_MIN_BI < 3:
        warnings.append(
            f"SEG_MIN_BI={SEG_MIN_BI} 低于硬下限 3（65 课），"
            "derive_segments 会直接抛 ValueError、段体系静默失效；"
            "请改回 >=3 后重启"
        )
    if SEG_ZS_MIN_SEG < 3:
        warnings.append(
            f"SEG_ZS_MIN_SEG={SEG_ZS_MIN_SEG} 低于硬下限 3（第17课·走势中枢定义："
            "「至少三个连续次级别走势类型的重叠部分」；"
            "注：第20课讲的是扩张/GG-DD 与第三类买点定理，不是本门槛的出处），"
            "derive_segment_zs 会直接抛 ValueError、段中枢全部消失；"
            "请改回 >=3 后重启"
        )
    # ⚠️ 合法值以 config.SEG_MODES 为单一来源（2026-09-21 收敛），
    # segment.derive_segments 引用同一元组，不再各自维护。
    # 此前白名单漏 "race"，使**合法配置**被误报为"段体系静默失效"。
    # 文案本身对"真正未知的值"是准确的：segment.derive_segments 确实会 raise ValueError。
    if SEG_MODE not in SEG_MODES:
        warnings.append(
            f"SEG_MODE={SEG_MODE!r} 无法识别（可选 {' / '.join(SEG_MODES)}），"
            "derive_segments 会抛 ValueError、段体系静默失效；请修正拼写"
        )
    # 2026-09-26：段买卖点触发档位。引擎按 `== "reversed_bi"` 分流 ——
    # **拼错会让它静默变成"更早"的那一档**（因为任何非 "reversed_bi" 的值都会放行），
    # 所以这里必须报出来，不能只靠默认值兜底。
    if SEG_BP_TRIGGER not in SEG_BP_TRIGGERS:
        warnings.append(
            f"SEG_BP_TRIGGER={SEG_BP_TRIGGER!r} 无法识别"
            f"（可选 {' / '.join(SEG_BP_TRIGGERS)}）——引擎会按"
            f"『段一成型即触发（更早、撤销更多）』运行；请修正拼写或改回 "
            f"'reversed_bi'"
        )
    # 2026-09-26：段点标记横坐标口径。消费方按 `== "price"` 走旧回贴分支，
    # **拼错会静默退回 "end"（用户口径）** —— 与上一档同理，必须报出来。
    if CHART_SEG_MARK_AT not in CHART_SEG_MARK_ATS:
        warnings.append(
            f"CHART_SEG_MARK_AT={CHART_SEG_MARK_AT!r} 无法识别"
            f"（可选 {' / '.join(CHART_SEG_MARK_ATS)}）——图表会按"
            f"『标记落在段的结束时刻』运行；请修正拼写或改回 'price'"
        )
    if SEG_DIV_AREA_RATIO <= 0:
        warnings.append(
        f"SEG_DIV_AREA_RATIO={SEG_DIV_AREA_RATIO} <= 0：面积比恒 >=0，"
        "段背驰永远不会成立（等效关闭段背驰推送）；常规取 0.6~1.0"
    )
        # 2026-09-27：段端点口径（tail/extreme）。拼错会静默退回 **tail（新口径）**，
    # 而这一档的影响面最大（段线末端 / 段点落点 / 段点价位 / 中枢读值全变）——
    # 与上两档同理，必须报出来而不是靠默认值兜底。
    if SEG_ENDPOINT_MODE not in SEG_ENDPOINT_MODES:
        warnings.append(
            f"SEG_ENDPOINT_MODE={SEG_ENDPOINT_MODE!r} 无法识别"
            f"（可选 {' / '.join(SEG_ENDPOINT_MODES)}）——段端点将按"
            f"『末笔（虚拟笔）终点』运行；请修正拼写或改回 'extreme'"
        )
    if SEG_TREND_MIN_ZS < 1:
        warnings.append(
            f"SEG_TREND_MIN_ZS={SEG_TREND_MIN_ZS} < 1，段趋势背驰级别判定"
            "将失真；建议 >=2（至少两个依次同向中枢）"
        )
    if SEG_ZS_UPGRADE_AT < SEG_ZS_MIN_SEG:
        warnings.append(
            f"SEG_ZS_UPGRADE_AT={SEG_ZS_UPGRADE_AT} 小于成枢段数 "
            f"SEG_ZS_MIN_SEG={SEG_ZS_MIN_SEG}，中枢延伸升级永远不会触发"
        )
    if SYS_SEGMENT_ENABLED and not SYS_CHANLUN_ENABLED:
        warnings.append(
            "SYS_SEGMENT_ENABLED=1 但 SYS_CHANLUN_ENABLED=0：段体系依赖"
            "笔结构将级联停用（配置合法但段体系实际不产出，勿误判故障）"
        )

    return warnings


def set_env_value(key: str, value: str) -> bool:
    """改写 .env 中某个 KEY=value 行（不存在则追加），返回是否成功。

    定位项目根目录的 .env；写入后立即对**已运行**的监控进程无效，
    必须重启 python main.py 才会重新读取。面板「背驰灵敏度」等控件用它落盘，
    消除「滑块调了但实际不生效」的假控件问题。
    """
    env_path = os.path.join(BASE_DIR, ".env")
    lines: list[str] = []
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            lines = f.readlines()
    found = False
    for i, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            lines[i] = f"{key}={value}\n"
            found = True
            break
    if not found:
        lines.append(f"{key}={value}\n")
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines)
    return True


def masked(value: str, keep: int = 6) -> str:
    """用于日志脱敏展示。"""
    if not value:
        return "<空>"
    if len(value) <= keep:
        return "*" * len(value)
    return value[:keep] + "*" * (len(value) - keep)


# 日志里可能带出凭据的三处：① 完整 URL（钉钉/企微/飞书机器人的 access_token 在 query，
# Telegram 的 bot token 在 path）；② **只有路径+query** 的片段——requests 的异常正是这种
# 形态（`Max retries exceeded with url: /robot/send?access_token=…`，host 在
# `HTTPSConnectionPool(host=…)` 里），只按 http(s):// 匹配会整段漏掉；③ 裸参数对。
# 所以凡是要 `logger.xxx("%s", exc)` 的地方都必须先过 scrub_urls()。
_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_QUERY_PAIR_RE = re.compile(
    r"(?i)\b(access_token|token|api_key|apikey|key|secret|signature|sig|password)"
    r"\s*=\s*([^\s&,;'\"]+)")
_TG_BOT_RE = re.compile(r"(?i)\bbot(\d{5,}):([0-9A-Za-z\-_]{6,})")
_AMP = chr(38)          # '&'，避免在 f-string 里写转义


def mask_url(url: str) -> str:
    """URL 脱敏：保留 `scheme://host/path`，query 隐去（只报参数个数）。"""
    try:
        parts = urllib.parse.urlsplit(str(url))
    except ValueError:
        return "<url 已隐去>"
    if not parts.netloc:
        return str(url)
    query = parts.query or parts.fragment
    tail = f"?已隐去{len(query.split(_AMP))}项参数" if query else ""
    path = parts.path
    if "telegram" in parts.netloc and "/bot" in path:
        path = _TG_BOT_RE.sub(r"bot\1:[token已隐去]", path)
    # 2026-09-18（全栈审查 P1-7）：netloc 里的 `user:pass@` 是**凭据**，此前原样保留
    # —— 配了带认证代理的用户，口令会经 `cli status` / 面板页 / 日志明文外泄。
    netloc = parts.netloc
    if parts.username or parts.password:
        host = parts.hostname or ""
        if ":" in host:            # IPv6 字面量需保留方括号
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        netloc = f"***@{host}"
    return f"{parts.scheme}://{netloc}{path}{tail}"


def scrub_urls(text: object) -> str:
    """把消息/异常里可能带凭据的部分全部脱敏后返回字符串。"""
    out = _URL_RE.sub(lambda m: mask_url(m.group(0)), str(text))
    out = _TG_BOT_RE.sub(lambda m: f"bot{m.group(1)}:[token已隐去]", out)
    return _QUERY_PAIR_RE.sub(lambda m: f"{m.group(1)}=[已隐去]", out)


def parse_monitor_symbols(raw: str | None = None) -> list[str]:
    """解析监控交易对列表（逗号分隔），去重去空并统一大写。

    传入空串 / None 时回退到 config.SYMBOL（单标的兜底）。
    结果受 MAX_MONITOR_SYMBOLS 截断。
    """
    src = (raw if raw is not None else MONITOR_SYMBOLS).strip()
    if not src:
        syms = [SYMBOL]
    else:
        seen: list[str] = []
        for s in src.split(","):
            s = s.strip().upper()
            if s and s not in seen:
                seen.append(s)
        syms = seen or [SYMBOL]
    return syms[:MAX_MONITOR_SYMBOLS]


# ---------------------------------------------------------------- 背驰前置宽松档（task-14，2026-11-13）
def loose_div_preset() -> dict[str, object]:
    """背驰宽松档组合（纯函数，便于单测；**默认不应用**，见 PREREQ_LOOSE_DIV）。"""
    return {
        "TREND_CRITERION": "box",
        "SEG_SEG_BREAK_USE_GGDD": False,
        "SEG_SEG_REF_ALL_DIRS": False,
        "TREND_GATE_ENABLED": False,
    }


if PREREQ_LOOSE_DIV:
    # 只改本进程内存中的模块属性（不写 .env、不改代码默认）——供 A/B 与临时排障。
    for _k, _v in loose_div_preset().items():
        globals()[_k] = _v
    _warn_once(
        "PREREQ_LOOSE_DIV",
        "PREREQ_LOOSE_DIV=1：已启用背驰宽松档 %s（默认不启用；是否切默认须 Lead/用户拍板）",
        loose_div_preset(),
    )
