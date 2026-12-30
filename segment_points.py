"""段级买卖点（Segment Buy/Sell Points）——原教旨派实现（缠论买卖点定理）。

纯函数模块：**不 import czsc / 数据库 / Streamlit**，对 `Segment` / `SegmentZS`
做鸭子类型读取（只需 `.direction` / `.high` / `.low` / `.start_dt` /
`.confirmed` / `.kind`），便于脱网单测。引擎只做「门控 + 缓存 + 锁 + 力度取数」。

════════════════════════════════════════════════════════════════════════
一、三类买卖点的缠论定义与在本段系统中的定位
════════════════════════════════════════════════════════════════════════

【第一类】seg_buy1 / seg_sell1
  定义（缠论买卖点定理）：下跌趋势（或盘整）中，最后一个段中枢之后的**离开段**
  向下创新低（卖出镜像：向上创新高），但离开段力度（段级同向 MACD 面积）弱于
  **进入段** → 底背驰（顶背驰）成立，**该离开段的终点**即第一类买点（卖点）。
  ⚠️ 2026-09-27 口径（用户两张示意图）：「买卖点都应该锚定在产生买卖点段的**终点**
     而不是最高点」⇒ 段点**价位**取 `Segment.end_px`（= 段的终点 = 末笔/虚拟笔终点价），
     与**标记落点**（`config.seg_mark_field()`，同一根 K 线）一致；
     而"突破 ZG/ZD""相对参照创新高"等**形态门**仍用 `Segment.high/low`（段内极值）——
     两者刻意分开：形态门回答"这波涨/跌到哪"，价位回答"卖点标在哪个价"。
  定位：
    · 离开段 = 最后一个**已确认**段（404 后验口径，末段 confirmed=False 不参与）；
    · 进入段 = 该段中枢之前紧邻的同向已确认段；
    · 形态与力度判据**完全复用** `segment_divergence`（突破 ZG/ZD + 创新高/新低
      + 面积比 < 阈值），因此**段一买 ≡ 段底背驰、段一卖 ≡ 段顶背驰**，
      属同一事件族，推送层必须做孪生去重（见 main._FAMILY_TWINS）。
  严格口径开关：`require_trend=True` 时只认趋势背驰（末尾依次同向中枢链 ≥
  SEG_TREND_MIN_ZS），盘整背驰不判买卖点；默认 False（盘整背驰亦成立，漏报优先）。

【第二类】seg_buy2 / seg_sell2
  定义：第一类买卖点之后，走势先反向一段（一买后的上涨段），随后**再次同向**
  回调（卖出镜像：反抽），该回调段极值**不破**第一类买卖点 → 该回调段的**终点**即
  第二类买卖点（价位同样取 `Segment.end_px`；判据仍用回调段极值 `last.low/high`）。
  （禅师原文：一买后的第一次回调不创新低，其结束点即二买。）
  定位：
    · 锚定段（回调/反抽段）= 最后一个已确认段，方向必须与信号同向（买=down）；
    · 一买候选 = 锚定段**往前数第二个同向段**（中间恰好隔一个反向段 →
      保证是"第一次回调"，第二次及以后的回调不再报，避免重复信号）；
    · 候选必须自身满足第一类形态：位于某段中枢之后 + 跌破该中枢 ZD（卖出镜像 ZG）
      + 相对进入段创新极值 + 力度衰竭（area(候选) < area(进入段)）；
    · 判定：锚定段 low > 候选 low（卖出镜像 high < 候选 high）→ 成立。

【第三类】seg_buy3 / seg_sell3
  定义（第 20 课第三类买卖点定理）：段中枢之后**第一次向上离开**（突破 ZG）
  → **紧邻的下一个向下回试段**低点不回到中枢内（> ZG）→ 该回试段低点即三买。
  卖出镜像：向下离开跌破 ZD → 紧邻向上反抽段高点 < ZD → 三卖。
  定位：
    · 离开段 = 末段中枢成员段之后**第一个**突破 ZG/ZD 且方向正确的段；
    · 回试段 = 离开段的**紧邻下一段**（唯一性：第二次及以后回试不报），且必须是
      最后一个已确认段（即信号刚刚成立，不报陈旧信号）。

════════════════════════════════════════════════════════════════════════
二、与主系统的一致性约定
════════════════════════════════════════════════════════════════════════
  1. **404 后验**：只有 confirmed=True 的段才可能被判为买卖点锚定段（末段恒
     False、不参与），与 `segment_zs` / `segment_divergence` 完全同口径；
  2. **退化段排除**：kind ∈ {provisional, break} 的段不参与（活段未定型、
     毁坏笔单笔段无结构意义）——段中枢侧只用 confirmed，此处额外排除 break；
  3. **去重锚点** = 锚定段的 `start_dt`（段划分稳定后不再变化），由 main 层
     用 `MonitorContext.alerted_bi(point_type)` 比对，跨收盘/心跳两条链路共享；
  4. **优先级**：同一时刻只报一个买点 / 一个卖点，顺序 第一类 → 第三类 → 第二类
     （与笔级 `_scan_side_points` 的顺序一致，保证跨体系行为可预期）；
  5. **力度口径**：段级同向 MACD 面积由引擎注入（`_seg_macd_area`），
     缺失/为 0 时按"漏报优先"退回形态判定（见 `second_point` 的 require_div）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import config  # 极值性门控开关 SEG_POINT_REQUIRE_EXTREME_SEG（2026-10-16）
import segment  # 纯函数模块，SEG_SKIP_KINDS 单一来源（2026-09-19 审计）
import segment_zs  # 只为 `body_end_of()`："中枢之后"分界线的容错取值

#   （2026-10-03）。`segment_zs` 只依赖 `segment`，与此处无导入环。

# 事件类型常量（signals.div_type 取值）。刻意与笔级 buy1/buy2/buy3 区分：
# signals 表唯一键是 (symbol, interval, bar_dt, div_type)，段级与笔级信号必须
# 能同根K线共存，因此段级一律带 seg_ 前缀。
SEG_BUY1, SEG_BUY2, SEG_BUY3 = "seg_buy1", "seg_buy2", "seg_buy3"
SEG_SELL1, SEG_SELL2, SEG_SELL3 = "seg_sell1", "seg_sell2", "seg_sell3"
SEG_BUY_TYPES = (SEG_BUY1, SEG_BUY2, SEG_BUY3)
SEG_SELL_TYPES = (SEG_SELL1, SEG_SELL2, SEG_SELL3)
SEG_POINT_TYPES = SEG_BUY_TYPES + SEG_SELL_TYPES
# 2026-12-17（用户选 B）：「盘整背驰候选」= 单中枢（同向中枢链=1）时的背驰候选。
#   原文 27 课：「如果在第一个中枢就出现背驰，那不会是真正意义上的背驰，只能算是
#   盘整背驰」⇒ **不是一买/一卖**：
#     · 独立类型，不算 seg_buy1/seg_sell1；
#     · 不进一买一卖登记（`_seg1_state`/`_seg1_by_zs`，二类前提门查不到）；
#     · 不产信号载荷（main 不落库不推送），只作图上提示；
#     · 由 `chanlun_engine._seg_fractal_candidate` 在 `div_level=consolidation`
#       时用它（原来会冒充 seg_buy1/seg_sell1）。
SEG_CONS_BUY, SEG_CONS_SELL = "seg_cons_buy", "seg_cons_sell"
SEG_CONS_TYPES = (SEG_CONS_BUY, SEG_CONS_SELL)

# div_level 取值（面板「级别」列）
LEVEL_SEG_BUY = "seg_buy"
LEVEL_SEG_SELL = "seg_sell"

# 不参与买卖点定位的退化段类型（见模块 docstring 一致性约定第 2 条）
# 2026-09-19 审计：值上提至 segment.SEG_SKIP_KINDS 作单一来源，
# 段中枢/段背驰/段买卖点三处共用同一口径，不再各自维护元组。
SKIP_KINDS = segment.SEG_SKIP_KINDS


@dataclass
class SegPointResult:
    """一次段级买卖点判定的完整结果。"""

    has_signal: bool = False
    point_type: str | None = None      # seg_buy1 / seg_sell3 ...
    is_buy: bool = True
    level: str | None = None           # 第一类：trend / consolidation；二三类：None
    message: str = ""
    # ⚠️ 2026-11-13（task-14 口径修复）：`signal_price` = **判据极值**
    #   （一/二买=锚定段 low、一/二卖=锚定段 high；三买=回试段 low、三卖=反抽段 high）。
    #   修复前是「锚定段终点价 end_px」，与判据（段 low/high）分离，导致：
    #   ① 买点信号价平均高于判据低点 11.2% 段幅（卖点镜像更差）；
    #   ② `point_broken` 用信号价判作废 ⇒ 结构仍有效时也被标作废（实测 94.7% ever-broken）。
    #   现在二者**同源**：图/推送显示的价位就是判据价位，破位判定才与结论一致。
    signal_price: float | None = None
    # 旧口径（锚定段终点价 end_px）：仅保留作展示/审计，不参与判定与破位。
    ref_end_px: float | None = None
    # 信号价（判据极值）出现的**时间**：图表落点必须用它，不能用段终点。
    # 2026-11-14 修复：R22 把 signal_price 从 end_px 改为段 high/low 后，
    # 图表横坐标仍取 end_dt，导致"卖点画在下跌段里"（图上价位是顶、横坐标是段尾）。
    price_dt: datetime | None = None
    # 真实「判据极值」出现时间（2026-12-15 新增，**仅显示/审计用**）。
    # R70（2026-11-18）把结构点的 `price_dt` 覆写成报出根（见
    # `chanlun_engine._seg1_gate_and_register`），导致图上 `gap_bars` 恒为 0；
    # 这里保留覆写前的原值，供回放算「真实极值 → 报出根」的距离。
    # 分型候选不覆写 price_dt，anchor_dt 留空时消费方回退 price_dt。
    anchor_dt: datetime | None = None
    seg_start_dt: datetime | None = None   # 锚定段起点（去重键）
    seg_idx: int = -1                  # 锚定段在 segments 列表中的下标
    zs_zd: float | None = None
    zs_zg: float | None = None
    # 本点**所属中枢**的稳定标识＝该中枢首段（`seg_indices[0]`）的 `start_dt`
    # （与 `chanlun_engine._zs_identity` 同算法）。供引擎做「同一中枢不重报」去重
    # （2026-10-05 用户口径 C，见 `chanlun_engine._seg2_state`）。
    # ⚠️ 不能用 `zs_zd/zs_zg` 当键：箱体可能被重绘（tentative）⇒ 同一中枢看起来像换了新的。
    zs_start_dt: datetime | None = None
    area_in: float = 0.0
    area_out: float = 0.0
    ratio: float | None = None
    confidence: str = "中"
    # 2026-11-15 R31：触发方式。
    #   None      = 结构触发（现有段/中枢形成后报出）
    #   "fractal" = 分型触发候选（顶/底分型确认当根；仍 provisional，等结构确认/撤销）
    trigger_mode: str | None = None
    # R35：二买/三买、二卖/三卖重合标签（空=单一类型）。
    overlap_points: tuple[str, ...] = ()
    provisional: bool = False       # 当下模式：信号锚在未确认的暂定末段上（可能重绘）
    # ---- 多级别走势共振（2026-09-23 用户需求）----
    resonance: bool = False         # 本/高级别同为趋势、同向，且本信号方向一致 → 特别标识
    resonance_level: int | None = None  # 共振级别：2＝高级别层／3＝第 3 层（2026-09-24 用户裁决）
    base_trend: str | None = None   # 本级别走势类型 trend/consolidation/none
    high_trend: str | None = None   # 高级别走势类型 trend/consolidation/none
    trend_move: str | None = None   # 共振/本级别移动方向 up/down/None


def _price_dt_for(seg, price: float | None):
    """信号价对应的极值时间：tail/ext 极值优先，回退段终点。

    段对象里的 `ext_dt` = 「区间内同向极值笔终点」；`tail_ext_dt` = 尾部延伸极值。
    只用于图表/推送落点，不参与任何判据。
    """
    if seg is None or price is None:
        return None
    try:
        p = float(price)
    except (TypeError, ValueError):
        return None
    for px_name, dt_name in (("tail_ext_px", "tail_ext_dt"),
                             ("ext_px", "ext_dt")):
        px = getattr(seg, px_name, None)
        dt = getattr(seg, dt_name, None)
        if px is not None and dt is not None:
            try:
                if abs(float(px) - p) <= max(1e-9, abs(p) * 1e-9):
                    return dt
            except (TypeError, ValueError):
                pass
    return getattr(seg, "ext_dt", None) or getattr(seg, "end_dt", None)


def _usable(seg, allow_tentative: bool = False) -> bool:
    """段是否可作为买卖点锚定段。

    事后模式（默认）：`confirmed` 且 `kind ∉ SKIP_KINDS`（provisional 活段、break
    单笔段、race 模式 single 单笔段都排除）。
    当下模式（allow_tentative=True）：**额外放行未确认的末段 provisional**（活段）作
    锚定段，使信号在段还没走完的当下即产出（结果标 provisional、可能重绘）；
    break / single 单笔段始终排除（无结构意义，与是否当下无关）。

    ⚠️ 活段另加一条**笔数门槛**：必须 ≥3 笔（2026-09-27 用户拍板「虚拟段必须有三笔」）。
    笔数的**奇偶**由段划分层保证（见 `segment.py` 模块头 4a），本处只管下限。
    """
    kind = getattr(seg, "kind", "normal")
    if kind in ("break", "single"):
        return False
    # ⚠️ 2026-12-15 修复：分层模式（SEG_LAYERED=1，R95 2026-12-12 起生产）的**虚拟段**
    #    kind 是 normal/broadening（不是 provisional）→ 只认 kind=="provisional" 会让
    #    `allow_tentative=True` 形同虚设 ⇒ 二/三类只能锚「已确认段」，要等段确认才报，
    #    实测滞后中位 40~46 根（用户口径「虚拟段分型成立那根就报」失效；一类因走
    #    `_seg_fractal_candidate`（直接看 segs[-1] 未确认段）不受影响，所以只坏二/三类）。
    #    这里把「未确认的分层虚拟段」与 provisional 同口径放行。
    _is_live = (kind == "provisional") or (
        bool(allow_tentative) and bool(getattr(seg, "_layered_virtual", False))
        and not bool(getattr(seg, "confirmed", False)))
    if _is_live:
        # 活段必须**至少三笔**（2026-09-27 用户拍板：「虚拟段必须有三笔」）。
        # 笔数的**奇数**侧由段划分层保证（`segment.py` 模块头 4a：活段不允许偶数笔）；
        # 此处只兜"不足三笔"——1~2 笔的活段没有结构意义（与 break / single 单笔段同理）。
        # 实测（BTCUSDT 15m，真盘 4999 根）：放行 1 笔活段 ⇒ 段点 36 / 一类 5 / 其中作废 1；
        # 不放行 ⇒ 34 / 3 / **0**（作废点归零）。
        i0, i1 = getattr(seg, "bi_indices", (0, -1))
        if (i1 - i0 + 1) < 3:
            return False
        # 事后模式：provisional 活段一律排除（与旧 SKIP_KINDS 口径一致）；
        # 当下模式：仅放行「未确认」的末段 provisional / 分层虚拟段，已确认的矛盾态不放行。
        return allow_tentative and not bool(getattr(seg, "confirmed", False))
    return bool(getattr(seg, "confirmed", False))


def _last_usable_idx(segments, allow_tentative: bool = False) -> int:
    """最后一个可用段的下标；没有则返回 -1。"""
    for i in range(len(segments) - 1, -1, -1):
        if _usable(segments[i], allow_tentative):
            return i
    return -1


def point_broken(div_type: str | None, anchor_px, bar_high, bar_low,
                 tol_pct: float = 0.0) -> bool:
    """点作废判据（**单一来源**，2026-09-22「窗口 / 点」分层）。

    一买/一卖是「点」：锚定在某价位上、宣称「此处是转折点」。价格越过该价位即
    这句断言的直接否证 —— 买点看**新低**（bar_low < 锚定价位）、卖点看**新高**
    （bar_high > 锚定价位）。

    ⚠️ 这是「破极值 ⇒ 失效」在本系统的**唯一**适用处：窗口（段背驰）由**力度**定义，
       创新极值＋力度衰竭正是背驰的成立条件，破极值**不关闭窗口**。

    调用方（同一把判据，避免实时与图上历史互相矛盾）：
      · 实时推送/撤回 —— `main._tent_break_check`（传最新K线的最值）；
      · 图上历史两态 —— `panels.data._replay_seg_point_history`。

    tol_pct：越界容差（%），仅作防抖余地；0 = 零容差（用户 2026-09-22 拍板）。

    ⚠️ `anchor_px` 必须传**判据极值**（2026-11-13 task-14 起二者同源）：
       修复前传的是「锚定段终点价 end_px」，与「段 low/high」判据分离，会出现
       「结构仍成立、价位已被判作废」。现在 SegPointResult.signal_price 即判据极值。
    """
    if anchor_px is None or div_type is None:
        return False
    try:
        _a = float(anchor_px)
        _hi, _lo = float(bar_high), float(bar_low)
    except (TypeError, ValueError):
        return False
    band = abs(float(tol_pct or 0.0)) * abs(_a) / 100.0
    _s = str(div_type)
    # 2026-12-17：盘整背驰候选（seg_cons_*）同样按「越过锚定价位即否证」标作废（×）。
    if _s.startswith(("seg_buy", "buy", "seg_cons_buy")):
        return _lo < _a - band        # 买点：跌破锚定低点 → 作废
    if _s.startswith(("seg_sell", "sell", "seg_cons_sell")):
        return _hi > _a + band        # 卖点：升破锚定高点 → 作废（镜像）
    return False


def usable_indices(segments, allow_tentative: bool = False) -> list[int]:
    """可用锚定段下标（段背驰与段买卖点共用的**单一来源**，2026-09-21 收敛）。

    严格口径 = 引擎段背驰链路（chanlun_engine._check_segment_divergence_impl）的历史
    内联副本，二者现已收敛为调用本函数：
      · break / single 单笔段恒排除；
      · normal 段要求 confirmed；
      · 活段（provisional 或分层虚拟段 `_layered_virtual`，未确认、≥3 笔）仅在
        `allow_tentative=True` 时放行；R126 起与 `_usable` 同判据，R127 起**全部虚拟段**
        （不限末段）一并放行 —— 与「已确认段」同等参与段背驰/连接段。
    注意与 `_usable(seg, allow_tentative=True)` 的差别：后者是无下标的单段谓词、无法表达
    「仅末段」，会对「非末段且未确认的 provisional」返回 True；本函数按引擎实际运行口径
    收紧（provisional 只认末段）。二者在「provisional 恒为末段」这一设计不变量下等价。
    """
    # R127（2026-12-18 用户拍板「放大虚拟段权限」）：**所有虚拟段**（不再只放行末段）
    # 与「已确认段」同样参与段背驰/连接段；`allow_tentative=False` 时退回只认已确认段。
    return [i for i, s in enumerate(segments)
            if _usable(s, allow_tentative)]


def anchor_extreme_ok(segs, res) -> bool:
    """产出时极值性门控（D2，2026-10-16）。

    只拦「首次产出」：锚定段非极值成段 → 不产出新点（不落库、不记账，故锚段变回
    极值后仍可产出）。已产出的点由 L1 去重/暂定槽位保护，不受本判据影响（D2 自动成立）。

    · 锚定段下标：优先 `res.seg_idx`（四类点），回落到 `res.leave_seg_idx`（段背驰离开段）；
    · 开关 `SEG_POINT_REQUIRE_EXTREME_SEG` 关 → 恒 True；取不到锚段 → **放行**
      （宁可多产，不可误杀 —— 项目纪律）。
    """
    if not bool(getattr(config, "SEG_POINT_REQUIRE_EXTREME_SEG", False)):
        return True
    si = getattr(res, "seg_idx", None)
    if si is None:
        si = getattr(res, "leave_seg_idx", None)
    if si is None:
        return True
    try:
        si = int(si)
    except (TypeError, ValueError):
        return True
    if not (0 <= si < len(segs)):
        return True
    return segment.is_extreme_formed(segs[si])


def _zs_before(zss, idx: int):
    """段下标 idx **之前**紧邻的那个段中枢（`body_end_idx < idx` 的最后一个）。

    ⚠️ 用 `body_end_idx`（本体+延伸末段，**不含离开段**）而不是 `seg_indices[-1]`：
    离开段并入成员后，后者是离开段自己 ⇒ 以离开段为候选的一类点会找不到中枢。
    """
    best = None
    for zs in zss:
        if not zs.seg_indices or segment_zs.body_end_of(zs) >= idx:
            continue
        if best is None or (segment_zs.body_end_of(zs)
                            > segment_zs.body_end_of(best)):
            best = zs
    return best


def _enter_seg(segments, zs, direction: str, allow_tentative: bool = False):
    """段中枢之前紧邻的同向已确认段（进入段，镜像段背驰的进入段口径）。"""
    if zs is None:
        return None, -1
    for i in range(zs.seg_indices[0] - 1, -1, -1):
        s = segments[i]
        if _usable(s, allow_tentative) and s.direction == direction:
            return s, i
    return None, -1


def _no(message: str, is_buy: bool) -> SegPointResult:
    return SegPointResult(has_signal=False, is_buy=is_buy, message=message)


# ---------------------------------------------------------------- 第一类
def first_point(
    *,
    is_buy: bool,
    has_div: bool,
    div_type: str | None,
    div_level: str | None,
    leave_seg,
    leave_idx: int,
    area_out: float,
    area_in: float,
    ratio: float | None,
    zs_zd: float | None = None,
    zs_zg: float | None = None,
    require_trend: bool = False,
    allow_tentative: bool = False,
    div_provisional: bool = False,
) -> SegPointResult:
    """第一类买卖点：**完全复用**段背驰的形态 + 力度裁决（一买≡底背驰）。

    require_trend=True 时要求 div_level == trend（严格缠论「下跌/上涨趋势末端」口径）；
    默认 False —— 盘整背驰同样产生第一类买卖点（缠论实务共识，且漏报优先）。

    「端点处反向分型成立」这道门**不在本函数**：它由引擎侧统一实现
    （`chanlun_engine._seg_points_impl` 末段门控：锚定段最后一笔方向须与段方向相反），
    六类买卖点共用。**不要再在这里加一道同类闸**——2026-09-22 复核时差点写成重复门。
    """
    # 局部导入：segment_divergence 同为纯函数模块，此处导入只为复用常量值，
    # 不构成对引擎/数据库的依赖（本模块仍可脱网单测）。
    from segment_divergence import EV_SEG_BOT, EV_SEG_TOP, LEVEL_TREND

    want = EV_SEG_BOT if is_buy else EV_SEG_TOP
    if not has_div:
        return _no("段背驰未成立，无第一类买卖点", is_buy)
    if div_type != want:
        return _no(
            f"段背驰方向不符（{'买点需底背驰' if is_buy else '卖点需顶背驰'}，"
            f"当前 {div_type}）", is_buy)
    if require_trend and div_level != LEVEL_TREND:
        # div_level 在此路径下恒非空（has_div 已前置校验），or "" 仅为满足静态类型
        _lv_cn = {"trend": "趋势", "consolidation": "盘整"}.get(
            div_level or "", div_level or "")
        return _no(f"严格口径要求趋势背驰，当前为{_lv_cn}背驰", is_buy)
    if leave_seg is None:
        return _no("取不到离开段，无第一类买卖点", is_buy)
    if not _usable(leave_seg, allow_tentative):
        return _no("离开段未确认（404 后验未完成），不判第一类买卖点", is_buy)

    side_cn = "买" if is_buy else "卖"
    # 段点**价位** = **判据极值**（2026-11-13 task-14 修复）：
    #   一买/二买 = 锚定段 low；一卖/二卖 = 锚定段 high。
    # 修复前取「锚定段终点价 end_px」，与判据（段 low/high）分离 —— 会同时造成
    #   ① 价位劣于判据（买更高/卖更低）；② 作废判据（point_broken）与结论不同源。
    # end_px 仅保留在 `ref_end_px` 供展示/审计。
    price = float(leave_seg.low) if is_buy else float(leave_seg.high)
    ref_end = float(leave_seg.end_px)
    lvl_cn = "趋势" if div_level == LEVEL_TREND else "盘整"
    head = (f"段一{side_cn}：{lvl_cn}{'底' if is_buy else '顶'}背驰成立——"
            f"离开段{'创新低' if is_buy else '创新高'}且力度衰竭")
    if area_in:
        detail = (f"（离开段/进入段 MACD 面积 {float(area_out):.4f}/"
                  f"{float(area_in):.4f}={float(area_out) / float(area_in):.3f}）")
    else:
        detail = f"（MACD 面积 {float(area_out):.4f}，进入段不可得）"
    return SegPointResult(
        has_signal=True,
        point_type=SEG_BUY1 if is_buy else SEG_SELL1,
        is_buy=is_buy,
        level=div_level,
        message=head + detail,
        signal_price=price,
        ref_end_px=ref_end,
        # 用 leave 对象自身的极值时间；连接段（合成对象）也带 ext_dt。
        price_dt=_price_dt_for(leave_seg, price),
        seg_start_dt=getattr(leave_seg, "start_dt", None),
        seg_idx=leave_idx,
        zs_zd=zs_zd, zs_zg=zs_zg,
        area_in=float(area_in), area_out=float(area_out), ratio=ratio,
        # 暂定身份有两个来源（2026-09-22 补齐）：①锚定段未确认；②**箱体本身可能重绘**
        # （中枢 tentative，由 sdiv.provisional 透传而来——引擎侧已把二者并过）。
        # 只算①会漏掉「中枢标了暂定、它派生的一买却没标」的不一致。
        provisional=(not bool(getattr(leave_seg, "confirmed", False))
                     or bool(div_provisional)),
        confidence="高" if div_level == LEVEL_TREND else "中",
    )


# ---------------------------------------------------------------- 第三类
def third_point(segments, zss, is_buy: bool,
                allow_tentative: bool = False) -> SegPointResult:
    """第三类买卖点：中枢后第一次离开 → 紧邻回试/反抽不回到中枢内。

    买点：中枢后第一个向上段突破 ZG（离开段）→ 紧邻的下一个向下段（回试段）
          低点 ≥ ZG（"不跌破"取等号，用户 2026-12-17 口径）→ 三买；
    卖点：镜像（跌破 ZD → 反抽段高点 ≤ ZD → 三卖）。
    回试段必须是**最后一个可用段**（信号刚刚成立），且第二次及以后回试不报。

    ⚠️ 本函数给出的 `signal_price` = 回试段极值（low/high）；**标记落点**由引擎
    `_seg_points_impl` 统一改写为「成立分型极值」（回试段终点分型，R124 2026-12-18
    用户口径）：三买/三卖标记的是**成立分型的低点/高点**（如 KORU 5m 2026-12-17
    三买：回试段低点 5.969 在第 1 笔，成立分型低点 5.981 在第三笔终点 03:35）。
    """
    if not segments or not zss:
        return _no("无线段或段中枢，无第三类买卖点", is_buy)
    last_idx = _last_usable_idx(segments, allow_tentative)
    if last_idx < 1:
        return _no("可用段不足，无第三类买卖点", is_buy)
    last = segments[last_idx]
    want_pull = "down" if is_buy else "up"          # 回试/反抽段方向
    want_leave = "up" if is_buy else "down"          # 离开段方向
    if last.direction != want_pull:
        return _no(
            f"最后确认段方向为 {last.direction}，非"
            f"{'向下回试' if is_buy else '向上反抽'}，无第三类买卖点", is_buy)

    # 只看**最后一个段中枢**：更早的中枢若有第三类买卖点，早在其后形成新中枢时
    # 就被历史化，不构成"当前刚成立"的信号。
    zs = zss[-1]
    # ⚠️ `base` ＝ 中枢本体+延伸的末段（**不含离开段**）：
    # 「中枢之后第一个突破 ZG/ZD 的段」正是离开段本身，若用 `seg_indices[-1]`
    # （＝离开段）当 base，区间 `range(base+1, ...)` 会从离开段之后起，恒找不到 ⇒ 三类点消失。
    base = segment_zs.body_end_of(zs)
    # 离开段：中枢之后第一个方向正确且突破 ZG/ZD 的段
    leave_idx = None
    for i in range(base + 1, len(segments)):
        s = segments[i]
        if not _usable(s, allow_tentative) or s.direction != want_leave:
            continue
        broke = (float(s.high) > float(zs.zg)) if is_buy \
            else (float(s.low) < float(zs.zd))
        if broke:
            leave_idx = i
            break
    # 回试段必须是离开段的**紧邻下一段**，且就是最后可用段（信号刚成立）
    if leave_idx is None or leave_idx + 1 != last_idx:
        return _no("未构成第三类买卖点形态（离开未完成，或回试段不是紧邻下一段）",
                   is_buy)
    if is_buy:
        # 2026-12-17 用户口径：「不跌破 ZG」取等号 → 低点 ≥ ZG 即不跌破（不回到中枢内）。
        if float(last.low) >= float(zs.zg):
            return SegPointResult(
                has_signal=True,
                point_type=SEG_BUY3, is_buy=True,
                message=(f"段三买：中枢后首次向上离开（破 ZG {float(zs.zg):.4f}）"
                         f"→ 紧邻回试不破 ZG（回试低点 {float(last.low):.4f}）"
                         f"；段点价 {float(last.end_px):.4f}"),
                # 段点价 = **判据极值**（回试段低点 low；2026-11-13 task-14 起同源）
                signal_price=float(last.low),
                ref_end_px=float(last.end_px),
                price_dt=_price_dt_for(last, float(last.low)),
                seg_start_dt=getattr(last, "start_dt", None),
                seg_idx=last_idx,
                zs_zd=float(zs.zd), zs_zg=float(zs.zg),
                # 三买/三卖**显式依赖该中枢**的 ZG/ZD：箱体若可能重绘（tentative），
            # 结论同样可能重绘 → 必须标暂定（2026-09-22 补齐第二个来源）。
            # 2026-09-22 五段模型追加第三来源：中枢为**临时**（formal=False，离开段
            # 未走出）时结论同样带暂定身份（临时中枢同样参与判定，但不产确认结论）。
            provisional=(not bool(getattr(last, "confirmed", False))
                         or bool(getattr(zs, "tentative", False))
                         or not bool(getattr(zs, "formal", True))),
                confidence="中",
            )
    elif float(last.high) <= float(zs.zd):
        return SegPointResult(
            has_signal=True,
            point_type=SEG_SELL3, is_buy=False,
            message=(f"段三卖：中枢后首次向下离开（破 ZD {float(zs.zd):.4f}）"
                     f"→ 紧邻反抽不升破 ZD（反抽高点 {float(last.high):.4f}）"
                     f"；段点价 {float(last.end_px):.4f}"),
            # 段点价 = **判据极值**（反抽段高点 high；2026-11-13 task-14 起同源）
            signal_price=float(last.high),
            ref_end_px=float(last.end_px),
            # ⚠️ 2026-12-15 修复：三卖分支**此前漏了 price_dt**（三买有、三卖没有；
            #    2026-11-13/14 给买卖加在极值时间时只补了买侧 → 三卖 price_dt=None
            #    ⇒ R70 后又变成报出根 ⇒ 回放算出的 gap_bars 恒为 0、真实滞后被隐藏。
            #    实测 BTC/BABA 4h 三卖：真实极值时间应在 11-05 12:00（反抽高点），
            #    报出却在 11-15 04:00，差 58 根。）
            price_dt=_price_dt_for(last, float(last.high)),
            seg_start_dt=getattr(last, "start_dt", None),
            seg_idx=last_idx,
            zs_zd=float(zs.zd), zs_zg=float(zs.zg),
            # 2026-09-22 修：卖点分支此前**漏标** provisional（买点侧见上方三买分支）。
            # 该字段是引擎「结束分型未成型则暂不触发」门控以及 main 层暂定分流的**唯一依据**，
            # 漏标会让暂定三卖冒充确认信号落库并占用去重键 —— 买卖必须严格对称。
            # 2026-09-22 五段模型：临时中枢（formal=False）同样参与、结论带暂定。
            provisional=(not bool(getattr(last, "confirmed", False))
                         or bool(getattr(zs, "tentative", False))
                         or not bool(getattr(zs, "formal", True))),
            confidence="中",
        )
    return _no("未构成第三类买卖点形态（回试回到中枢内）", is_buy)


# ---------------------------------------------------------------- 第二类
def second_point(
    segments, zss, is_buy: bool, *,
    area_fn=None, require_div: bool = False,
    allow_tentative: bool = False,
    seg1_broken_fn=None, seg1_exist_fn=None,
    seg1_info_fn=None,
) -> SegPointResult:
    """第二类买卖点（2026-11-15 R35 简化）。

    原文口径：一买/一卖之后，第一次回试/反抽不破一类点极值，即二买/二卖。
    它属于中枢震荡的次低/次高点，不要求二买段自身再创新低/背驰，也不要求
    一买与二买之间只有一根线段。

    前提：**该中枢下已经报出过同类一类点**（由 seg1_info_fn / seg1_exist_fn 提供）。
    `area_fn` / `require_div` 仅为兼容旧调用保留，不再参与判定（二买不需要背驰）。
    """
    if not segments:
        return _no("无线段，无第二类买卖点", is_buy)
    want_dir = "down" if is_buy else "up"

    usable = [(i, s) for i, s in enumerate(segments) if _usable(s, allow_tentative)]
    if len(usable) < 2:
        return _no("可用段不足（需一买段＋回试段）", is_buy)
    last_idx, last = usable[-1]
    if last.direction != want_dir:
        return _no(
            f"最后确认段方向为 {last.direction}，非"
            f"{'向下回调' if is_buy else '向上反抽'}，无第二类买卖点", is_buy)

    # 一买候选：回试段之前、方向相同的可用段；中间允许任意多段（复合走势）。
    # 若注入 seg1_info_fn（引擎），逐个候选中枢查“该中枢下已报出的一类点”，
    # 不要求一买恰好是 -3 段；查不到任何一类点 → 无二类点。
    candidates = [(usable[i][0], usable[i][1])
                  for i in range(len(usable) - 2, -1, -1)
                  if usable[i][1].direction == want_dir]
    if not candidates:
        return _no("找不到一买/一卖候选段，无第二类买卖点", is_buy)
    first_orig, first_seg = candidates[0]
    zs = _zs_before(zss, first_orig) if zss else None
    if zs is None and zss:
        zs = zss[-1]
    if zs is None:
        return _no("一买候选之前无段中枢，无第二类买卖点", is_buy)

    # 一类点必须已出现；有状态时优先取实际锚定价。
    info = None
    if seg1_info_fn is not None:
        for _orig, _seg in candidates:
            _zs = _zs_before(zss, _orig) if zss else None
            if _zs is None:
                continue
            try:
                _info = seg1_info_fn(_zs)
            except Exception:  # noqa: BLE001
                _info = None
            if _info:
                first_orig, first_seg, zs, info = _orig, _seg, _zs, _info
                break
        if not info:
            _cn = "买" if is_buy else "卖"
            return _no(f"该中枢下尚未出现一{_cn}，无二{_cn}", is_buy)
    if seg1_exist_fn is not None:
        try:
            exists = bool(seg1_exist_fn(zs))
        except Exception:  # noqa: BLE001
            exists = True
        if not exists:
            _cn = "买" if is_buy else "卖"
            return _no(f"该中枢下尚未报出一{_cn}，无二{_cn}", is_buy)
    if seg1_broken_fn is not None:
        try:
            dead = bool(seg1_broken_fn(zs))
        except Exception:  # noqa: BLE001
            dead = False
        if dead:
            _cn = "买" if is_buy else "卖"
            return _no(f"一{_cn}已作废，二{_cn}不成立", is_buy)

    first_price = None
    if info is not None:
        try:
            first_price = float(info.get("price")) if isinstance(info, dict) else None
        except (TypeError, ValueError):
            first_price = None
    if first_price is None:
        first_price = float(first_seg.low) if is_buy else float(first_seg.high)

    if is_buy:
        if not (float(last.low) > first_price):
            return _no(
                f"回试跌破一买低点（{float(last.low):.4f} <= {first_price:.4f}），"
                f"一买失效，无二买", is_buy)
        price = float(last.low)
        msg = (f"段二买：一买后回试不创新低（回试低点 {price:.4f} > "
               f"一买低点 {first_price:.4f}；中枢震荡次低点）")
    else:
        if not (float(last.high) < first_price):
            return _no(
                f"反抽升破一卖高点（{float(last.high):.4f} >= {first_price:.4f}），"
                f"一卖失效，无二卖", is_buy)
        price = float(last.high)
        msg = (f"段二卖：一卖后反抽不创新高（反抽高点 {price:.4f} < "
               f"一卖高点 {first_price:.4f}；中枢震荡次高点）")

    return SegPointResult(
        has_signal=True,
        point_type=SEG_BUY2 if is_buy else SEG_SELL2,
        is_buy=is_buy,
        message=msg,
        signal_price=price,
        ref_end_px=float(last.end_px),
        price_dt=_price_dt_for(last, price),
        seg_start_dt=getattr(last, "start_dt", None),
        seg_idx=last_idx,
        zs_zd=float(zs.zd), zs_zg=float(zs.zg),
        zs_start_dt=(getattr(segments[int(zs.seg_indices[0])], "start_dt", None)
                     if getattr(zs, "seg_indices", None)
                     and 0 <= int(zs.seg_indices[0]) < len(segments) else None),
        provisional=(not bool(getattr(last, "confirmed", False))
                     or bool(getattr(zs, "tentative", False))
                     or not bool(getattr(zs, "formal", True))),
        confidence="中",
    )


def scan_points(segments, zss, is_buy: bool, *,
                sdiv=None, leave_seg=None, leave_idx: int = -1,
                area_fn=None, require_trend: bool = False,
                require_div: bool = True,
                allow_tentative: bool = False,
                seg1_broken_fn=None, seg1_exist_fn=None,
                seg1_info_fn=None) -> SegPointResult:
    """六类买卖点的统一扫描入口：第一类 → 第三类 → 第二类（优先级见模块约定 4）。

    sdiv       —— 段背驰结果（`segment_divergence.SegmentDivergenceResult`），
                  第一类判定直接复用它（一买≡底背驰 / 一卖≡顶背驰）；
    leave_seg/leave_idx —— 离开段对象与其下标（sdiv.leave_seg_idx 对应）；
    area_fn    —— 段级力度取数回调（第二类用）；
    seg1_broken_fn —— 「一类点是否已作废」回调（**只传给第二类**，2026-10-04 口径）；
                      第一类/第三类不接收该参数 ⇒ **三类点天然不受此门影响**。
    seg1_exist_fn  —— 「该中枢下是否已报出一类点」回调（**只传给第二类**，2026-10-05
                      口径 B）；同样不影响第一类/第三类。
    """
    if sdiv is not None:
        r1 = first_point(
            is_buy=is_buy,
            has_div=bool(getattr(sdiv, "has_divergence", False)),
            div_type=getattr(sdiv, "div_type", None),
            div_level=getattr(sdiv, "div_level", None),
            leave_seg=leave_seg,
            leave_idx=leave_idx,
            area_out=float(getattr(sdiv, "area_out", 0.0) or 0.0),
            area_in=float(getattr(sdiv, "area_in", 0.0) or 0.0),
            ratio=getattr(sdiv, "ratio", None),
            zs_zd=getattr(sdiv, "zs_zd", None),
            zs_zg=getattr(sdiv, "zs_zg", None),
            require_trend=require_trend,
            allow_tentative=allow_tentative,
            # 暂定身份的来源②：背驰结论本身是否暂定（含中枢 tentative）
            div_provisional=bool(getattr(sdiv, "provisional", False)),
        )
        if r1.has_signal:
            return r1

    r3 = third_point(segments, zss, is_buy, allow_tentative)
    r2 = second_point(segments, zss, is_buy,
                      area_fn=area_fn, require_div=require_div,
                      allow_tentative=allow_tentative,
                      seg1_broken_fn=seg1_broken_fn,
                      seg1_exist_fn=seg1_exist_fn,
                      seg1_info_fn=seg1_info_fn)
    # 用户 2026-12-13 拍板：优先级改为「一 → 二 → 三」（原为「一 → 三 → 二」）。
    # 原文第 21 课按时间先二后三（二买在一买后的第一段回调即成立，三买在其后），
    # 同根K线同时满足时以**更早成立**的二类为先，更符合「先到先得」的操作顺序。
    # 二/三类允许重合（R35 口径不变）：主类型取二类，另一类作为重合标签保留。
    if r2.has_signal and r3.has_signal and r3.point_type not in (
            getattr(r2, "overlap_points", ()) or ()):
        overlap = tuple(dict.fromkeys((r2.point_type, r3.point_type)))
        r2.overlap_points = overlap
        r2.message = f"【二/三类重合】{r2.message}"
        return r2
    if r2.has_signal:
        return r2
    return r3


# ===========================================================================
# 29 课「反弹必触 DD」—— 一买之后的最小反弹目标
# ===========================================================================
def buy1_dd_validation(*, signal_dt, dd: float, bars, max_bars: int = 60) -> dict:
    """第 29 课《转折的力度与级别》· 背驰-转折定理第一类的推论：

      原文：「该背驰段出现第一类买点发生反弹，显然，**该反弹一定触及最后一个中枢的
              DD = min(dn)**，也就是围绕该中枢震荡的最低点，否则，如果反弹连这都触及
              不了，就等于在下面又至少形成一个新的中枢，这与上中枢是最后一个矛盾。」

    用法（用户 2026-12-13 拍板「只做 ①」）：
      · **只读校验，不否决信号** —— 一买出现后跟踪后续 K 线是否触及 DD；
      · 触及 → `status='touched'`（一买与 29 课定理自洽）；
      · 未触及且已过 `max_bars` 根 → `status='weak'`（弱反弹·存疑，交人工判断）；
      · 未触及但仍在窗口内 → `status='pending'`。

    ⚠️ 不做「未触及就取消一买」—— 原文的「一定触及」是理论保证，
       实际未触及更可能是**一买识别有误**或**反弹尚未走完**，应由人判断，不能被机械否决。
    """
    out = {"dd": float(dd), "touched": False, "status": "pending",
           "bars_after": 0, "first_touch_dt": None, "max_high": None}
    if dd is None or not bars:
        out["status"] = "no_data"
        return out
    hi = None
    n = 0
    for b in bars:
        bt = getattr(b, "dt", None)
        if bt is None or signal_dt is None or bt <= signal_dt:
            continue
        n += 1
        bh = float(getattr(b, "high", 0.0) or 0.0)
        hi = bh if hi is None else max(hi, bh)
        if not out["touched"] and bh >= float(dd):
            out["touched"] = True
            out["first_touch_dt"] = bt
        if n >= max_bars:
            break
    out["bars_after"] = n
    out["max_high"] = hi
    if out["touched"]:
        out["status"] = "touched"
    elif n >= max_bars:
        out["status"] = "weak"
    return out
