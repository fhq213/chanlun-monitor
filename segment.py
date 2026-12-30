"""缠论线段（Segment）——原教旨派实现（65 / 67 / 404 课）。

纯函数模块：**不 import czsc**，对 `bi_list` 做鸭子类型读取（只需 `.direction` /
`.high` / `.low` / `.sdt` / `.edt`），便于脱网单测。引擎只做「桥接 + 缓存 + 锁」
（见 `docs/00-规范与口径/段体系与多体系统一管理方案_2026-09-18.md` 第一部分）。

判定红线（方案 §1.1，验收约束编号沿用）：
  1. 每段 ≥3 笔、笔数奇数（结构上由终结机制保证：分型终结点 = e2 源笔(奇偏移)-1，
     笔破坏终结点 = 破坏笔-1，两者均为偶偏移 → 段长恒为奇数且 ≥3）；
  2. 前三笔有重叠（不成段则平移 2 笔重试）；
  3. 段方向 = 首笔方向，段内不变；
  4. 特征序列 = 与段方向相反的笔；包含处理方向与段方向**同向**（B 口径，
     2026-09-20 用户白线校准定死：上段「高高」max/max，下段「低低」min/min；
     旧 A 口径「低低/高高」在两版对拍中把 15m 段29 主升浪切碎，已弃用）；
  5. 上段只考顶分型、下段只考底分型（严格双边界比较）；
  6. 缺口两情况：情况一（e1/e2 区间重叠）分型即终结；情况二（有缺口）须待
     后续特征序列出现**反向分型**确认，线段才在第一个分型处终结；
  7. 404 后验：只有产出下一段，前一段才 confirmed=True（末段恒 False）；
  8. 相邻段方向相反、端点连续（退化情形见下「实现口径」第 6 条）。

模式（决策④）：`feature_seq`（67 课特征序列，**默认主判据**）与 `pen_break`
（65 课笔破坏，简化对照）**二选一**，不做并行混判——65 课笔破坏判据天然偏松
（如健康上升趋势中 d3 ≤ g1 即触发），与 67 课方法并行会系统性提前终结线段，
故方案 §1.7「并行谁先触发」在此收敛为「模式互斥」，以 67 课为原教旨主口径。

实现口径（歧义处的显式决策，均已写入方案评审记录）：
  1. 段终点映射：分型命中后，段终点 = e2 合并链中**极值源笔**的前一笔
     （上段取链内最高 high 的源笔 index-1；下段镜像）——保证向上段终点即段顶。
  2. 情况二确认状态机：反向分型（含 (e2,e3,e4) 形态，e3 为中间元素）确认；
     新元素极值超越待确认分型 → 取消待确认（段延续；新极值晚一笔才被察觉，
     不影响最终划分）；更高的新分型替代旧待确认项重新评估。
  3. 笔破坏公式照方案 §1.7：上段 ∃i,j(j≥i+2) 使 d_j ≤ g_i；下段镜像 g_j ≥ d_i。
     破坏笔即反向笔（特征序列源笔），终结于破坏笔前一笔。
  4. kind 语义：end 不在段极值 → `broadening`（方案守卫 2「不强制收在极值」的
     机械化判据）；扫描耗尽全部笔仍无终结 → `provisional`（活段，**笔数恒为奇数**，
     见 4a；允许进入图表但不进段中枢/段背驰下游）；其余 `normal`。
  4a. **活段不允许偶数笔**（2026-09-27 用户拍板）：线段首尾同向 ⇒ 笔数必为奇数。
     末段吃"剩余全部笔"时，若末笔是**反向笔**（＝本段尚未承认的回抽），本段只取到
     上一条**同向笔**为止。改前实测 40.6% 的根活段是偶数笔，后果是 `end_fx_dt`
     （末笔终点）落到向下笔里、图上卖点标记被画进下跌过程。
  5. 端点（决策①）：默认严格首/末笔端点（不回溯段内极值）；
     `anchor_extreme=True` 时起止点钳制到段内极值。
  6. 退化缺口：若某候选起点前三笔始终无重叠，按方案伪代码平移 2 笔重试，
     极端行情下可能产生不属于任何段的「孤儿笔」（方案约束 8 在此退化），
     仅出现在无重叠的病态序列，下游只用段对象、不受影响。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import config  # 运行期开关（如段末端成笔门槛 `SEG_TAIL_MIN_LEN`）
from config import SEG_MODES  # 段划分模式合法值（单一来源，2026-09-21 收敛）

# 特征序列分型命中类型
FX_CASE1 = "case1"   # 情况一：无缺口，分型即终结（67 课）
FX_CASE2 = "case2"   # 情况二：有缺口，反向分型确认后终结（67 课）

# 退化段类型 —— **结构口径单一来源**（2026-09-19 段系统审计 P0-2/P0-3，
# 经用户确认取代 2026-09-18「1 笔段正常成枢」旧规则）：
#   provisional —— 活段（扫描耗尽未定型，**笔数恒为奇数**，见模块头 4a）；
#   break       —— 毁坏笔单独成的 1 笔段（无结构意义）。
# 段中枢构造（segment_zs）、段背驰离开段（chanlun_engine）、段级买卖点
# （segment_points._usable）三处共用本常量。旧实现只买卖点侧过滤，
# 实测实证：break 段入枢会压低 ZD、撑大 GG/DD、乃至翻转中枢方向。


# ---------------------------------------------------------------- 数据结构
@dataclass
class Segment:
    """一条线段（笔的上一级结构）。方向由首笔决定、段内不变。"""

    direction: str                 # "up" / "down"
    start_dt: datetime
    end_dt: datetime
    start_px: float                # 决策①：= 首笔起点价（不回溯段内极值）
    end_px: float                  # = 末笔终点价（笔破坏时取破坏点）
    bi_indices: tuple[int, int]    # 成员笔在 bi_list 中的下标区间 (start, end)，闭区间
    kind: str = "normal"           # normal | broadening | provisional | break(毁坏笔单笔段)
                                   # | single(方法三追认的单笔段, race 模式)
    confirmed: bool = False        # 404 后验：被下一反向段"证明"后才为 True
    high: float = 0.0              # 段内最高价（便捷字段，供中枢/图表）
    low: float = 0.0               # 段内最低价
    method: str = ""               # race 模式：成段依据（"m1"标准成段 / "m3"事后修正）
    # ------------------------------------------------------------------ 尾部极值
    # 2026-09-22（背驰段窗口/点分层）：**结构端点之后、尚未成笔**的那段行情的
    # 同向极值（上段取最高 high、下段取最低 low）。仅末段 provisional 上计算。
    #
    # 为什么需要它：所有端点都锚在「已确认的分型」上（笔的终点=最后一个已确认
    # 分型极值，段端点继承之），虚拟段只解除了「段需下一段确认」，**没有**解除
    # 「笔端点需下一分型确认」。实测（BTCUSDT 1h 6000 根）：笔级 22.6% 的样本、
    # 段级 8.4% 的样本，端点落后于「其之后行情的运行极值」（笔级中位 0.55%、
    # 段级中位约 2 根、最长约 32 根 K 线）。滞后窗口里，锚点与信号定价都停在
    # 已被越过的旧极值上。
    #
    # ⚠️ 它是**独立字段**，绝不参与 bi_indices / end_px / end_dt 的构造——
    # 那三者必须笔对齐（相邻段共用转折点、段中枢按笔区间构造、段长奇偶校验）。
    # 尾部极值只供：锚点跟随、图上延伸、力度延伸计算。
    tail_ext_px: float | None = None   # 尾部极值（价）
    tail_ext_dt: datetime | None = None  # 该极值出现的时间（K线时间）

    # ---------------------------------------------------------------- 极值端点
    # 2026-09-27（口径切换）：`ext_dt/ext_px` = **区间内同向极值笔终点**，即
    # "这一段最高/最低点出现在哪一笔"——**原 `end_dt/end_px` 的语义迁到这里**。
    #
    # 为什么迁而不用删：`segment_zs` 的「离开段判定」与力度诊断在语义上需要
    # "这一段真正走到多高/多低"，把它直接丢掉会丢失信息、也无法做口径对拍。
    #
    # ⚠️ 判据与绘制**一律走 `end_dt/end_px`（段的终点 = 末笔终点）**；
    #    本字段仅供对拍、诊断与少数需要"段极值点"的地方使用。
    ext_dt: datetime | None = None
    ext_px: float | None = None

    # ------------------------------------------------------------------ 结束时刻
    # `end_fx_dt` = **这一段什么时候结束的** = 末笔终点分型的时刻。
    #
    # ⚠️ 它与 `end_dt` **不是一回事**，必须分开存（2026-09-26 用户指出后补齐）：
    #   · `end_dt/end_px` 锚在**区间内同向笔的极值笔**上（`derive_segments` 末尾的
    #     `seg.end_dt = bis[best_i].edt`），目的是让"段线斜率 ≡ 段方向"恒成立；
    #     中枢 / 段背驰 / 段点价位都依赖这个口径，**不能动**。
    #   · 但极值笔常常**不是末笔**（实测 27/37 个样本二者不同，差中位 9 根）。
    #     用户的段/虚拟段/虚拟笔模型里，"段的端点分型 = 让虚拟笔成立的那个分型"，
    #     指的是**末笔终点**——那才是"新虚拟段诞生 == 旧虚拟段落实"发生的时刻。
    #
    # 用途：图表落点（`chart.py` / `chartapi/segpoints.py`）用 `end_fx_dt` 作横坐标，
    # 使"买卖点标记"与"报出那一根"同根。**不参与任何判据/中枢/背驰计算。**
    end_fx_dt: datetime | None = None

# 退化段类型单一来源（段中枢/段背驰/段买卖点三处共用，2026-09-19 审计；
# 2026-09-20 race 模式新增 single：方法三追认的单笔段，结构上只有 1 笔，
# 入枢/作离开段同样会扭曲箱体与面积，与 break 同待遇过滤）
def signal_end_px(seg) -> float:
    """**信号端点**价位：末笔终点（买卖点标记/价位用）。"""
    v = getattr(seg, "end_px", None)
    if v is not None:
        return float(v)
    hi = float(getattr(seg, "high", 0.0))
    lo = float(getattr(seg, "low", 0.0))
    return hi if str(getattr(seg, "direction", "")).lower().startswith("up") else lo


def signal_end_dt(seg):
    """**信号端点**时间：末笔终点时间。"""
    return getattr(seg, "end_dt", None)


def end_fractal_ok(seg) -> bool:
    """补全点分型门：段末端必须有已成立的分型（end_fx_dt 非空）。

    暂定段（provisional）也允许——只要末端分型已成立（用户 2026-11-11 口径 A）。
    """
    return getattr(seg, "end_fx_dt", None) is not None


def struct_end_px(seg) -> float:
    """**结构端点**价位：extreme 档取 ext_px，否则回退末笔终点。"""
    if str(getattr(config, "SEG_STRUCT_ENDPOINT_MODE", "tail")).lower() == "extreme":
        v = getattr(seg, "ext_px", None)
        if v is not None:
            return float(v)
    return signal_end_px(seg)


def struct_end_dt(seg):
    """**结构端点**时间：extreme 档取 ext_dt，否则回退末笔终点。"""
    if str(getattr(config, "SEG_STRUCT_ENDPOINT_MODE", "tail")).lower() == "extreme":
        d = getattr(seg, "ext_dt", None)
        if d is not None:
            return d
    return signal_end_dt(seg)


SEG_SKIP_KINDS = ("provisional", "break", "single")


@dataclass
class EigenElem:
    """标准特征序列的一个元素（包含处理后的区间 + 源笔回溯信息）。

    hi/lo      —— 包含处理后的区间上下沿（分型判定用）；
    first/last —— 合并链最早/最晚源笔下标（时间范围）；
    max_hi/min_lo 及其 idx —— 合并链源笔的极值与所在源笔（找段终点用）：
    低低/高高合并会收缩区间，链内真实极值可能高于/低于处理后边界，
    段终点必须取链内真实极值，否则向上段终点会低于段顶（详见模块口径第 1 条）。
    """

    hi: float
    lo: float
    first_idx: int
    last_idx: int
    max_hi: float
    min_lo: float
    max_hi_idx: int
    min_lo_idx: int


@dataclass
class FxHit:
    """一次终结性分型命中。"""

    e2: EigenElem      # 分型中间元素（其合并链极值决定段终点）
    case: str          # FX_CASE1 / FX_CASE2
    fx: str            # "top"（上段顶分型）/ "bottom"（下段底分型）


# ---------------------------------------------------------------- 基础工具
def _bi_dir_up(bi) -> bool:
    """鸭子类型判笔方向：兼容 czsc Direction 枚举（.name == "Up"）与
    测试用字符串（"up"/"Up"/"向上"/"上涨"）。"""
    d = getattr(bi, "direction", None)
    if d is None:
        raise ValueError("笔对象缺少 direction 属性")
    name = getattr(d, "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower() == "up"
    return str(d).strip().lower() in ("up", "向上", "上涨")


# 成笔的**最少无包含K线**（2026-09-27 用户口径）。
#   `bi_build` 规则 P2：两分型的 NewBar 间距 >= MIN_GAP(4) ⇔ 两分型之间存在
#   **至少一根独立K线**；等价于 `fx_b.i - fx_a.i + 1 >= 5`（= `Bi.length >= 5`）。
#   与 `bi_zs` 那边「末笔 `bars_ubi.len() < 5` 就丢掉」是**同一个判据**。
BI_MIN_LEN = 5


def _bi_len(bi) -> int | None:
    """笔的**无包含K线**数量（含两端分型所在K线）；取不到返回 None。

    自研笔（`bi_build.Bi`）直接有 `.length`（= `fx_b.i - fx_a.i + 1`）；
    czsc 笔没有该属性，用两端分型的 NewBar 下标算（czsc `FX` 亦带 `.i`）。
    """
    ln = getattr(bi, "length", None)
    if isinstance(ln, int) and ln > 0:
        return ln
    fa, fb = getattr(bi, "fx_a", None), getattr(bi, "fx_b", None)
    try:
        return int(fb.i) - int(fa.i) + 1
    except (AttributeError, TypeError, ValueError):
        return None


def _bi_qualified(bi) -> bool:
    """该笔是否满足**成笔的最少K线门槛**（含包含处理）。

    门槛来源 = `config.seg_tail_min_len()`（默认 5；`<=1` 表示**关闭**门槛）。
    ⚠️ 取不到长度信息时**保守返回 True** —— 判不出来就维持原有行为，
    绝不因"读不出长度"而凭空砍段（czsc 等外部笔对象走这条兜底）。
    """
    mn = config.seg_tail_min_len()
    if mn <= 1:
        return True
    ln = _bi_len(bi)
    return True if ln is None else ln >= mn


def _bi_start_px(bi) -> float:
    """笔起点价：向上笔起点=低点，向下笔起点=高点。"""
    return float(bi.low) if _bi_dir_up(bi) else float(bi.high)


def _bi_end_px(bi) -> float:
    """笔终点价：向上笔终点=高点，向下笔终点=低点。"""
    return float(bi.high) if _bi_dir_up(bi) else float(bi.low)


def _has_incl(a: EigenElem, b: EigenElem) -> bool:
    """两元素是否存在包含关系（任一区间包含另一区间）。"""
    return ((a.hi >= b.hi and a.lo <= b.lo)
            or (b.hi >= a.hi and b.lo <= a.lo))


def _eigen_push(elems: list[EigenElem], bi, idx: int, seg_dir: str) -> None:
    """追加一个特征序列源笔，做（向后级联的）包含处理。原地修改 elems。

    包含处理方向（约束 4，B 口径，2026-09-20 定死）：与段方向**同向**——
    上段「高高」(max/max)、下段「低低」(min/min)。旧 A 口径（上段低低/下段高高）
    经用户白线逐段对拍否决（15m 段29 上涨被 A 切碎、B 保持单段 74968→81400）。
    合并链向后级联：合并结果若再与前一个元素包含，继续合并（同 K 线处理）。
    合并元素的源笔区间取两者并集；极值/极值下标跨链传递。
    """
    hi, lo = float(bi.high), float(bi.low)
    cur = EigenElem(hi, lo, idx, idx, hi, lo, idx, idx)
    while elems and _has_incl(elems[-1], cur):
        p = elems[-1]
        # 包含方向**动态**（2026-12-12 对照原文 67 课「把特征序列元素看成K线」+
        # chan-lun 的 _feature_append）：方向跟随特征序列元素自身的走势——
        #   有 2+ 个已合并元素时，p 高点 > 更前元素高点 → 向上（高高）；
        #   否则（第一个包含关系）沿用段方向（上段高高 / 下段低低）。
        # 旧 B 口径「固定与段方向同向」在特征序列元素 high 走低（转跌前兆）时
        # 仍用高高、丢弃 low 信息 → 分型看不到「创新低」→ 假顶/假底。
        dir_up = (p.hi > elems[-2].hi) if len(elems) >= 2 else (seg_dir == "up")
        if dir_up:
            n_hi, n_lo = max(p.hi, cur.hi), max(p.lo, cur.lo)
        else:
            n_hi, n_lo = min(p.hi, cur.hi), min(p.lo, cur.lo)
        cur = EigenElem(
            n_hi, n_lo,
            p.first_idx, cur.last_idx,
            max(p.max_hi, cur.max_hi), min(p.min_lo, cur.min_lo),
            p.max_hi_idx if p.max_hi >= cur.max_hi else cur.max_hi_idx,
            p.min_lo_idx if p.min_lo <= cur.min_lo else cur.min_lo_idx,
        )
        elems.pop()
    elems.append(cur)


def build_std_eigen(bis, start_idx: int, seg_dir: str,
                    upto: int | None = None) -> list[EigenElem]:
    """构建标准特征序列（67 课）：取段内反向笔，逐个包含处理。

    bis       —— 笔序列（鸭子类型）；
    start_idx —— 段首笔下标（特征序列从 start_idx+1 起取反向笔）；
    seg_dir   —— "up" / "down"（决定包含处理方向，约束 4）；
    upto      —— 最晚纳入的笔下标（含），None = 到序列末尾。
    """
    n = len(bis)
    end = n - 1 if upto is None else min(upto, n - 1)
    seg_up = seg_dir == "up"
    elems: list[EigenElem] = []
    for c in range(start_idx + 1, end + 1):
        if _bi_dir_up(bis[c]) != seg_up:
            _eigen_push(elems, bis[c], c, seg_dir)
    return elems


# ---------------------------------------------------------------- 分型判定
def _is_fx(e1: EigenElem, e2: EigenElem, e3: EigenElem, want: str) -> bool:
    """严格分型判定（双边界）：top = e2 高低点均高于两侧；bottom 镜像。"""
    if want == "top":
        return (e2.hi > e1.hi and e2.hi > e3.hi
                and e2.lo > e1.lo and e2.lo > e3.lo)
    return (e2.hi < e1.hi and e2.hi < e3.hi
            and e2.lo < e1.lo and e2.lo < e3.lo)


def _gap_between(e1: EigenElem, e2: EigenElem, seg_dir: str) -> bool:
    """分型前两元素 e1/e2 是否存在特征序列缺口（区间无重叠）。

    上段顶分型：e2 整体在 e1 上方（e2.lo > e1.hi）才算缺口；
    下段底分型：e2 整体在 e1 下方（e2.hi < e1.lo）。
    """
    if seg_dir == "up":
        return e2.lo > e1.hi
    return e2.hi < e1.lo


def _exceeds(e: EigenElem, pending: EigenElem, seg_dir: str) -> bool:
    """元素 e 的链内极值是否超越待确认分型（上段比 max_hi，下段比 min_lo）。"""
    if seg_dir == "up":
        return e.max_hi > pending.max_hi
    return e.min_lo < pending.min_lo


def detect_eigen_fx(elems: list[EigenElem], seg_dir: str) -> FxHit | None:
    """在**标准特征序列**上扫描首个终结性分型（纯函数，无外部状态）。

    状态机（模块口径第 2 条）：
      无 pending：命中目标分型 → 无缺口（情况一）立即返回；有缺口 → 挂起待确认；
      有 pending：① 新元素极值超越 pending → 取消（段延续，新极值真实）；
                  ② 反向分型（含 (e2,e3,e4) 形态）→ 确认，返回 pending（情况二）；
                  ③ 更高的新目标分型 → 替代 pending 重新评估（缺口再挂起/无缺口返回）。
    """
    if len(elems) < 3:
        return None
    want = "top" if seg_dir == "up" else "bottom"
    other = "bottom" if want == "top" else "top"
    pending: EigenElem | None = None
    for k in range(2, len(elems)):
        e1, e2, e3 = elems[k - 2], elems[k - 1], elems[k]
        if pending is None:
            if _is_fx(e1, e2, e3, want):
                if _gap_between(e1, e2, seg_dir):
                    pending = e2          # 情况二：有缺口，挂起待反向分型确认
                else:
                    return FxHit(e2, FX_CASE1, want)   # 情况一：无缺口，分型即终结（67课）
        else:
            if _exceeds(e3, pending, seg_dir):
                pending = None            # 新极值：缺口分型失效，段延续
            elif _is_fx(e1, e2, e3, other):
                return FxHit(pending, FX_CASE2, want)
            elif (_is_fx(e1, e2, e3, want)
                  and _exceeds(e2, pending, seg_dir)):
                # 更高的新分型：替代旧 pending 重新评估
                if _gap_between(e1, e2, seg_dir):
                    pending = e2
                else:
                    return FxHit(e2, FX_CASE1, want)
    return None


# ---------------------------------------------------------------- 笔破坏（65 课）
class _PenBreakState:
    """65 课笔破坏的增量判定状态（供 pen_break 公开接口与扫描器共用）。

    上段 d1g1d2g2…（d=低点、g=高点）：∃ i,j (j≥i+2) 使 d_j ≤ g_i 即破坏；
    下段镜像 g_j ≥ d_i。破坏笔恒为反向笔（上段的 d_j 在向下笔上、下段的
    g_j 在向上笔上）。判据天然偏松（对照用），默认段划分不走本判据。

    播种：首笔同时携带 d1（其低点）与 g1/h1（其高点）——上段 g_highs 播种
    [g1]（g1 不会再经喂入到达）；d_lows 恒播种 [d1]（首笔低点）。
    下段 g1 由首个反向笔自然到达，不播种。j 下标随到达顺序递增，
    判据只回看 g_highs/d_lows[:j-2]（即 i ≤ j-2）。
    """

    __slots__ = ("seg_up", "g_highs", "d_lows")

    def __init__(self, bis, i0: int, seg_dir: str):
        self.seg_up = seg_dir == "up"
        self.g_highs: list[float] = (
            [float(bis[i0].high)] if self.seg_up else [])
        self.d_lows: list[float] = [float(bis[i0].low)]

    def feed_same(self, bi) -> None:
        """同向笔喂入：上段到达 g（高点）、下段到达 d（低点）。"""
        if self.seg_up:
            self.g_highs.append(float(bi.high))
        else:
            self.d_lows.append(float(bi.low))

    def feed_reverse(self, bi) -> bool:
        """反向笔喂入：上段到达 d_j、下段到达 g_j。返回是否构成破坏。"""
        if self.seg_up:
            self.d_lows.append(float(bi.low))
            j = len(self.d_lows)
            if j >= 3:
                dj = self.d_lows[-1]
                return any(g >= dj for g in self.g_highs[:j - 2])
        else:
            self.g_highs.append(float(bi.high))
            j = len(self.g_highs)
            if j >= 3:
                gj = self.g_highs[-1]
                return any(d <= gj for d in self.d_lows[:j - 2])
        return False


def pen_break(bis, start_idx: int, seg_dir: str) -> int | None:
    """65 课笔破坏判据（对照模式/测试用）：返回首个破坏笔下标，无则 None。"""
    n = len(bis)
    if start_idx < 0 or start_idx >= n:
        return None
    st = _PenBreakState(bis, start_idx, seg_dir)
    seg_up = seg_dir == "up"
    for c in range(start_idx + 1, n):
        if _bi_dir_up(bis[c]) != seg_up:
            if st.feed_reverse(bis[c]):
                return c
        else:
            st.feed_same(bis[c])
    return None


# ---------------------------------------------------------------- 主入口
def _first3_overlap(bis, i: int) -> bool:
    """约束 2：候选段前三笔价格区间有公共重叠。"""
    a, b, c = bis[i], bis[i + 1], bis[i + 2]
    return max(float(a.low), float(b.low), float(c.low)) <= \
        min(float(a.high), float(b.high), float(c.high))


def _at_extreme(end_px, hi, lo, seg_dir: str) -> bool:
    """极值性判据（唯一来源）：末笔端点是否等于段内极值。"""
    return (float(end_px) == float(hi)) if seg_dir == "up" else (float(end_px) == float(lo))


def is_extreme_formed(seg) -> bool:
    """段是否「极值成段」（末笔创出本段极值）。

    ⚠️ 不读 `kind` —— `_derive_race` 把末段 kind 无条件覆写为 "provisional"
    （`segs[-1].kind = "provisional"`），原始 normal/broadening 在该处丢失；
    而活段正是买卖点的主要产出锚 ⇒ 必须**按需重算**。
    """
    return _at_extreme(seg.end_px, seg.high, seg.low,
                       str(getattr(seg, "direction", "")))


def _make_seg(bis, i0: int, end: int, seg_dir: str,
              anchor_extreme: bool, kind: str | None = None) -> Segment:
    """由 [i0..end] 笔区间构建 Segment（含端点/极值/kind 判定）。"""
    member = bis[i0:end + 1]
    hi = max(float(b.high) for b in member)
    lo = min(float(b.low) for b in member)
    start_px = _bi_start_px(bis[i0])
    end_px = _bi_end_px(bis[end])
    if anchor_extreme:
        # 决策①的 B 口径（非默认）：起止点钳制到段内真极值
        if seg_dir == "up":
            start_px, end_px = lo, hi
        else:
            start_px, end_px = hi, lo
    if kind is None:
        # 守卫 2 的机械化判据：终点不在段极值 → broadening（端点非严格极值）。
        # 复核（P2-25）：hi/lo 是成员笔高/低点的 max/min，end_px 亦取自成员笔价，
        # 表示同一极值时二者**逐位相同** → `==` 精确可靠，非「计算值浮点比较」隐患。
        # ⚠️ 2026-09-27（口径切换）：此处 `end_px` 已是**末笔终点**（`_bi_end_px(bis[end])`），
        #    即 kind 判据本来就按"末笔终点是否等于段极值"算；把端点覆盖成极值笔的动作
        #    发生在 `_derive_race` 物化**之后**（且 tail 档已不再覆盖）⇒ **kind 不受影响**。
        at_extreme = _at_extreme(end_px, hi, lo, seg_dir)
        kind = "normal" if at_extreme else "broadening"
    # ---- 极值端点（原 `end_dt/end_px` 语义，2026-09-27 迁到 `ext_*`）----
    # 区间内**同向极值笔**：向上段取 high 最大的向上笔、向下段取 low 最小的向下笔；
    # 并列取更靠后者（与 `_snap_end_to_extreme` 同口径）。仅供对拍 / 诊断 /
    # `segment_zs` 中需要"段极值点"的少数位置；**判据与绘制一律走 end_dt/end_px**。
    _up = seg_dir == "up"
    _bi_, _bv_ = end, None
    for _k in range(i0, end + 1):
        if _bi_dir_up(bis[_k]) != _up:
            continue
        _v = float(bis[_k].high) if _up else float(bis[_k].low)
        if _bv_ is None or (_v >= _bv_ if _up else _v <= _bv_):
            _bv_, _bi_ = _v, _k
    return Segment(
        direction=seg_dir,
        start_dt=bis[i0].sdt,
        end_dt=bis[end].edt,
        start_px=start_px,
        end_px=end_px,
        bi_indices=(i0, end),
        kind=kind,
        confirmed=False,
        high=hi,
        low=lo,
        # 段的**结束时刻** = 末笔（＝用户说的"虚拟笔"）终点分型。
        # 2026-09-27 口径切换后 `end_dt` 本身也取末笔终点 ⇒ 二者同值；
        # 本字段保留以兼容既有引用（图表落点、引导线、报出根对齐）。
        end_fx_dt=bis[end].edt,
        ext_dt=bis[_bi_].edt if _bi_ is not None else bis[end].edt,
        ext_px=_bv_ if _bv_ is not None else end_px,
    )


def _snap_end_to_extreme(bis, i0: int, end: int, seg_dir: str) -> int:
    """把段终点回切到「段内同向笔创极值」那一笔（定义2回归，2026-09-18）。

    向上段：取 [i0..end] 中 high 最大的**向上笔**；向下段：取 low 最小的**向下笔**
    （同向笔的端点即段极值，反向笔的高/低只是与前一同向笔共用的转折点）。
    并列取更靠后者（尽量不提前砍段）。若极值笔已是 end、或回切后 <3 笔，则原样返回 end。
    回切后下一段从 (回切点+1) 起，端点价仍与下一段起点严格相等（共用转折点）。
    """
    seg_up = seg_dir == "up"
    best_i = -1
    best_val = None
    for i in range(i0, end + 1):
        if _bi_dir_up(bis[i]) != seg_up:      # 只看同向笔
            continue
        v = float(bis[i].high) if seg_up else float(bis[i].low)
        if best_val is None or (v >= best_val if seg_up else v <= best_val):
            best_val, best_i = v, i
    if best_i < 0 or best_i >= end:           # 已在极值 / 无同向笔
        return end
    if best_i - i0 + 1 < 3:                    # 回切后不足 3 笔 → 不回切
        return end
    return best_i


def tail_extreme(bars, since_dt, seg_dir: str):
    """尾部极值 E′：`since_dt` **之后**（严格大于）那段行情的同向极值。

    bars     —— K 线**序列**（鸭子类型 .dt/.high/.low，按时间升序）。用序列而非
                可迭代对象是为了**自尾部倒扫**：尾部通常只有几根，倒扫命中即停，
                避免每根 K 线都全量正扫（回放 5000 根时正扫是 O(n²)）。
    since_dt —— 结构端点时间；只统计 dt > since_dt 的 K 线。
    seg_dir  —— "up" 取最高 high；"down" 取最低 low（镜像）。

    返回 (极值价, 该极值的K线时间)；没有更晚的 K 线时返回 None。
    """
    if not bars or since_dt is None:
        return None
    up = seg_dir == "up"
    best_v = None
    best_dt = None
    for i in range(len(bars) - 1, -1, -1):
        b = bars[i]
        if b.dt <= since_dt:
            break
        v = float(b.high) if up else float(b.low)
        if best_v is None or (v > best_v if up else v < best_v):
            best_v, best_dt = v, b.dt
    return (best_v, best_dt) if best_v is not None else None


def annotate_tail_extreme(seg, bars) -> bool:
    """给（末段）虚线段就地写入尾部极值，返回是否确实存在尾部行情。

    口径（2026-09-22 用户拍板）：
      · 只对 `kind == "provisional"` 的活段计算——已确认段的极值已由后续结构锁定；
      · 尾部区间 = **严格晚于结构端点 end_dt** 的 K 线（含未收盘那根，若已喂入）；
      · 写 tail_ext_px / tail_ext_dt 两个**独立字段**，不动 bi_indices/end_px/end_dt。
    """
    if seg is None or getattr(seg, "kind", "") != "provisional":
        return False
    got = tail_extreme(bars, getattr(seg, "end_dt", None),
                       getattr(seg, "direction", "up"))
    if got is None:
        seg.tail_ext_px = None
        seg.tail_ext_dt = None
        return False
    seg.tail_ext_px, seg.tail_ext_dt = float(got[0]), got[1]
    return True


def seg_extreme(seg, use_tail: bool = True) -> tuple[float, float] | None:
    """段的有效极值 (最高, 最低)：结构极值 ∪（可选）尾部极值。

    背驰/一买一卖的**锚点与展示**都取这个口径——这才是「端点跟随行情」的落点，
    而段的 bi_indices/end_px/end_dt 仍保持笔对齐。
    """
    if seg is None:
        return None
    hi, lo = float(seg.high), float(seg.low)
    if use_tail and getattr(seg, "tail_ext_px", None) is not None:
        if getattr(seg, "direction", "up") == "up":
            hi = max(hi, float(seg.tail_ext_px))
        else:
            lo = min(lo, float(seg.tail_ext_px))
    return hi, lo


# ================================================================ 71/67/78 课完整终结状态机
# 2026-12-12：照 chan-lun `xd.py` 的 `_segment_end` / `_candidate_end` 结构实现。
# 原文依据：
#  · 71 课「最早破坏那一笔属于**中间地带**，既不属于前面一段的特征序列，也不属于后一段」
#    ⇒ 破坏笔前后的特征序列**不做跨界包含**（left = 旧段最后一个标准特征元素；
#      right = 从破坏笔起重新累积）。
#  · 71 课「两种情况」：破第一笔结束位置 → 新段成立；破第一笔开始位置 → 旧段延续。
#  · 67 课：情况一无缺口（分型即终结）／情况二有缺口（须第二特征序列分型确认）。
#  · 78 课：逆时间传递（后继段破坏本段时可同时确认），古怪线段（内部极值可超越端点）。

def _eigen_append_std(out: list, elem: tuple, direction_up: bool) -> list:
    """同一特征序列**顺序**包含（chan-lun `_feature_append`）。原地语义但返回新列表。

    elem = (low, high, idx)。
    包含方向**动态**：已有 2+ 元素时，前一个元素高点 > 更前一个元素高点 → 向上合并；
    否则向下合并。首个包含关系沿用调用方给定方向（旧段方向）。
    ⚠️ 与 `_eigen_push` 的区别：本函数是 chan-lun 口径（元组、动态方向、保留 ref 下标），
    `_eigen_push` 是历史 EigenElem 口径（保留 max_hi/min_lo 链信息），二者并存：
    旧路径（race / 非 strict）继续用 `_eigen_push`，新路径用本函数。
    """
    if not out:
        return [elem]
    last = out[-1]
    contained = ((last[0] <= elem[0] and last[1] >= elem[1])
                 or (elem[0] <= last[0] and elem[1] >= last[1]))
    if not contained:
        return out + [elem]
    if len(out) > 1:
        direction_up = last[1] > out[-2][1]
    if direction_up:
        n_lo, n_hi = max(last[0], elem[0]), max(last[1], elem[1])
        ref = elem[2] if elem[1] > last[1] else last[2]
    else:
        n_lo, n_hi = min(last[0], elem[0]), min(last[1], elem[1])
        ref = elem[2] if elem[0] < last[0] else last[2]
    return out[:-1] + [(n_lo, n_hi, ref)]


def _has_fx_elem(feats: list, kind: str) -> int | None:
    """末尾三元素是否构成分型（chan-lun `_has_fx`）。顶=中间元素高低均最高；底镜像。"""
    if len(feats) < 3:
        return None
    a, b, c = feats[-3], feats[-2], feats[-1]
    if kind == "top":
        if b[1] > a[1] and b[1] > c[1] and b[0] > a[0] and b[0] > c[0]:
            return len(feats) - 3
    elif b[0] < a[0] and b[0] < c[0] and b[1] < a[1] and b[1] < c[1]:
        return len(feats) - 3
    return None


def _candidate_end(bis, start: int, candidate: int, left: tuple,
                   depth: int = 0) -> tuple[int, int, int] | None:
    """假设「candidate 是第一反向笔（转折点）」是否成立（71/67/78 课）。

    返回 (分界笔, 证据末笔, mode) 或 None。mode: 1=情况一(无缺口) 2=情况二(缺口确认)。
    left = 旧段最后一个标准特征元素 (low, high, idx) —— 71 课「左右不跨界」的左界。
    """
    if depth > 3:
        return None
    up = _bi_dir_up(bis[start])
    first = bis[candidate]
    # 假设转折须相对左特征元素同向突出（否则只是旧段内部的一次回抽）
    f_hi, f_lo = float(first.high), float(first.low)
    if (f_hi <= left[1]) if up else (f_lo >= left[0]):
        return None
    right = [(f_lo, f_hi, candidate)]      # 右特征序列（与 first 同向）
    second: list = []                      # 第二特征序列（与旧段同向）
    pending_first_kind = False
    extreme = _bi_start_px(bis[candidate])
    gap = (left[1] < f_lo) if up else (left[0] > f_hi)
    n = len(bis)
    for i in range(candidate + 1, n):
        bi = bis[i]
        same_as_first = (_bi_dir_up(bi) == _bi_dir_up(first))
        if same_as_first:
            right = _eigen_append_std(right, (float(bi.low), float(bi.high), i), up)
        else:
            second = _eigen_append_std(second, (float(bi.low), float(bi.high), i), not up)
            # 情况二：缺口 + 第二特征序列出现反向分型 → 旧段终结
            if gap and len(right) >= 2 and _has_fx_elem(
                    second, "bottom" if up else "top") is not None:
                return candidate, i, 2
            if pending_first_kind:
                # 78 课逆时间传递：后继段已破坏这条反向段时，两段破坏可同时确认
                _nd = "up" if _bi_dir_up(bis[candidate]) else "down"
                follow = _scan_termination_fx79(bis[:i + 1], candidate, _nd, depth + 1)
                if follow is not None:
                    return candidate, i, 1
            endv = _bi_end_px(bi)
            # 第二序列未确认前先创新极值 → 假设撤销（段延续）
            if (endv > extreme) if up else (endv < extreme):
                return None
        if len(right) < 2:
            continue
        a, b = right[0], right[1]
        turned = ((b[1] < a[1] and b[0] < a[0]) if up
                  else (b[1] > a[1] and b[0] > a[0]))
        if turned and not gap and same_as_first:
            # 情况一（无缺口）：右特征序列已转向，再看是否破第一笔结束位置
            endv = _bi_end_px(bi)
            first_end = _bi_end_px(first)
            selected = (endv < first_end) if up else (endv > first_end)
            seg_start = _bi_start_px(bis[start])
            crossed_start = (endv < seg_start) if up else (endv > seg_start)
            if selected or crossed_start:
                return candidate, i, 1
            pending_first_kind = True
        if turned and gap and _has_fx_elem(
                second, "bottom" if up else "top") is not None:
            return candidate, i, 2
    return None


def _gap_waiting_at(bis, candidate: int, left: tuple, evidence: int,
                    up: bool) -> bool:
    """截止 evidence 笔，该「缺口候选」是否仍在等第二特征序列确认（chan-lun 同名）。

    用途（78 课）：一个更早出现、缺口转折、且第一特征分型已成立、但第二特征序列
    还没走出反向分型的候选，会**阻塞**后续更低/更高候选抢走段边界。
    实测（BTC 4h 段30）：缺失此逻辑时，2 月大跌的底（60000）被 3 月的假底
    （65618）抢走边界，段终点错标在 65618。
    """
    first = bis[candidate]
    f_lo, f_hi = float(first.low), float(first.high)
    if not (left[1] < f_lo if up else left[0] > f_hi):
        return False                      # 该处无缺口，不属此逻辑
    right = [(f_lo, f_hi, candidate)]
    second: list = []
    first_fractal = False
    for i in range(candidate + 1, evidence + 1):
        bi = bis[i]
        same = (_bi_dir_up(bi) == _bi_dir_up(first))
        if same:
            right = _eigen_append_std(right, (float(bi.low), float(bi.high), i), up)
        else:
            second = _eigen_append_std(second, (float(bi.low), float(bi.high), i), not up)
        if len(right) >= 2 and _has_fx_elem(
                [left] + right[:2], "top" if up else "bottom") is not None:
            first_fractal = True
        # 第二序列出现反向分型 → 已确认，不再等待
        if first_fractal and _has_fx_elem(
                second, "bottom" if up else "top") is not None:
            return False
        # 旧段方向笔创出超越转折点的新极值 → 假设撤销
        if (not same) and ((_bi_end_px(bi) > _bi_start_px(first)) if up
                           else (_bi_end_px(bi) < _bi_start_px(first))):
            return False
    return first_fractal


def _scan_termination_fx79(bis, i0: int, seg_dir: str,
                           depth: int = 0) -> tuple[int, tuple] | None:
    """按 71/67/78 课完整状态机扫描段终结（chan-lun `_segment_end` 简化版）。

    与旧实现的关键差异（都是原文要求、之前缺的）：
      1. **破坏笔分界**：特征序列 left 取 `features[-1]`（转折点前最后一个标准元素），
         `_candidate_end` 内从破坏笔起重新累积 right —— 71 课「左右不跨界包含」；
      2. **两种情况**：情况一无缺口（分型+破第一笔结束位置）／情况二有缺口（第二序列分型）；
      3. **逆时间传递**：78 课（后继段破坏本段时可同时确认，递归深度受限）。
    返回 (段末笔下标, ("fx", (mode, evidence))) 或 None。
    """
    up = seg_dir == "up"
    feat_dir_up = up                 # 特征序列元素 = 反向笔，其内部包含方向沿用段方向
    features: list = []              # 标准特征序列（元素 = 反向笔）
    endings: list = []
    gaps: list = []                  # 缺口候选 (笔下标, 左元素)，供 blocked 判定
    seg_start_px = _bi_start_px(bis[i0])
    n = len(bis)
    for i in range(i0, n):
        bi = bis[i]
        if _bi_dir_up(bi) == up:
            continue                 # 只处理反向笔
        # 段已成 ≥3 笔 → 检候选终结
        if i >= i0 + 3 and features:
            b_start = _bi_start_px(bi)
            gate_ok = (b_start > seg_start_px) if up else (b_start < seg_start_px)
            if gate_ok:
                left = features[-1]
                # 记录「缺口转折」候选（71/78 课：缺口候选若仍在等第二序列确认，
                # 会阻塞后续候选抢段边界）
                if (left[1] < float(bi.low)) if up else (left[0] > float(bi.high)):
                    gaps.append((i, left))
                got = _candidate_end(bis, i0, i, left, depth)
                if got is not None:
                    endings.append(got)
                # 78 课古怪线段：内部极值可超越端点 —— 用「相邻原始笔」当左界再试一次
                if i - 2 >= i0:
                    raw = bis[i - 2]
                    got2 = _candidate_end(
                        bis, i0, i, (float(raw.low), float(raw.high), i - 2), depth)
                    if got2 is not None:
                        ev = _bi_end_px(bis[got2[1]])
                        rev = bis[i:got2[1] + 1]
                        first3 = rev[:3]
                        crossed = ((ev < seg_start_px) if up else (ev > seg_start_px))
                        overl = (len(first3) == 3
                                 and max(float(x.low) for x in first3)
                                 <= min(float(x.high) for x in first3))
                        if crossed and overl:
                            endings.append(got2)
        features = _eigen_append_std(
            features, (float(bi.low), float(bi.high), i), feat_dir_up)
    if not endings:
        # 兜底（78 课「线段被线段破坏」）：若始终无特征序列分型（典型是「首段顶
        # 就在第一笔、后面价格跌破段起点」这类退化起点），段必须终结在
        # **段内同向极值笔**，不能把整段行情吞成一个活段。判据：反向笔起点已越过
        # 段起点（gate 失败）且段已成 ≥3 笔。
        # ⚠️ 这是「段被段破坏」的落地，不是补丁：缠论里上涨段被后续下跌跌破起点，
        #    说明上涨段更早之前已结束，终结于其最高点。
        for i in range(i0 + 3, n):
            bi = bis[i]
            if _bi_dir_up(bi) == up:
                continue
            b_start = _bi_start_px(bi)
            gate_ok = (b_start > seg_start_px) if up else (b_start < seg_start_px)
            if gate_ok:
                continue
            j = _extreme_end_idx(bis, i0, i - 1, seg_dir)
            if j is not None:
                return j, ("destroy", i)
        return None
    # ---- 缺口候选阻塞（chan-lun `blocked`）：更早的缺口候选仍在等第二序列时，
    #      不允许后续更「极端」的候选抢走段边界。没有这段，2 月大跌的底会被
    #      3 月的假底抢走（BTC 4h 段30 实测：60000 → 65618）。----
    allowed: list = []
    for cand, evidence, mode in endings:
        blocked = False
        for earlier, left in gaps:
            if earlier >= cand:
                break
            stronger = ((_bi_start_px(bis[earlier]) > _bi_start_px(bis[cand])) if up
                        else (_bi_start_px(bis[earlier]) < _bi_start_px(bis[cand])))
            if not stronger:
                continue
            if _gap_waiting_at(bis, earlier, left, evidence, up):
                blocked = True
                break
        if not blocked:
            allowed.append((cand, evidence, mode))
    if not allowed:
        return None
    cand, evidence, mode = min(allowed, key=lambda r: (r[1], r[0]))
    return cand - 1, ("fx", (mode, evidence))


def _scan_termination(bis, i0: int, seg_dir: str, mode: str,
                      strict_fx: bool = False):

    """前向扫描段 [i0..] 的终结事件。

    返回 (段末笔下标, 终结信息) 或 None（扫描耗尽全部笔仍无终结 → 活段 provisional）。
    终结信息：("fx", FxHit) | ("break", 破坏笔下标)。

    mode="feature_seq"（默认，主口径）——**双判据并行**（2026-09-19 定稿）：
      A. 67 课特征序列分型：段终点 = e2 合并链极值源笔的前一笔，**不做定义2回切**
         （实证：回切到段内更早极值会孤儿化段尾两笔、迫使下一段以反向笔起步且方向
         标注与段内行情相反——15m 实测 down 段横跨整段上涨=「连续两段向上」根因）；
      B. 紧毁坏笔（用户定义①）：反向笔终点击穿**段结构起点**（上段 endp≤起点、
         下段镜像 ≥起点）且段已成 ≥3 笔 → 立即终结于该笔前一笔。负责杀死「刚起步
         就被反向行情击穿起点」的幼段（15m 实测：down 幼段起点 77088 被主升浪
         bi212=77715 击穿，无此判据则 down 段吞掉整段上涨）。
      ⚠️ 65 课松笔破坏（d_j≤g_i 局部击穿）实证过切（碎片化+1笔段），仅存 pen_break 对照。
    mode="pen_break"（65 课松笔破坏，纯对照）——不走特征序列分型，仅松笔破坏终结。
    """
    # 2026-12-12：strict 档走 71/67/78 课完整状态机（chan-lun 结构）。
    # 这条路径实现「破坏笔分界 + 左右不跨界 + 两种情况 + 逆时间传递」，
    # 替换此前「情况一分型即终结 + 可选紧毁坏笔」的简化口径。
    if strict_fx and mode == "feature_seq":
        return _scan_termination_fx79(bis, i0, seg_dir)

    n = len(bis)
    seg_up = seg_dir == "up"
    start = _bi_start_px(bis[i0])   # 段结构起点（紧毁坏笔判据基准）
    elems: list[EigenElem] = []
    pb = _PenBreakState(bis, i0, seg_dir) if mode == "pen_break" else None
    for c in range(i0 + 1, n):
        bi_up = _bi_dir_up(bis[c])
        if bi_up == seg_up:
            if pb is not None:
                pb.feed_same(bis[c])
            continue
        # ---- 反向笔 ----
        if mode == "pen_break":
            assert pb is not None  # mode=="pen_break" 时上方已构造
            if pb.feed_reverse(bis[c]):
                return c - 1, ("break", c)
            continue
        # A. 67 课特征序列分型（段终点=分型极值源笔前一笔，不回切）
        _eigen_push(elems, bis[c], c, seg_dir)          # 约束 4（B）：包含方向与段同向
        hit = detect_eigen_fx(elems, seg_dir)
        if hit is not None:
            end = (hit.e2.max_hi_idx if seg_up else hit.e2.min_lo_idx) - 1
            return end, ("fx", hit)
        # B. 紧毁坏笔：击穿段结构起点（段已成 ≥3 笔才谈被破坏）
        #    ⚠️ strict_fx（严格 67 课档）跳过：原文没有「击穿起点即终结」这条，
        #    它会产出终点不在段极值的段（实测 BTC 4h：64133→62429→64818→62670）。
        if not strict_fx and c - i0 >= 3:
            endp = _bi_end_px(bis[c])
            broke = (endp <= start) if seg_up else (endp >= start)
            if broke:
                return c - 1, ("destroy", c)
    return None


def _extreme_end_idx(bis, i0: int, i1: int, seg_dir: str) -> int | None:
    """区间 [i0..i1] 内、与段同方向且终点为该方向极值的笔下标（严格档用）。

    67 课：线段终点 = 特征序列分型的高点/低点，也就是本方向笔端点里的极值。
    分型命中点偶尔会比区间内真实极值早（情况二 pending/包含合并所致），
    严格档在这里把终点钳回真实极值笔，保证「段的终点即段的极值」。
    """
    best = None
    best_px = None
    up = seg_dir == "up"
    # 段至少 3 笔（67 课）：极值若落在首笔（偏移 0）或第二笔，钳过去会得到
    # 1 笔段。这类起点本身不构成线段边界，保持分型终点（严格档会记 warning）。
    for j in range(i0 + 2, i1 + 1):
        if _bi_dir_up(bis[j]) != up:
            continue
        px = _bi_end_px(bis[j])
        if best_px is None or (px > best_px if up else px < best_px):
            best, best_px = j, px
    return best


def _bi_breaks_seg_origin(seg: Segment, bi) -> bool:
    """紧毁坏笔（用户定义①）在段对象上的口径：笔端点击穿段的**结构起点**。

    上段：向下笔终点（low）≤ 段底；下段镜像：向上笔终点（high）≥ 段顶。
    结构起点的价格锚取 start_px/end_px 的极值——默认严格端点口径下即
    start_px，broadening 段（终点非极值）下才不会把起点锚抬错到终点价。
    只看笔端点、不看笔内穿越（与 _scan_termination 判据 B 一致）。
    """
    if seg.direction == "up":
        return _bi_end_px(bi) <= min(float(seg.start_px), float(seg.end_px))
    return _bi_end_px(bi) >= max(float(seg.start_px), float(seg.end_px))


# ================================================================ race 模式
# 三案竞试、m1 优先（m3 兜底）（用户 2026-09-20 成段规则，方案见 docs/ 段划分三案竞试）
#   2026-09-21 口径调整（用户确认）：旧「最早者胜」改为「m1 优先」，详见 _start_candidate。
#   方法一 标准成段（连续创新极值）：候选 c 之后，回调不得触及出发点（严格
#           low<=origin 即废）、第一根同向笔必须创出超越 c 终点的新极值
#           （high<=前高即废）→ 终点=该创新极值笔。笔交替 ⇒ 恒为 3 笔段。
#   方法二 一笔成段（吞没前段）：仅最高级启用；笔→线段层关闭（本期不实现）。
#   方法三 事后修正（区间消化失败，严格锚定）：D 从候选下一笔起算、U 紧随 D
#           （各自经方法一成立），D 未触及候选起点、U 未触及候选终点 → 追认
#   候选单独成段（kind=single）。与方法一互斥（补偿路径）。
#   段链无缝由物化阶段的连续区间 [start_i, start_{i+1}-1] 天然保证（起点价=上一段
#   终点价、终点=区间真极值），故不再需要独立的「端点延伸」层（原 _race_extend_endpoints
#   已删，2026-09-21 死代码清理）。
#   末段（虚线段系统，2026-09-20 用户新规则）：已成段（方法一/三登记）但未获
#           终结条件（后继段未成型）的末段 = 虚线段（kind=provisional）；端点
#           锚「已完成分型」的极值（向下段=最低底分型=最低已完成向下笔终点，
#           向上段镜像），不追 live 价；尾巴凑不成段（候选全败）→ 不画段，
#           只画笔（末笔=虚线笔，由图表层以 analyzer.ubi 起点绘制到 live）。
#           虚线笔击穿端点分型时端点不动（ubi 不在 bi_list 内，结构性保证），
#           待其走完成为已完成笔、创出更低底分型后端点才延伸（回滚规则）。

def _race_method1(bis, c: int, seg_dir: str) -> int | None:
    """方法一 · 标准成段（连续创新极值，严格口径）。

    向上段：origin=低(c)、run=高(c)。c 后第一根反向笔（回调）low<=origin 即废；
    第一根同向笔 high>run → 返回其下标（终点）；high<=run 即废。
    向下段镜像。笔严格交替 ⇒ 通过时终点恒为 c+2（3 笔段）。
    数据不足（无后续同向笔）→ None（未成型）。
    """
    n = len(bis)
    seg_up = seg_dir == "up"
    origin = _bi_start_px(bis[c])
    run = _bi_end_px(bis[c])
    for k in range(c + 1, n):
        k_up = _bi_dir_up(bis[k])
        if k_up != seg_up:
            # 回调防守：触及出发点即废（严格口径，2026-09-20 用户拍板）
            endp = _bi_end_px(bis[k])
            if (endp <= origin) if seg_up else (endp >= origin):
                return None
        else:
            # 同向攻击：第一根必须创新极值，未创新即废（严格 higher-highs）
            ext = _bi_end_px(bis[k])
            if (ext > run) if seg_up else (ext < run):
                return k
            return None
    return None


def _race_method3(bis, c: int, seg_dir: str) -> int | None:
    """方法三 · 事后修正（区间消化失败，严格锚定口径，2026-09-20 用户拍板）。

    D 必须从候选笔的**下一笔**起算（第一波反向推动自身经方法一成立）、
    U 必须紧随 D 末笔（同向推动同样经方法一成立）——贴合方案「先走出一段
    完整的反向推动，接着又走出一段完整的同向推动」的字面顺序。若 D 的极值
    未触及 c 起点、U 的极值未触及 c 终点（严格：== 即失败）→ c 的幅度困住
    了后续两段完整推动 → 追认 c 单独成段（kind=single）。
    与方法一互斥：D 的回调防守（反弹不越 D 起点＝c 的终点价）与 m1 的攻击
    检验（同向笔须创新极值）对同一根笔提出相反要求 → m3 是 m1 失败时的
    补偿路径，与方案「一条补偿性规则」定位一致。
    （旧宽松口径=跳过失败候选找远处首个通过者，盘整里连环单笔段，已弃。）
    """
    n = len(bis)
    seg_up = seg_dir == "up"
    rev_dir = "down" if seg_up else "up"
    if c + 1 >= n:
        return None
    if _bi_dir_up(bis[c + 1]) == seg_up:
        return None                        # 首笔非反向（非交替输入防御）
    d_end = _race_method1(bis, c + 1, rev_dir)
    if d_end is None:
        return None
    if d_end + 1 >= n:
        return None
    if _bi_dir_up(bis[d_end + 1]) != seg_up:
        return None                        # U 未紧随 D（防御）
    u_end = _race_method1(bis, d_end + 1, seg_dir)
    if u_end is None:
        return None
    d_members = bis[c + 1:d_end + 1]
    u_members = bis[d_end + 1:u_end + 1]
    c_start, c_end = _bi_start_px(bis[c]), _bi_end_px(bis[c])
    if seg_up:
        if min(float(b.low) for b in d_members) <= c_start:
            return None                    # 回调段触及候选起点
        if max(float(b.high) for b in u_members) >= c_end:
            return None                    # 反抽段触及候选终点
    else:
        if max(float(b.high) for b in d_members) >= c_start:
            return None
        if min(float(b.low) for b in u_members) <= c_end:
            return None
    return c


def _derive_race(bis, min_bi: int, anchor_extreme: bool,
                 end_at_tail: bool = True) -> list[Segment]:
    """race 状态机（2026-09-20 v6）：三案竞试 + 三笔完成即终结（不回滚）。

    首段由 m1/m3 登记。活跃段 A（方向 F、起点价 a_origin、端点极值 a_ext）
    上，反向笔 c 发起反转评估（回调 pb=c+1 为 F 向、攻击 att=c+2 为 D 向）。
    （up 段为例，down 镜像）：

      · 回调笔 pb 的 high > a_ext → **收复**：回调即新高，反转胎死，
        A 端点滚动到 pb，继续扫描（pending 一并撤销）；
      · 回调笔 pb 的 high ≤ a_origin → **毁坏笔**（定义①）：回调越过
        段起点，即时交接；
      · 否则三笔结构完成（c 破极值、pb 守住、att 未收复）→ **成立即
        终结**：A 终结于 c-1，新段自 c 开盘（挂虚线，创新极值转实）；
      · 数据耗尽时三笔未走完但 [c..末笔] ≥3 笔 → **软终结**：A 终结于
        c-1，反转段 [c..末笔] 成立挂虚线。

    不回滚：已终结段不因后续行情重绘（与「当下标注、可修正」的虚线段
    延伸规则配合——虚线段只延伸自身端点，不复活已死段）。
    段区间=[start_i, start_{i+1}-1]（末段到 n-1）全链无缝；起点价=上一段终点价。

    **端点口径（`end_at_tail`，2026-09-27）**：
      · True（默认，`SEG_ENDPOINT_MODE=tail`）= 末笔（虚拟笔）终点 = **段的终点**
        —— 用户口径：段线画到虚拟笔终点、买卖点锚定段终点；不变量变为
        「相邻段首尾相接且端点落在笔端点上」。
      · False（`extreme`，回退）= 区间内同向极值笔真极值 ⇒ 旧不变量
        「段线斜率 ≡ 段方向」。
    两档**只换端点**：`bi_indices` / `kind` / `confirmed` 一律不变。
    """
    n = len(bis)
    if n == 0:
        return []

    def _start_candidate(c: int) -> tuple[int, str] | None:
        """无活跃段时的成段登记（m1 优先，m3 兜底）。

        2026-09-21 口径调整（用户确认）：改为 **m1 优先**——「连续创新极值」的标准
        三笔段先判；m1 不成段时再退 m3（候选单独成段，kind="single" 仅用于推进扫描
        指针，下游经 SEG_SKIP_KINDS 过滤，不参与中枢/买卖点）。旧口径「m3 优先=最早
        者胜」会压制本应由 m1 成立的三笔段，与缠论「连续创新极值」语义相悖。
        """
        c_dir = "up" if _bi_dir_up(bis[c]) else "down"
        e1 = _race_method1(bis, c, c_dir)
        if e1 is not None and e1 - c + 1 >= min_bi:
            return e1, "m1"
        if _race_method3(bis, c, c_dir) is not None:
            return c, "m3"
        return None

    def _ext(k: int, up0: bool) -> float:
        """笔 k 沿 up0 方向的完成极值：up 取 high / dn 取 low。"""
        return float(bis[k].high) if up0 else float(bis[k].low)

    def _rev(k: int, up0: bool) -> float:
        """笔 k 的反向极值：up 段取 low / dn 段取 high。"""
        return float(bis[k].low) if up0 else float(bis[k].high)

    bounds: list[list] = []          # [start, dir, method]
    a_start, a_dir, a_method = -1, "", ""
    a_ext = 0.0
    a_origin = 0.0
    pend: int | None = None          # 挂起反转候选笔下标
    # R128（2026-12-18 用户口径「A」）：转折处「第三笔未破第一笔结束位置」的待定反转。
    # 71 课：三笔方向未定，后续先破第一笔结束位置→新段成立；先破第一笔开始位置→旧段延续。
    turn: int | None = None          # 待定反转的「第一笔」下标（潜在新段起点）

    def _open(c: int, dir0: str, method: str) -> None:
        nonlocal a_start, a_dir, a_method, a_ext, a_origin, pend
        bounds.append([c, dir0, method])
        a_start, a_dir, a_method = c, dir0, method
        up0 = dir0 == "up"
        a_ext = _ext(c, up0)
        a_origin = _rev(c, up0)
        pend = None

    i = 0
    while i < n:
        c_up = _bi_dir_up(bis[i])
        # ---- R128：待定反转（第三笔未破第一笔结束位置的「中间地带」）----
        #   71 课：后续先破第一笔结束位置 → 新段成立（自 turn 起）；先破第一笔
        #   开始位置 → 旧段延续（清待定，父段继续）。
        if turn is not None and a_start >= 0:
            up_parent0 = a_dir == "up"
            nd0_up = not up_parent0
            t_end = _bi_end_px(bis[turn])
            t_start = _bi_start_px(bis[turn])
            if c_up == nd0_up:                    # 潜在新段方向的笔
                ext = _bi_end_px(bis[i])
                if (ext < t_end) if not nd0_up else (ext > t_end):
                    _open(turn, "up" if nd0_up else "down", "m1")
                    a_ext = _ext(i, nd0_up)
                    turn = None
                    i += 1
                    continue
                i += 1
                continue
            # 父段方向的笔
            v = _ext(i, up_parent0)
            if (v > a_ext) if up_parent0 else (v < a_ext):
                a_ext = v
            if (v > t_start) if up_parent0 else (v < t_start):
                turn = None                       # 先破第一笔开始位置 → 旧段延续
            i += 1
            continue
        if a_start < 0:
            got = _start_candidate(i)
            if got is None:
                i += 1
                continue
            end, method = got
            _open(i, "up" if c_up else "down", method)
            a_ext = _ext(end, c_up)          # 首段极值=登记笔完成极值
            i = end + 1
            continue
        up_parent = a_dir == "up"
        c = i
        # ---------- 同向（F）笔：收复 / 端点刷新 ----------
        if c_up == up_parent:
            v = _ext(c, up_parent)
            if (v > a_ext) if up_parent else (v < a_ext):
                a_ext = v
                pend = None
            i += 1
            continue
        # ---------- 反向（D）笔：三笔结构评估 ----------
        # 挂起中：本 D 笔未破候选极值则继续等待；破了则早已在 ① 处理
        if c + 1 >= n:
            break
        pb = c + 1
        f_pb = _ext(pb, up_parent)             # 回调笔（F 向）完成极值
        # ① 收复：回调创极值 → 反转胎死，A 滚动
        if (f_pb > a_ext) if up_parent else (f_pb < a_ext):
            a_ext = f_pb
            pend = None
            i = pb + 1
            continue
        # ② 毁坏笔（定义①）：回调越过段起点 → 即时交接
        if (f_pb <= a_origin) if up_parent else (f_pb >= a_origin):
            _open(c, "down" if up_parent else "up", "m1")
            a_ext = f_pb
            i = pb + 1
            continue
        # ③ 三笔完成（攻击笔存在且未收复）→ 成立即终结
        # ⚠️ 有意口径（2026-09-21 用户确认「保持现状」）：此处**不校验**攻击笔是否真
        # 创新极值，与 _race_method1 的严格口径（「首笔必须创新极值」）有意不一致。
        # 后果与取舍：race 段数普遍为 feature_seq 的 2~4 倍（41 个真盘文件合计 1791 处
        # 边界分歧）；若收紧（此处要求 _race_method1 成立）会使 race 段数 -46.5%
        # （1809→967）。用户评估四个周期对比图后选择保留更敏感的成段口径。
        # ⚠️ **勿当缺陷修复**；评估依据见 docs/02-审查与审计/代码审查与改进报告_2026-09-21.md §7.3。
        if c + 2 < n:
            nd = "down" if up_parent else "up"
            # ---- R10（2026-10-11 用户拍板「采纳 v3」）：开段**前**校验新段自己的起点 ----
            # 原实现直接 `_open(...); i = c + 3` —— 盲跳该段自己的两根骨架笔
            # （回调笔 c+1、攻击笔 c+2），两笔从不进入任何判定 ⇒ 新段在「零价格证据」
            # 下成立，可以造出「一开段就被价格否证」的段：SOXLBUSDT 15m 实测
            # `down 114.87→117.63`（净 +2.76，即"下跌段的终点比起点还高"），
            # 图上因此出现「连续三段同向」。判据：**回调笔不得反超新段起点**
            #   （新段 down：high(c+1) < high(c)；新段 up：low(c+1) > low(c)）。
            # 不满足 ⇒ 价格未证明反转成立 ⇒ **不新开段**，让父段继续（回到循环重扫）。
            # ⚠️ 与上方「不校验攻击笔是否创新极值」**正交**：这里**不看**攻击笔。
            # ⚠️ `pend = None` 与 `_open()` 的副作用对齐（否则残留 pend 会在
            #    「数据耗尽」处凭空补一段）；`i = c + 1` 必推进，不会死循环。
            if config.seg_open_verify():
                nd_up = nd == "up"
                org = _rev(c, nd_up)               # 新段起点价（down 段取 high(c)）
                pull = _ext(c + 1, not nd_up)      # 回调笔 c+1 沿**反向**的极值
                if not ((pull > org) if nd_up else (pull < org)):
                    pend = None
                    i = c + 1
                    continue
            # ---- R128（2026-12-18 用户拍板「A」）：遵守 71/81 课 ----
            # 转折处三笔：**第三笔必须破第一笔的结束位置**，才可直接定成新段：
            #   新段 down：第三笔（c+2，向下笔）终点低 < 第一笔（c）终点低；
            #   新段 up：第三笔（c+2，向上笔）终点高 > 第一笔（c）终点高。
            # 第三笔未破（完全在第一笔范围内）⇒ 71 课「三笔分不出向上还是向下」，
            # 不能立即成新段（81 课 5/7：5=7 或 5<7 → 旧段延续）；先挂为「待定反转」
            # `turn=c`，等后续：先破第一笔结束位置 → 新段成立（自 c 起）；
            # 先破第一笔开始位置 → 旧段延续。
            _first_end = _bi_end_px(bis[c])
            _third_end = _bi_end_px(bis[c + 2])
            _third_break = (_third_end < _first_end) if nd == "down" \
                else (_third_end > _first_end)
            if not _third_break:
                pend = None
                turn = c
                i = c + 3                  # 三笔已评估；等待后续突破（父段继续）
                continue
            _open(c, nd, "m1")
            i = c + 3                          # att 已消费，从其后继续
            continue
        # ④ 数据将尽：挂起候选
        pend = c
        i += 1
    # ---------- 数据耗尽：挂起反转 ≥3 笔 → 软终结 ----------
    if a_start >= 0 and pend is not None and n - pend >= 3:
        bounds.append([pend, "down" if a_dir == "up" else "up", "m1"])

    # ---- 物化：区间=[start_i, start_{i+1}-1]；终点=区间真极值；
    #      起点价=上一段终点价（链式连续）----
    segs: list[Segment] = []
    for j, (s0, dir0, method) in enumerate(bounds):
        e0 = (bounds[j + 1][0] - 1) if j + 1 < len(bounds) else n - 1
        # ---- 活段（末段）末端的两道钳制（2026-09-27 用户拍板，缺一不可）----
        # ① **不允许偶数笔**：线段首尾同向 ⇒ 笔数必须为奇数。末段吃"剩余全部笔"，
        #    其末笔可能是**反向笔**（那是"本段尚未承认的回抽"），此时本段只取到
        #    上一条**同向笔**为止。实测（BTC/ETH/BNB 15m + LTC 4h）改前 **40.6%
        #    的根**活段是偶数笔；后果：`end_fx_dt`（末笔终点）落在向下笔里 ⇒ 图上
        #    卖点标记被画进下跌过程（用户报障「段的卖点不可能出现在下降笔」的来源）。
        # ② **末笔必须是"真正成立的笔"**（成笔最少K线门槛 `BI_MIN_LEN`）：末笔若只
        #    有 1~2 根无包含K线（某分型刚成立、右边只接了一根K线就收笔），那是
        #    **残段**，不构成笔 —— 段的成立不能建在它上面，否则段端点/段级买卖点
        #    会锚在一个本不该存在的位置（2026-09-27 用户点破，实测两例末笔
        #    无包含K线仅 2~3 根、间距 gap=1 远低于门槛 4）。此时末端一路回退，
        #    取到「合格 且 使笔数为奇数」的笔为止。
        # ⚠️ 只钳**末段**：已定型段的成员笔都由成段裁决（分型/毁坏笔/三笔完成）
        #    保证是完成笔，动它会连带改中枢与段背驰。
        if j + 1 == len(bounds):
            while e0 >= s0 and ((e0 - s0 + 1) % 2 == 0
                                or not _bi_qualified(bis[e0])):
                e0 -= 1
            if e0 - s0 + 1 < 3:
                # 退到不足 3 笔 ⇒ 该活段**不成立**（虚拟段必须由真正成立的笔构成；
                # 宁可不报，也不拿残段当段）。
                continue
        if e0 < s0:
            continue
        seg = _make_seg(bis, s0, e0, dir0, anchor_extreme)
        if not end_at_tail:
            # ⚠️ 旧口径（`SEG_ENDPOINT_MODE=extreme`，**回退用**）：端点锚「区间内同向极值笔」。
            #    tail 档**不做**这步 —— `_make_seg` 给出的 `end_dt/end_px` 本就是
            #    末笔（虚拟笔）终点 = 段的终点（用户 2026-09-27 口径）；
            #    极值笔信息已在 `_make_seg` 内写进 `ext_dt/ext_px`，供对拍与诊断。
            #    成员区间 [s0,e0] 连续覆盖（DIS 不变量）两档一致。
            up0 = dir0 == "up"
            best_i, best_v = s0, None
            for k in range(s0, e0 + 1):
                if _bi_dir_up(bis[k]) != up0:
                    continue
                v = _ext(k, up0)
                if best_v is None or (v >= best_v if up0 else v <= best_v):
                    best_v, best_i = v, k
            # s0 <= e0（上方已 guard），循环至少执行一次 → best_v 必已赋值
            assert best_v is not None
            seg.end_px = best_v
            seg.end_dt = bis[best_i].edt
        seg.method = method
        if method == "m3":
            seg.kind = "single"
        if j > 0:
            seg.start_px = segs[-1].end_px     # 链式连续（共用拐点价）
            seg.start_dt = segs[-1].end_dt
        segs.append(seg)

    # ---- 末端虚线段：已成段无后继 → provisional（端点已锚区间真极值）----
    if segs:
        segs[-1].kind = "provisional"
    for s in segs[:-1]:
        s.confirmed = True
    return segs


def _fold_gap_back(segs: list, bis: list, i: int, anchor_extreme: bool) -> None:
    """gap-fold：把 [上一段末笔+1 .. i-1] 中注定不成段的孤儿笔折回上一段。

    折回收尾对齐到**与上一段同向**的笔（1h 实测段14 down 终点 76500 后 bi219 反弹
    + bi220 创新低 74968 被弃 → 折回使段14 收在真终点 74968，与后继段起点无缝）；
    若窗口以反向笔结尾（少见），折到倒数第二笔，尾笔维持旧「孤儿笔」退化口径。

    2026-09-21 收敛：此前该逻辑在 `derive_segments` 的两条分支（活段 / 分型终结）里
    逐字重复（5 行完全相同），改一处漏一处即产生不一致——此处提为唯一实现。
    """
    if not segs or i <= segs[-1].bi_indices[1] + 1:
        return
    prev = segs[-1]
    j = i - 1
    if _bi_dir_up(bis[j]) != (prev.direction == "up"):
        j -= 1
    if j > prev.bi_indices[1]:
        segs[-1] = _make_seg(bis, prev.bi_indices[0], j,
                             prev.direction, anchor_extreme)


def derive_segments(
    bi_list, *, min_bi: int = 3, anchor_extreme: bool = False,
    mode: str = "feature_seq", end_at_tail: bool = True,
    strict_fx: bool | None = None,
) -> list[Segment]:
    """主入口：由 `bi_list` 划分线段序列（65/67/404 课，方案 §2.2）。

    min_bi         —— 候选窗口下限（硬性 ≥3；段长由 65/67 课规则结构性保证
                      ≥3 且为奇数，min_bi 仅约束"不足 N 笔不开扫"）；
    anchor_extreme —— 决策①：False（默认）严格首/末笔端点；
    mode           —— "feature_seq"（67 课主判据，默认）/ "pen_break"（65 课对照）；
    end_at_tail    —— **端点口径（2026-09-27）**：True（默认）= 端点取**末笔（虚拟笔）
                      终点** = 段的终点（用户口径「买卖点锚定段的终点」）；False = 旧口径，
                      feature_seq 下把端点回切到区间内同向极值笔（保「段线斜率 ≡ 段方向」）。
                      ⚠️ 两档**只换端点**：`bi_indices` / `kind` / `confirmed` 一律不变。

    返回 list[Segment]：除末段外 confirmed=True（404 后验）；末段
    confirmed=False，扫描耗尽为 kind="provisional"（活段，不进下游）。

    规则①「假段吞并」（2026-09-20 用户新增）：新段首笔击穿上一段 S2 的结构
    起点 → S2 判为假段取消，前一段 S1 延长到该破坏笔（S1 与破坏笔同向，
    奇偶守恒），后续从破坏笔继续开扫。与定义③「毁坏笔归属」互补：毁坏笔
    终结的是**正在扫描**的段，假段吞并否定的是**刚落盘**的幼段。
    """
    if min_bi < 3:
        raise ValueError(f"SEG_MIN_BI 硬下限为 3（65 课），当前 {min_bi}")
    if mode not in SEG_MODES:
        raise ValueError(
            f"SEG_MODE 非法: {mode!r}（可选 {' / '.join(SEG_MODES)}）")
    if strict_fx is None:
        strict_fx = bool(getattr(config, "SEG_FEATURE_SEQ_STRICT", False))
    # 严格 67 课档只对 feature_seq 生效（race/pen_break 是自定义/对照口径）
    strict_fx = bool(strict_fx) and mode == "feature_seq"
    bis = list(bi_list)
    if mode == "race":
        # 三案竞试（2026-09-20 用户成段规则）：与 65/67 课管线完全独立，
        # 与 feature_seq 并存供真盘 A/B 对拍，.env 切 SEG_MODE=race 启用。
        return _derive_race(bis, min_bi, anchor_extreme, end_at_tail)
    n = len(bis)
    segs: list[Segment] = []
    i = 0
    destroy_head = False   # 当前 i 是否为「毁坏笔起点的待定新段」
    while i < n:
        # ---- 毁坏笔归属（定义③）----
        #    严格 67 课档不做（67 课没有「毁坏笔单独成 1 笔段」这条）
        if destroy_head and not strict_fx:
            destroy_head = False
            # (a) 毁坏笔能续成段（还有≥3笔且前三笔重叠）→ 落入下方正常流程作新段首笔；
            # (b) 否则毁坏笔后走势率先反向成段 → 毁坏笔单独成「1 笔段」(kind=break)。
            if i + 3 > n or not _first3_overlap(bis, i):
                _d = "up" if _bi_dir_up(bis[i]) else "down"
                segs.append(_make_seg(bis, i, i, _d,
                                      anchor_extreme, kind="break"))
                i += 1
                continue
        # ---- 规则① 假段吞并（2026-09-20 用户新增）----
        # 本段首笔若击穿上一段 S2 的结构起点，说明 S2 刚起步即被否定＝假段：
        # 取消 S2，把 S1 延长到该破坏笔（S1 方向与破坏笔同向，奇偶性守恒），
        # 下一段从 S2 结束后一笔重新开扫。实盘校准：15m 段13（80503→81423）
        # 首笔即被 bi99（→78660）击穿起点 → 段13 取消、段12 延长至 bi99。
        if (not strict_fx and len(segs) >= 2 and not destroy_head and i < n
                and segs[-1].kind in ("normal", "broadening")
                and _bi_dir_up(bis[i]) != (segs[-1].direction == "up")
                and _bi_breaks_seg_origin(segs[-1], bis[i])):
            s_ext = segs[-2]
            # 奇偶守恒校验：破坏笔必与 S1 同向（假段奇数笔时天然成立）；
            # 不成立＝非标准假段形态，不动栈、落回常规流程（先验后弹，禁止
            # 先 pop 再验——旧实现在此不回滚，凭空丢段并把断口留在图面）。
            if _bi_dir_up(bis[i]) == (s_ext.direction == "up"):
                segs.pop()
                segs[-1] = _make_seg(bis, s_ext.bi_indices[0], i,
                                     s_ext.direction, anchor_extreme)
                # 破坏笔归 S1 末尾，新段从破坏笔下一笔起扫并与其共用终点拐点
                # （笔端点交替 ⇒ 该笔必与 S1 反向，方向交替守恒）。
                # ⚠️ 不可停在 i 本身：破坏笔已入 S1，再作新段首笔会造成
                # 同笔重叠两段 + 连续同向段，且沿链级联吞并（15m 实测）。
                i += 1
                continue
        if i + min_bi > n:
            break
        seg_dir = "up" if _bi_dir_up(bis[i]) else "down"
        if not _first3_overlap(bis, i):
            # 约束 2 失败：本候选起点不成段，平移 2 笔重试（保持方向奇偶性）。
            # 被跳过的笔此刻还不能定归属（下一候选可能成段、也可能继续平移），
            # 统一在「新段落盘」处折回上一段（见下方 gap-fold）。
            i += 2
            continue
        # 段终点 = 顶分型/底分型高点/低点（67课「该顶分型的高点处结束」= 净端点），
        # 不再钳到段内极值笔（78课「古怪的线段」内部极值可超越净端点，属正常）。
        term = _scan_termination(bis, i, seg_dir, mode, strict_fx=strict_fx)
        if term is None:
            # 扫描耗尽：活段（provisional）＝【末端虚线段】。
            # 端点口径（2026-09-27，两档）：
            #   · `end_at_tail=True`（默认）→ **末笔终点**：段端点即"这一段结束在哪"，
            #     与已定型的段同口径（用户口径：段线画到虚拟笔终点）。原注释里
            #     "down 段末笔是反弹笔时端点画在反弹高点"的问题由下方**奇数笔钳制**
            #     解决（活段末笔恒与段同向）⇒ 无需再回切极值。
            #   · `end_at_tail=False`（回退）→ 沿用 `_snap_end_to_extreme` 把端点
            #     临时钳到当前极值（最近一个未被破坏的反向分型极值），新极值出现时
            #     端点滚动后移（＝规则2"失效回滚、虚线继续延伸"）。
            _end = ((n - 1 if end_at_tail else _snap_end_to_extreme(bis, i, n - 1, seg_dir))
                    if not strict_fx
                    else _snap_end_to_extreme(bis, i, n - 1, seg_dir))
            # 活段两道钳制（与 `_derive_race` 同口径，理由见该处注释）：
            #   ① 奇数笔（线段首尾同向）；② 末笔须为**真正成立的笔**（成笔最少K线
            #   门槛 `BI_MIN_LEN`）—— 残段不构成笔，段不能建在它上面。
            #   `_snap_end_to_extreme` 回切到**同向笔**时笔数天然为奇数；"不回切"
            #   分支（极值笔即末笔 / 回切后不足 3 笔 / tail 档）会返回 n-1 ⇒ 兜一刀。
            while _end >= i and ((_end - i + 1) % 2 == 0
                                 or not _bi_qualified(bis[_end])):
                _end -= 1
            if _end - i + 1 < 3:
                # 退到不足 3 笔 ⇒ 活段不成立（宁可不报，也不拿残段当段）。
                break
            # 虚线段落盘前同口径 gap-fold（1h 断口即此路径：段14 与新虚段之间
            # 被弃的 bi219-220 折回段14，端点才无缝）。
            _fold_gap_back(segs, bis, i, anchor_extreme)
            segs.append(_make_seg(bis, i, _end, seg_dir,
                                  anchor_extreme, kind="provisional"))
            break
        end, info = term
        # ---- gap-fold：折回约束2平移跳过的孤儿笔（2026-09-20 修 1h 断线）----
        # 走到这里，[上一段末笔+1 .. i-1] 已注定不成段（无重叠平移被弃）。
        # 折回收尾对齐到**与上一段同向**的笔：1h 实测段14 down 终点 76500 后
        # bi219 反弹 + bi220 创新低 74968 被弃 → 折回使段14 收在真终点 74968，
        # 与后继（虚线）段起点无缝相接；若窗口以反向笔结尾（少见，吸收后或
        # 尾巴截断），折到倒数第二笔，尾笔维持旧「孤儿笔」退化口径。
        _fold_gap_back(segs, bis, i, anchor_extreme)
        segs.append(_make_seg(bis, i, end, seg_dir, anchor_extreme))
        if info[0] == "destroy" and end + 1 == info[1]:
            # 未回切：毁坏笔 c=end+1 本身作下一段首笔（归属 a 起点），待定归属
            i = info[1]
            destroy_head = True
        else:
            # 分型终结，或毁坏笔终结但已回切（毁坏笔并入下一段区间）→ 普通续扫
            i = end + 1
    # ---- 收尾：尾巴孤儿笔归并（2026-09-20 修复 1h 图段间断线）----
    # 主循环因「剩余笔数不足」或「无重叠平移越过 i+1」break 后，[i..n-1] 成为
    # 不属于任何段的孤儿笔（旧口径见模块实现口径第 6 条）。实测后果是段线
    # 断开、相邻段端点不连续（1h bi219-220 被平移跳过）。缠论口径下这段
    # 走势本就未走出新段结构 → 并入上一段末尾（其终点滚动到最后孤儿笔）。
    # ⚠️ 末段为 provisional 时不动：末端虚线段端点恒钳在极值回切点，
    # 尾巴反弹笔属「最后一笔虚线延伸」，吞并会把端点拖离极值（口径第 2a 条）。
    if (segs and i <= n - 1 and bis
            and segs[-1].kind != "provisional"
            and segs[-1].bi_indices[1] < n - 1):
        last = segs[-1]
        segs[-1] = _make_seg(bis, last.bi_indices[0], n - 1,
                             last.direction, anchor_extreme)
    # 404 后验：只有下一段成立，前一段才被确认终结
    for s in segs[:-1]:
        s.confirmed = True
    return segs


# ================================================================ 分层划分（时间分层）
# 2026-12-12 用户拍板架构：「过去的走势」与「当下的走势」分开理解。
#   · 确认段（过去） = strict（特征序列分型）→ 正确性第一，允许回溯；
#   · 虚拟段（当下） = race（三笔成段 + anchor_extreme 钳极值）→ 及时性第一，
#     负责背驰判断与买卖点形成，不允许次高次低点成段。
# 拼接：strict 的 confirmed 段 + race 里「起点笔 > strict 最后确认段终点笔」的段。
# 实测（BTC/ETH 4h/15m）：边界笔连续、价格连续、方向交替。
def derive_layered(bi_list, *, min_bi: int = 3,
                   end_at_tail: bool = True) -> list[Segment]:
    """分层段划分：确认段 strict + 虚拟段 race（时间分层）。

    返回 confirmed 段（strict，正确）+ virtual 段（race，及时）。
    虚拟段用动态属性 `_layered_virtual=True` 标记，confirmed/kind 保持 race 原样
    （不破坏下游买卖点检测的 _usable 语义）。
    """
    bis = list(bi_list)
    strict = derive_segments(bis, min_bi=min_bi, mode="feature_seq",
                             end_at_tail=end_at_tail, strict_fx=True)
    confirmed = [s for s in strict if s.confirmed]
    if not confirmed:
        # 无确认段（历史太短，strict 还没确认任何段）→ 全用 race
        return derive_segments(bis, min_bi=min_bi, mode="race",
                               end_at_tail=end_at_tail)
    boundary = confirmed[-1].bi_indices[1]

    # ── 虚拟段（2026-12-14 修复 BNBUSDT 15m「没有虚拟段」bug）───────────────
    # 旧实现：全局跑一遍 race，再筛 `start > boundary`。这有两个致命问题：
    #   ① race 的段边界是按**全局**锚定的，末段常「起点早于 boundary、终点越过后半段」，
    #      例如 BNBUSDT 15m：confirmed 末段 `down bi[404,406]`（boundary=406），
    #      而 race 末段是 `down bi[404,412]` —— 起点 404 ≤ 406 ⇒ 被整段过滤掉
    #      ⇒ 虚拟段 0 个，图上 406 之后 16 小时的行情完全没有段。
    #   ② strict 自己产出的**未确认段**（本例 `up bi[407,409]`）被 `if s.confirmed`
    #      直接丢弃，也没补到虚拟段里。
    #
    # 正确做法：**从 boundary 起在尾部切片上重跑 race**。
    #   · 切片内的段天然都从 boundary 之后开始 ⇒ 与确认段绝不重叠；
    #   · race 口径保证**及时性**（这是虚拟段的唯一目的）；
    #   · 实测该切片首段正好等于 strict 的未确认段（`up bi[407,409]`），两条路径互证。
    tail = bis[boundary:]
    virtual: list = []
    if len(tail) >= max(3, int(min_bi)):
        sub = derive_segments(tail, min_bi=min_bi, mode="race",
                              anchor_extreme=True, end_at_tail=end_at_tail)
        for _s in sub:
            _a0 = boundary + int(_s.bi_indices[0])
            _a1 = boundary + int(_s.bi_indices[1])
            if _a0 <= boundary:      # 起点仍在确认段内 → 跳过（防重叠）
                continue
            virtual.append(_make_seg(bis, _a0, _a1, _s.direction, False))
    # ── 交界处理（2026-12-13 修复 XRPUSDT 1m 同向双段 bug）────────────────
    # 旧实现把确认段无脑延长到 `first_start - 1`：那可能落在**反向笔**上 ⇒
    #   段变成偶数笔、且终点价越过起点（实测 `down bi[331,340] 0.78340→0.78640`，
    #   下跌段却越走越高，违反 77 课「同一线段两端一顶一底，顶高于底」），
    #   随后虚拟段又是 down ⇒ 图上出现**两段连续同向**。
    #
    # 正确做法分两步：
    #   ① 若虚拟首段与确认末段**同向** → 按缠论它们本来就是一段 ⇒ **合并**
    #      （合并后仍为奇数笔、端点价方向自洽）；
    #   ② 否则若有空档笔 → 把确认段延长到「与段方向相同」的笔（保证奇数笔）。
    if virtual and confirmed:
        if str(virtual[0].direction) == str(confirmed[-1].direction):
            last = confirmed[-1]
            merged = _make_seg(bis, last.bi_indices[0],
                               virtual[0].bi_indices[1], last.direction, False)
            merged.confirmed = True
            merged._layered_virtual = True     # 末端进入虚拟区，仍按虚拟段语义
            confirmed[-1] = merged
            virtual = virtual[1:]
        else:
            first_start = virtual[0].bi_indices[0]
            if first_start > boundary + 1:
                last = confirmed[-1]
                want_up = str(last.direction).lower() in ("up", "向上", "上涨")
                # 从 first_start-1 向前找**与段方向相同**的笔作终点（笔交替 ⇒ 保证奇数笔）
                _end = first_start - 1
                while _end > last.bi_indices[1] and \
                        (_bi_dir_up(bis[_end]) != want_up):
                    _end -= 1
                if _end > last.bi_indices[1]:
                    fixed = _make_seg(bis, last.bi_indices[0], _end,
                                      last.direction, False)
                    fixed.confirmed = True
                    confirmed[-1] = fixed
    # 交界价格对齐：两套口径的端点价可能不等 → 强制虚拟段起点对齐确认段终点。
    if virtual and confirmed:
        virtual[0].start_px = confirmed[-1].end_px
        virtual[0].start_dt = confirmed[-1].end_dt
    for s in virtual:
        s._layered_virtual = True          # 动态标记：虚拟段（当下）
    for s in confirmed:
        s._layered_virtual = False
    return confirmed + virtual
