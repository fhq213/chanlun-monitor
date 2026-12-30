"""自研笔系统 · **第一层：K线包含处理**（规范 §1）。

口径来源：`docs/00-规范与口径/自研笔系统_三层递进逻辑规范_2026-09-26.md`
缠论依据：第 62 课（包含定义与合并）、第 65 课（**顺序原则 / 不可传递**）。

设计与 czsc 的关系：
    czsc 把包含处理放在编译模块里（不可读、不可改）。本模块是**自研替代**的第一层，
    输出 `NewBar` 序列供第二层分型识别使用。**实测合并比与 czsc 口径一致**（4999 根 → 3610 根）。

⚠️ 三条实现铁律（踩过或明确推导出来的）：
    1. **方向是逐根动态确定的**：相邻两根 NewBar 高低点同向才定方向，否则**沿用**上一次的方向。
       不是"预先给每根K线标方向"。
    2. **顺序原则不可违反（65课）**：包含关系不满足传递律 ⇒ **必须逐根按序两两合并**，
       禁止"先扫描全序列再批量合并"。
    3. **合并时 `dt` 保持不变**（取组内第一根）—— 决策 D-3。

## 增量（S3，2026-09-26）
本层的**唯一可变状态是 `out[-1]`**（吸收新K线时原地改 `high/low/n/elements`），
之前的 NewBar 一旦被"另起一组"就**永久冻结**。这是本层可增量的全部依据。

增量 API 的形状也是因此定的：状态存的是
    **(末组之外的 NewBar 前缀, 末组的原始K线, 进入末组首根时的 direction)**
—— **不含任何下标**，所以引擎按 `MAX_BARS` 裁剪 `bars` 前端时状态依然有效
（存下标的话每次裁剪都要平移，且末组跨裁剪边界时无从重放）。

`merge_include` 与增量路径**共用同一个 `_merge_step`** —— 不存在两份合并实现，
"增量 == 全量"因此只需验证"状态传递正确"，而不是"两套逻辑恰好一致"。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class NewBar:
    """无包含K线（合并后）。

    `dt` 取**组内第一根**原始K线的时间（决策 D-3）；`n` 为合并了几根；`elements` 保留原始K线。
    """
    dt: datetime
    high: float
    low: float
    n: int = 1
    elements: list[Any] = field(default_factory=list)

    def __repr__(self) -> str:  # 便于日志/断言
        return (f"NewBar({self.dt:%m-%d %H:%M}, h={self.high:g}, l={self.low:g}, n={self.n})")


def _merge_step(out: list[NewBar], direction: str | None, b) -> str | None:
    """**唯一**的合并步：把一根原始K线并入 `out`（可能原地改 `out[-1]`，也可能新起一组）。

    返回新的 `direction` —— 与传入的 `out` 一起构成完整状态，
    因此增量路径可以"从任意状态继续跑"，而全量路径就是"从空状态跑到底"。
    """
    cur = NewBar(dt=b.dt, high=float(b.high), low=float(b.low), n=1, elements=[b])
    if not out:
        out.append(cur)
        return direction
    k = out[-1]
    # 方向：由最后两根 NewBar 的高低点关系决定；不同向则沿用上一次
    if len(out) >= 2:
        p = out[-2]
        if k.high > p.high and k.low > p.low:
            direction = "up"
        elif k.high < p.high and k.low < p.low:
            direction = "down"
    contained = ((cur.high >= k.high and cur.low <= k.low)
                 or (cur.high <= k.high and cur.low >= k.low))
    if contained and direction is not None:
        # ⚠️ **`dt` 必须在改 high/low 之前比** —— czsc 比的是合并前的 k2.high / k3.high：
        #     Up   => `dt = if k2.high > k3.high { k2.dt } else { k3.dt }`
        #     Down => `dt = if k2.low  < k3.low  { k2.dt } else { k3.dt }`
        # 即 **dt 跟随「决定该方向极值的那一根」**，不是组内第一根。
        # （2026-09-26 修：原 D-3"取组内第一根"与 czsc 不一致 → 分型坐标落空 15.8%、
        #   段端点落空 22.6%，图上的段买卖点标记会画到不存在的坐标上。
        #   czsc 源码：`crates/czsc-core/src/analyze/utils.rs::remove_include`）
        if direction == "up":
            if k.high <= cur.high:
                k.dt = cur.dt
            k.high = max(k.high, cur.high)
            k.low = max(k.low, cur.low)
        else:
            if k.low >= cur.low:
                k.dt = cur.dt
            k.high = min(k.high, cur.high)
            k.low = min(k.low, cur.low)
        k.n += 1
        k.elements.append(cur.elements[0])
    else:
        out.append(cur)
    return direction


def merge_include(bars) -> list[NewBar]:
    """原始K线序列 → 无包含K线序列（逐根按序合并，符合 65 课顺序原则）。

    `bars` 需带 `.dt / .high / .low`（czsc 的 RawBar 或任何同名属性对象）。
    """
    out: list[NewBar] = []
    direction: str | None = None
    for b in bars:
        direction = _merge_step(out, direction, b)
    return out


# ---------------------------------------------------------------- 增量（S3）
@dataclass
class MergeState:
    """L1 增量状态。**不含下标**（见模块头"增量"一节）。

    · `prefix`     —— 不含当前末组的 NewBar 列表。这些对象**永不再被修改**（只读复用）。
    · `group_bars` —— 当前末组覆盖的**原始K线**（= `nb[-1].elements`，不额外拷贝）。
    · `dir_in`     —— 进入 `group_bars[0]` 做**包含判断**时所用的 direction
                      （= 那次 `_merge_step` 调用**返回**的值；`len(out)>=2` 时它会重算方向，
                       所以不能记"调用前传入的值" —— 见 `_replay_group` 的注释）。
    · `n` / `last_dt` —— 已消费的原始K线数与末根时间，供调用方判断"新增了哪几根 / 序列是否被换掉"。
    """
    prefix: list[NewBar] = field(default_factory=list)
    group_bars: list = field(default_factory=list)
    dir_in: str | None = None
    n: int = 0
    last_dt: datetime | None = None

    @property
    def nb(self) -> list[NewBar]:
        """当前无包含K线序列（末组现算 —— 它是唯一可能还在变的一组）。"""
        if not self.group_bars:
            return self.prefix
        _, last, _ = _replay_group(self.prefix, self.group_bars, self.dir_in)
        return self.prefix + ([last] if last is not None else [])


def _replay_group(prefix, group_bars, dir_in):
    """重放末组（+可选新增）。返回 `(nb, 末组NewBar, 进入新末组首根的方向)`。

    为什么要重放而不是"原地追加"：`out[-1]` 会被反复原地修改，且 `direction` 在组内
    可能多次重算 ⇒ 想撤销必须能从组首重来。重放代价 = 末组长度（实测平均 1.4 根）。
    """
    out = list(prefix)                 # 浅拷贝外层：prefix 里的 NewBar 永不被改
    direction = dir_in
    group_dir_in = None
    for b in group_bars:
        before = len(out)
        direction = _merge_step(out, direction, b)
        if len(out) > before:
            # 本次新起了一组 ⇒ 它的首根就是这根。
            # ⚠️ 取**调用后**的 direction：`_merge_step` 在 `len(out)>=2` 时会**重算**方向，
            #    而包含判断用的正是重算后的值。取调用前的值在 len(out)>=2 时是错的
            #    （那也正是"重放不等于原跑"的经典来源）。
            group_dir_in = direction
    if not out:
        return [], None, dir_in
    return out, out[-1], group_dir_in


def merge_state_is_stale(state: MergeState | None, bars) -> bool:
    """状态是否**已经不代表 `bars` 这条序列**（长度回退 / 已消费末根时间对不上）。

    只有需要"喂完整序列"的调用方（`bi_pipeline.feed`，测试/脚本用）需要它；
    引擎走 `merge_include_extend`（只喂新增K线），状态永远不过期。
    """
    if state is None:
        return True
    if state.n > len(bars):                      # 序列回退（换交易对/周期）
        return True
    # 已消费部分的末根对不上 → 序列被替换
    return state.n >= 1 and bars[state.n - 1].dt != state.last_dt


def _extend(state: MergeState, new_bars) -> tuple[list[NewBar], MergeState]:
    """状态 + 若干根**新增**K线 → `(nb, new_state)`。增量合并的**唯一实现**。"""
    nb, last, group_dir_in = _replay_group(state.prefix, state.group_bars + list(new_bars),
                                           state.dir_in)
    g = list(last.elements) if last is not None else []
    st = MergeState(
        prefix=nb[:-1],
        group_bars=g,
        dir_in=group_dir_in,
        n=state.n + len(new_bars),
        # 末组最后一根原始K线 = 全序列最后一根（新增的最后一根要么被末组吸收、要么自成末组）
        last_dt=g[-1].dt if g else state.last_dt,
    )
    return nb, st


def merge_include_extend(state: MergeState | None, new_bars):
    """**追加**若干根新K线（`state is None` 等价于从零开始吃 `new_bars`）。

    这是 `bi_pipeline.append` 用的入口 —— 调用方只给"新的那几根"，
    状态自己持有全部历史（`prefix` 的 `elements` + `group_bars` 覆盖所有已消费K线）。
    """
    if state is None:
        state = MergeState()
    if not new_bars:
        return state.nb, state
    return _extend(state, new_bars)


def merge_state_from_nb(nb: list[NewBar], n: int = 0, last_dt=None) -> MergeState:
    """从一份完整 NewBar 列表构造增量状态（**冷启动用**）。

    `dir_in` 无法从结果反推（它只在计算过程中用），故**重放一次末组**拿到它 ——
    代价 = 末组长度（实测均值 ~1.4 根），换来的是"状态与全量路径严格同源"。
    """
    if not nb:
        return MergeState(n=n, last_dt=last_dt)
    prefix = nb[:-1]
    g = list(nb[-1].elements)
    _, _, group_dir_in = _replay_group(prefix, g, None)
    return MergeState(prefix=prefix, group_bars=g, dir_in=group_dir_in,
                      n=n, last_dt=g[-1].dt if g else last_dt)


def raw_bars_between(nb: list[NewBar], i0: int, i1: int) -> list:
    """取 NewBar 下标区间 [i0, i1] 覆盖的**原始K线**（供笔的 `raw_bars` 用）。"""
    out: list = []
    for k in range(max(0, i0), min(len(nb) - 1, i1) + 1):
        out.extend(nb[k].elements)
    return out
