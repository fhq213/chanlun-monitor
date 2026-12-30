"""缠论图表渲染（Plotly）。

注意：czsc 1.0.1 为 Rust 重写版，CZSC.to_plotly() / to_echarts() 均只返回
"not implemented in Rust version" 占位字符串，因此这里自行绘制。

配色遵循国内习惯：涨红、跌绿。
"""
from __future__ import annotations

import contextlib
import threading
from collections.abc import Sequence
from datetime import datetime

import plotly.graph_objects as go
from czsc import Direction
from plotly.subplots import make_subplots

import config
import segment_divergence  # 段背驰事件常量（EV_SEG_TOP / LEVEL_TREND …）
import theme as _theme

# 色彩统一收敛到 theme.py（审计 S2-3，2026-09-16）。涨跌主色改经 _theme.up_down(dark)
# 按主题选择（2026-09-21 深色化），故原 UP_COLOR/DOWN_COLOR/FX_*_COLOR 别名已移除；
# 此处仅保留仍需按常量引用的分型描边别名。
FX_TOP_EDGE_COLOR = _theme.FX_TOP_EDGE
FX_BOT_EDGE_COLOR = _theme.FX_BOT_EDGE

# LIVE（未收盘当前K线）配色：与已收盘K线同色系但半透明，一眼区分「进行中」
LIVE_FILL_ALPHA = _theme.LIVE_FILL_ALPHA
LIVE_LINE_COLOR = _theme.LIVE_LINE    # 中性灰边框，避免与涨/跌色混淆


def _rgba(hex_color: str, alpha: float) -> str:
    """#RRGGBB → rgba(r,g,b,alpha)：半透明 LIVE 蜡烛填充用。"""
    return _theme.rgba(hex_color, alpha)


# 「已作废」标记的颜色（2026-09-22 窗口/点分层）：点的锚定价位被价格越过。
# 刻意用中性灰、不参与买卖语义色（红/绿/沙金/雾青…），避免与「仍有效」的点混淆。
_BROKEN_MARKER_COLOR = "#888780"


def _zs_palette(dark: bool) -> dict:
    """中枢配色（2026-09-10 需求一/三：亮边框 + 半透明填充，日/夜双主题可读）。

    实现在 theme.zs_palette（审计 S2-3 收敛），此处保留函数名以兼容既有调用。
    """
    return _theme.zs_palette(dark)


def _seg_palette(dark: bool) -> dict:
    """线段层配色（P2-3：实现收敛到 theme.seg_palette，此处保留别名兼容调用）。"""
    return _theme.seg_palette(dark)


def _seg_zs_palette(dark: bool) -> dict:
    """段中枢配色（P2-3：实现收敛到 theme.seg_zs_palette，此处保留别名兼容调用）。"""
    return _theme.seg_zs_palette(dark)


# Plotly 交互配置：滚轮缩放 x 轴，去掉框选工具。
# ⚠️ doubleClick=False：双击已被「Y轴自适应」自定义交互占用（见 web.py 的
# _Y_ADAPTIVE_JS），原生「双击复位」会让位；复位视图改用 modebar 的 home 按钮。
PLOTLY_CONFIG = {
    "scrollZoom": True,       # 鼠标滚轮缩放
    "displaylogo": False,
    "modeBarButtonsToRemove": ["lasso2d", "select2d"],
    "doubleClick": False,
    # P2-4：窗口缩放图表跟随；高清导出（scale=2）；modebar 悬停才显示
    "responsive": True,
    "displayModeBar": "hover",
    "toImageButtonOptions": {"format": "png", "scale": 2},
}


def _to_dt(value):
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 派生结构缓存（P2-3）
# 缠论引擎每次渲染都重算分型/笔，开销不小；但结构只在出现新K线时变化。
# 以「引擎的内容标识」为键缓存，命中则直接复用，安全且省算力。
#
# P2-1：原实现用 `id(engine)` 作键——id() 在对象被 GC 后会**复用**，
# @st.cache_resource 淘汰旧引擎后新对象可能拿到同一个 id，若 last_dt 也相同
# 就会返回旧引擎的结构，且完全静默（图上笔错位，无任何报错）。
# 改用内容键（symbol/interval/last_dt/bars 长度），并加弱引用兜底回收。
_fractal_cache: dict = {}
_CACHE_MAX = 256

# I11/M3（2026-09-11）：模块级缓存各配一把锁。
# Streamlit 多会话线程并发访问，原 _cache_get 的 get→pop→set（LRU 重排）与
# _cache_put 的 set→evict 都是 check-then-act 复合序列，GIL 只保证单操作原子，
# 多线程交错可能丢键 / KeyError / 淘汰错乱。锁只保护 dict 操作，
# **不**覆盖昂贵的 compute（engine.fractals / build_figure），避免慢路径阻塞。
_fractal_lock = threading.Lock()
_figure_lock = threading.Lock()


def _cache_key(engine) -> tuple:
    return (
        getattr(engine, "symbol", ""),
        getattr(engine, "interval", ""),
        getattr(engine, "last_dt", None),
        len(getattr(engine, "bars", []) or []),
    )


def _cache_get(cache: dict, key, lock: threading.Lock) -> list | None:
    with lock:
        val = cache.get(key)
        if val is not None:
            # LRU：命中后移到末尾
            cache.pop(key, None)
            cache[key] = val
        return val


def _cache_put(cache: dict, key, val, lock: threading.Lock,
               max_items: int = _CACHE_MAX) -> None:
    with lock:
        cache[key] = val
        if len(cache) > max_items:
            cache.pop(next(iter(cache)))


def _cached_fractals(engine) -> list:
    key = _cache_key(engine)
    val = _cache_get(_fractal_cache, key, _fractal_lock)
    if val is None:
        # compute 在锁外（慢路径），算完再持锁写入
        val = list(engine.fractals(None))
        _cache_put(_fractal_cache, key, val, _fractal_lock)
    return val


# ---------------------------------------------------------------- 图级缓存（P0-2）
# 面板默认每 30s 自动刷新一次；同一根K线收盘前引擎内容不变，
# 整图重算纯属浪费。以「引擎内容键 + 全部影响渲染的参数 + 信号指纹」为键，
# 命中则直接复用 Figure（warm 58ms → ~0ms）。
#
# ⚠️ 复用的是同一个 Figure 对象：调用方（st.plotly_chart）只读不改，安全；
# 但**禁止**在拿到返回值后继续 add_trace/update_layout，否则污染缓存。
_figure_cache: dict = {}
_FIG_CACHE_MAX = 32


def _dt_index(dts):
    """返回 查找函数：datetime → K线索引（不在索引上时取首个不早于它的位置）。"""
    import bisect

    idx = {d: i for i, d in enumerate(dts)}

    def _of(dt_):
        i = idx.get(dt_)
        return i if i is not None else bisect.bisect_left(dts, dt_)
    return _of


def dedup_side_markers(pending, idx_of, dedup_bars: int):
    """买卖点标记去重（改进二 2026-09-11）。

    同一类型相邻两个信号间距 < dedup_bars 根K线 → 只画前一个，后一个
    不绘制（解决短时间重启在同一区间重复落标）。**仅影响图表显示**，
    消息推送与此逻辑无关（推送由 main/price_alert 链路决定）。
    dedup_bars<=0 → 不去重。
    """
    if not pending:
        return []
    out = sorted(pending, key=lambda t: t[0])
    if dedup_bars <= 0:
        return out
    kept, last = [], {}
    for item in out:
        dt_, price, stype = item[:3]
        i = idx_of(dt_)
        j = last.get(stype)
        if j is not None and 0 <= i - j < dedup_bars:
            continue
        last[stype] = i
        kept.append(item)
    return kept


def _snap_marker_time(dt_, price, bars, idx_of):
    """把「价格不属于该时刻」的标记**贴回价格真实所属的那根K线**（纯显示层）。

    ## 背景（「虚空卖点」根因，2026-09-22 定位）

    落库/回放给出的两个分量**取自不同时刻**：
      · 落点时间 = **触发信号的那根K线**（`bar.dt`，即当前时刻）；
      · 落点价格 = `signal_price` = **最后一笔的极值**（卖点取该笔最高价）。
    而笔的端点固定在**上一个已确认的分型**上（端点天然滞后，实测笔级 22.6% 的样本
    端点落后于运行极值）。当行情已回落、而反向笔尚未被确认时，「最后一笔」仍停在
    那根上涨笔上 → 标记被画在「**当前时间 × 旧顶部价格**」这个**从未同时成立**的
    坐标点上，表现为悬在K线上方/下方、不与任何K线相接的「虚空标记」。

    ## 本函数做什么 / 不做什么

      · 做：若 `price` 不在 `dt_` 那根K线的 [low, high] 内 → 向前回溯，把落点移到
        **包含该价格的最近一根K线**上（这才是这个价格真正出现的位置）。
      · 不做：**不改 DB 的 `bar_dt`**（它是唯一键与审计基准，语义保持「触发时刻」），
        也不改推送内容 —— 只影响图表落点。
      · 回溯找不到（该价在已发送窗口内从未出现）→ 原样返回，标记保持原位
        （此时它确实无法归属任何K线，宁可不假装）。

    bars 为**与 dts 对齐**的K线序列（build_figure 传的是聚合后的绘制序列）。
    """
    if not bars:
        return dt_
    try:
        i = idx_of(dt_)
    except Exception:  # noqa: BLE001
        return dt_
    if i is None or i < 0 or i >= len(bars):
        return dt_
    try:
        p = float(price)
        b = bars[i]
        if float(b.low) <= p <= float(b.high):
            return dt_                      # 价格本就在该K线内 → 无需校正
    except (TypeError, ValueError):
        return dt_
    for j in range(i - 1, -1, -1):
        bb = bars[j]
        if float(bb.low) <= p <= float(bb.high):
            return bb.dt                    # 贴回价格真实所属的那根
    return dt_


def _signals_fingerprint(signals) -> tuple:
    """信号列表指纹：条数 + 最新一条的时间/类型/价格。

    信号由监控进程异步写库，与引擎内容键无关，必须单独参与缓存键，
    否则新信号入库后图表仍复用旧 Figure（漏打点）。
    """
    if not signals:
        return (0, None, None, None)
    last = signals[-1] if isinstance(signals[-1], dict) else {}
    return (
        len(signals),
        str(last.get("bar_dt")),
        last.get("div_type"),
        last.get("price"),
    )


