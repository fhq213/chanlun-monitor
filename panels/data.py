"""数据加载层（T3-1，从 web.py 抽出）。

包含：交易对列表、实时价、共享只读K线缓存（C3）、面板引擎重建（C3）。
所有 @st.cache_* 装饰的函数在模块级定义，Streamlit 缓存按函数全局生效，
移到本模块不影响缓存语义。
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta, timezone

import streamlit as st

import config
import segment_points  # 点作废判据的单一来源（纯函数模块，无导入环）
from data_feed import (
    SymbolInfo,
    convert_to_raw_bars,
    drop_unclosed,
    fetch_klines,
    fetch_symbol_infos,
)
from error_handling import FAILURES
from intervals import interval_seconds
from logger import get_logger
from panels.state import RESET_REASON_DATA

logger = get_logger("panels.data")

# ---- 段级历史回放（2026-10-02 抽到纯模块 `segpoint_replay`）----
# 原先 `_anchor_still_live` / `_SEG_REPLAY_WARMUP` / `_replay_seg_point_history`
# 定义在本文件里，而本文件**模块级 import streamlit** ⇒ chartapi（依赖锁不含
# streamlit）只要碰它们就 500。**原样重导出**这三个名字，既有调用点与测试无需改动。
from segpoint_replay import (  # noqa: F401  纯重导出（兼容既有 from panels.data import ...）
    _SEG_REPLAY_WARMUP,
    _anchor_still_live,
    _replay_seg_point_history,
)

# 窗口行「历时 XhYm」的读侧正则（与 main._track_seg_window 的写侧格式成对出现，
# 改动任一侧必须同步；tests/test_seg_window_bands.py 锁死这对约定）。
_SEG_WIN_DUR_RE = re.compile(r"历时\s*(\d+)h(\d+)m")

# 热门交易对（无搜索词时的快捷列表，贴近主流交易软件的自选/热门区）
# DEFAULT_SYMBOL 置顶（用户要求的默认交易对），即便币安暂未上市也会兜底回退。
HOT_SYMBOLS = [
    config.DEFAULT_SYMBOL, "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT",
    "XRPUSDT", "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT",
]


@st.cache_data(ttl=config.SYMBOL_LIST_TTL_SECONDS, show_spinner="加载交易对列表…")
def load_symbol_infos(universe: str | None = None) -> list[SymbolInfo]:
    """按检索域（SYMBOL_UNIVERSE）拉取标的结构化列表，供键盘精灵检索与精度校验。

    列表变化很慢（币安每天新增/下架数量有限），故缓存 ttl 默认 6 小时
    （SYMBOL_LIST_TTL_SECONDS）；网络完全失败时 data_feed 会回退到上次成功
    的快照（data/symbols_snapshot.json），避免「断网只剩一个交易对」。
    缓存键含 universe：切换检索域自动失效，不会拿到上一个市场的列表。

    注意：返回 list[SymbolInfo]（frozen dataclass，可被 Streamlit 安全哈希）。
    """
    u = config.SYMBOL_UNIVERSE if universe is None else universe
    try:
        infos = fetch_symbol_infos(universe=u)
        if infos:
            FAILURES.record_success("symbol_list")
            return infos
        logger.warning("交易对列表为空（universe=%s，网络失败且无快照），回退当前标的", u)
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("symbol_list", exc)
        logger.warning("交易对列表拉取失败: %s", exc)
    return [SymbolInfo(symbol=config.SYMBOL)]


def load_symbols() -> list[str]:
    """标的代码升序列表（兼容旧调用方；检索请用 load_symbol_infos 拿结构化字段）。"""
    return [i.symbol for i in load_symbol_infos()]


def refresh_symbol_list() -> None:
    """清空标的列表缓存，强制下次渲染重新拉取（面板「↻ 刷新列表」按钮）。"""
    load_symbol_infos.clear()


# ================================================================ S2-5（2026-09-16）
# 修复「ttl 形参不生效」。
#
# 原实现：`@st.cache_data(ttl=30)` + 形参 `ttl: int = 30`。
# `st.cache_data` 的过期时间由**装饰器**固定，形参只参与缓存键 →
# 调用方传 ttl=5 既不会让它 5 秒过期，反而把缓存键污染成两份；
# 于是 refresh_secs=5 时「最新价」最坏仍要 30 秒才更新。
#
# 现改为手写进程级 TTL 缓存：**形参真正决定过期时间**。
# 只缓存成功结果 —— 失败/空结果不写缓存，下一次立刻重试（此前失败态会粘住 30s）。
_live_cache: dict[tuple, tuple[float, object]] = {}
_live_cache_lock = threading.Lock()


def _ttl_cached(label: str, key: tuple, ttl: float, produce):
    """进程级 TTL 缓存：命中直接返回；未命中调用 produce 并在成功时写入。"""
    now = time.monotonic()
    with _live_cache_lock:
        hit = _live_cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    try:
        val = produce()
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure(label, exc)
        logger.debug("%s 拉取失败（不缓存失败态，下次立即重试）: %s", label, exc)
        return None
    FAILURES.record_success(label)
    if val:
        with _live_cache_lock:
            _live_cache[key] = (now, val)
    return val


def invalidate_live_cache() -> None:
    """作废实时价/实时K线的 TTL 缓存（面板「🔄 立即刷新」用）。

    S2-5（2026-09-16）：这两个函数原先靠 `st.cache_data` 装饰器提供 `.clear()`，
    改为手写 TTL 缓存后需显式提供等价入口（方法名保留语义：清空=下次必重拉）。
    """
    with _live_cache_lock:
        _live_cache.clear()


def fetch_live_price(symbol: str, interval: str, ttl: int = 30) -> float | None:
    """轻量拉取最新价：只拉 1 根K线，用于头部指标快速刷新。

    与K线缓存（get_shared_bars，ttl=45s）解耦：那边负责缠论结构，这里定期拉
    一根K线让「最新价」指标保持新鲜，避免为了一个数字重建整个引擎。

    P2-10：原 ttl=15 而默认刷新间隔是 30s——缓存永不命中却每次都要走一遍
    过期判断，等于无效缓存。改为与刷新间隔对齐（由调用方传入）。

    S2-5（2026-09-16）：`ttl` 形参现在**真正生效**（原被 st.cache_data 的
    装饰器 ttl 覆盖，形参只污染缓存键）。故本函数不再叠一层 st.cache_data。

    I5/H2（2026-09-11）：失败记入 FAILURES["live_price"]，供面板数据源角标展示。
    """
    def _fetch() -> float | None:
        klines = fetch_klines(symbol, interval, 1, timeout=10, retries=3)
        return float(klines[-1][4]) if klines else None

    val = _ttl_cached("live_price", ("price", symbol, interval), ttl, _fetch)
    return val if isinstance(val, float) else None


# ================================================================ C3（2026-09-11）
# 面板引擎隔离：修掉「共享可变引擎」导致的信号污染。
#
# 原实现（已废弃）：
#   @st.cache_resource load_engine 返回**跨会话共享**的 ChanlunEngine；
#   refresh_engine 原地 engine.update()；check_buy_point 写 buy1_fired 锁。
#   后果：① 多标签页同看一标的时信号互相污染；② 同一会话首次渲染消费掉
#   buy1_fired 锁后，刷新一下买点就消失（「刷新买点就没了」）。
#
# 新实现：
#   get_shared_bars  —— @st.cache_resource 缓存**只读 RawBar 列表**（不可变，
#                       跨会话共享引用安全）；网络往返每 ttl 一次，非每渲染。
#   load_panel_engine —— 每渲染从共享 bars **重建全新引擎**（~10ms），
#                       buy1_fired/sell1_fired 恒 False → 信号稳定显示；
#                       每会话/每渲染独立 → 无跨标签页污染。
#   check_divergence 幂等 + decayed 现场算（引擎文档保证），重建结果与持久引擎一致。
#   监控进程 main.py 的持久引擎 + 推送去重锁完全不受影响。
#
# K线缓存 ttl：drop_unclosed 已剔除未收盘K线，已收盘序列每 interval 才变一次，
# 无需每渲染拉网络。ttl 固定 45s（兼顾 1m 短周期新鲜度与网络成本），
# 新收盘K线最迟 45s 内可见；实时价新鲜度由 fetch_live_price 单独保证。
_BARS_CACHE_TTL = 45
# 历史信号查询缓存 ttl（秒）—— 见 query_signals_cached()。
_SIGNALS_CACHE_TTL = 15


@st.cache_resource(ttl=_BARS_CACHE_TTL, max_entries=16,
                   show_spinner="加载行情…")
def get_shared_bars(symbol: str, interval: str, limit: int):
    """跨会话共享的**只读**K线缓存（C3）。

    返回 list[RawBar]。RawBar 不可变，多会话共享引用安全；引擎构建每渲染
    单独做（load_panel_engine），不共享可变状态。

    注意：参数名不能带下划线前缀（Streamlit 约定下划线参数不参与缓存键哈希）。
    面板路径用较短 timeout（10s）+ retries（3），避免代理异常时整页长时间转圈。
    """
    from engine_factory import fetch_bars  # 局部导入：避免面板启动即加载重型依赖

    return fetch_bars(symbol, interval, limit, timeout=10, retries=3)




def _break_segment_outside_zs(eng, rec, bar_dt) -> bool | None:
    """打破极值的「新段」是否**从中枢外起步**（用户 2026-09-22 要求①）。

    ⚠️ **2026-09-27 起本函数不再参与产品判定**（用户口径 #1 取消了 `locked` 豁免：
    「锚定段此后创新极值时，已 locked 的段级点作废重报」⇒ 作废只由 `point_broken`
    一把尺子决定，不再需要"区分新段起点在不在中枢内"）。**保留**该函数供历史用例
    （`tests/test_seg_point_break.py`）与外部脚本调用，勿据它推断当前口径。

    这是与「同一段内被打穿」（价格作废）并列的**结构取消**判据，也是**上一轮
    「被新段打穿不算作废」规则的例外**：若打破买/卖点极值的新段，其**起点价不在**
    「锚定段之前最近的段中枢」区间 [zd, zg] 内 → 说明反弹/反抽**从未回到中枢**
    （趋势延续，而非中枢内的反复）→ 该买卖点并未被结构承认，应当**取消**。

    返回：
      True  —— 新段起点确实在中枢之外（取消成立）；
      None/False —— 无法判定（无可参照中枢、还没出现新段、K线不落在新段内）
                   或新段起点在中枢内（＝中枢内反复，不作废）。
    """
    try:
        segs = eng.seg_list
    except Exception:  # noqa: BLE001
        return None
    if not segs:
        return None
    anchor_dt = rec.get("anchor")
    # 1) 定位「打破极值的那一根K线」落在哪一段（＝新段），且该段必须**晚于**锚定段。
    # ⚠️ 以 **K 线**为参照、而不是按锚定段 start_dt 去反查段：段会被端点重锚/规则①
    #    吞并，按标识反查会在真实回放里**全部落空**（实测 27/27 返回 None，
    #    等于该功能从未生效）。按 K 线定位只依赖「锚定段的时间早于新段」这一个弱条件。
    idx = -1
    for i, s in enumerate(segs):
        # ⚠️ 段的**覆盖区间**右端要取「极值端点」与「末笔终点」的**较晚者**：
        #    极值端点可能早于段的真实结束（实测 27/37 个样本两者不同），只用 `end_dt`
        #    会把「落在 end_dt 之后、末笔终点之前」的 K 线误判成"不属于该段"。
        _sdt = getattr(s, "start_dt", None)
        _edt = max([d for d in (getattr(s, "end_dt", None),
                                getattr(s, "end_fx_dt", None)) if d is not None],
                   default=None)
        if _sdt is None or _edt is None:
            continue
        if _sdt <= bar_dt <= _edt:
            if anchor_dt is None or str(_sdt) > str(anchor_dt):
                idx = i
            break
    if idx < 0:
        return None
    # 2) 该新段**之前**最近的段中枢 = 它离开的那个中枢
    try:
        zs = segment_points._zs_before(eng.seg_zs_list, idx)
    except Exception:  # noqa: BLE001
        zs = None
    if zs is None:
        return None
    _sp = float(getattr(segs[idx], "start_px", 0.0) or 0.0)
    return not (float(zs.zd) <= _sp <= float(zs.zg))


def seg_window_bands(sig_rows, live_window: dict | None = None) -> list[dict]:
    """段背驰**窗口**区间带（2026-09-22「窗口 / 点」分层）。

    分层口径：**背驰段＝窗口**（持续态）、一买/一卖＝点。窗口按政策**不推送**，
    所以图上区间带是它唯一的可见出口。

    两路数据合并（当前窗口优先，避免「正在进行的窗口」在图上缺失）：
      1. `live_window` —— 引擎 `seg_window()` 快照：active/opened_at/closed_at/div_type；
      2. `sig_rows`    —— signals 表里的 `seg_win_top` / `seg_win_bot` 行。
         落库口径是**一个窗口一行**（bar_dt = 开启时刻；关闭时同键原地刷新，
         message 里带「历时 XhYm」）——这里按该约定解析关闭时刻。
         `_track_seg_window` 的写侧格式与这里的读侧正则是**同一份约定**，
         改动任一侧必须同步（有回归用例锁定）。

    返回 [{"start", "end"|None, "div_type", "open"}]；end=None 表示仍在窗口内。
    """
    out: list[dict] = []
    seen: set = set()

    def _dt_of(v):
        if isinstance(v, datetime):
            return v
        try:
            return datetime.strptime(str(v), "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None

    if isinstance(live_window, dict):
        _s = live_window.get("opened_at")
        if _s is not None:
            _active = bool(live_window.get("active"))
            _t = ("seg_win_top" if live_window.get("div_type") == "seg_top"
                  else "seg_win_bot")
            out.append({"start": _s,
                        "end": None if _active else live_window.get("closed_at"),
                        "div_type": _t, "open": _active})
            seen.add(_s)

    for r in sig_rows or []:
        _t = str(r.get("div_type") or "")
        if _t not in ("seg_win_top", "seg_win_bot"):
            continue
        _s = _dt_of(r.get("bar_dt"))
        if _s is None or _s in seen:
            continue
        m = _SEG_WIN_DUR_RE.search(str(r.get("message") or ""))
        # 有「历时」= 已关闭；没有 = 该行还是「开启」态（尚未刷新为关闭）
        _e = (_s + timedelta(hours=int(m.group(1)), minutes=int(m.group(2)))
              if m else None)
        out.append({"start": _s, "end": _e, "div_type": _t, "open": _e is None})
        seen.add(_s)
    return out


@st.cache_data(ttl=_SIGNALS_CACHE_TTL, max_entries=32, show_spinner=False)
def query_signals_cached(symbol: str, interval: str, limit: int):
    """历史信号查询的短 ttl 缓存（2026-09-18 全栈审查 P1-3）。

    面板**每次 rerun 都会重查**上千行信号（历史 Tab 1000 行 / 实时监控 300 行），
    而信号由监控进程写入，最快也就每根 K 线收盘变一次。切筛选、动滑块这类交互
    反复打库纯属浪费，且带上千行结果走一遍 DataFrame 构造。

    ttl 取 15s（比 K 线缓存 45s 更严）：既让交互不再重复打库，又保证新信号
    最迟 15s 内可见，不会出现"信号已经推了、表里还没有"。
    """
    import storage  # 局部导入：避免面板数据层与存储层形成导入环

    return storage.query_signals(symbol, interval, limit)


# ================================================== 段级历史买卖点回放（2026-09-21）
# 需求：面板切到哪个周期，就把该周期**计算窗口内**全部历史段级买卖点标在图上。
# 背景：signals 表只存监控进程实时落库的信号（监控何时启动、哪些周期建过引擎，
# 就只有哪些）——面板切到 4h 这类"引擎从未收盘产出过信号"的周期时图上零标记，
# 但引擎其实能算出完整历史（实测 4h 全史 15 个买卖点）。故改为**面板侧回放**：
# 对计算窗口K线逐根 update 引擎，在每个结构变化点调用段级买卖点检查，收集全部
# 历史信号（当下口径：暂定信号在结束分型成型时触发，锚定段端点为标记时刻）。

# 回放预热根数：前 N 根只建引擎不评估（MACD/缠论结构需预热；与实测校准一致）



def seg_point_history_cached(symbol: str, interval: str, bars: list,
                             keep_broken: bool = False) -> list[dict]:
    """段级历史买卖点（回放计算），按 K 线指纹做会话级缓存。

    缓存口径与 build_panel_engine_cached 一致：（末根 dt, 根数）不变则复用
    ——新收盘K线才重算（15m 周期即每 15 分钟一次），缩放/交互零重算。
    ⚠️ 还必须带上 `config.SEG_REPLAY_CACHE_VER`（口径版本）：改回放逻辑而 K 线没变时，
    只按 K 线做的键会继续命中旧结果（2026-09-27 落点冻结实测踩过）。
    段体系或买卖点关闭时直接返回空（零开销）。keep_broken 纳入缓存键（切换即重算）。
    """
    if not (getattr(config, "SYS_SEGMENT_ENABLED", False)
            and getattr(config, "SEG_BP_ENABLED", True)):
        return []
    ver = str(getattr(config, "SEG_REPLAY_CACHE_VER", "v1"))
    fp = (ver, bars[-1].dt, len(bars)) if bars else None
    cache = st.session_state.get("_seg_hist_cache")
    if cache is None:
        cache = {}
        st.session_state["_seg_hist_cache"] = cache
    key = (symbol, interval, bool(keep_broken))
    hit = cache.get(key)
    if hit is not None and hit[0] == fp:
        return hit[1]
    result = _replay_seg_point_history(symbol, interval, bars,
                                       keep_broken=keep_broken)
    cache[key] = (fp, result)
    return result


def load_panel_engine(symbol: str, interval: str, limit: int):
    """每渲染新建面板专用引擎（C3：不跨会话共享、不持久化 mutate）。

    从 get_shared_bars 的只读缓存重建全新 ChanlunEngine。每次调用都是新对象，
    buy1_fired/sell1_fired 锁恒为初始 False，买点/卖点稳定显示。

    I5/H2（2026-09-11）：成功/失败记入 FAILURES["engine_build"]，供数据源角标展示；
    异常仍向上抛，由 status.render_data_error 兜底（不静默降级）。
    """
    from engine_factory import build_engine_from_bars

    try:
        bars = get_shared_bars(symbol, interval, limit)
        engine = build_engine_from_bars(symbol, interval, bars)
    except Exception as exc:  # noqa: BLE001  # 记录后重新抛出，交给错误页兜底
        FAILURES.record_failure("engine_build", exc)
        raise
    FAILURES.record_success("engine_build")
    return engine


def build_panel_engine(symbol: str, interval: str, bars: list):
    """从**已有**K线序列每渲染新建面板引擎（C3 语义不变，只是不经过共享缓存）。

    与 load_panel_engine 的唯一区别：bars 由调用方（K线仓）提供，
    用于「计算与视图解耦」后固定只喂最后 CHART_COMPUTE_BARS 根的场景。
    """
    from engine_factory import build_engine_from_bars

    try:
        engine = build_engine_from_bars(symbol, interval, list(bars))
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("engine_build", exc)
        raise
    FAILURES.record_success("engine_build")
    return engine


def build_panel_engine_cached(symbol: str, interval: str, bars: list):
    """按 K 线指纹缓存的引擎构建：bars 未变时复用上一引擎（P1-2，2026-09-16）。

    实时监控页每 10s fragment 重跑都会 build_panel_engine() 全量重建 CZSC 引擎
    （分型有缓存但 build_engine_from_bars 本身没有），K 线未变时纯浪费 CPU。
    以「最后一根 dt + 根数」为指纹——新收盘 K 线（或口径变化）才重建；
    未收盘 LIVE 蜡烛变化不经过这里（不入仓），指纹自然不变。

    缓存放 session_state（每会话独立、不跨会话串扰），符合 C3 语义；
    手动刷新/切换标的时由 invalidate_panel_engine_cache() 强制失效。
    """
    fp = (bars[-1].dt, len(bars)) if bars else None
    cache = st.session_state.get("_panel_engine_cache")
    if cache is None:
        cache = {}
        st.session_state["_panel_engine_cache"] = cache
    key = (symbol, interval)
    if cache.get(key, (None, None))[0] == fp and fp is not None:
        return cache[key][1]
    engine = build_panel_engine(symbol, interval, list(bars))
    cache[key] = (fp, engine)
    return engine


def invalidate_panel_engine_cache() -> None:
    """清空面板引擎缓存（手动刷新/切换标的时用）。"""
    st.session_state.pop("_panel_engine_cache", None)


# ================================================== K线仓（2026-09-14，P2）
# 「计算与视图解耦」落地：
#   - K线仓保存**视图口径**的全部已加载K线（初始 CHART_COMPUTE_BARS 根，
#     向左缩放自动追加，上限 CHART_MAX_LOAD_BARS）；
#   - 引擎恒定只吃仓里**最后 CHART_COMPUTE_BARS 根**（以「现在」为锚），
#     因此缩放/加载深度改变**不会改变任何信号**；
#   - 更老的历史只用于画K线（视觉背景），不参与缠论计算。
#
# 存 session_state（每会话独立）：K线仓含上万根 RawBar，放全局缓存会跨会话
# 串扰且难以按会话回收；切换交易对/周期时按 key 失效并重新装载。
_EPOCH = datetime(1970, 1, 1)


def _store_key(symbol: str, interval: str) -> str:
    return f"{symbol}|{interval}"


def _dt_to_ms(dt) -> int:
    """naive UTC datetime → 毫秒时间戳（**不能用 timestamp()**，它会按本机时区解释）。"""
    return int((dt - _EPOCH).total_seconds() * 1000)


def _ms_to_dt(ms: int) -> datetime:
    """毫秒时间戳 → naive UTC datetime（与 data_feed.to_utc_datetime 同口径）。"""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)


def get_bar_store(symbol: str, interval: str) -> dict:
    """取（必要时装载）当前标的/周期的K线仓。

    返回 dict：{key, bars, earliest, exhausted}。
    bars 为**已收盘**K线（RawBar，按 dt 升序）；earliest 是仓里最早一根的 dt。
    """
    key = _store_key(symbol, interval)
    store = st.session_state.get("bar_store")
    if isinstance(store, dict) and store.get("key") == key and store.get("bars"):
        return store

    # 首装：直接复用跨会话只读缓存（45s ttl），减少冷启动的网络往返
    try:
        bars = list(get_shared_bars(symbol, interval, config.CHART_COMPUTE_BARS))
    except Exception as exc:  # noqa: BLE001  # 记录后向上抛，由面板错误页兜底
        FAILURES.record_failure("engine_build", exc)
        raise
    store = {
        "key": key,
        "bars": bars,
        "earliest": bars[0].dt,
        "exhausted": False,
    }
    st.session_state["bar_store"] = store
    # 换标的/周期 → 旧的可视区间、发送窗口、复位请求对新数据都无意义，清掉。
    # 2026-09-22：复位标志带原因 'data'（数据仓重装）。前端据此**先试同标的的
    # 会话记忆**再回默认 —— 会话重连/Socket 重连导致仓重装时，用户正看的视窗
    # 不该被顶掉；真换了标的时存储键不同，自然落回默认。
    st.session_state.pop("chart_view", None)
    st.session_state.pop("chart_view_data_end", None)
    st.session_state.pop("render_window", None)
    st.session_state["_reset_pending"] = RESET_REASON_DATA
    return store


def reset_bar_store() -> None:
    """清空K线仓（切换标的/周期、手动刷新时用）。"""
    st.session_state.pop("bar_store", None)
    st.session_state.pop("chart_view", None)


def get_render_window() -> int:
    """**发送窗口**：本次渲染最多把多少根K线发给浏览器（尾部对齐）。

    为什么需要它：为了让 figure 的 `layout.xaxis.range` **永远为空**（视图完全交给
    前端与 uirevision，避免「有 range ↔ 无 range」的属性跳变把视窗顶回 autorange），
    Python 就不再知道用户视窗，也就无法"按视窗裁剪"数据。折中办法是发一个
    **尾部窗口**：初始 `CHART_MAX_RENDER_BARS`(2500) 根，用户向左翻到窗口边缘
    时再按 `CHART_LOAD_STEP_BARS` 逐步扩大（见 chart_bridge._widen_window）。
    """
    n = st.session_state.get("render_window")
    if not n:
        n = int(config.CHART_MAX_RENDER_BARS)
        st.session_state["render_window"] = n
    return int(n)


def set_render_window(n: int) -> None:
    """扩大发送窗口（不会小于 CHART_MAX_RENDER_BARS，也不会超过已加载总量）。"""
    st.session_state["render_window"] = max(int(config.CHART_MAX_RENDER_BARS), int(n))


def reset_render_window() -> None:
    """回到初始发送窗口（切换标的/周期、复位时用）。"""
    st.session_state.pop("render_window", None)


def window_bars(store: dict) -> list:
    """按发送窗口取尾部子集（引擎仍吃 compute_bars，两者互不影响）。"""
    bars = store.get("bars") or []
    n = get_render_window()
    return bars[-n:] if len(bars) > n else bars


def compute_bars(store: dict) -> list:
    """**计算口径**：仓里最后 CHART_COMPUTE_BARS 根 —— 引擎唯一输入。

    无论仓里加载了 2000 还是 20000 根，这里恒返回最后 N 根，
    故信号序列与加载深度无关（回归用例锁死该不变式，见 verify [8]）。
    """
    from engine_factory import compute_window  # 局部导入：纯函数，无面板依赖

    return compute_window(store.get("bars") or [])


def load_older_bars(symbol: str, interval: str) -> int:
    """向左追加更早历史（缩放自动加载 / 「⤒ 加载更早」按钮共用）。

    返回新增根数；0 表示已到顶或达上限（store["exhausted"] 会被置 True）。
    用 fetch_klines(end_time=earliest-1) 做**向前翻页**，不与最新K线重复。
    """
    store = get_bar_store(symbol, interval)
    if store.get("exhausted"):
        return 0
    total = len(store["bars"])
    cap = int(config.CHART_MAX_LOAD_BARS)
    if total >= cap:
        store["exhausted"] = True
        return 0

    want = min(int(config.CHART_LOAD_STEP_BARS), cap - total)
    earliest = store["earliest"]
    end_ms = _dt_to_ms(earliest) - 1

    def _fetch() -> list:
        klines = fetch_klines(symbol, interval, want, end_time=end_ms,
                              timeout=10, retries=2)
        return drop_unclosed(klines, interval=interval)

    # S2-5 / P1-7（2026-09-16）：必须区分「真的到顶」与「这一次请求失败」。
    # 原实现走 safe_call(default=[]) 后只看 `not older` 就置 exhausted=True ——
    # 一次瞬时网络错误就会把左缘加载**永久冻结**（直到切换标的），
    # 用户看到「已是最早历史」但数据源明明还有更早的K线。
    try:
        older = _fetch()
    except Exception as exc:  # noqa: BLE001
        FAILURES.record_failure("load_older", exc)
        logger.warning("向前加载失败，**不**标记为已到顶（贴左缘可重试）: %s", exc)
        return 0
    FAILURES.record_success("load_older")
    if not older:
        store["exhausted"] = True      # 请求成功但数据源确实没有更早的K线
        return 0
    new_bars = [b for b in convert_to_raw_bars(older, symbol, interval)
                if b.dt < earliest]
    if not new_bars:
        store["exhausted"] = True
        return 0
    store["bars"] = new_bars + store["bars"]
    store["earliest"] = new_bars[0].dt
    logger.info("K线仓向前加载 %s %s：+%d 根（合计 %d，最早 %s）",
                symbol, interval, len(new_bars), len(store["bars"]),
                store["earliest"])
    return len(new_bars)


def fetch_live_bars(symbol: str, interval: str, ttl: int = 10) -> list[dict]:
    """实时源：**含未收盘**的最新 N 根K线（P1 实时化）。

    与K线仓（已收盘、喂引擎）完全分离：这里只拉最后 CHART_LIVE_BARS 根，
    权重极低（1 次请求 ≤3 根），**不依赖监控进程是否在跑**。
    返回 [{"dt","open","high","low","close","closed"}...] 升序，最后一根即当前 forming。

    closed 判定：dt + 周期 <= now（与 data_feed.drop_unclosed 同口径，见下）。

    S2-5（2026-09-16）：`ttl` 形参现在真正生效（原被 st.cache_data 装饰器覆盖）。
    """
    n = max(1, int(config.CHART_LIVE_BARS))

    def _fetch() -> list[dict]:
        klines = fetch_klines(symbol, interval, n, timeout=8, retries=1)
        return _pack_live(symbol, interval, klines)

    val = _ttl_cached("live_bars", ("bars", symbol, interval), ttl, _fetch)
    return val if isinstance(val, list) else []


def _pack_live(symbol: str, interval: str, klines: list) -> list[dict]:
    """K线原始数组 → 轻量 dict（含 closed 标记），供图表画 live 蜡烛。"""
    out: list[dict] = []
    if not klines:
        return out
    secs = interval_seconds(interval) or 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for k in klines:
        dt_ = _ms_to_dt(int(k[0]))
        out.append({
            "dt": dt_,
            "open": float(k[1]), "high": float(k[2]),
            "low": float(k[3]), "close": float(k[4]),
            "closed": bool(secs and (dt_ + timedelta(seconds=secs)) <= now),
        })
    return out


def latest_price(symbol: str, interval: str, ttl: int = 10) -> float | None:
    """实时最新价（取 live bars 最后一根收盘价，未收盘即当前价）。"""
    bars = fetch_live_bars(symbol, interval, ttl=ttl)
    return bars[-1]["close"] if bars else None
