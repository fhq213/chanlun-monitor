"""段级历史买卖点**逐根回放**（纯函数，零 UI 依赖）。

2026-10-02 从 `panels/data.py` 抽出（六维度审查 M-4 / 阶段 2.1「方案 B：抽模块」）。

为什么抽
--------
`chartapi` 是独立的轻量图表数据服务（依赖锁 `requirements-chartapi.lock`
**不含 streamlit**），但 `/api/segpoints` 要调这里的回放函数，而它原先住在
`panels/data.py` —— 该模块**模块级 `import streamlit`**。结果是：

  · 按 README「快速开始」只装 chartapi 锁的环境里，`/api/segpoints` **必然 500**；
  · 更糟的是 `/api/health` 也 500 —— 因为 `chartapi/app.py:133` 的 health 探针
    会调 `segpoints.status()`，而它触发了同一条导入链（实测：屏蔽 streamlit 后
    `segpoints.status()` 抛 `ModuleNotFoundError`）。

方案 A（给 chartapi 锁补 streamlit）能把 ~100MB 的 UI 栈塞进一个纯数据服务，
治标不治本；方案 B（把纯计算抽出来）同时解决了 `scripts/seg_backtest.py`、
`scripts/cancel_rate_by_system.py` 也在从 `panels.data` 导入 `_anchor_still_live`
的同类问题 —— 那两个脚本本不该拖着 streamlit 启动。

兼容性
------
`panels/data.py` **原样重导出**这三个名字，所有既有调用点与测试
（`tests/test_bi_coord_consistency.py`、`tests/test_chartapi_segpoints.py`、
`tests/test_seg_point_break.py`）**无需改动**。

⚠️ 本模块**绝不允许 import streamlit**（`tests/test_chartapi_no_streamlit.py` 锁死）。

⚠️ 不要为此新建第二遍回放 —— 回放成本 ≈ O(n^1.84)，跑两遍会让面板明显变卡。
"""

from __future__ import annotations

import contextlib

import bi_seg_sync  # 笔段共振判定（与 main 实时链路、chartapi 回放共用的单一真相源）
import config
import segment  # 极值性门控判据 is_extreme_formed（2026-10-16，叶子模块无环）
import segment_points  # 点作废判据的单一来源（纯函数模块，无导入环）
from logger import get_logger

logger = get_logger("segpoint_replay")


def _anchor_still_live(eng, anchor) -> bool:
    """锚定段是否仍是**未坐实**的活段（点作废规则的条件②）。

    「坐实」= 已有后继段（404 后验）→ 该段上的买卖点从此**不再参与作废判定**：
    之后的打穿归**新段**的行情，不算把这个点打穿（新段自会产生它自己的买卖点）。

    段不存在（被规则①吞并/端点重建）时同样返回 False —— 那种情形属**结构否证**，
    走另一条链路（实时由 `_tent_retract_stale` 处理），不在这里判价格作废。
    """
    if not anchor:
        return False
    try:
        for _s in eng.seg_list:
            if str(getattr(_s, "start_dt", "")) == str(anchor):
                return not bool(getattr(_s, "confirmed", False))
    except Exception:  # noqa: BLE001
        return False
    return False


_SEG_REPLAY_WARMUP = 500