def _aggregate_bars(bars: list, max_bars: int) -> list:
    """K线聚合（P3）：超过 max_bars 时按整数倍合并，保证极远视窗也不卡。

    合并规则：每 k=ceil(n/max_bars) 根合成 1 根 —— open 取首根 open、
    close 取末根 close、high/low 取区间极值、dt 取首根 dt（时间轴锚点）。
    返回的对象只用于**画K线**（读 dt/open/high/low/close），不入引擎。

    注意：聚合是**纯视觉**行为。缠论结构（笔/中枢/信号）仍按原始坐标绘制，
    因此缩放再远也不会改变任何计算结果。
    """
    n = len(bars)
    if max_bars <= 0 or n <= max_bars:
        return bars
    import math
    from types import SimpleNamespace

    k = math.ceil(n / max_bars)
    out = []
    for i in range(0, n, k):
        chunk = bars[i:i + k]
        if not chunk:
            continue
        first, last = chunk[0], chunk[-1]
        if len(chunk) == 1:
            out.append(first)
            continue
        out.append(SimpleNamespace(
            dt=first.dt,
            open=first.open,
            close=last.close,
            high=max(float(b.high) for b in chunk),
            low=min(float(b.low) for b in chunk),
        ))
    return out


def _polyline(segs: list[tuple]) -> tuple[list, list]:
    """把 [(x0,y0,x1,y1), ...] 拼成**一条**折线（段间插 None 断开）。

    P1-4：原实现每根笔各 add_trace 一条，1000 根K线下产出 70 条 trace，
    build_figure 实测 262ms、JSON 0.18MB。合并后 trace 数降到个位数，
    前端渲染与序列化成本同步下降。
    """
    xs: list = []
    ys: list = []
    for x0, y0, x1, y1 in segs:
        xs.extend((x0, x1, None))
        ys.extend((y0, y1, None))
    return xs, ys


