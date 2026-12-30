"""走势必完美（Perfection）—— 走势类型序列的结构校验 + 信号门控。

原文含义（工程化）：
  · 任何走势类型（趋势/盘整）最终都会完成，并转化为其他走势类型；
  · 趋势必须由至少 2 个同向中枢构成，盘整必须至少 1 个中枢；
  · 已完成的趋势不能与同向趋势直接相邻（中间必须有反向走势/盘整）；
  · 未完成的走势（forming）不应当被当作“已结束”来确认买卖点；
  · 严格模式下，趋势结束（completed/diverged）必须带背驰证据。

本模块是**校验器 + 门控**，不重新识别走势；输入 `TrendType` 序列（或等价 dict）。
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from trend_type import TrendType

__all__ = ["Violation", "PerfectionReport", "validate", "signal_gate"]


@dataclass(frozen=True)
class Violation:
    code: str
    message: str
    index: int | None = None

    def __str__(self) -> str:
        where = f"#{self.index}" if self.index is not None else "-"
        return f"[{where}][{self.code}] {self.message}"


@dataclass(frozen=True)
class PerfectionReport:
    ok: bool
    violations: tuple[Violation, ...]
    warnings: tuple[Violation, ...]
    total: int
    trends: int
    consolidations: int
    completed: int
    forming: int
    diverged: int

    def summary(self) -> str:
        s = (f"走势 {self.total} 个（趋势 {self.trends} / 盘整 {self.consolidations}），"
             f"completed={self.completed} diverged={self.diverged} forming={self.forming}")
        s += "；结构校验通过" if self.ok else f"；违规 {len(self.violations)} 条"
        if self.warnings:
            s += f"；提示 {len(self.warnings)} 条"
        return s


def _as_trend(u: Any) -> TrendType:
    if isinstance(u, TrendType):
        return u
    if isinstance(u, dict):
        return TrendType(
            level=int(u.get("level", 0)),
            kind=str(u.get("kind", "consolidation")),
            direction=str(u.get("direction", "flat")),
            start_dt=u["start_dt"], end_dt=u["end_dt"],
            start_px=float(u.get("start_px", 0)), end_px=float(u.get("end_px", 0)),
            low=float(u.get("low", 0)), high=float(u.get("high", 0)),
            zs_indices=tuple(u.get("zs_indices") or ()),
            state=str(u.get("state", "confirmed")),
            divergence=u.get("divergence"),
            tentative=bool(u.get("tentative", False)),
            children=tuple(u.get("children") or ()),
        )
    raise TypeError(f"不支持的走势类型: {type(u)!r}")


def validate(units: Iterable[Any], *, strict_divergence: bool = False,
             allow_multi_consolidation: bool = True) -> PerfectionReport:
    """校验走势类型序列（走势必完美规则）。"""
    seq = [_as_trend(u) for u in units]
    violations: list[Violation] = []
    warnings: list[Violation] = []

    for i, tr in enumerate(seq):
        # 原文（17 课）：
        #   原理二「任何级别**任何完成的走势类型，必然包含一个以上的缠中说禅走势中枢**」
        #   走势分解定理二「任何级别的任何走势类型，都至少由**三段以上次级别走势类型**构成」
        # ⚠️ 定理二的「三段」**不是线段**（形态学单位的 Segment），而是「三个次级别
        #    **走势类型**」（动力学单位）。本项目在「段中枢级别」上用**段**近似
        #    次级别走势类型，故此处文案写「次级别走势类型（段近似）」，不写「段」。
        #    由于「中枢 = 至少三个连续次级别走势类型重叠」，原理二成立 ⇒ 定理二自动成立，
        #    因此只校验中枢个数即可，段数不必单独硬校验。
        if tr.kind == "trend" and tr.zs_count < 2:
            violations.append(Violation(
                "trend_zs", "趋势至少需要 2 个中枢（17 课趋势定义）", i))
        if tr.kind == "consolidation" and tr.zs_count < 1:
            violations.append(Violation(
                "cons_zs", "盘整至少需要 1 个中枢（17 课盘整定义）", i))
        # 定理二推论校验：走势类型至少含 3 个次级别走势类型（本项目以段近似）
        n_seg_hint = int(getattr(tr, "seg_count", 0) or 0)
        if n_seg_hint and n_seg_hint < 3:
            violations.append(Violation(
                "theorem2_segs",
                f"走势类型仅含 {n_seg_hint} 个次级别走势类型（段近似），"
                f"少于 3（17 课走势分解定理二）", i))
        if tr.state not in ("forming", "confirmed", "diverged", "completed"):
            violations.append(Violation("state", f"非法状态 {tr.state}", i))
        if i > 0 and seq[i - 1].end_dt > tr.start_dt:
            violations.append(Violation(
                "overlap", f"与前一走势时间重叠：{seq[i - 1].end_dt} > {tr.start_dt}", i))
        if i < len(seq) - 1 and tr.state == "forming":
            violations.append(Violation("forming_mid", "中间走势仍为 forming（未完成）", i))
        if (i > 0 and seq[i - 1].kind == "trend" and tr.kind == "trend"
                and seq[i - 1].direction == tr.direction):
            violations.append(Violation(
                "same_dir_trend", f"两个同向趋势直接相邻：{seq[i - 1].direction}", i))
        if (not allow_multi_consolidation and i > 0
                and seq[i - 1].kind == "consolidation" and tr.kind == "consolidation"):
            violations.append(Violation("multi_cons", "连续两个盘整单元", i))
        if tr.kind == "trend" and tr.state in ("completed", "diverged"):
            if strict_divergence and not tr.divergence:
                violations.append(Violation(
                    "trend_no_div", "趋势已结束但无背驰证据（严格模式）", i))
            elif not tr.divergence:
                warnings.append(Violation(
                    "trend_no_div", "趋势已结束但当前未挂背驰证据", i))
        if i == len(seq) - 1 and tr.state == "completed":
            warnings.append(Violation(
                "last_completed", "最后一个走势已 completed，但序列到此为止", i))

    trends = sum(1 for t in seq if t.kind == "trend")
    cons = sum(1 for t in seq if t.kind == "consolidation")
    return PerfectionReport(
        ok=not violations, violations=tuple(violations), warnings=tuple(warnings),
        total=len(seq), trends=trends, consolidations=cons,
        completed=sum(1 for t in seq if t.state == "completed"),
        forming=sum(1 for t in seq if t.state == "forming"),
        diverged=sum(1 for t in seq if t.state == "diverged"),
    )


def signal_gate(units: Sequence[Any], point: str, *,
                strict: bool = False) -> tuple[bool, str]:
    """用走势必完美门控买卖点。

    默认（strict=False）只做**方向上下文过滤**，避免误杀：
      · 一买/一卖：最后走势若是反向趋势 → 拦（逆势抄底/摸顶）；同向趋势或盘整 → 放行；
      · 二买/二卖：默认放行（项目原有的“一买前提门”已在结构层约束）；
      · 三买/三卖：默认放行（项目原有“最后可用段/紧邻回试”已约束）。
    strict=True 时才要求趋势已 completed/diverged（信号更少、更严）。
    """
    seq = [_as_trend(u) for u in units]
    if not seq:
        return False, "无走势类型"
    last = seq[-1]
    point = (point or "").strip()

    if point in ("seg_buy1", "seg_sell1"):
        want = "down" if point == "seg_buy1" else "up"
        if last.kind == "trend" and last.direction != want:
            return False, f"最后走势是{last.direction}趋势，与{point}方向相反"
        if strict:
            if last.kind != "trend" or last.direction != want:
                return False, f"严格模式：最后走势不是{'下跌' if want == 'down' else '上涨'}趋势"
            if last.state not in ("diverged", "completed"):
                return False, f"严格模式：最后走势状态={last.state}，未完成/未背驰"
        return True, (f"最后走势={last.direction}/{last.kind}/{last.state}"
                      + ("（盘整上下文）" if last.kind == "consolidation" else ""))

    if point in ("seg_buy2", "seg_sell2"):
        if not strict:
            return True, "默认模式：二类点结构与一买前提由原规则负责"
        want = "down" if point == "seg_buy2" else "up"
        for tr in reversed(seq[:-1]):
            if tr.kind == "trend" and tr.direction == want and tr.state in ("completed", "diverged"):
                return True, f"前序{want}趋势已{tr.state}"
        return False, "严格模式：前面没有已完成的同向趋势（缺一买/一卖前提）"

    if point in ("seg_buy3", "seg_sell3"):
        if not strict:
            return True, "默认模式：三类点结构由原规则负责"
        if len(seq) < 2:
            return False, "严格模式：走势类型不足 2 个"
        prev = seq[-2]
        if prev.state not in ("completed", "diverged"):
            return False, f"严格模式：前一个走势状态={prev.state}，未完成"
        want = "up" if point == "seg_buy3" else "down"
        if last.kind == "trend" and last.direction != want:
            return False, "严格模式：当前走势方向不符"
        return True, f"前序走势已{prev.state}"

    return False, f"未知买卖点类型: {point}"
