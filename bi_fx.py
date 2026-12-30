"""自研笔系统 · **第二层：分型识别**（规范 §2）。

缠论依据：第 62 课（顶/底分型定义 + 同性质分型的筛选规则）。

两个阶段：
    ① `detect_fx`：在 NewBar 序列上识别**严格分型**
    ② `filter_fx`：按 62 课**筛选** —— 相邻同性质分型只保留更极端的，得到**有效分型序列**

⚠️ 本层的两个关键点：
    · **间距一律用 `FX.i`（NewBar 下标）**，绝不能用"分型列表下标" —— 两者完全不同，
      本项目曾因用错导致大批合法的更极值分型被误判"太近"。
    · **筛选不可跳过**：不做筛选会出现相邻同性质分型，破坏第三层"两端类型相反"的前提。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from bi_include import NewBar

TOP = "G"      # 顶分型
BOTTOM = "D"   # 底分型


@dataclass
class FX:
    """分型。字段与 czsc 的 `FX` 对齐，便于下游鸭子类型消费。

    `i` 是**在 NewBar 序列中的下标**（间距判断只认它）；`price` 顶取 `high`、底取 `low`。
    """
    i: int
    dt: datetime
    price: float
    kind: str          # TOP / BOTTOM
    high: float
    low: float

    @property
    def fx(self) -> float:
        """与 czsc `FX.fx` 同名（= 该分型的极值价）。"""
        return self.price

    @property
    def mark(self) -> str:
        """与 czsc `Mark` 的语义对齐（顶分型 / 底分型）。"""
        return "顶分型" if self.kind == TOP else "底分型"

    @property
    def fxs(self) -> list[FX]:
        """单分型序列（占位，保持与 czsc 属性面一致）。"""
        return [self]

    def __repr__(self) -> str:
        return f"FX({'顶' if self.kind == TOP else '底'} i={self.i} {self.dt:%m-%d %H:%M} {self.price:g})"


def detect_fx(nb: list[NewBar], from_i: int = 1, seed: list[FX] | None = None) -> list[FX]:
    """严格分型识别（62 课）：

        顶分型：中间那根 `high` 最高 **且** `low` 最高
        底分型：中间那根 `low` 最低 **且** `high` 最低

    首尾两根不能成为分型的中间根（缺邻居）。

    ## 增量（S3，2026-09-26）
    分型 `i` **只依赖 `nb[i-1..i+1]` 三根** ⇒ 这是一个纯局部函数，天然可增量：
        `detect_fx(nb, from_i=k, seed=前缀分型)` 等价于 `detect_fx(nb)` 中下标 `i >= k` 的部分。
    调用方（`bi_pipeline`）在 L1 只改了 `nb[-1]` 之后，从 `k = len(nb) - 2` 重算即可
    （`nb[:len(nb)-1]` 与上一轮逐值相同 ⇒ 下标 `<= len(nb)-3` 的分型一字不变）。

    **只有一个实现**：全量就是 `from_i=1, seed=None`。
    """
    out: list[FX] = list(seed) if seed else []
    for i in range(max(1, from_i), len(nb) - 1):
        a, b, c = nb[i - 1], nb[i], nb[i + 1]
        if b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low:
            out.append(FX(i=i, dt=b.dt, price=b.high, kind=TOP, high=b.high, low=b.low))
        elif b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high:
            out.append(FX(i=i, dt=b.dt, price=b.low, kind=BOTTOM, high=b.high, low=b.low))
    return out


def filter_fx(fxs: list[FX]) -> list[FX]:
    """62 课筛选（原文）：

        「如果前后两分型是同一性质的，对于顶，前面的低于后面的，只保留后面的；
          对于底，前面的高于后面的，只保留后面的，前面那个可以 X 掉。」

    价格相等时**保留先出现的**（决策 D-2）。
    输出保证：相邻分型类型**严格相反**。
    """
    out: list[FX] = []
    for f in fxs:
        if out and out[-1].kind == f.kind:
            keep_new = (f.price > out[-1].price) if f.kind == TOP else (f.price < out[-1].price)
            if keep_new:
                out[-1] = f
            continue          # 同性质且不更极端 → 丢弃新的
        out.append(f)
    return out


def valid_fx(nb: list[NewBar]) -> list[FX]:
    """一步到位：NewBar 序列 → 有效分型序列（detect + filter）。"""
    return filter_fx(detect_fx(nb))
