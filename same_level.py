"""同级别分解（Same-Level Decomposition）——原教旨实现（第 38 / 39 课）。

原文依据（逐字摘录）：

  第 38 课《走势类型连结的同级别分解》：
    「所谓同级别分解，就是把所有走势按一固定级别的走势类型进行分解。根据
      『缠中说禅走势分解定理』，同级别分解具有**唯一性**，不存在任何含糊乱分解的可能。」
    「操作中只选择其中的上涨和盘整类型，而避开所有下跌类型。」
    「永远只针对一个正在完成着的同级别中枢，一旦该中枢完成，就继续关注下一个同级别中枢。」
    「在这种同级别的分解中，是**不需要中枢延伸或扩展的概念**的，对30分钟来说，只要
      5分钟级别的三段上下上或下上下类型有价格区间的重合就构成中枢。如果这5分钟次级别
      延伸出6段，那么就当成两个30分钟盘整类型的连接，在这种分解中，是**允许盘整+盘整**的。」
    「在某级别中，**不定义中枢延伸**，允许该级别上的盘整+盘整连接；与此同时，规定该级别
      以下的所有级别，都允许中枢延伸，不允许盘整+盘整连接；至于该级别以上级别，根本不考虑。」

  第 39 课《同级别分解再研究》：
    「把 a 定义为 A0，则 Ai 与 Ai+2 之间就可以不断地比较力度，用盘整背驰的方法决定买卖点。」
    「只要盘整背驰，就在 i+2 为偶数时卖出，为奇数时买入。」

口径（用户 2026-12-13 拍板）：
  · 操作级别 = 段中枢级别，**次级别 = 段**（「选项甲」）；
  · 本模块**只用于看图分析**，不参与预警/买卖点判断；
  · 与「非同级别分解」（现有 segment_zs 带延伸/扩展/升级）**并存、可切换**。

与 `segment_zs` 的关键差别：
  · 中枢 = **连续三段重叠**，一旦成立即锁定，**不吸收后续段**（无 extension）；
  · 因此相邻中枢可以重叠 —— 那就是 38 课允许的「盘整+盘整连接」；
  · 不构成中枢的段（三段无公共重叠）记为「连接段 a」（39 课的 a）。

纯函数：不 import 引擎/数据库，只吃段对象（鸭子类型：direction/high/low/start_dt/end_dt）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# 走势类型（第 17/18 课）：盘整 = 只含一个中枢；趋势 = 两个及以上同向中枢。
KIND_CONSOLIDATION = "consolidation"
KIND_TREND = "trend"

UNIT_MIN_SEG = 3          # 38 课：三段类型有价格区间重合即构成中枢


@dataclass
class SLUnit:
    """一个同级别中枢（= 一个盘整走势类型的骨架）。"""

    i0: int                # 首个成员段下标
    i1: int                # 末个成员段下标（含）
    zd: float              # 中枢下沿 = max(三段低点)
    zg: float              # 中枢上沿 = min(三段高点)
    dd: float              # 波动最低 = min(三段低点)
    gg: float              # 波动最高 = max(三段高点)
    direction: str         # 三段首段方向（up/down），仅用于展示
    start_dt: Any = None
    end_dt: Any = None

    @property
    def n_seg(self) -> int:
        return self.i1 - self.i0 + 1


@dataclass
class SLTrend:
    """同级别分解出来的一个走势类型（盘整 / 趋势）。"""

    kind: str              # consolidation / trend
    direction: str         # up / down / flat
    unit_indices: tuple    # 成员 SLUnit 下标
    start_dt: Any = None
    end_dt: Any = None
    low: float = 0.0
    high: float = 0.0
    state: str = "completed"   # completed / forming


def _side(seg) -> tuple[float, float]:
    """段的（低, 高）—— 用段的两端价与 high/low 的并集，避免只取端点漏极值。"""
    lo = min(float(getattr(seg, "low", 0.0)), float(getattr(seg, "start_px", 0.0)),
             float(getattr(seg, "end_px", 0.0)))
    hi = max(float(getattr(seg, "high", 0.0)), float(getattr(seg, "start_px", 0.0)),
             float(getattr(seg, "end_px", 0.0)))
    return lo, hi


def _disp(prev: SLUnit, nxt: SLUnit) -> int:
    """位移判定（第 20 课）：后中枢波动区间 DD>前 GG = 上移，GG<前 DD = 下移，否则重叠。"""
    if float(nxt.dd) > float(prev.gg):
        return 1
    if float(nxt.gg) < float(prev.dd):
        return -1
    return 0


def build_units(segments: list) -> tuple[list[SLUnit], list[tuple[int, int]]]:
    """把段序列切成同级别中枢（38 课：三段重叠即锁定，**不延伸**）。

    规则（严格照原文）：
      · 从当前指针取**连续三段**，若三者的公共重叠区非空 → 构成一个中枢，指针前移 3；
      · 若无公共重叠 → 该位置不构成中枢，指针前移 1（这三段里有「连接段 a」）。
      · 成员段**不重复使用**（分解唯一性的前提）。

    返回 (中枢列表, 连接段区间列表)。
    """
    units: list[SLUnit] = []
    gaps: list[tuple[int, int]] = []
    segs = list(segments)
    n = len(segs)
    i = 0
    while i + UNIT_MIN_SEG - 1 < n:
        trio = segs[i:i + UNIT_MIN_SEG]
        lows = [_side(s)[0] for s in trio]
        highs = [_side(s)[1] for s in trio]
        zd = max(lows)
        zg = min(highs)
        if zd > zg:
            # 三段无公共重叠 → 不构成中枢（38 课：不成中枢的段属于连接段）
            if gaps and gaps[-1][1] == i - 1:
                gaps[-1] = (gaps[-1][0], i)
            else:
                gaps.append((i, i))
            i += 1
            continue
        units.append(SLUnit(
            i0=i, i1=i + UNIT_MIN_SEG - 1, zd=zd, zg=zg,
            dd=min(lows), gg=max(highs),
            direction=str(getattr(trio[0], "direction", "")),
            start_dt=getattr(trio[0], "start_dt", None),
            end_dt=getattr(trio[-1], "end_dt", None),
        ))
        i += UNIT_MIN_SEG
    return units, gaps


def build_trends(units: list[SLUnit]) -> list[SLTrend]:
    """中枢序列 → 走势类型序列（第 17/18 课定义）。

    · 走势类型 = **盘整**（只含一个中枢）或 **趋势**（两个及以上**同向**中枢）；
    · 「同向」按第 20 课：相邻中枢波动区间 DD/GG 不重叠（后 DD>前 GG = 上移，镜像 = 下移）；
    · 重叠（位移 0）时**不合并**，各自成为盘整 —— 这正是 38 课允许的「盘整+盘整连接」。

    ⚠️ 与非同级别分解 `trend_type.build_trend_types` 的差别：这里绝不做
    「同向趋势合并（merge_same_direction）」，因为那会把盘整+盘整吞成一个大趋势，
    违反同级别分解的切分原则。
    """
    out: list[SLTrend] = []
    units = list(units)
    if not units:
        return out
    i = 0
    while i < len(units):
        u = units[i]
        rel = _disp(units[i], units[i + 1]) if i + 1 < len(units) else 0
        if rel == 0:
            out.append(SLTrend(
                kind=KIND_CONSOLIDATION, direction="flat",
                unit_indices=(i,), start_dt=u.start_dt, end_dt=u.end_dt,
                low=float(u.dd), high=float(u.gg)))
            i += 1
            continue
        # 连续同向位移 → 趋势
        j = i
        while j + 1 < len(units) and _disp(units[j], units[j + 1]) == rel:
            j += 1
        members = tuple(range(i, j + 1))
        if len(members) < 2:
            # 单个中枢后面位移就变了 → 它本身仍是盘整
            out.append(SLTrend(
                kind=KIND_CONSOLIDATION, direction="flat",
                unit_indices=(i,), start_dt=u.start_dt, end_dt=u.end_dt,
                low=float(u.dd), high=float(u.gg)))
            i += 1
            continue
        out.append(SLTrend(
            kind=KIND_TREND,
            direction="up" if rel > 0 else "down",
            unit_indices=members,
            start_dt=units[i].start_dt, end_dt=units[j].end_dt,
            low=min(float(units[k].dd) for k in members),
            high=max(float(units[k].gg) for k in members)))
        i = j + 1
    # 最后一项标 forming（尚未被后续结构确认）
    if out:
        out[-1].state = "forming"
    return out


def decompose(segments: list) -> dict:
    """一次拿到同级别分解的全部结果（供 API/图表消费）。"""
    units, gaps = build_units(segments)
    trends = build_trends(units)
    return {"units": units, "gaps": gaps, "trends": trends}

# ===========================================================================
# 39 课「Ai 与 Ai+2 比较力度」
# ===========================================================================
def build_force_compare(segments: list, area_fn=None) -> list[dict]:
    """第 39 课：「把 a 定义为 A0，则 **Ai 与 Ai+2 之间**就可以不断地比较力度，
    用**盘整背驰**的方法决定买卖点。」

    原文语境（逐字）：「想考虑 a+A 是向上的情况，显然，**Ai 当 i 为奇数时是向下的，
    为偶数时是向上的**……只要盘整背驰，就在 **i+2 为偶数时卖出、为奇数时买入**。」

    力度口径：**盘整背驰的力度判据 = MACD 同向柱面积**（第 24 / 27 课），
    由调用方通过 `area_fn(seg) -> (面积, 根数)` 传入（引擎的 `seg_macd_area`）。
    未传 `area_fn` 时退回「段幅度」仅作**展示参考**，`basis` 会标成 'amplitude'，
    下游不得把它当盘整背驰判据用。

    返回每条比较：
      i / j(=i+2) / dir / area_i / area_j / ratio(=area_j/area_i)
      diverged(bool) / point('buy'|'sell'|None) / basis('macd'|'amplitude')
    其中 `point` 只在 `diverged` 时有值，方向按**段方向**定
    （向上段盘整背驰 → 卖；向下段 → 买）。原文用「奇偶」表述，是因为
    a+A 向上时偶数段必然向上；向下情形原文未展开，此处按方向镜像处理，
    并在报告里标注为「待用户确认」。
    """
    segs = list(segments)
    n = len(segs)
    out: list[dict] = []
    for i in range(0, n - 2):
        a, b = segs[i], segs[i + 2]
        dir_a = str(getattr(a, "direction", "")).lower()
        dir_b = str(getattr(b, "direction", "")).lower()
        lo_a, hi_a = _side(a)
        lo_b, hi_b = _side(b)
        if area_fn is not None:
            area_i = float(area_fn(a)[0])
            area_j = float(area_fn(b)[0])
            basis = "macd"
        else:
            area_i = abs(hi_a - lo_a)
            area_j = abs(hi_b - lo_b)
            basis = "amplitude"
        ratio = (area_j / area_i) if area_i > 0 else None
        # 盘整背驰：后一同向段力度小于前一段
        diverged = bool(area_i > 0 and area_j > 0 and area_j < area_i)
        point = None
        if diverged:
            point = "sell" if dir_b == "up" else ("buy" if dir_b == "down" else None)
        out.append({
            "i": i, "j": i + 2,
            "dir_i": dir_a, "dir_j": dir_b,
            "amp_i": float(hi_a - lo_a), "amp_j": float(hi_b - lo_b),
            "area_i": area_i, "area_j": area_j,
            "ratio": ratio, "diverged": diverged, "point": point, "basis": basis,
            "t_i": getattr(a, "start_dt", None), "t_j": getattr(b, "end_dt", None),
        })
    return out

