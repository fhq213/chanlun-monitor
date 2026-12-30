"""自研笔系统 · **第三层：笔构建**（规范 §3，规则 P0–P7）。

口径来源：`docs/00-规范与口径/自研笔系统_三层递进逻辑规范_2026-09-26.md`（用户 2026-09-26 拍板）
缠论依据：第 62/65 课（笔由分型构成、两笔共用端点分型）+ 用户对粒度的要求。

规则（全部经过受控实验验证）：
    P0  起点 = 有效分型序列的第 1 个分型；起点后移（P4）对它同样生效
    P1  一笔连接**类型相反**的两个分型（一顶一底）
    P2  间距：两分型的中间 NewBar 相距 **≥ min_gap**（默认 4）
        ⇔ 两分型之间存在**至少一根独立K线**（用户指定）
    P3  候选终点**取极值**（顶取最高、底取最低），不是"第一个够距离的"
    P4  起点后移：找到候选终点之前若出现更极端的同向分型 → 起点后移，
        **并同步延长上一条笔的终点**（否则会留下断口）
    P5  收笔（touch）：出现**同向分型**即收笔
    P6  收尾对齐：剩余部分对齐到末分型（同向则延长最后一条笔的终点）
    P7  不变量：相邻笔**方向相反**、**端点相接**（`_selfcheck` 强制）

⚠️ 两个已踩过的坑（改动本文件前务必看）：
    1. **间距必须用 `FX.i`（NewBar 下标）之差**，不能用"分型列表下标"之差。
    2. **P4 起点后移时必须同步延长上一条笔的终点**，否则断口会被绘图伪装成"连续同向的笔"。

接口契约（下游消费面已枚举，务必保持）：
    Bi.direction / .high / .low / .sdt / .edt / .fx_a / .fx_b / .raw_bars / .length
    —— `segment.py` 是鸭子类型，只需前 5 个 ⇒ **段体系可一行不改**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from bi_fx import BOTTOM, FX, TOP
from bi_include import NewBar, raw_bars_between

# 间距门槛：4 ⇔ 两分型之间存在一根独立K线（决策 P2）
MIN_GAP = 4


class Direction(Enum):
    """笔方向。`.name` ∈ {'Up','Down'} —— `segment.py` 按 `.name` 判方向。

    ⚠️ **跨库比较（S2 补，务必保留）**：引擎里有 ~30 处写的是
    `bi.direction == Direction.Up`，其中 `Direction` 是 **czsc 的 pyo3 枚举**。
    本枚举若不重写 `__eq__`，自研笔一旦上线，这些比较**全部返回 False**
    （`is_up` 恒为假 → 段方向、买卖点、趋势链会集体走反），且不会报错。
    重写后 `自研Direction.Up == czsc.Direction.Up` 为 True。
    反向比较（`czsc.Direction.Up == 自研Direction.Up`）pyo3 侧仍为 False ——
    本工程不存在这种写法（czsc 方向值只来源于 czsc 对象之间），
    另有 `chanlun_engine._zs_direction` 统一归一化兜底。
    """
    Up = "向上"
    Down = "向下"

    def __eq__(self, other) -> bool:
        name = getattr(other, "name", None)
        if isinstance(name, str) and name:
            return name.strip().lower() == self.name.lower()
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.name)


@dataclass
class Bi:
    """一笔。字段面向**下游鸭子类型消费**设计（见模块头接口契约）。"""
    fx_a: FX
    fx_b: FX
    direction: Direction
    high: float
    low: float
    raw_bars: list = field(default_factory=list)
    provisional: bool = False      # 末笔尚未被后续走势确认

    @property
    def sdt(self) -> datetime:
        return self.fx_a.dt

    @property
    def edt(self) -> datetime:
        return self.fx_b.dt

    @property
    def length(self) -> int:
        """笔的长度 = **无包含K线**数量。"""
        return self.fx_b.i - self.fx_a.i + 1

    @property
    def fxs(self) -> list[FX]:
        return [self.fx_a, self.fx_b]

    def __repr__(self) -> str:
        return (f"Bi({'上' if self.direction is Direction.Up else '下'} "
                f"{self.sdt:%m-%d %H:%M}→{self.edt:%m-%d %H:%M} "
                f"{self.low:g}~{self.high:g} len={self.length}"
                f"{' 待确认' if self.provisional else ''})")


def _opposite(kind: str) -> str:
    return TOP if kind == BOTTOM else BOTTOM


def _more_extreme(a: FX, b: FX) -> bool:
    """a 是否比 b 更极端（顶：更高；底：更低）。"""
    return a.price > b.price if a.kind == TOP else a.price < b.price


def _make_bi(fx_a: FX, fx_b: FX, nb: list[NewBar], provisional: bool) -> Bi:
    return Bi(
        fx_a=fx_a, fx_b=fx_b,
        direction=Direction.Up if fx_a.kind == BOTTOM else Direction.Down,
        # **62 课口径（2026-12-14 R111 修正）**：笔 = 相邻顶和底之间 ⇒
        #   笔的 high = **顶价**、low = **底价**，即两端分型的**极值** `fx.price`。
        #
        # 原文（62 课）：「顶分型的最高点叫该分型的**顶**，底分型的最低点叫该分型的**底**……
        #   两个相邻的顶和底之间构成一笔。」
        #
        # ⚠️ 旧实现（至 2026-12-13）照抄 czsc 的 `BI::get_high/get_low`：
        #   `high = fx_a.high.max(fx_b.high)` —— 用的是**分型所在合并 K 线**的高/低。
        #   对**底分型**而言 `fx_a.high` 是那根 K 线的高（不是底），可能越过后续顶价，
        #   于是出现「笔 high > 顶价」「相邻笔端点不接」：实测各标的 2~9 处（1~2% 的笔）。
        #   czsc 为何那样写在项目中无法考证（其核心为 Rust 二进制），
        #   但按「原文优先」原则不应让 czsc 口径凌驾于 62 课。
        high=max(float(fx_a.price), float(fx_b.price)),
        low=min(float(fx_a.price), float(fx_b.price)),
        raw_bars=raw_bars_between(nb, fx_a.i, fx_b.i),
        provisional=provisional,
    )


def build_bi(fxs: list[FX], nb: list[NewBar], min_gap: int = MIN_GAP) -> list[Bi]:
    """有效分型序列 → 笔列表。末笔标 `provisional=True`。"""
    pairs: list[tuple[int, int]] = []
    n = len(fxs)
    i = 0
    while i < n - 1:
        want = _opposite(fxs[i].kind)
        best: int | None = None
        j = i + 1
        while j < n:
            f = fxs[j]
            if f.kind == want:
                # P2 间距用 NewBar 下标；P3 取极值
                if (f.i - fxs[i].i) >= min_gap and (best is None or _more_extreme(f, fxs[best])):
                    best = j
            elif best is None and _more_extreme(f, fxs[i]):
                # P0/P4 起点后移：同步延长上一条笔的终点（否则留断口）
                if pairs and fxs[pairs[-1][1]].kind == f.kind:
                    pairs[-1] = (pairs[-1][0], j)
                i = j
                want = _opposite(fxs[i].kind)
            elif best is not None:
                break                     # P5 收笔（touch）
            j += 1
        if best is None:
            break
        pairs.append((i, best))
        i = best

    pairs = _close_tail(pairs, fxs, min_gap)
    bis = [_make_bi(fxs[a], fxs[b], nb, provisional=(k == len(pairs) - 1))
           for k, (a, b) in enumerate(pairs)]
    _selfcheck(bis)
    return bis


def _close_tail(pairs: list[tuple[int, int]], fxs: list[FX],
                min_gap: int = MIN_GAP) -> list[tuple[int, int]]:
    """P6 收尾对齐：把剩余分型对齐到末分型，保证不断口。

    ⚠️ **2026-10-02 修（用户报障「虚线笔只有 3 根K线」）**：
    旧实现「反向 → 补一条」**不看间距**，会在末尾造出 `gap < min_gap` 的**残笔**
    （实测 BTCUSDT 15m 末笔 gap=1 / length=2；1h 末笔 gap=3）。
    这违反 P2 成笔门槛（两分型之间须至少一根独立K线），且与
    `SEG_TAIL_MIN_LEN` 的既定口径矛盾 —— 该门槛在段级要求「末段回退到最后一根
    合格笔」，但笔层却把不合格的末笔留着。

    三种情况（改后）：

    | 末分型 vs 当前端点 | 间距 | 处理 |
    |---|---|---|
    | 类型**相反** | `>= min_gap` | 补一条笔（P2 合规，原行为） |
    | 类型**相反** | `< min_gap` | **不成笔** → 该末分型丢弃（不回退前一笔） |
    | 类型**相同** | — | 延长最后一条笔的终点（保证不断口，原行为） |

    ⚠️ 为什么「间距不足」时**不**学 P4 那样「延长前一笔」：末分型与端点类型**相反**，
    若把前一笔的终点拉过去，等于让该笔**反向走**（实测：向上笔终点被拉到更低的底分型
    ⇒ 向上笔反而走低），几何上倒退、破坏「向上笔终点必为高点」的不变量。
    丢弃末分型则既不造残笔、也不动已成立的笔与段。

    影响面：残笔本就在**末段之外**（`SEG_TAIL_MIN_LEN` 已把不合格末笔挡在段外
    ⇒ `seg.bi_indices` 不含它），故此改动**不改动任何已有段划分**，只让笔列表干净。
    """
    n = len(fxs)
    if not pairs:
        return []
    last_a, last_b = pairs[-1]
    if last_b >= n - 1:
        return pairs
    if fxs[last_b].kind != fxs[n - 1].kind:
        # 反向 → 补一条，但**必须过 P2 间距门槛**，否则丢弃末分型（不造残笔）
        if (n - 1 - last_b) < min_gap:
            return pairs
        return pairs + [(last_b, n - 1)]
    return pairs[:-1] + [(last_a, n - 1)]          # 同向 → 延长最后一条


def _selfcheck(bis: list[Bi]) -> None:
    """P7 不变量。**不可删除** —— 两个实现级 bug 就是靠它抓出来的。"""
    for k, b in enumerate(bis):
        if b.fx_a.kind == b.fx_b.kind:
            raise AssertionError(f"第{k}笔两端类型相同：{b!r}")
        if b.fx_b.i <= b.fx_a.i:
            raise AssertionError(f"第{k}笔终点不在起点之后：{b!r}")
    for k in range(1, len(bis)):
        if bis[k].fx_a is not bis[k - 1].fx_b and bis[k].fx_a.i != bis[k - 1].fx_b.i:
            raise AssertionError(f"第{k}笔与第{k-1}笔不接续：{bis[k-1]!r} → {bis[k]!r}")
        if bis[k].direction is bis[k - 1].direction:
            raise AssertionError(f"第{k}笔与第{k-1}笔方向相同：{bis[k-1]!r} → {bis[k]!r}")


def build_from_nb(nb: list[NewBar], min_gap: int = MIN_GAP,
                  from_i: int = 1, seed: list[FX] | None = None) -> tuple[list[Bi], list[FX]]:
    """给定 **NewBar 序列** →（有效分型, 笔）。返 `(bis, fxs)`。

    供增量路径使用（`n` 已经由 L1 增量维护好，不必再 merge 一遍）。
    `from_i` / `seed` 透传给 `detect_fx` 的增量形式。
    """
    from bi_fx import detect_fx, filter_fx
    fxs = filter_fx(detect_fx(nb, from_i=from_i, seed=seed))
    return build_bi(fxs, nb, min_gap), fxs


def build_from_bars(bars, min_gap: int = MIN_GAP) -> tuple[list[Bi], list[NewBar], list[FX]]:
    """全量一站式：原始K线 →（NewBar, 有效分型, 笔）。便于调用与测试。

    ⚠️ 这是**参照实现**（增量路径的正确性判据）。S3 之后增量走 `bi_pipeline.BiPipeline`，
    但 L2 筛选与 L3 连笔仍复用本文件里的同一批函数（不存在第二份实现）。
    """
    from bi_include import merge_include
    nb = merge_include(bars)
    bis, fxs = build_from_nb(nb, min_gap)
    return bis, nb, fxs