def _replay_seg_point_history(symbol: str, interval: str, bars: list,
                              keep_broken: bool = False) -> list[dict]:
    """逐根回放计算窗口，收集全部历史段级买卖点（纯函数，供缓存层调用）。

    评估降频（性能关键）：完成笔列表指纹（长度+末笔方向/高低）不变则跳过——
    bi_list 只含已完成笔，指纹不变 ⇒ 段/中枢结构不变 ⇒ 检查结果不变；
    5m/15m 5000 根实测降频 5:1，全程 ~16s（MACD 增量锁优化后）。

    去重/冻结：键=(类型, 锚定段 start_dt)。**记录一旦产生，落点即冻结**
    （2026-09-27 用户口径「只有被取消的买卖点，没有延误的买卖点」）——
    此前是"端点滚动（v6.1 重锚）时原位替换"，会把落点一路推成段最终端点，
    实测 19/37 条后移、中位 11 根、最大 85 根，表现为"面板标记比报出晚几根"。
    段之后再延伸由作废判定 / 实时链路的「已撤销」负责，不靠挪标记。

    keep_broken（2026-09-23 用户要求，2026-09-27 语义更新）：控制**作废标记**的口径 ——

      · True  = **ever-broken**：曾被打穿过就永久标 ×（不被重锚/恢复抹除），
                使"所有被取消过的买卖点"都可见（与回测 ever-broken 口径对齐）；
      · False = **当前态**（默认）：价格回到锚定侧后 × 消失、恢复为正常标记
                —— 即口径 B 的「买卖点允许反复取消又建立」。
    ⚠️ 它**不影响落点**：2026-09-27 起"全都冻结"，`bar_dt`/`mark_dt` 一律保留首次报出位置。

    ⚠️ 2026-09-27 口径 B（用户拍板「买卖点**允许反复取消又建立**」）：
    作废标记是**两态可逆**的 —— 价格越过锚定价位 → `broken=True`（图上 ×）；
    价格回到锚定侧 → `broken` 翻回 False（图上恢复为正常标记，记 `revived_dt` /
    `revived_count`）。**只翻当前状态**，历史留档在 `ever_broken` / `broken_dt`
    （回测与审计照旧能拿到"曾被取消过"）。旧实现单向（一旦 × 永久保留）会让
    图面与实时链路互相矛盾：通知说"重新建立"，图上却仍标作废。
    """
    from chanlun_engine import ChanlunEngine  # 局部导入避免导入环

    n = len(bars)
    if n <= _SEG_REPLAY_WARMUP:
        return []
    # 标记K/触发K的根距索引：`mark_dt`/`rep_dt` 都是 bars 里的 K 线时间。
    _dt_index = {str(getattr(b, "dt", "")): i for i, b in enumerate(bars)}
    try:
        eng = ChanlunEngine(symbol, interval, list(bars[:_SEG_REPLAY_WARMUP]))
    except Exception as exc:  # noqa: BLE001
        get_logger("panel").warning("段级历史回放引擎初始化失败: %s", exc)
        return []
    pts: list[dict] = []
    seen: dict[tuple, dict] = {}
    prev_fp = None
    # 笔段共振（2026-09-29）：逐根记账「最近一次笔级信号」，段点产出那根判定一次并**冻结**
    # （用户口径：随首次报出那根冻结，与落点冻结一致）。
    tracker = bi_seg_sync.BiSegTracker()
    for b in bars[_SEG_REPLAY_WARMUP:]:
        try:
            if not eng.update(b):
                continue
        except Exception:  # noqa: BLE001  单根失败跳过（回放容错）
            continue
        # 笔段共振记账（2026-09-29）：**每根**老化 + 登记，与实时链路
        # `main._on_bar_close` 完全同序（先老化、后登记）。
        # ⚠️ 必须放在所有 `continue` **之前** —— 降到判定根会漏计根距。
        # ⚠️ 笔级判定也**必须每根做**，不能只在降频判定根上做：`check_buy_point` 依赖
        #    MACD 面积，而面积是**逐根累计**的 —— 笔结构未变时它照样会变，故"降频根上判"
        #    会漏掉中间产生的笔级信号，使图上的根距与推送说的不一致（口径分裂）。
        tracker.tick()
        with contextlib.suppress(Exception):
            tracker.touch(eng.check_buy_point(), eng.check_sell_point())

        # ---- ★ 点作废判据（用户 2026-09-22 规则）：**只有「同一段内被打穿」才作废**，
        # 被**新段**打穿不算。判定三条件（缺一不可）：
        #   ① 该点产出时锚定段尚未坐实（`locked` 为假）——产出在已坐实的实线段上的
        #      买卖点，永不参与作废（它当时就是一个已确认的转折点）；
        #   ② 打穿发生时该锚定段**仍未坐实**（还是活段/虚线段）→ 属于「同一段内」；
        #      段一旦坐实（已有后继段 404 后验），之后被打穿一律**不算作废**；
        #   ③ 价格越过锚定价位（买点看**新低**、卖点看**新高**，与实时推送同一把尺子）。
        # 直观口径：虚线段触发买卖点后、坐实之前被打穿 → 作废；坐实之后的打穿归**新段**
        # 的行情，不算作废（新段自会产生它自己的买卖点）。
        # ⚠️ 必须在下面 `fp == prev_fp: continue` **之前**：判据基于**价格**，与笔结构
        #    是否变化无关；放在跳过早退之后会漏掉「笔没变但价格破了」的 K 线
        #    ——而那正是用户报障的急速行情。
        # ⚠️ 只标不改：历史点保留在图上，仅把标记形态换成「已作废」（× 灰）。
        # 本根是否发生了「作废 / 恢复」的状态翻转（下面循环里置位）。
        # 用途：让降频指纹带上它 —— 「作废重报」（用户口径 #1）只依赖**价格**，
        # 与笔结构无关，而指纹只看笔 ⇒ 不补这一维，重报会在"笔没变"的那些根上被吞掉
        # （本机实测漏 1 条，由 `test_fp_skip_is_lossless` 抓出）。
        _flip = False
        for _rec in pts:
            # ⚠️ 2026-09-27 口径 B（用户拍板「买卖点允许反复取消又建立」）：
            #    **已作废的记录必须继续参与判定** —— 价格回到锚定侧时要能恢复。
            #    旧实现见 `broken` 就 `continue`，于是 × 一旦打上就永远抹不掉，
            #    与实时链路「回归 → 重新建立并推送」的通知自相矛盾（图上说废、
            #    通知说重建）。恢复只翻 *当前* 状态，历史用 `ever_broken` 留档。
            #
            # ★ 2026-09-27 用户口径 #1（**取代** 2026-09-22「被新段打穿不算作废」）：
            #   「锚定段此后创新极值时，**已 locked 的段级点作废重报**」——
            #   故此处**不再有 locked 豁免**：只要价格越过锚定价位（买点看**新低**、
            #   卖点看**新高**，与实时推送同一把尺子 `point_broken`），无论锚定段
            #   是否已坐实、该点是否曾 locked，一律作废；此后价格回到锚定侧再恢复。
            #   产出时仍写 `locked`（= 产出时锚定段已坐实）**仅供审计**，不再阻断判定。
            _live = _anchor_still_live(eng, _rec.get("anchor"))
            # 判据与实时推送**共用** segment_points.point_broken（单一来源），
            # 否则「图上历史」与「实时推送」会各说各话。
            if segment_points.point_broken(_rec.get("div_type"),
                                           _rec.get("price"),
                                           b.high, b.low):
                if not _rec.get("broken"):
                    # 首次被打穿才记时刻/原因（反复打穿不刷新"何时被否证"）
                    _rec["broken_dt"] = str(b.dt)
                    _rec["broken_reason"] = ("price_break" if _live
                                             else "struct_cancel")
                    _flip = True                    # 状态翻转 → 本根必须重新判定
                _rec["broken"] = True
                _rec["ever_broken"] = True          # 回测口径：曾被打穿（不随恢复清除）
            elif _rec.get("broken"):
                # 价格回到锚定侧 → 该点恢复有效（"取消了又建立"）。
                # 只翻**当前**状态：`broken_dt` / `ever_broken` 保留供审计。
                _rec["broken"] = False
                _rec["revived_dt"] = str(b.dt)
                _rec["revived_count"] = int(_rec.get("revived_count", 0)) + 1
                _flip = True                        # 状态翻转 → 本根必须重新判定
        # ⚠️ 指纹源必须与**判定源同源**：下面判定用的是 `eng.bi_list`（跟随 `BI_ENGINE`），
        # 指纹若取 `eng.analyzer.bi_list`（永远是 czsc 的笔），切到 refined 后会**误跳过**
        # —— 当"czsc 的笔没变、refined 的笔变了"时直接 continue，实测漏 3 个段点
        # （27→24，而不降频为 26）。方向取 `.name`（两个引擎都是 'Up'/'Down'，口径无关）。
        bl = eng.bi_list
        lb = bl[-1] if bl else None
        _d = getattr(lb, "direction", None)
        # ⚠️ 必须带上 `_flip`：本根若有记录被作废/恢复，**即使笔结构没变也要重新判定**
        #    —— 「作废重报」（用户口径 #1）靠的就是"旧点已废 + 新价位更极端"，
        #    少了这一维，重报会在"笔未变"的那些根上被降频吞掉（实测漏 1 条）。
        # ⚠️ 必须带上末笔**终点时间** `edt`：笔在增量更新中会被**延长**（P4/P6 规则），
        #    `edt` 前移而 高/低 尚未刷新时，只按 (笔数, 方向, 高, 低) 算指纹会**误跳过**
        #    —— 表现为"段的端点已经移到新位置、该段的点却迟迟不产出"，
        #    直到很久以后被别的事件强制重算才补上（实测重报记录 `mark_dt` 与 `rep_dt`
        #    相差 **18 根**，直接违反「没有延误的买卖点」）。
        fp = (len(bl), getattr(_d, "name", None) or str(_d),
              float(lb.high), float(lb.low), str(getattr(lb, "edt", "")),
              _flip) if lb is not None else None
        def _emit(r, _bar=b):
            if not (r is not None and getattr(r, "has_signal", False)):
                return
            segs = eng.seg_list
            si = getattr(r, "seg_idx", -1)
            # 产出时极值性门控（2026-10-16 D2）：非极值锚段不产出记录；
            # 已记录的点由下方「落点冻结」（key in seen）语义保护 → D2 自动成立。
            if (bool(getattr(config, "SEG_POINT_REQUIRE_EXTREME_SEG", False))
                    and 0 <= si < len(segs)
                    and not segment.is_extreme_formed(segs[si])):
                return
            end_dt = (segs[si].end_dt if 0 <= si < len(segs)
                      else eng.last_dt)
            # 落点口径 `config.seg_mark_field()`（**单一来源**，与 chartapi / 面板实时行共用）：
            #   "vertex" / "price" → `end_dt` = 段内**同向极值笔**终点
            #        （向上段＝创本段新高的顶分型；向下段＝创本段新低的底分型）—— **默认**
            #   "end"              → `end_fx_dt` = **末笔**终点分型
            # ⚠️ `bar_dt` 语义不变（既有唯一键/审计/去重逻辑都依赖它）；
            #     `mark_dt` 纯显示用，缺省时消费方回退到 `bar_dt`。
            _fld = config.seg_mark_field()
            # vertex/price 档：落点 = **信号价（判据极值）出现的时间**；end 档 = 段结束分型。
            # 2026-11-14 修复：R22 后 signal_price 是段 high/low，若仍用 end_dt，
            # 卖点会画在下跌段末尾（图上价是顶、横坐标却已跌下来）。
            if str(getattr(config, "CHART_SEG_MARK_AT", "vertex")).strip().lower() in (
                    "vertex", "price") and getattr(r, "price_dt", None) is not None:
                _mark = r.price_dt
            else:
                _mark = (getattr(segs[si], _fld, None)
                         if 0 <= si < len(segs) else None) or end_dt
            key = (r.point_type, str(r.seg_start_dt))
            _mark_s = str(_mark)
            _rep_s = str(_bar.dt)
            _ri = _dt_index.get(_rep_s)
            # 2026-12-15：R70 把结构点 `price_dt` 覆写成报出根 ⇒ 旧的 mark→报出环距
            # 对结构点恒为 0（图上永远"+0根"，真实滞后被隐藏）。改为用真实极值时间
            # `anchor_dt` 算「极值 → 报出根」的距离；分型候选没有 anchor_dt → 回退 price_dt。
            _anchor_dt = getattr(r, "anchor_dt", None) or getattr(r, "price_dt", None)
            _ai = _dt_index.get(str(_anchor_dt)) if _anchor_dt is not None else None
            _gap = (_ri - _ai) if (_ai is not None and _ri is not None) else None
            rec = {"bar_dt": str(end_dt), "mark_dt": str(_mark),
                   "price_dt": (str(r.price_dt) if getattr(r, "price_dt", None) else None),
                   # 真实极值时间（仅显示/审计）：R70 覆写 price_dt 前的原值
                   "anchor_dt": (str(_anchor_dt) if _anchor_dt is not None else None),
                   # 真实极值K → 报出根 的 K 线根数（结构点 = 真实滞后；分型候选 = 分型→报出）
                   "gap_bars": _gap,
                   # 「报出根」= 这一根引擎真正产出了该点（= 预警信息发出的那一根）。
                   # 循环变量 `b` 就是它：回放每根都问一次引擎，产出即当根。
                   # 用途：图表上把「标记落点」连到它 —— 让"这个标记 = 那条预警"可见。
                   # ⚠️ 落点取 vertex 档后，二者相差 = 段从极值点到末笔终点的根数
                   #    （中位 ~10 根），**不再是**"分型确认的固有 1 根"。
                   "rep_dt": str(_bar.dt),
                   # R31：分型触发候选（空=结构触发）。
                   "trigger_mode": getattr(r, "trigger_mode", None),
                   "price": r.signal_price,
                   "div_type": r.point_type,
                   # ---- 作废规则的依据（用户 2026-09-22 拍板，见下方判定）----
                   # anchor：锚定段标识（用来判断该段是否已坐实）
                   # locked：产出时锚定段**已坐实** → 该点永不参与作废判定
                   #   （规则：只有「同一段内被打穿」才作废；被新段打穿不算）
                   "anchor": str(r.seg_start_dt),
                   "locked": not bool(getattr(r, "provisional", False))}
            if key in seen:
                # 2026-09-27 用户口径：**「只有被取消的买卖点，没有延误的买卖点」**
                # → 报出位置**冻结**：记录一旦产生，`bar_dt`/`mark_dt` 不再被后续状态改写。
                #
                # 此前这里是「端点重锚：原位替换」—— 段还是 provisional、端点会滚动时，
                # 同一条记录被反复整条覆盖，落点一路被推成**段最终的极值端点/末笔终点**
                # ⇒ 面板上"标记比报出晚几根"。实测（BTCUSDT 15m / 37 条段点）
                # **19 条（51%）被后移，中位 11 根、范围 2~85 根**。
                #
                # 段之后再延伸属于"该点仍是暂定"的范畴：由作废判定（`price_break` /
                # `struct_cancel`）与**实时链路的「已撤销」**负责（`main.py::_tent_retract_stale`
                # 遇端点重锚就是补发撤销，而不是把标记挪走）—— 两条链路从此同口径。
                # `keep_broken` 的既有语义（作废点原位冻结、不被替换抹掉）在"全都冻结"后
                # 自然满足，故这里不再分叉。
                #
                # ★ 2026-09-27 口径 #1 后半句「**作废重报**」：锚定段此后**创新极值**
                #   ⇒ 旧点已被上方判定循环判为 `broken`（该循环先于本处以**截至本根**的
                #   价格跑完），此时允许按**更极端的新价位**再记一条 —— 图上表现为
                #   "旧标记打 ×、新标记落在新极值处"，与实时链路 `_tent_retract_stale`
                #   （撤回 + 按新锚点重报）同口径。
                #   ⚠️ 必须**同时**满足"旧点已作废"与"极值确实更新"两个条件；
                #      只判前者的话，段每延伸一根就会追加一条，记录会爆掉。
                _prev = seen[key]
                _p0 = float(_prev.get("price") or 0.0)
                _p1 = float(r.signal_price or 0.0)
                _is_buy = str(r.point_type).startswith(("seg_buy", "buy"))
                _newer_extreme = (_p1 < _p0) if _is_buy else (_p1 > _p0)
                # ⚠️ 重报**只在锚定段仍未坐实（活段正在被延伸）时**成立 ——
                #    否则「段早已终结、价格由**后段**刷新」也会追加一条，而新记录的
                #    `mark_dt`（锚定段的旧端点）与 `rep_dt`（本根）会相隔很远
                #    （夹具实测 **18 根**）⇒ 直接违背用户口径「**没有延误的买卖点**」，
                #    也让 `test_mark_and_report_root_gap_is_one` 变红。
                #    `r.provisional` = 该点基于**活段**（未坐实）产出，用它当闸门。
                _anchor_live = bool(getattr(r, "provisional", False))
                if not (_prev.get("broken") and _newer_extreme and _anchor_live):
                    return
            # 笔段共振（2026-09-29 用户口径：**随首次报出那根冻结**）：只在此处算一次，
            # 后续重锚/重报都不改写 —— 与「落点冻结」同口径。图上据此打角标。
            _rel = tracker.relation(r)
            if _rel is not None:
                rec["bi_seg_relation"], rec["bi_seg_bars"], rec["bi_seg_type"] = _rel
            pts.append(rec)
            seen[key] = rec
        # ---- 判定门控（2026-10-05 重构）：中枢点与补全点**各用各的降频指纹** ----
        # · 中枢点：沿用笔指纹 `fp`（与重构前逐行等价）。
        # · 补全点：**不降频**（每根都判）—— 它做不到可靠降频，原因见下。
        #   ⚠️ 曾两轮尝试给补全点单独做降频指纹，都失败：
        #   ① `(笔指纹, 末笔K线数)` —— refined 口径仍漏 1 条；
        #   ② `_seg_sig`（段划分 + 段内 K 线数）—— 反而漏 7 条。
        #   根因：判据是**面积比**，而面积依赖 `_macd_map` 的**覆盖补齐** ——
        #   映射尚未覆盖某些 K 线时面积被**低估**，随后补齐即变化；
        #   这与「段划分 / 笔结构 / K 线数」**全都无关**，任何结构指纹都刻不住它。
        #   ⇒ 唯一可靠做法是每根都判；成本由引擎侧 `_seg_macd_area` 的
        #   **完整值缓存**兜住（段面积算完整后不再变），实测可接受。
        #   ⚠️ 这也让 `test_fp_skip_is_lossless` 对补全点**天然成立**（不降频即无损）。
        #   末笔在「极值未刷新、端点未变」时仍会被新 K 线**延长**
        #   （`high/low/edt` 三者全不变 ⇒ `fp` 不变），此时段集合没变，
        #   但**段内 MACD 面积变了** —— 而面积比是补全点的**唯一判据** ⇒
        #   只看 `fp` 会**漏掉**这些根上的补全点（实测 `test_fp_skip_is_lossless`
        #   在 refined 口径下漏 1 条）。中枢点不受影响：它的判据同时依赖
        #   「段中枢之后的离开段」，结构未变时结果确实不变。

        if fp != prev_fp:
            prev_fp = fp
            for _chk in (eng.check_segment_buy_point,
                         eng.check_segment_sell_point):
                try:
                    _r = _chk()
                except Exception:  # noqa: BLE001
                    continue
                _emit(_r)

    if keep_broken:
        # ⚠️ 开关语义（2026-09-27 口径 B 起它**重新有了区别**）：
        #   开 → **ever-broken** 口径：曾被打穿过就永久标 ×（对齐回测审计口径）；
        #   关（默认）→ **当前**状态口径：价格回到锚定侧，× 即消失（= 「取消又建立」）。
        for _rec in pts:
            _rec["broken"] = bool(_rec.get("ever_broken"))
    return pts