def _add_signal_markers(fig, signals, show: dict, dts, x_start, x_end,
                        dark: bool = False, bars=None) -> int:
    """绘制「背驰三角 + 买卖点标记」到 fig（row=1,col=1），返回写入的 trace 数。

    2026-09-21 抽取自 build_figure（原内联约 97 行）：输入输出边界清晰
    （signals + 显示开关 + 可视窗口 → traces），抽取后可直接单测。
    同时落地 P1「暂定(provisional)与已确认信号图上不可区分」：
      · 暂定信号（s["provisional"] is True）用更小尺寸(11) + 半透明(0.55) +
        文案后缀「(预判)」，与已确认信号区分，避免把「会重绘的预判」误当「已固化入库」。
    不触碰 xaxis.range 铁律（本函数不写 range）；样式仍走 theme.signal_style 单一来源。
    """
    if not signals or not (show["signals"] or show.get("seg_bp")):
        return 0
    # 「笔级背驰」视觉标记（顶/底背驰段三角）的**独立门控**。
    #   用户 2026-09-29 口径：图上不再显示笔级背驰（持续态、反复重绘、且会与买卖点抢图层）。
    #   单一来源 = `config.CHART_SHOW_BI_DIV`（默认 False）；`show` 里显式带 "bi_div"
    #   时以它为准（供单测/灰度覆盖）。⚠️ 与买卖点共用本函数，故**必须独立判**，
    #   否则「关背驰」会把买卖点一并关掉（这正是本次拆开关的原因）。
    _bi_div = bool(show.get("bi_div", config.CHART_SHOW_BI_DIV))
    _up, _down = _theme.up_down(dark)
    top_x, top_y, bot_x, bot_y = [], [], [], []
    side_markers: dict[str, tuple[list, list, list, list]] = {
        # 第 4 个列表 = 「已作废」（2026-09-22 窗口/点分层）：点的锚定价位被价格越过。
        # 作废的标记改成「×」+ 灰、文案后缀「(已作废)」——与「(预判)」两态并存。
        k: ([], [], [], []) for k in (
            "buy1", "buy2", "buy3", "sell1", "sell2", "sell3",
            "seg_buy1", "seg_buy2", "seg_buy3",
            "seg_sell1", "seg_sell2", "seg_sell3")
    }
    side_style = {
        k: (s["marker"], s["color"], s["label"], s["textposition"])
        for k, s in _theme.signal_style(dark).items()
    }
    side_pending: list[tuple] = []
    _idx_of = _dt_index(dts)
    # 段点落点口径（`config.seg_mark_field()`，**单一来源**）：
    #   "vertex" = 段的**极值顶点分型**（`mark_dt` = `end_dt` = 段内同向极值笔终点）—— **默认**。
    #              落点**就是**价格出现处（同根），所以既不回贴、也没有引导线。
    #   "end"    = 段的**结束时刻**（`mark_dt` = `end_fx_dt` = 末笔终点分型）。落点比价格
    #              出现处晚，故画一条引导线连回去（`CHART_SEG_MARK_GUIDE`）。
    #   "price"  = 旧口径：贴到价格真正出现的那根 K 线（`_snap_marker_time`）。
    _mark_at_end = config.seg_mark_uses_report_line()      # 非 "price" 档
    _guide: list[tuple] = []          # (落点, 价格, 价格实际出现的那根) → 引导线
    for s in signals:
        _bar_dt = _to_dt(s.get("bar_dt"))
        _is_seg = str(s.get("div_type") or "").startswith("seg_")
        _mk = _to_dt(s.get("mark_dt")) if (_mark_at_end and _is_seg) else None
        dt_ = _mk or _bar_dt
        price = s.get("price")
        if dt_ is None or price is None:
            continue
        if _mk is not None:
            # 用户口径：落点＝段的结束时刻，**不回贴**到价格出现处；
            # 价格真正出现的位置改由「引导线」指出 —— 否则就退回 2026-09-22
            # 修掉的「虚空标记」观感（标记悬空、不与任何 K 线相接）。
            if _bar_dt is not None and _bar_dt != _mk:
                _guide.append((_mk, price, _bar_dt))
        else:
            # 2026-09-22「虚空标记」显示层校正：标记的价格若不属于它那一刻的K线
            # （原因是落点时间取「触发K线」而价格取「最后一笔的旧极值」），把它贴回
            # 价格真正出现的那根K线。**不改 DB 的 bar_dt**（唯一键/审计基准）。
            dt_ = _snap_marker_time(dt_, price, bars, _idx_of)
        if not (x_start <= dt_ <= x_end):
            continue
        stype = s.get("div_type")
        prov = bool(s.get("provisional"))
        # 「已作废」（2026-09-22）：该点锚定的价位已被价格越过 → 标记改为 × 灰。
        # 数据来自面板回放（panels/data._replay_seg_point_history 与实时同一判据）。
        broken = bool(s.get("broken"))
        if stype == "top":
            # 笔级背驰段标记：买卖点门（signals）× 背驰独立门（bi_div）**两道都要开**。
            if not (show["signals"] and _bi_div):
                continue
            top_x.append(dt_)
            top_y.append(price)
        elif stype == "bot":
            if not (show["signals"] and _bi_div):
                continue
            bot_x.append(dt_)
            bot_y.append(price)
        elif stype in side_markers:
            # seg_ 级标记受独立显示开关门控（关闭时笔级照常）。
            if stype.startswith("seg_") and not show.get("seg_bp"):
                continue
            side_pending.append((dt_, price, stype, prov, broken))

    # 改进二：同类型间距 < 阈值的重复标记不绘制（仅图表层，推送不受影响）
    for dt_, price, stype, prov, broken in dedup_side_markers(
            side_pending, _dt_index(dts),
            int(getattr(config, "CHART_MARKER_DEDUP_BARS", 0) or 0)):
        side_markers[stype][0].append(dt_)
        side_markers[stype][1].append(price)
        side_markers[stype][2].append(prov)
        side_markers[stype][3].append(broken)

    # 引导线：从「段的结束时刻」连到「价格实际出现的那根K线」（仅 "end" 口径下产生）。
    # 放在标记之前 add_trace ⇒ 后画的标记压在线之上。
    if _guide and bool(getattr(config, "CHART_SEG_MARK_GUIDE", True)):
        _gx: list = []
        _gy: list = []
        for _a, _p, _b in _guide:
            _gx += [_a, _b, None]
            _gy += [_p, _p, None]
        fig.add_trace(
            go.Scatter(x=_gx, y=_gy, mode="lines", name="段点价格归属",
                       line=dict(color="rgba(130,130,130,0.75)", width=1,
                                 dash="dot"),
                       hoverinfo="skip", showlegend=False),
            row=1, col=1,
        )

    written = 0
    if top_x:
        fig.add_trace(
            go.Scatter(
                x=top_x, y=top_y, mode="markers", name="顶背驰段",
                marker=dict(symbol="triangle-down", size=14, color=_up,
                            line=dict(color=_theme.WHITE, width=1.5)),
                hovertemplate="%{x}<br>顶背驰段 %{y:.4f}<extra></extra>",
            ),
            row=1, col=1,
        )
        written += 1
    if bot_x:
        fig.add_trace(
            go.Scatter(
                x=bot_x, y=bot_y, mode="markers", name="底背驰段",
                marker=dict(symbol="triangle-up", size=14, color=_down,
                            line=dict(color=_theme.WHITE, width=1.5)),
                hovertemplate="%{x}<br>底背驰段 %{y:.4f}<extra></extra>",
            ),
            row=1, col=1,
        )
        written += 1
    # 已作废点的「×」覆盖层坐标（用户 2026-09-22 要求②：灰 + 打叉）。
    # 单独收集、最后统一画**一条** trace —— 元素数不随作废点数增长。
    broken_x: list = []
    broken_y: list = []
    for stype, (xs, ys, provs, brokens) in side_markers.items():
        if not xs:
            continue
        symbol_, color_, label_, tpos = side_style[stype]
        # P1-3：符号旁直接写类型名；P2-2：段级标记稍大一号（16 vs 13）。
        # 2026-09-21 P1：暂定/确认按点区分（原实现用尺寸 + 半透明 + 「(预判)」后缀）。
        # 2026-09-22 用户要求③：**统一仅边框、无填充、无透明度**——
        #   · 语义色画在**可见的着色通道**上（实心符号→marker.line.color；
        #     空心 *-open 符号→marker.color，见下方 2026-09-25 修复说明）；
        #   · 不再用 opacity 表达任何状态 → 暂定改由「更小尺寸 + (预判) 后缀」表达；
        #   · 已作废 → 转中性灰（要求②），× 由下方统一覆盖层画。
        base_size = 16 if stype.startswith("seg_") else 13
        sizes = [11 if p else base_size for p in provs]
        edge_colors = [_BROKEN_MARKER_COLOR if b else color_ for b in brokens]
        # 2026-09-25 修复「段一买/段二买/段一卖/段二卖标识隐形」：
        #   plotly 的 `*-open` 空心符号，可见色相取自 **marker.color**（环带即填充区），
        #   marker.line.color 对它们不产生任何像素；而要求③把 color 恒设为
        #   rgba(0,0,0,0)，于是 theme 里声明为 circle-open / diamond-open 的这四个
        #   段级买卖点在图上与图例中整体消失（只剩文字），只有 star-triangle-*
        #   （段三买/段三卖，实心符号）还能看见。
        #   故按符号族分流着色通道，两族最终观感一致：只有描边、无填充、无透明度。
        #   判定用「含 -open」而非「以 -open 结尾」：`circle-open-dot`（段一/段二，
        #   环带 + 中心点）同样只认 marker.color，写成 endswith 会再次隐形。
        hollow = "-open" in symbol_
        labels = [f"{label_}(已作废)" if b else
                  (f"{label_}(预判)" if p else label_)
                  for p, b in zip(provs, brokens, strict=False)]
        broken_x.extend(x for x, b in zip(xs, brokens, strict=False) if b)
        broken_y.extend(y for y, b in zip(ys, brokens, strict=False) if b)
        fig.add_trace(
            go.Scatter(
                x=xs, y=ys, mode="markers+text", name=label_,
                marker=dict(symbol=symbol_, size=sizes,
                            # 无填充（要求③）；空心符号的环带本身就是「边框」，
                            # 语义色必须落在 marker.color 上才画得出来
                            color=edge_colors if hollow else "rgba(0,0,0,0)",
                            line=dict(color="rgba(0,0,0,0)" if hollow
                                      else edge_colors, width=1.8)),
                text=labels,
                textposition=tpos,
                textfont=dict(size=11, color=color_),
                hovertemplate="%{x}<br>%{text} %{y:.4f}<extra></extra>",
            ),
            row=1, col=1,
        )
        written += 1

    # ---- 已作废点的「×」覆盖层（用户 2026-09-22 要求②）----
    # 灰色轮廓标记之上叠一个 ×（符号本身即纯描边，无填充、无透明度）。
    # 所有类型合并为**一条** trace：元素数恒定 +1，不随作废点数增长。
    if broken_x:
        fig.add_trace(
            go.Scatter(
                x=broken_x, y=broken_y, mode="markers",
                name="已作废·失效标记",
                marker=dict(symbol="x", size=12,
                            color=_BROKEN_MARKER_COLOR,
                            line=dict(color=_BROKEN_MARKER_COLOR, width=2.0)),
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    return written


def _add_zs_markers(fig, zs_list, is_up_of, x_start, x_right, dark: bool) -> int:
    """绘制笔中枢到 fig（row=1,col=1），返回写入的 trace 数（annotation 不计）。

    2026-09-21 抽取自 build_figure（原内联约 106 行）。输入：合并后的中枢列表 +
    方向谓词 is_up_of(zs)->bool + 可视窗口 [x_start, x_right]。
    只读 zs 的 .sdt/.edt/.zg/.zd/.bis 字段，便于脱引擎单测。
    铁律：fill="toself" 合并 trace（非裸 add_shape）；不写 xaxis.range。
    口径：每中枢左上角编号 ZS{idx}·n={笔数}；仅最后中枢在右轴标 ZG/ZD 价格。
    """
    zs_visible = [(i + 1, z) for i, z in enumerate(zs_list) if z.edt >= x_start]
    if not zs_visible:
        return 0
    pal = _zs_palette(dark)
    fill_x: dict[bool, list] = {True: [], False: []}
    fill_y: dict[bool, list] = {True: [], False: []}
    fill_text: dict[bool, list] = {True: [], False: []}
    edge_x: dict[bool, list] = {True: [], False: []}
    edge_y: dict[bool, list] = {True: [], False: []}
    line_x: dict[str, list] = {"ZG": [], "ZD": []}
    line_y: dict[str, list] = {"ZG": [], "ZD": []}
    last_idx, last_z = zs_visible[-1]
    for idx, zs in zs_visible:
        zx0 = max(zs.sdt, x_start)
        is_up = is_up_of(zs)
        # 闭合五边形（最后回到起点）：fill="toself" 与边框线共用
        pts_x = [zx0, zs.edt, zs.edt, zx0, zx0]
        pts_y = [zs.zd, zs.zd, zs.zg, zs.zg, zs.zd]
        d_cn = "上涨中枢" if is_up else "下跌中枢"
        hover = (
            f"ZS{idx} · {d_cn}<br>"
            f"{zs.sdt} ~ {zs.edt}<br>"
            f"ZG={float(zs.zg):.4f}  ZD={float(zs.zd):.4f}<br>"
            f"笔数 n={len(zs.bis)}"
        )
        fill_x[is_up].extend(pts_x + [None])
        fill_y[is_up].extend(pts_y + [None])
        fill_text[is_up].extend([hover] * 5 + [None])
        edge_x[is_up].extend(pts_x + [None])
        edge_y[is_up].extend(pts_y + [None])
        # ZG/ZD 水平延伸线：中枢起点 → 可视区右边界
        for level, lname in ((zs.zg, "ZG"), (zs.zd, "ZD")):
            line_x[lname].extend([zx0, x_right, None])
            line_y[lname].extend([level, level, None])
        # 中枢编号标注（矩形上沿内侧，左对齐；颜色与边框一致）
        fig.add_annotation(
            x=zx0, y=zs.zg, text=f"ZS{idx}·n={len(zs.bis)}",
            xref="x", yref="y", row=1, col=1,
            showarrow=False, xanchor="left", yanchor="bottom",
            font=dict(size=9,
                      color=pal["up_line"] if is_up else pal["down_line"]),
        )
    written = 0
    for is_up in (True, False):
        if not fill_x[is_up]:
            continue
        # 填充层：半透明，hover 挂在填充上（不遮挡K线细节）
        fig.add_trace(
            go.Scatter(
                x=fill_x[is_up], y=fill_y[is_up],
                mode="none", fill="toself", connectgaps=False,
                fillcolor=pal["up_fill"] if is_up else pal["down_fill"],
                hoveron="fills",
                hovertext=fill_text[is_up],
                hoverinfo="text",
                name="上涨中枢" if is_up else "下跌中枢",
                legendgroup="zs", showlegend=False,
            ),
            row=1, col=1,
        )
        written += 1
        # 边框层：**完全不透明**的亮色描边（透明度只作用于填充层）
        fig.add_trace(
            go.Scatter(
                x=edge_x[is_up], y=edge_y[is_up],
                mode="lines", connectgaps=False,
                line=dict(color=pal["up_line"] if is_up else pal["down_line"],
                          width=1.8),
                name="上涨中枢" if is_up else "下跌中枢",
                legendgroup="zs",
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    for lname in ("ZG", "ZD"):
        if not line_x[lname]:
            continue
        fig.add_trace(
            go.Scatter(
                x=line_x[lname], y=line_y[lname],
                mode="lines", connectgaps=False,
                line=dict(color=pal["ext_line"], width=1, dash="dot"),
                name=lname + "延伸线", legendgroup="zs",
                showlegend=(lname == "ZG"),
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    # 仅最后中枢在右轴标 ZG/ZD 价格（P2-3：底色跟随主题，不再写死白底）
    _anno_bg = _theme.ANNO_BG_DARK if dark else _theme.ANNO_BG_LIGHT
    _anno_fg = _theme.ANNO_FG_DARK if dark else _theme.ANNO_FG_LIGHT
    for level, lname in ((last_z.zg, "ZG"), (last_z.zd, "ZD")):
        fig.add_annotation(
            x=x_right, y=level, text=f"{lname} {level:.4f}",
            xref="x", yref="y", row=1, col=1,
            showarrow=False, xanchor="left",
            font=dict(size=9, color=_anno_fg),
            bgcolor=_anno_bg,
        )
    return written


def _add_candles(fig, dts, bars, dark: bool = False, reserve_dt=None) -> int:
    """K线主图（row=1,col=1）。2026-09-21 抽取自 build_figure。

    reserve_dt（2026-09-24，LIVE 蜡烛等距留位）：**末尾追加一根全 None 的空蜡烛**，
    令该 dt 进入主序列的 x 值域。Plotly 对日期轴上的「孤立单点 trace」**不会自动
    补时隙**——LIVE 蜡烛原会与最后一根已收盘K线完全贴住（看着像同一根被画粗）。
    由主序列占住该 dt 后，LIVE 与前一K线之间就有了**一个周期的自然间距**。
    该槽 OHLC 全 None → 不画任何蜡烛；仅参与横轴值域（不影响 hover/hovermode）。
    """
    _up, _down = _theme.up_down(dark)
    _x = list(dts)
    _o = [b.open for b in bars]
    _h = [b.high for b in bars]
    _lo = [b.low for b in bars]
    _c = [b.close for b in bars]
    if reserve_dt is not None and reserve_dt not in _x:
        _x.append(reserve_dt)
        _o.append(None)
        _h.append(None)
        _lo.append(None)
        _c.append(None)
    fig.add_trace(
        go.Candlestick(
            x=_x, open=_o, high=_h, low=_lo, close=_c,
            name="K线",
            increasing=dict(line=dict(color=_up), fillcolor=_up),
            decreasing=dict(line=dict(color=_down), fillcolor=_down),
        ),
        row=1, col=1,
    )
    return 1


def _add_live_candle(fig, live_bar, dark: bool = False) -> int:
    """未收盘当前K线（半透明+灰边框），只画不入引擎。2026-09-21 抽取。"""
    if not live_bar:
        return 0
    try:
        _up, _down = _theme.up_down(dark)
        _live_dt = live_bar["dt"]
        _lo_ = float(live_bar["open"])
        _lh_ = float(live_bar["high"])
        _ll_ = float(live_bar["low"])
        _lc_ = float(live_bar["close"])
        _fill = _rgba(_up if _lc_ >= _lo_ else _down, LIVE_FILL_ALPHA)
        fig.add_trace(
            go.Candlestick(
                x=[_live_dt], open=[_lo_], high=[_lh_], low=[_ll_], close=[_lc_],
                name="当前K线(LIVE)",
                increasing=dict(line=dict(color=LIVE_LINE_COLOR, width=1),
                                fillcolor=_fill),
                decreasing=dict(line=dict(color=LIVE_LINE_COLOR, width=1),
                                fillcolor=_fill),
                hovertemplate=(
                    "%{x}<br>当前K线·未收盘<br>"
                    "O %{open:.4f}  H %{high:.4f}  "
                    "L %{low:.4f}  C %{close:.4f}<extra></extra>"),
            ),
            row=1, col=1,
        )
        return 1
    except Exception as exc:  # noqa: BLE001  # LIVE 层失败不影响主图
        from logger import get_logger
        get_logger("chart").warning("LIVE 蜡烛渲染失败: %s", exc)
        return 0


def _add_fx_markers(fig, engine, x_start, dark: bool = False) -> int:
    """分型标记（仅画构成笔端点的分型，降噪）。2026-09-21 抽取自 build_figure。"""
    _up, _down = _theme.up_down(dark)
    fx_pts: dict[str, tuple[list, list]] = {"top": ([], []), "bot": ([], [])}
    try:
        # 笔端点（fx_a/fx_b）的分型时间集合：只保留这些分型
        bi_fx_dts: set = set()
        for bi in engine.bi_list:
            if bi.edt < x_start:
                continue
            for fx in (bi.fx_a, bi.fx_b):
                dt_ = getattr(fx, "dt", None)
                if dt_ is not None:
                    bi_fx_dts.add(dt_)
        for f in _cached_fractals(engine):
            if f["dt"] < x_start or f["dt"] not in bi_fx_dts:
                continue
            fx_pts[f["kind"]][0].append(f["dt"])
            fx_pts[f["kind"]][1].append(f["price"])
    except Exception as exc:  # noqa: BLE001
        from logger import get_logger
        get_logger("chart").warning("分型渲染失败: %s", exc)
    written = 0
    if fx_pts["top"][0]:
        fig.add_trace(
            go.Scatter(
                x=fx_pts["top"][0], y=fx_pts["top"][1], mode="markers",
                name="顶分型",
                marker=dict(symbol="circle", size=6, color=_up,
                            line=dict(color=FX_TOP_EDGE_COLOR, width=1)),
                hovertemplate="%{x}<br>顶分型 %{y:.4f}<extra></extra>",
            ),
            row=1, col=1,
        )
        written += 1
    if fx_pts["bot"][0]:
        fig.add_trace(
            go.Scatter(
                x=fx_pts["bot"][0], y=fx_pts["bot"][1], mode="markers",
                name="底分型",
                marker=dict(symbol="circle", size=6, color=_down,
                            line=dict(color=FX_BOT_EDGE_COLOR, width=1)),
                hovertemplate="%{x}<br>底分型 %{y:.4f}<extra></extra>",
            ),
            row=1, col=1,
        )
        written += 1
    return written


def _add_bi_layer(fig, engine, show, x_start, x_end, live_bar, min_amp, dark) -> int:
    """笔（polyline 合并 trace + 端点 + 序号徽章 + 暂定笔延伸）。2026-09-21 抽取。

    双向裁剪：笔整体在可视区右侧才跳过，起点在区外但终点在内的笔保留。
    """
    _up, _down = _theme.up_down(dark)

    def _amp_ok(p0: float, p1: float) -> bool:
        """笔幅度阈值过滤：过滤震荡噪音产生的极短笔（阈值来自 CHART_BI_MIN_AMP_PCT）。"""
        thr = min_amp or 0.0
        if thr <= 0:
            return True
        lo = min(p0, p1)
        if lo <= 0:
            return True
        return abs(p1 - p0) / lo * 100.0 >= thr

    bi_segs: dict[bool, list[tuple]] = {True: [], False: []}
    bi_end: dict[bool, tuple[list, list]] = {True: ([], []), False: ([], [])}
    bi_num_x, bi_num_y, bi_num_t = [], [], []
    for bi_no, bi in enumerate(engine.bi_list, start=1):
        if bi.edt < x_start or bi.sdt > x_end:
            continue
        is_up = bi.direction == Direction.Up
        try:
            x0, y0 = bi.fx_a.dt, bi.fx_a.fx
            x1, y1 = bi.fx_b.dt, bi.fx_b.fx
        except Exception:  # noqa: BLE001
            x0, y0 = bi.sdt, (bi.low if is_up else bi.high)
            x1, y1 = bi.edt, (bi.high if is_up else bi.low)
        if not _amp_ok(float(y0), float(y1)):
            continue
        bi_segs[is_up].append((x0, y0, x1, y1))
        bi_end[is_up][0].append(x1)
        bi_end[is_up][1].append(y1)
        if show.get("bi_num"):
            try:
                x_mid = x0 + (x1 - x0) / 2
            except TypeError:
                x_mid = x0 + (x1 - x0) / 2
            bi_num_x.append(x_mid)
            bi_num_y.append((float(y0) + float(y1)) / 2.0)
            bi_num_t.append(str(bi_no))
    written = 0
    for is_up, segs in bi_segs.items():
        if not segs:
            continue
        xs, ys = _polyline(segs)
        fig.add_trace(
            go.Scatter(
                x=xs, y=ys, mode="lines", connectgaps=False,
                line=dict(color=_up if is_up else _down, width=2.2),
                name="向上笔" if is_up else "向下笔",
                legendgroup="up" if is_up else "down",
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    # 当下模式：末笔用点状虚线延伸到 live（进行中的暂定笔，会重绘）
    if (bool(getattr(config, "SEG_TENTATIVE_ENABLED", False))
            and live_bar and engine.bi_list):
        _lb = engine.bi_list[-1]
        _lb_up = _lb.direction == Direction.Up
        try:
            _lx, _ly = _lb.fx_b.dt, float(_lb.fx_b.fx)
        except Exception:  # noqa: BLE001
            _lx = _lb.edt
            _ly = float(_lb.high if _lb_up else _lb.low)
        try:
            _ldt = live_bar["dt"]
            _lpx = float(live_bar["low"] if _lb_up else live_bar["high"])
        except (KeyError, TypeError, ValueError):
            _ldt = _lpx = None
        if _ldt is not None and _lpx is not None and _ldt > _lx:
            fig.add_trace(
                go.Scatter(
                    x=[_lx, _ldt], y=[_ly, _lpx],
                    mode="lines+markers", connectgaps=False,
                    line=dict(color=_down if _lb_up else _up,
                              width=1.8, dash="dot"),
                    marker=dict(symbol="circle-open", size=5,
                                color=_down if _lb_up else _up),
                    name="暂定笔(进行中)", legendgroup="bi_tent",
                    showlegend=False, hoverinfo="skip",
                ),
                row=1, col=1,
            )
            written += 1
    for is_up, (xs, ys) in bi_end.items():
        if not xs:
            continue
        fig.add_trace(
            go.Scatter(
                x=xs, y=ys, mode="markers",
                marker=dict(symbol="circle-open", size=4,
                            color=_up if is_up else _down,
                            line=dict(width=1.2)),
                name="笔端点", legendgroup="bi_end", showlegend=False,
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    if bi_num_x:
        _badge = _theme.BI_NUM_BADGE_DARK if dark else _theme.BI_NUM_BADGE_LIGHT
        fig.add_trace(
            go.Scatter(
                x=bi_num_x, y=bi_num_y, mode="markers+text", text=bi_num_t,
                marker=dict(symbol="circle", size=18, color=_badge,
                            line=dict(color=_theme.WHITE, width=1.5)),
                textfont=dict(size=12, color=_theme.WHITE),
                textposition="middle center",
                name="笔序号", legendgroup="bi_num", showlegend=True,
                hoverinfo="skip",
            ),
            row=1, col=1,
        )
        written += 1
    return written


def _add_macd(fig, engine, x_start, dark: bool = False) -> list:
    """MACD 副图柱（row=2,col=1），返回 (dt, val) pairs 供片区底色取范围。2026-09-21 抽取。"""
    try:
        _up, _down = _theme.up_down(dark)
        macd_dts, macd_vals = engine.macd_series()
        pairs = [(d, v) for d, v in zip(macd_dts, macd_vals, strict=False)
                 if d >= x_start and v is not None]
        if pairs:
            mx = [p[0] for p in pairs]
            mv = [p[1] for p in pairs]
            fig.add_trace(
                go.Bar(
                    x=mx, y=mv, name="MACD柱",
                    marker=dict(color=[_up if v >= 0 else _down
                                       for v in mv]),
                    hovertemplate="%{x}<br>MACD %{y:.4f}<extra></extra>",
                ),
                row=2, col=1,
            )
        return pairs
    except Exception as exc:  # noqa: BLE001
        from logger import get_logger
        get_logger("chart").warning("MACD 副图渲染失败: %s", exc)
        return []


def _tent_seg_tip(seg, x_start):
    """末段（provisional 活段）的**虚线末端**如何画（O-7 / 阶段 3.3 抽出的可测切口）。

    返回 `(xs, ys, mode, name)`；不可画（不可见 / 无活段）返回 None。

    2026-09-22（窗口/点分层·尾部极值）：活段的**结构端点**之后、尚未成笔的那段
    行情极值（`tail_ext_*`）若已越过结构端点，则把虚线**画到那里**并在文案标
    「延展中」——解决「端点停在旧极值上、看不出段还在延伸」的观感问题。

    ⚠️ 只动**展示**端点：段对象的 `end_px/end_dt/bi_indices` 一字不改
    （相邻段衔接、段中枢构造、段长奇偶都依赖它们笔对齐）。

    ⚠️ 未延伸时**不塞重复点**：保持与改造前逐点一致（既有断言与 hover 语义不变），
    只在真正延伸时多一个端点 + 空心标记（mode 由 "lines" 升为 "lines+markers"）。
    """
    if seg is None or getattr(seg, "end_dt", None) is None:
        return None
    if seg.end_dt < x_start:
        return None
    is_up = seg.direction == "up"
    ext_px = getattr(seg, "tail_ext_px", None)
    ext_dt = getattr(seg, "tail_ext_dt", None)
    extended = (ext_px is not None and ext_dt is not None
                and ext_dt > seg.end_dt
                and ((ext_px > seg.end_px) if is_up
                     else (ext_px < seg.end_px)))
    tip_dt = ext_dt if extended else seg.end_dt
    tip_px = ext_px if extended else seg.end_px
    name = ("末端虚线段·延展中(预判)" if extended else "末端虚线段(预判)")
    if extended:
        xs = [seg.start_dt, seg.end_dt, tip_dt]
        ys = [seg.start_px, seg.end_px, tip_px]
        mode = "lines+markers"
    else:
        xs = [seg.start_dt, seg.end_dt]
        ys = [seg.start_px, seg.end_px]
        mode = "lines"
    return xs, ys, mode, name


def _add_segment_layer(fig, engine, show, x_start, x_end, dark) -> int:
    """段体系（线段 + 段中枢 + 段背驰标记，三层独立门控）。2026-09-21 抽取。"""
    try:
        _segs = engine.seg_list
        _seg_zss = engine.seg_zs_list
        written = 0
        # ---- 线段：固化段=实线、末段 provisional=末端虚线段（预判）----
        if show.get("seg") and _segs:
            _sp = _seg_palette(dark)
            _tent_seg = None
            if _segs[-1].kind == "provisional" and not _segs[-1].confirmed:
                _tent_seg = _segs[-1]
            _seg_lines: dict[bool, list[tuple]] = {True: [], False: []}
            for _sg in _segs:
                if _sg is _tent_seg:
                    continue
                if _sg.end_dt < x_start or _sg.start_dt > x_end:
                    continue
                _is_up = _sg.direction == "up"
                _seg_lines[_is_up].append(
                    (_sg.start_dt, _sg.start_px, _sg.end_dt, _sg.end_px))
            for _is_up, _sl in _seg_lines.items():
                if not _sl:
                    continue
                _sx, _sy = _polyline(_sl)
                fig.add_trace(
                    go.Scatter(
                        x=_sx, y=_sy, mode="lines", connectgaps=False,
                        line=dict(color=_sp["up_line"] if _is_up else _sp["down_line"],
                                  width=3.5),
                        name="向上线段" if _is_up else "向下线段",
                        legendgroup="seg", hoverinfo="skip",
                    ),
                    row=1, col=1,
                )
                written += 1
            # O-7（2026-10-02）：末端极值判定抽成纯函数 `_tent_seg_tip`（可单测）。
            # 原先它内联在这 322 行里，改一次要读完全文才知道有没有踩到别的分支。
            _tip = (_tent_seg_tip(_tent_seg, x_start)
                    if _tent_seg is not None else None)
            if _tip is not None:
                _tx, _ty, _tmode, _tname = _tip
                _tup = _tent_seg.direction == "up"
                fig.add_trace(
                    go.Scatter(
                        x=_tx, y=_ty,
                        mode=_tmode, connectgaps=False,
                        marker=dict(size=7, symbol="circle-open",
                                    color=(_sp["up_line"] if _tup
                                           else _sp["down_line"])),
                        line=dict(color=_sp["up_line"] if _tup else _sp["down_line"],
                                  width=3.0, dash="dot"),
                        name=_tname, legendgroup="seg", hoverinfo="skip",
                    ),
                    row=1, col=1,
                )
                written += 1
        # ---- 段中枢：fill+edge 合并 trace，紫/青系独立配色 ----
        if show.get("seg_zs") and _seg_zss:
            _szp = _seg_zs_palette(dark)
            _sz_fill_x: dict[bool, list] = {True: [], False: []}
            _sz_fill_y: dict[bool, list] = {True: [], False: []}
            _sz_edge_x: dict[tuple, list] = {
                (u, g, f): [] for u in (True, False)
                for g in (True, False) for f in (True, False)}
            _sz_edge_y: dict[tuple, list] = {
                (u, g, f): [] for u in (True, False)
                for g in (True, False) for f in (True, False)}
            for _si, _sz in enumerate(_seg_zss, start=1):
                if _sz.edt < x_start:
                    continue
                _szx0 = max(_sz.sdt, x_start)
                _sz_up = _sz.direction == "up"
                _sz_formal = bool(getattr(_sz, "formal", True))
                _pts_x = [_szx0, _sz.edt, _sz.edt, _szx0, _szx0]
                _pts_y = [_sz.zd, _sz.zd, _sz.zg, _sz.zg, _sz.zd]
                _sz_fill_x[_sz_up].extend(_pts_x + [None])
                _sz_fill_y[_sz_up].extend(_pts_y + [None])
                _key = (_sz_up, bool(getattr(_sz, "upgraded", False)), _sz_formal)
                _sz_edge_x[_key].extend(_pts_x + [None])
                _sz_edge_y[_key].extend(_pts_y + [None])
                _tag = "·升级" if getattr(_sz, "upgraded", False) else ""
                # 2026-09-22：后置标签上标注 —— 明确区分「中枢已成立但尚未离开」
                # 与「已离开」，并标出「暂定·可重绘」（成员含虚线段）。
                # 它们都**不影响**中枢是否存在，只是给复盘/归档看的状态。
                if getattr(_sz, "tentative", False):
                    _tag += "·暂定"
                # 2026-09-24 四结构状态机：悬置段（走出本体但未出波动）→「·待定」，
                # 与「·未离开」区分——它是「没有确定的离开段」，后续可能被救回为延伸段。
                if getattr(_sz, "pending_leave_idx", None) is not None:
                    _tag += "·待定"
                # 2026-09-22 五段模型：临时中枢（离开段尚未走出）标「·待离开」，
                # 与「·未离开」区分——后者是观测标签，前者是成立条件（formal=False）。
                if not _sz_formal:
                    _tag += "·待离开"
                elif getattr(_sz, "pending_leave_idx", None) is None:
                    _tag += "·已离开" if getattr(_sz, "exited", False) else "·未离开"
                fig.add_annotation(
                    x=_szx0, y=_sz.zg,
                    text=f"段ZS{_si}·n={_sz.n_seg}{_tag}",
                    xref="x", yref="y", row=1, col=1,
                    showarrow=False, xanchor="left", yanchor="bottom",
                    font=dict(size=9, color=_szp["up_line"] if _sz_up
                              else _szp["down_line"]),
                )
                if getattr(_sz, "expands_next", False):
                    fig.add_annotation(
                        x=_sz.edt, y=_sz.zg, text="⇔ 扩张",
                        xref="x", yref="y", row=1, col=1,
                        showarrow=False, xanchor="right", yanchor="bottom",
                        font=dict(size=9, color="#D4A017"),
                    )
            for _sz_up in (True, False):
                if not _sz_fill_x[_sz_up]:
                    continue
                fig.add_trace(
                    go.Scatter(
                        x=_sz_fill_x[_sz_up], y=_sz_fill_y[_sz_up],
                        mode="none", fill="toself", connectgaps=False,
                        fillcolor=_szp["up_fill"] if _sz_up else _szp["down_fill"],
                        hoveron="fills", hoverinfo="skip",
                        name="段上涨中枢" if _sz_up else "段下跌中枢",
                        legendgroup="seg_zs", showlegend=False,
                    ),
                    row=1, col=1,
                )
                written += 1
            for (_sz_up, _upg, _formal), _ex in _sz_edge_x.items():
                if not _ex:
                    continue
                _lbl = ("段上涨中枢·升级" if _sz_up else "段下跌中枢·升级") \
                    if _upg else ("段上涨中枢" if _sz_up else "段下跌中枢")
                # 2026-09-22 五段模型：临时中枢（formal=False）用虚线边框区分，
                # 与「升级」的 dashdot 错开；正式中枢实线。
                _dash = "dashdot" if _upg else ("dash" if not _formal else "solid")
                fig.add_trace(
                    go.Scatter(
                        x=_ex, y=_sz_edge_y[(_sz_up, _upg, _formal)],
                        mode="lines", connectgaps=False,
                        line=dict(color=_szp["up_line"] if _sz_up else _szp["down_line"],
                                  width=2.4 if _upg else 1.8,
                                  dash=_dash),
                        name=_lbl, legendgroup="seg_zs",
                        showlegend=not _upg, hoverinfo="skip",
                    ),
                    row=1, col=1,
                )
                written += 1
        # ---- 高级别中枢（双层模型）：升级中枢的 [dd,gg] 箱体叠加层 ----
        if show.get("seg_zs"):
            _hzs = getattr(engine, "high_level_zs_list", [])
            if _hzs:
                _hz_fill_x: list = []
                _hz_fill_y: list = []
                _hz_edge_x: list = []
                _hz_edge_y: list = []
                for _hi, _hz in enumerate(_hzs, start=1):
                    if _hz.edt < x_start:
                        continue
                    _hzx0 = max(_hz.sdt, x_start)
                    _px = [_hzx0, _hz.edt, _hz.edt, _hzx0, _hzx0]
                    _py = [_hz.dd, _hz.dd, _hz.gg, _hz.gg, _hz.dd]
                    _hz_fill_x.extend(_px + [None])
                    _hz_fill_y.extend(_py + [None])
                    _hz_edge_x.extend(_px + [None])
                    _hz_edge_y.extend(_py + [None])
                    _n_src = len(_hz.source_zss) if getattr(_hz, "source_zss", ()) else 1
                    fig.add_annotation(
                        x=_hzx0, y=_hz.gg,
                        text=f"高级{_hi}·[{_hz.dd:.0f},{_hz.gg:.0f}]"
                             f"{'·合并'+str(_n_src) if _n_src > 1 else ''}",
                        xref="x", yref="y", row=1, col=1,
                        showarrow=False, xanchor="left", yanchor="bottom",
                        font=dict(size=9, color="#B8860B"),
                    )
                if _hz_fill_x:
                    fig.add_trace(
                        go.Scatter(
                            x=_hz_fill_x, y=_hz_fill_y,
                            mode="none", fill="toself", connectgaps=False,
                            fillcolor="rgba(184,134,11,0.06)",
                            hoveron="fills", hoverinfo="skip",
                            name="高级别中枢", legendgroup="seg_zs_high",
                            showlegend=False,
                        ),
                        row=1, col=1,
                    )
                    written += 1
                    fig.add_trace(
                        go.Scatter(
                            x=_hz_edge_x, y=_hz_edge_y,
                            mode="lines", connectgaps=False,
                            line=dict(color="#B8860B", width=1.5, dash="dot"),
                            name="高级别中枢", legendgroup="seg_zs_high",
                            showlegend=False, hoverinfo="skip",
                        ),
                        row=1, col=1,
                    )
                    written += 1
        # ---- 第 3 层中枢（2026-09-24 用户裁决「增加第三层」）：同级合并升级而来的更大级别单位。
        # 只到第 3 层，层内允许重叠 → 用加粗长虚线 + 「高3」标签区分于第 2 层（点线）。
        if show.get("seg_zs"):
            _l3 = getattr(engine, "higher_level_zs_list", [])
            if _l3:
                _l3_edge_x: list = []
                _l3_edge_y: list = []
                for _li, _lz in enumerate(_l3, start=1):
                    if _lz.edt < x_start:
                        continue
                    _l3x0 = max(_lz.sdt, x_start)
                    _lx = [_l3x0, _lz.edt, _lz.edt, _l3x0, _l3x0]
                    _ly = [_lz.dd, _lz.dd, _lz.gg, _lz.gg, _lz.dd]
                    _l3_edge_x.extend(_lx + [None])
                    _l3_edge_y.extend(_ly + [None])
                    fig.add_annotation(
                        x=_l3x0, y=_lz.gg,
                        text=f"高3·{_li}·[{_lz.dd:.0f},{_lz.gg:.0f}]",
                        xref="x", yref="y", row=1, col=1,
                        showarrow=False, xanchor="left", yanchor="top",
                        font=dict(size=9, color="#8A6A24"),
                    )
                if _l3_edge_x:
                    fig.add_trace(
                        go.Scatter(
                            x=_l3_edge_x, y=_l3_edge_y,
                            mode="lines", connectgaps=False,
                            line=dict(color="#8A6A24", width=1.2, dash="dash"),
                            name="第3层中枢", legendgroup="seg_zs_high3",
                            showlegend=False, hoverinfo="skip",
                        ),
                        row=1, col=1,
                    )
                    written += 1
        # ---- 段背驰标记（三角箭头，趋势/盘整分色）----
        if show.get("seg_trend_div") or show.get("seg_cons_div"):
            _sdiv = engine.check_segment_divergence()
            if _sdiv.has_divergence and _sdiv.leave_seg_idx >= 0:
                _is_trend = _sdiv.div_level == segment_divergence.LEVEL_TREND
                _show_this = (show.get("seg_trend_div") if _is_trend
                              else show.get("seg_cons_div"))
                if _show_this and _segs:
                    _lv = _segs[_sdiv.leave_seg_idx]
                    if _lv.end_dt >= x_start and _lv.start_dt <= x_end:
                        _is_top = _sdiv.div_type == segment_divergence.EV_SEG_TOP
                        # 2026-09-22 修 P1-3：暂定（离开段是末端虚线段）与确认背驰
                        # **图上必须可区分** —— 更小尺寸 + 半透明 + 文案后缀「(预判)」，
                        # 与笔级/段级买卖点标记同款口径（chart._add_signal_markers）。
                        _prov = bool(getattr(_sdiv, "provisional", False))
                        _mk_sym = "triangle-down" if _is_top else "triangle-up"
                        _mk_color = "#9B59B6" if _is_trend else "#E67E22"
                        if _is_trend:
                            _mk_label = "段趋势顶背驰" if _is_top else "段趋势底背驰"
                        else:
                            _mk_label = "段盘整顶背驰" if _is_top else "段盘整底背驰"
                        # 多级别趋势共振加强（2026-09-23）：本/高级别同为趋势、同向且
                        # 背驰方向一致 → 特别标识（★共振 + 更大尺寸 + 描边加粗）。
                        _reson = bool(getattr(_sdiv, "resonance", False))
                        if _reson:
                            _mk_label += "★共振"
                        if _prov:
                            _mk_label += "(预判)"
                        _mk_y = _lv.high if _is_top else _lv.low
                        _edge = "#C0392B" if _reson else _theme.WHITE
                        fig.add_trace(
                            go.Scatter(
                                x=[_lv.end_dt], y=[_mk_y], mode="markers+text",
                                marker=dict(symbol=_mk_sym,
                                            size=(19 if _reson else 16)
                                            if not _prov else 11,
                                            opacity=0.55 if _prov else 1.0,
                                            color=_mk_color,
                                            line=dict(
                                                color=_edge,
                                                width=3 if _reson else 1.5)),
                                text=[_mk_label],
                                textposition="top center" if _is_top else "bottom center",
                                textfont=dict(size=10, color=_mk_color),
                                name=_mk_label, legendgroup="seg_div",
                                hovertemplate=(
                                    f"%{{x}}<br>{_mk_label}<br>"
                                    f"面积比 {_sdiv.ratio:.3f}<br>"
                                    f"ZG={_sdiv.zs_zg:.4f} ZD={_sdiv.zs_zd:.4f}"
                                    "<extra></extra>"),
                            ),
                            row=1, col=1,
                        )
                        written += 1
        return written
    except Exception as exc:  # noqa: BLE001
        from logger import get_logger
        get_logger("chart").warning("段体系渲染失败: %s", exc)
        return 0


def _add_trend_label(fig, engine, dark) -> int:
    """走势类型角标（左上角摘要：趋势/盘整 + 中枢数 + 笔数 + 片区背离数）。2026-09-21 抽取。"""
    try:
        _tt, _n_same, _mv = engine._detect_level(engine._zs_for_judgement())
        if _tt == "trend":
            _tt_txt = (f"趋势·同向{'下移' if _mv == 'down' else '上移'}"
                       f"中枢×{_n_same}")
        else:
            _tt_txt = f"盘整·中枢×{_n_same}"
        _sum_txt = f"{_tt_txt}  ·  笔{len(engine.bi_list)}"
        _sum_bg = _theme.SUMMARY_BG_DARK if dark else _theme.SUMMARY_BG_LIGHT
        _sum_fg = _theme.SUMMARY_FG_DARK if dark else _theme.SUMMARY_FG_LIGHT
        fig.add_annotation(
            x=0.005, y=0.985, xref="x domain", yref="y domain",
            text=_sum_txt, showarrow=False, xanchor="left", yanchor="top",
            font=dict(size=11, color=_sum_fg), bgcolor=_sum_bg,
            bordercolor="rgba(128,128,128,0.4)", borderwidth=1, borderpad=3,
            row=1, col=1,
        )
        # ---- 段级别 / 高级别 走势类型角标（2026-09-23 用户需求）----
        # 本级别=段中枢（比 zd/zg），高级别=升级中枢（比 dd/gg），各自数依次同向
        # 不重叠中枢链：≥2 趋势 / ==1 盘整。两级可同时存在、绝不混用中枢。
        if getattr(config, "SYS_SEGMENT_ENABLED", False):
            try:
                ms = engine.market_state()

                def _lvl_txt(node, name):
                    t, mv, n = node["type"], node["move"], node["n"]
                    if t == "trend":
                        return f"{name}{'上' if mv == 'up' else '下'}趋势×{n}"
                    if t == "consolidation":
                        return f"{name}盘整×{n}"
                    return f"{name}未成势"

                _line2 = (f"段走势：{_lvl_txt(ms['base'], '本级别')}"
                          f" · {_lvl_txt(ms['high'], '高级别')}")
                _h3 = ms.get("higher")
                if _h3 is not None:
                    _line2 += f" · {_lvl_txt(_h3, '第3层')}"
                # 共振（2026-09-24 用户裁决：第 2 层无趋势时用第 3 层参与判定）
                _reson_lv = None
                _rs_fn = getattr(engine, "resonance_level", None)
                if callable(_rs_fn):
                    _reson_lv = _rs_fn(ms["base"]["move"], ms)
                _reson = _reson_lv is not None
                if _reson:
                    _line2 += "  ★趋势共振" if _reson_lv == 2 else "  ★趋势共振(第3层)"
                _r_col = "#C0392B" if _reson else _sum_fg
                fig.add_annotation(
                    x=0.005, y=0.94, xref="x domain", yref="y domain",
                    text=_line2, showarrow=False, xanchor="left", yanchor="top",
                    font=dict(size=11, color=_r_col), bgcolor=_sum_bg,
                    bordercolor="rgba(128,128,128,0.4)", borderwidth=1,
                    borderpad=3, row=1, col=1,
                )
            except Exception:  # noqa: BLE001
                pass
        return 1
    except Exception as exc:  # noqa: BLE001
        from logger import get_logger
        get_logger("chart").warning("走势类型角标渲染失败: %s", exc)
        return 0


def _add_seg_window_band(fig, windows, show: dict, x_start, x_end,
                         y_lo: float, y_hi: float, dark: bool) -> int:
    """段背驰**窗口**区间带（2026-09-22「窗口 / 点」分层）。

    分层口径：**背驰段＝窗口**（持续态：进入 → 保持 → 力度追平离开）、
    **一买/一卖＝点**（锚定价位、价格越界作废）。窗口用**区间带**表达「何时进入、
    何时离开」；点用标记（见 `_add_signal_markers`）。窗口按用户政策**不推送**，
    因此区间带是它在图上唯一的可见出口。

    windows —— [{"start": dt, "end": dt|None, "div_type": "seg_win_top"/"seg_win_bot",
                 "open": bool}, ...]；`end=None` 表示**仍在窗口内** → 画到 x_end。

    ⚠️ 沿用段中枢的成熟写法：矩形点集**用 None 分隔**累加后合并成**单条** trace
    （`mode="none"` + `fill="toself"` + `connectgaps=False`），不用 `fig.add_shape`
    —— 后者元素数随窗口数增长，且与 uirevision / 属性跳变铁律打架。
    """
    if not (show or {}).get("seg_win", True) or not windows:
        return 0
    _up, _down = _theme.up_down(dark)
    # 顶背驰窗口出现在**上行段末端**（风险提示）→ 取「涨」色；底窗口镜像取「跌」色。
    # 与信号卡的 accent 口径一致（_render_signal_cards: top→_up / bot→_down）。
    _fx: dict[tuple, list] = {}
    _fy: dict[tuple, list] = {}
    for w in windows:
        _s = w.get("start")
        _e = w.get("end")
        if _s is None:
            continue
        if _e is None:
            _e = x_end
        if _e < x_start or _s > x_end:
            continue
        _is_top = w.get("div_type") == "seg_win_top"
        _k = (_is_top, bool(w.get("open")))
        _fx.setdefault(_k, []).extend([_s, _e, _e, _s, _s, None])
        _fy.setdefault(_k, []).extend([y_lo, y_lo, y_hi, y_hi, y_lo, None])
    _n = 0
    for _k in sorted(_fx, key=lambda t: (t[0], t[1])):
        _is_top, _open = _k
        _base = _up if _is_top else _down
        fig.add_trace(
            go.Scatter(
                x=_fx[_k], y=_fy[_k],
                mode="none", fill="toself", connectgaps=False,
                fillcolor=_rgba(_base, 0.13 if _open else 0.07),
                hoveron="fills", hoverinfo="skip",
                name=(("段顶" if _is_top else "段底")
                      + ("背驰窗口·进行中" if _open else "背驰窗口")),
                legendgroup="seg_win", showlegend=True,
            ),
            row=1, col=1,
        )
        _n += 1
    return _n


def build_figure(
    engine,
    lookback: int | None = None,
    signals: Sequence[dict] | None = None,
    title: str = "",
    show: dict | None = None,
    bi_min_amp_pct: float | None = None,
    template: str | None = None,
    height: int | None = None,
    y_range: tuple | None = None,
    ui_rev: int = 0,
    bars: Sequence | None = None,
    x_range: tuple | None = None,
    live_bar: dict | None = None,
    live_price: float | None = None,
    windows: Sequence[dict] | None = None,
) -> go.Figure:
    """构建「K线 + 笔 + 中枢 + 信号」主图，外加 MACD 副图。

    show / bi_min_amp_pct：面板侧栏的**运行时覆盖**（纯显示层），
    不传则回落 config 集中配置。不直接改全局 config（避免多会话串扰）。
    height：图表高度（像素），None 时用默认 680（P2-6 高度分档）。
    y_range：(lo, hi) 固定主图 y 轴区间（Y 轴双击自适应，见 panels/chart_bridge）；
    None 表示自动范围。
    ui_rev：uirevision 修订号——进入自适应时 +1，使 Plotly 丢弃旧的
    用户缩放状态、让 y_range 干净生效；平时保持不变以保住 x 缩放。

    2026-09-14「计算与视图解耦」新增三参：
    bars    —— **视图口径**的K线序列（K线仓全量，可能上万根）。只用于画K线，
               不参与任何计算；None 时回落到 engine.bars（旧行为）。
    x_range —— 显式 x 可视区间 (x0, x1)。给定则**只渲染区间内**的K线
               （超出 CHART_MAX_RENDER_BARS 时按整数倍聚合），保证 2 万根深度也不卡。
               注意：结构层（笔/中枢/信号）仍来自 engine，只是按同一区间裁剪显示。
    live_bar / live_price —— 未收盘的当前K线与最新价：画成半透明 LIVE 蜡烛 +
               最新价横线，**只画不入引擎**（引擎吃的是已收盘序列）。
    lookback —— 兼容旧调用方：x_range 为空时取最近 N 根；None/0 = 取全量。
    """
    _show = {
        "fx": config.CHART_SHOW_FX, "bi": config.CHART_SHOW_BI,
        "bi_num": config.CHART_SHOW_BI_NUM,
        "zs": config.CHART_SHOW_ZS,
        "signals": config.CHART_SHOW_SIGNALS,
        # 笔级背驰**视觉标记**的独立开关（用户 2026-09-29：图上默认不显示）。
        # 拆出来的原因见 `_add_signal_markers` 开头注释：背驰段与买卖点共用图层，
        # 不独立门控就无法「只关背驰、留买卖点」。
        "bi_div": config.CHART_SHOW_BI_DIV,
        # ---- 段体系图层（P5，方案 §3）：总闸 CHART_SHOW_SEGMENT × 元素级 ----
        # SYS_SEGMENT_ENABLED=0 时 engine.seg_list/seg_zs_list 直接返回 []、
        # check_segment_divergence 返回 has_divergence=False，渲染层天然空转，
        # 无需在此重复判 SYS 开关（渲染优先级公式在引擎侧已闭合）。
        "seg": config.CHART_SHOW_SEGMENT and config.CHART_SHOW_SEG,
        "seg_zs": config.CHART_SHOW_SEGMENT and config.CHART_SHOW_SEG_ZS,
        "seg_trend_div": config.CHART_SHOW_SEGMENT
        and config.CHART_SHOW_SEG_TREND_DIV,
        "seg_cons_div": config.CHART_SHOW_SEGMENT
        and config.CHART_SHOW_SEG_CONS_DIV,
        # P2-2（2026-09-19 段系统审计）：段级买卖点图上标记
        "seg_bp": config.CHART_SHOW_SEGMENT and config.CHART_SHOW_SEG_BP,
        # 段背驰**窗口**区间带（2026-09-22 窗口/点分层）：窗口＝持续态，用区间带；
        # 点（一买/一卖）用标记。窗口不推送，**区间带是它唯一的可见出口**。
        "seg_win": config.CHART_SHOW_SEGMENT and config.CHART_SHOW_SEG_WIN,
    }
    if show:
        _show.update({k: bool(v) for k, v in show.items() if k in _show})
    _min_amp = (config.CHART_BI_MIN_AMP_PCT if bi_min_amp_pct is None
                else float(bi_min_amp_pct))
    _dark = "dark" in (template or "")
    _height = int(height) if height else 680

    # ---- 可视K线子集（P3 渲染瘦身）----
    # 画K线用 bars（视图口径，可能上万根）；缠论结构仍来自 engine（计算口径）。
    _bars_explicit = bars is not None
    _bars_src = list(bars) if _bars_explicit else list(engine.bars)
    _max_render = int(getattr(config, "CHART_MAX_RENDER_BARS", 2500) or 2500)
    # P2-10（2026-09-17 审计修复）：指纹原本只有 (dt, close) —— 未收盘那根只改
    # high/low 而 close 不变时，指纹不变化 → 缓存命中旧图，最新价动线/影线不刷新。
    # 补上 open/high/low，让"未收盘K线的任何变动"都能让缓存失效。
    _live_fp = (None if not live_bar
                else (str(live_bar.get("dt")),
                      float(live_bar.get("open") or 0),
                      float(live_bar.get("high") or 0),
                      float(live_bar.get("low") or 0),
                      float(live_bar.get("close") or 0)))

    _x0 = _x1 = None
    if x_range:
        try:
            _x0, _x1 = x_range[0], x_range[1]
            if not (_x1 > _x0):
                _x0 = _x1 = None
        except (TypeError, IndexError, ValueError):
            _x0 = _x1 = None

    _view_valid = _x0 is not None
    if _view_valid:
        sel = [b for b in _bars_src if _x0 <= b.dt <= _x1]
        if not sel:
            # 视窗落在数据之外（切周期 / 换数据源后残留的旧锚点）→ 视窗作废，
            # 回落到最近一段，**且不回写 range**（否则图表一片空白）。
            _view_valid = False
    if not _view_valid:
        if lookback:
            # 旧调用方显式指定根数（bars=None 走 engine.bars 时最常见）
            sel = _bars_src[-int(lookback):]
        elif _bars_explicit:
            # 面板已按发送窗口裁好 bars 传入 → 整窗渲染；聚合仍受 _max_render 约束。
            # （旧 bug：这里再切 LOOKBACK_DEFAULT=1000，导致 store 加载到 5000/20000
            #   也永远只画最后 1000 根 →「加载不了更多K线」。）
            sel = _bars_src
        else:
            sel = _bars_src[-int(config.LOOKBACK_DEFAULT):]
    if not sel:
        return go.Figure()

    draw_bars = _aggregate_bars(sel, _max_render)
    x_start = sel[0].dt
    x_end = sel[-1].dt

    # ---- P0-2 图级缓存：内容键 + 全部影响渲染的参数 + 信号指纹 ----
    # 2026-09-14：bars 序列长度、x 区间、live 蜡烛都参与键——任一变化都要重算，
    # 否则会出现「加载了更早历史但图没变」或「LIVE 蜡烛不更新」。
    # 2026-09-15：补上 **x_range 本身**（_view_fp）。此前只放 sel 的首尾 dt，
    # 两个不同的用户视窗可能算出同一对 (x_start, x_end) → 命中同一缓存条目 →
    # 返回**上一次构建时固化在 layout 里的 range**，把用户刚缩放的视窗顶回去。
    _view_fp = (None if not _view_valid else (str(_x0), str(_x1)))
    # 窗口区间带指纹（2026-09-22）：窗口数据来自 DB + 引擎快照，与引擎内容键无关，
    # 必须单独参与缓存键——否则新窗口开启/关闭后图表仍复用旧 Figure（带子不动）。
    _win_fp = tuple(
        (str(w.get("start")), str(w.get("end")), str(w.get("div_type")),
         bool(w.get("open")))
        for w in (windows or [])
    )
    _fkey = (
        _cache_key(engine), int(lookback or 0),
        tuple(sorted(_show.items())), float(_min_amp or 0.0),
        _dark, _height, _signals_fingerprint(signals),
        int(getattr(config, "CHART_MARKER_DEDUP_BARS", 0) or 0),
        tuple(y_range) if y_range else None, int(ui_rev),
        len(_bars_src), len(sel), str(x_start), str(x_end), _live_fp,
        None if live_price is None else round(float(live_price), 6),
        _view_fp, _win_fp,
    )
    _cached = _cache_get(_figure_cache, _fkey, _figure_lock)
    if _cached is not None:
        return _cached

    bars = draw_bars
    dts = [b.dt for b in bars]

    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.74, 0.26], vertical_spacing=0.03,
        subplot_titles=None,
    )

    # ---------------------------------------------------------- 段背驰窗口区间带
    # 2026-09-22（窗口/点分层）：窗口是持续态，用**区间带**表达「何时进入/离开」。
    # 画在**最底层**（先于K线）：半透明填充不遮价格，也不压住任何一个标记。
    if windows and bars:
        _wlo = min(float(b.low) for b in bars)
        _whi = max(float(b.high) for b in bars)
        if _whi > _wlo:
            _wpad = (_whi - _wlo) * 0.06
            _add_seg_window_band(fig, windows, _show, x_start, x_end,
                                 _wlo - _wpad, _whi + _wpad, _dark)

    # ---------------------------------------------------------- K线
    # reserve_dt（2026-09-24）：为 LIVE 蜡烛在**主序列**末尾占一个槽位，
    # 使两者之间保持「一个周期」的等距（否则 Plotly 会把孤立单点 trace 贴住上一根）。
    # 仅在确实要画 LIVE 且其 dt 晚于已收盘末尾时留位；否则不留（避免右侧多余空白）。
    _live_dt = None
    if live_bar:
        _live_dt = live_bar.get("dt") if isinstance(live_bar, dict) else None
        if _live_dt is not None and dts and _live_dt <= dts[-1]:
            _live_dt = None          # 不晚于已收盘末尾 → 不重复占位
    _add_candles(fig, dts, bars, _dark, reserve_dt=_live_dt)

    # ---------------------------------------------------------- LIVE 蜡烛（P1）
    # 未收盘的当前K线：半透明 + 灰边框。**只画不入引擎**——引擎吃的是已收盘序列，
    # 这根还在变动中，进引擎会让笔/中枢/背驰在收盘前反复跳变。
    _add_live_candle(fig, live_bar, _dark)

    # ---------------------------------------------------------- 分型（顶/底）
    # 说明：包含关系处理在 czsc 内部完成（K线合成时已标准化），
    # 这里只做可视化，不复算，保证与笔端点严格同源。
    # P2-2 降噪：全量分型（实测 173 个 / 999 根）密集处糊成一片；
    # 真正有结构意义的分型恰好就是笔的端点，故**只画构成笔端点的分型**。
    if _show["fx"]:
        _add_fx_markers(fig, engine, x_start, _dark)

    # ---------------------------------------------------------- 笔
    # P1-4：同向笔合并为一条 trace。
    if _show["bi"]:
        _add_bi_layer(fig, engine, _show, x_start, x_end, live_bar, _min_amp, _dark)

    # ---------------------------------------------------------- 中枢（P1 重写）
    # 2026-09-21 重构：中枢渲染抽取为 _add_zs_markers（可单测）。
    # 2026-09-29 P1-1：改用 `_mark_expanded_zs` —— **展示真实箱体**（不再画合并后的
    #   包络），扩张关系以标记承载（`expanded`/`expands_next`，供需要时上角标）。
    #   口径不变处：方向分 fill/边框两组 trace、编号 + 右轴 ZG/ZD 价格标注。
    if _show["zs"]:
        _add_zs_markers(
            fig,
            engine._mark_expanded_zs(engine.valid_zs_list),
            lambda z: engine._zs_direction(z) == Direction.Up,
            x_start, dts[-1], _dark)

    # ---------------------------------------------------------- 背驰信号
    # 2026-09-21 重构：信号标记渲染抽取为 _add_signal_markers（可单测），
    # 并落地「暂定(provisional)/已确认信号图上区分」P1。门控/样式/去重逻辑均在其内。
    # bars 传入的用途只有一个：**显示层校正**「价格不属于其时刻」的标记落点
    # （虚空卖点）——见 `_snap_marker_time`。DB 的 bar_dt 语义不受影响。
    _add_signal_markers(fig, signals, _show, dts, x_start, x_end, _dark, bars=bars)

    # ---------------------------------------------------------- MACD 副图
    _add_macd(fig, engine, x_start, _dark)

    # ---------------------------------------------------------- 段体系（P5，2026-09-18）
    # 渲染优先级 = SYS_SEGMENT_ENABLED AND CHART_SHOW_SEGMENT AND 元素级开关。
    # 段线/段中枢/段背驰三层独立门控，互不依赖。
    if _show.get("seg") or _show.get("seg_zs") or _show.get("seg_trend_div") or _show.get("seg_cons_div"):
        _add_segment_layer(fig, engine, _show, x_start, x_end, _dark)

    # ---------------------------------------------------------- 走势类型角标（P2-5）
    # 复用引擎的走势判定：趋势(同向中枢≥2)/盘整，与同向中枢链的移动方向。
    _add_trend_label(fig, engine, _dark)

    # ---------------------------------------------------------- 布局
    fig.update_layout(
        # 标题固定在左上角、留在绘图区**之外**（margin 区）；图例改到绘图区**内部顶部**，
        # 两者上下分离 —— 修复「标题文字压住图例」的重叠问题（2026-09-24 用户反馈）。
        title=dict(text=title, font=dict(size=14), x=0.0, xanchor="left"),
        height=_height,
        margin=dict(l=50, r=24, t=56, b=36),
        # D1：主题跟随——不写死 plotly_white，由调用方按 Streamlit 主题传入，
        # 暗色主题下传 plotly_dark，避免图表白底与页面暗色割裂。
        template=template or "plotly_white",
        # P0-1 uirevision：自动刷新（默认 30s）时保持用户缩放/平移。
        # 值绑定 symbol-interval + ui_rev：同标的刷新保持视图、切标的自动复位；
        # 进入 Y 轴自适应时 ui_rev +1，丢弃旧缩放状态让 y_range 干净生效。
        uirevision=(f"{getattr(engine, 'symbol', '')}-"
                    f"{getattr(engine, 'interval', '')}-a{int(ui_rev)}"),
        hovermode="x unified",
        legend=dict(
            orientation="h", yanchor="top", y=0.995,
            xanchor="left", x=0, font=dict(size=11),
            bgcolor="rgba(0,0,0,0)",
        ),
        xaxis_rangeslider_visible=False,
        # 滚轮缩放：dragmode=pan 拖拽平移；滚轮缩放由 st.plotly_chart(config=...) 控制
        dragmode="pan",
    )
    fig.update_yaxes(title_text="价格", row=1, col=1)
    fig.update_yaxes(title_text="MACD", row=2, col=1)
    fig.update_xaxes(showgrid=False, row=1, col=1)
    fig.update_xaxes(showgrid=False, row=2, col=1)
    # P0-3 十字准线：随鼠标显示虚线，精确读价读时
    fig.update_xaxes(showspikes=True, spikemode="across",
                     spikedash="dot", spikethickness=1,
                     spikecolor=_theme.SPIKE, row=1, col=1)
    fig.update_yaxes(showspikes=True, spikemode="across",
                     spikedash="dot", spikethickness=1,
                     spikecolor=_theme.SPIKE, row=1, col=1)
    # 副图 x 轴十字线（P1-1，2026-09-16）：hovermode="x unified" 下副图 x 轴
    # 此前未设 showspikes，主图有虚线、MACD 副图没有。补齐使主副图十字光标同步。
    fig.update_xaxes(showspikes=True, spikemode="across",
                     spikedash="dot", spikethickness=1,
                     spikecolor=_theme.SPIKE, row=2, col=1)
    fig.update_xaxes(fixedrange=False)
    fig.update_yaxes(fixedrange=False, row=1, col=1)
    # Y 轴双击自适应：给定区间则固定 y 轴范围（用户拖动/缩放 y 会触发
    # plotly_relayout → 前端上报退出自适应，见 web.py _Y_ADAPTIVE_JS）。
    if y_range is not None:
        _lo, _hi = float(y_range[0]), float(y_range[1])
        if _hi > _lo:
            fig.update_yaxes(range=[_lo, _hi], autorange=False, row=1, col=1)
    fig.update_yaxes(fixedrange=True, row=2, col=1)  # MACD 副图 y 轴固定，随主图联动

    # ---------------------------------------------------------- x 区间回写（P1/P2）
    # 显式回写用户当前的 x 可视区间：自动刷新（10s）重跑时视图不跳位。
    #
    # ⚠️ 2026-09-15 修复：原实现 `_r1 = max(_x1, x_end)` —— 只要用户视窗右边界早于
    # 数据末端（即正在看历史区段），右边界就被**强行拉到数据末端**，span 同时被放大，
    # 表现为「一缩放就被拉回最右、缩放级别也变了」。
    # 现在严格按用户区间回写；是否需要跟随新K线由 chart_bridge.resolve_view()
    # 的「贴边跟随」判定（只有视窗本来就贴着最右端时才整体右移，span 不变）。
    if _x0 is not None and _view_valid:
        # SIM105：用 contextlib.suppress 替代 try/except/pass
        with contextlib.suppress(TypeError, ValueError):
            fig.update_xaxes(range=[_x0, _x1], row=1, col=1)

    # ---------------------------------------------------------- 最新价横线（P1）
    # 只在有未收盘K线时画（收盘后最新价＝最后一根收盘价，横线无额外信息量）。
    if live_price is not None:
        try:
            _lp = float(live_price)
            _base = engine.current_price
            _up_c, _down_c = _theme.up_down(_dark)
            _lpc = _up_c if (_base is None or _lp >= float(_base)) \
                else _down_c
            fig.add_hline(
                y=_lp, row=1, col=1,
                line=dict(color=_rgba(_lpc, 0.75), width=1, dash="dot"),
                annotation_text=f"{_lp:,.4f}",
                annotation_position="right",
                annotation_font=dict(size=10, color=_lpc),
            )
        except Exception as exc:  # noqa: BLE001  # 横线失败不影响主图
            from logger import get_logger
            get_logger("chart").warning("最新价横线渲染失败: %s", exc)

    # P0-2：写入图级缓存（只读复用；调用方不得继续修改返回的 Figure）
    _cache_put(_figure_cache, _fkey, fig, _figure_lock, _FIG_CACHE_MAX)
    return fig
