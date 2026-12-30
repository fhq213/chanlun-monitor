"""走势结合律（Composition / Associativity）—— 把「走势分解可重组」落成可计算模块。

════════════════════════════════════════════════════════════════════════
一、这个模块解决什么
════════════════════════════════════════════════════════════════════════
缠论里「结合律」的工程含义：

  · 同级别、相邻、已完成的一段段走势，可以按任意先后顺序两两合并
    （(A+B)+C 与 A+(B+C) 结果相同）；
  · 相邻 3 个同级别单元若区间重叠，可合成一个**高一级别中枢单元**
    （这是级别递归/走势类型的基础）；
  · 同一序列可能存在多种合法分组（多义性）—— 不硬选，返回全部候选，
    由上层（走势类型/区间套）在后续 K 线中再定。

本模块只做**纯计算**：不 import czsc / 数据库 / Streamlit，也不依赖现有引擎类；
任何带 `direction/start_dt/end_dt/start_px/end_px/low/high/confirmed/kind`
的对象（或 dict）都能转成 `Unit`。

════════════════════════════════════════════════════════════════════════
二、核心概念
════════════════════════════════════════════════════════════════════════
Unit          一段走势/线段（叶子）。level 越低级别越小；direction=up/down/mixed。
compose(a,b)  相邻同级别单元合并为一个 Span（不升级别，只做区间/方向合并）。
              它满足结合律：compose(compose(a,b),c) == compose(a,compose(b,c))。
group3        3 个相邻同级别 Unit，若 [max(low) <= min(high)]（区间有重叠），
              合成一个高一级别 Unit（kind="zs"），方向="flat"，区间取重叠部分。
partition     把一段 Unit 序列按 group3 规则做**最大分组**，同时保留未分组单元。
              若存在多个同样优秀的分组 → ambiguous=True，返回候选。
report        = 二元 compose 结合律自检 + 分组结果（含多义性）。

⚠️ 理论边界：原文的走势类型递归还涉及「走势完成/背驰/级别升级」等判定，
本模块只提供**组合代数与结合律校验**；走势类型状态机（trend_type.py）后续接上。
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

__all__ = [
    "Unit", "CompositionError", "compose", "compose_many", "associative_triple",
    "group3", "Partition", "PartitionResult", "partition_units",
    "AssociativityReport", "associativity_report",
    "unit_from_segment", "units_from_segments", "MAX_UNITS",
]

MAX_UNITS = 4000          # 防止误传超大序列导致 DP 爆内存
MAX_PARTITIONS = 8        # 多义性最多保留几个候选
_EPS = 1e-9


class CompositionError(ValueError):
    """组合非法（不相邻 / 级别不同 / 未确认 / 区间非法）。"""


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v
    if isinstance(v, (int, float)):
        from datetime import timezone
        return datetime.fromtimestamp(float(v), timezone.utc).replace(tzinfo=None)
    if isinstance(v, str):
        # 兼容 ISO / "2026-11-08 12:00:00"
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(v, fmt)
            except ValueError:
                pass
        return datetime.fromisoformat(v.replace("Z", "+00:00")).replace(tzinfo=None)
    raise CompositionError(f"无法解析时间: {v!r}")


@dataclass(frozen=True)
class Unit:
    """一段走势/线段的规范化单元（frozen，可安全做 memo / 比较）。"""

    level: int
    direction: str              # up | down | mixed | flat
    start_dt: datetime
    end_dt: datetime
    start_px: float
    end_px: float
    low: float
    high: float
    kind: str = "segment"       # segment | span | zs | trend
    confirmed: bool = True
    children: tuple[Unit, ...] = ()

    def __post_init__(self) -> None:
        if self.level < 0:
            raise CompositionError("level 不能为负")
        if self.direction not in ("up", "down", "mixed", "flat"):
            raise CompositionError(f"非法方向 {self.direction!r}")
        if not (self.start_dt < self.end_dt):
            raise CompositionError("start_dt 必须早于 end_dt")
        if not (self.low <= self.high + _EPS):
            raise CompositionError(f"low({self.low}) > high({self.high})")
        if not (self.low <= self.start_px + _EPS and self.start_px <= self.high + _EPS):
            raise CompositionError("start_px 不在 [low, high] 内")
        if not (self.low <= self.end_px + _EPS and self.end_px <= self.high + _EPS):
            raise CompositionError("end_px 不在 [low, high] 内")

    # ------------------------------------------------------------- 只读属性
    @property
    def key(self) -> tuple:
        """规范键：只由级别+起止时间决定，用于结合律等价性比较。"""
        return (self.level, self.start_dt, self.end_dt)

    @property
    def span(self) -> float:
        return float(self.high) - float(self.low)

    @property
    def leaves(self) -> tuple[Unit, ...]:
        """展开成叶子单元（按时间顺序）。"""
        if not self.children:
            return (self,)
        out: list[Unit] = []
        for c in self.children:
            out.extend(c.leaves)
        return tuple(out)

    @property
    def leaf_count(self) -> int:
        return len(self.leaves)


def _as_unit(u: Any) -> Unit:
    if isinstance(u, Unit):
        return u
    if isinstance(u, dict):
        return Unit(
            level=int(u.get("level", 0)),
            direction=str(u.get("direction", "mixed")),
            start_dt=_dt(u.get("start_dt")),
            end_dt=_dt(u.get("end_dt")),
            start_px=float(u.get("start_px", u.get("low", 0.0))),
            end_px=float(u.get("end_px", u.get("high", 0.0))),
            low=float(u.get("low", 0.0)),
            high=float(u.get("high", 0.0)),
            kind=str(u.get("kind", "segment")),
            confirmed=bool(u.get("confirmed", True)),
            children=tuple(u.get("children") or ()),
        )
    # 鸭子类型（现有 Segment 等）
    return Unit(
        level=int(getattr(u, "level", 0)),
        direction=str(getattr(u, "direction", "mixed")),
        start_dt=_dt(u.start_dt),
        end_dt=_dt(u.end_dt),
        start_px=float(getattr(u, "start_px", getattr(u, "low", 0.0))),
        end_px=float(getattr(u, "end_px", getattr(u, "high", 0.0))),
        low=float(getattr(u, "low", 0.0)),
        high=float(getattr(u, "high", 0.0)),
        kind=str(getattr(u, "kind", "segment")),
        confirmed=bool(getattr(u, "confirmed", True)),
        children=tuple(getattr(u, "children", ())),
    )


def _direction(a: str, b: str) -> str:
    if a == b:
        return a
    if a in ("flat",) or b in ("flat",):
        return "flat"
    return "mixed"


def compose(a: Unit | Any, b: Unit | Any) -> Unit:
    """相邻、同级别、已确认的两段合并为一个 Span（级别不变）。

    这是「结合律」的二元运算：只做区间并、方向归并，不做级别升级。
    级别升级由 `group3`（三合一）负责。
    """
    ua, ub = _as_unit(a), _as_unit(b)
    if not ua.confirmed or not ub.confirmed:
        raise CompositionError("只能组合已确认的单元（confirmed=True）")
    if ua.level != ub.level:
        raise CompositionError(f"级别不同：{ua.level} vs {ub.level}")
    if ua.end_dt != ub.start_dt:
        raise CompositionError(
            f"不相邻：{ua.start_dt}~{ua.end_dt} 与 {ub.start_dt}~{ub.end_dt}")
    return Unit(
        level=ua.level,
        direction=_direction(ua.direction, ub.direction),
        start_dt=ua.start_dt,
        end_dt=ub.end_dt,
        start_px=ua.start_px,
        end_px=ub.end_px,
        low=min(ua.low, ub.low),
        high=max(ua.high, ub.high),
        kind="span",
        confirmed=True,
        children=(ua, ub),
    )


def compose_many(units: Sequence[Unit | Any]) -> Unit:
    """按时间顺序 reduce compose；空/单元素序列也返回 Unit（单元素直接归一）。"""
    seq = [_as_unit(u) for u in units]
    if not seq:
        raise CompositionError("空序列不可组合")
    if len(seq) > MAX_UNITS:
        raise CompositionError(f"序列过长（>{MAX_UNITS}）")
    out = seq[0]
    for nxt in seq[1:]:
        out = compose(out, nxt)
    return out


def associative_triple(a: Any, b: Any, c: Any) -> bool:
    """三元结合律自检：(A+B)+C 与 A+(B+C) 是否完全等价。

    等价判据：规范键（级别+起止时间）、方向、区间（low/high）逐项相等。
    注意：单元必须是相邻且有序的 a.end==b.start==...；否则抛 CompositionError。
    """
    ua, ub, uc = _as_unit(a), _as_unit(b), _as_unit(c)
    left = compose(compose(ua, ub), uc)
    right = compose(ua, compose(ub, uc))
    return (
        left.key == right.key
        and left.direction == right.direction
        and abs(left.low - right.low) <= _EPS
        and abs(left.high - right.high) <= _EPS
        and len(left.leaves) == len(right.leaves) == 3
    )


def group3(units: Sequence[Unit | Any], *, require_adjacent: bool = True) -> Unit | None:
    """3 个相邻同级别单元区间重叠 → 高一级别中枢单元；不重叠返回 None。

    区间：low=max(三段 low)，high=min(三段 high)；kind="zs"；direction="flat"。
    """
    seq = [_as_unit(u) for u in units]
    if len(seq) != 3:
        raise CompositionError("group3 只接受恰好 3 个单元")
    if len({u.level for u in seq}) != 1:
        raise CompositionError("group3 要求三段同级别")
    if require_adjacent:
        for x, y in zip(seq, seq[1:], strict=False):
            if x.end_dt != y.start_dt:
                raise CompositionError("group3 要求段相邻")
    if not all(u.confirmed for u in seq):
        raise CompositionError("group3 只接受已确认单元")
    lo = max(u.low for u in seq)
    hi = min(u.high for u in seq)
    if lo > hi + _EPS:
        return None
    # 成组后区间收缩到重叠区，首尾价也必须落在 [lo, hi] 内（Unit 不变量）
    start_px = min(max(float(seq[0].start_px), lo), hi)
    end_px = min(max(float(seq[-1].end_px), lo), hi)
    return Unit(
        level=seq[0].level + 1,
        direction="flat",
        start_dt=seq[0].start_dt,
        end_dt=seq[-1].end_dt,
        start_px=start_px,
        end_px=end_px,
        low=lo,
        high=hi,
        kind="zs",
        confirmed=True,
        children=tuple(seq),
    )


@dataclass(frozen=True)
class Partition:
    """一种分组方案：组（高一级 Unit）+ 未成组的剩余 Unit。"""

    groups: tuple[Unit, ...]
    leftovers: tuple[Unit, ...]
    score: tuple[int, int] = field(compare=True)  # (组数, -剩余数)，越大越好

    @property
    def group_count(self) -> int:
        return len(self.groups)

    @property
    def covered(self) -> int:
        return sum(g.leaf_count for g in self.groups)


@dataclass(frozen=True)
class PartitionResult:
    best: Partition | None
    alternatives: tuple[Partition, ...]
    ambiguous: bool
    total_units: int

    @property
    def partitions(self) -> tuple[Partition, ...]:
        if self.best is None:
            return self.alternatives
        return (self.best, *self.alternatives)


def _partition_candidates(units: Sequence[Unit], *, require_adjacent: bool = True) -> list[Partition]:
    """DP：从右往左，最多保留 MAX_PARTITIONS 个同分方案。

    每步两种选择：① 跳过当前单元（成为 leftover）；② 若当前 3 段可成组，吞 3 段。
    评分 = (组数, -leftover 数) 字典序最大。
    """
    n = len(units)
    memo: dict[int, list[tuple[tuple[int, int], list[int], list[int]]]] = {}
    # 返回：[(score, group_start_indices, leftover_indices)]，按 score 降序去重
    def solve(i: int) -> list[tuple[tuple[int, int], list[int], list[int]]]:
        if i >= n:
            return [((0, 0), [], [])]
        if i in memo:
            return memo[i]
        cands: list[tuple[tuple[int, int], list[int], list[int]]] = []
        # ① 跳过
        for score, gs, lf in solve(i + 1):
            cands.append(((score[0], score[1] - 1), gs[:], [i, *lf]))
        # ② 三合一
        if (i + 3 <= n
                and group3(units[i:i + 3], require_adjacent=require_adjacent) is not None):
            for score, gs, lf in solve(i + 3):
                cands.append(((score[0] + 1, score[1]), [i, *gs], lf[:]))
        # 按分数排序、去重（同分且分组/剩余完全相同视为同一方案）
        cands.sort(key=lambda x: x[0], reverse=True)
        out, seen = [], set()
        for score, gs, lf in cands:
            sig = (tuple(gs), tuple(lf))
            if sig in seen:
                continue
            seen.add(sig)
            out.append((score, gs, lf))
            if len(out) >= MAX_PARTITIONS:
                break
        memo[i] = out
        return out

    raw = solve(0)
    partitions = []
    for score, gs, lf in raw:
        groups = tuple(group3(units[i:i + 3], require_adjacent=require_adjacent) for i in gs)  # type: ignore[arg-type]
        groups = tuple(g for g in groups if g is not None)
        partitions.append(Partition(groups=groups,
                                    leftovers=tuple(units[i] for i in lf),
                                    score=score))
    return partitions


def partition_units(units: Sequence[Unit | Any], *, require_adjacent: bool = True) -> PartitionResult:
    """把 Unit 序列按三合一规则做最大分组（保留多义性）。"""
    seq = [_as_unit(u) for u in units]
    if len(seq) > MAX_UNITS:
        raise CompositionError(f"序列过长（>{MAX_UNITS}）")
    if not seq:
        return PartitionResult(best=None, alternatives=(), ambiguous=False, total_units=0)
    parts = _partition_candidates(seq, require_adjacent=require_adjacent)
    if not parts:
        return PartitionResult(best=None, alternatives=(), ambiguous=False, total_units=len(seq))
    top_score = parts[0].score
    bests = [p for p in parts if p.score == top_score]
    best = bests[0]
    alternatives = tuple(bests[1:])
    return PartitionResult(best=best, alternatives=alternatives,
                           ambiguous=len(bests) > 1, total_units=len(seq))


@dataclass(frozen=True)
class AssociativityReport:
    ok: bool
    compose_triples: int
    compose_failures: tuple[str, ...]
    partition: PartitionResult
    note: str

    def summary(self) -> str:
        parts = [f"compose 三元检查 {self.compose_triples} 组，失败 {len(self.compose_failures)} 组",
                 f"分组：{self.partition.best.group_count if self.partition.best else 0} 组 / "
                 f"共 {self.partition.total_units} 段"
                 + ("（存在多义性 " + str(len(self.partition.alternatives) + 1) + " 种）"
                    if self.partition.ambiguous else "（唯一）")]
        if self.compose_failures:
            parts.append("首失败：" + self.compose_failures[0])
        if self.note:
            parts.append(self.note)
        return "；".join(parts)


def associativity_report(units: Sequence[Unit | Any]) -> AssociativityReport:
    """对一段序列自检结合律 + 三合一分组。

    · compose 三元检查：所有连续三元组做 (A+B)+C vs A+(B+C)；
    · 分组：按三合一规则做最大分组，保留多义性候选；
    · ok = 三元检查全通过（分组多义性不算失败，由上层决定）。
    """
    seq = [_as_unit(u) for u in units]
    failures: list[str] = []
    triples = 0
    for i in range(len(seq) - 2):
        try:
            triples += 1
            if not associative_triple(seq[i], seq[i + 1], seq[i + 2]):
                failures.append(f"{seq[i].start_dt}~{seq[i + 2].end_dt} 结合结果不一致")
        except CompositionError as exc:
            failures.append(f"{seq[i].start_dt} 起的三元组: {exc}")
    part = partition_units(seq)
    return AssociativityReport(ok=not failures, compose_triples=triples,
                               compose_failures=tuple(failures), partition=part,
                               note="分组多义性属正常，交上层走势类型确认")


# ---------------------------------------------------------------- 与现有项目对接
def unit_from_segment(seg: Any, level: int = 0) -> Unit:
    """现有 `Segment` / structures JSON 项 → Unit（只读鸭子类型，不依赖 segment.py）。"""
    def g(name: str, default: Any = None) -> Any:
        if isinstance(seg, dict):
            return seg.get(name, default)
        return getattr(seg, name, default)

    direction = str(g("direction") or "mixed")
    kind = str(g("kind") or "segment")
    confirmed = bool(g("confirmed", True))
    # structures JSON 里 a/b 是 {t,p}
    a = g("a") or {}
    b = g("b") or {}
    start_dt = g("start_dt") or g("sdt") or (a.get("t") if isinstance(a, dict) else None)
    end_dt = g("end_dt") or g("edt") or (b.get("t") if isinstance(b, dict) else None)
    if start_dt is None or end_dt is None:
        raise CompositionError("Segment 缺少 start_dt/end_dt")
    start_px = g("start_px", a.get("p") if isinstance(a, dict) else None)
    end_px = g("end_px", b.get("p") if isinstance(b, dict) else None)
    low = g("low")
    high = g("high")
    if start_px is None or end_px is None or low is None or high is None:
        raise CompositionError("Segment 缺少 px/low/high 字段")
    return Unit(
        level=int(level),
        direction=direction if direction in ("up", "down") else "mixed",
        start_dt=_dt(start_dt), end_dt=_dt(end_dt),
        start_px=float(start_px), end_px=float(end_px),
        low=float(low), high=float(high),
        kind=kind, confirmed=confirmed,
    )


def units_from_segments(segments: Iterable[Any], level: int = 0,
                        confirmed_only: bool = True) -> list[Unit]:
    out = []
    for seg in segments:
        u = unit_from_segment(seg, level=level)
        if confirmed_only and not u.confirmed:
            continue
        out.append(u)
    return out
