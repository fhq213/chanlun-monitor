"""自研笔系统 · **增量流水线**（改造计划 S3，2026-09-26）。

## 为什么需要
改造前 `_refined_bis()` 每次喂一根新K线就**整条链全量重算**。线上 5000 根的实测分层耗时：

| 层 | 耗时 | 占比 |
|---|---|---|
| L1 包含处理 `merge_include` | **26.3ms** | **88%** |
| L2 分型识别 `detect_fx` | 1.6ms | 5% |
| L2 筛选 `filter_fx` | 0.11ms | 0.4% |
| L3 连笔 `build_bi` | 1.9ms | 6% |
| 合计 | **29.9ms** | |

⇒ **瓶颈在 L1**，而 L1 恰好是唯一一层"只能改末组"的（吸收新K线时只原地改 `out[-1]`）。

## 增量到什么程度（**刻意不做全增量**）
| 层 | 策略 | 依据 | 省下 |
|---|---|---|---|
| L1 包含处理 | **增量**：前缀复用，只重放"末组 + 新增" | 唯一可变状态是 `out[-1]`；之前的 NewBar 一旦另起一组就永久冻结 | 26ms |
| L2 分型识别 | **增量**：从 `len(nb)-2` 重算，前缀复用 | 分型 `i` 只依赖 `nb[i-1..i+1]`，纯局部函数 | 1.6ms |
| L2 筛选 `filter_fx` | 全量重跑 | 0.11ms；它"同性质只留更极端的"会**原地替换** `out[-1]`，做增量需额外保存被替换值 | — |
| L3 连笔 `build_bi` | 全量重跑 | 1.9ms；它有 P4「起点后移 + **同步延长上一条笔的终点**」这种回溯改上一条笔的动作，做增量必须重写成可恢复状态机 | — |

**为什么不全增量**：后两层合计仅 **2ms**，而全增量要重写两个带回溯的状态机 ——
收益 2ms 对不上风险（改造计划把 S3 标为"做不到等价就停"的 🔴 高危项）。
现在 **L2 筛选 / L3 连笔 各只有一份实现**，所以"增量 == 全量"需要证明的东西从
"两套逻辑恰好一致"缩小为**两条局部性质**（见 `tests/test_bi_incremental.py`）。

> 若将来回放/回测吞吐仍不够，**只需把 L3 换成可恢复状态机**，本模块以下全不动。

## 窗口口径（**S3 顺带修掉的一处不一致**）
本管线持有**引擎出生以来喂入的全部K线**（`prefix[].elements` + `group_bars` 覆盖全历史），
与 czsc 侧 `analyzer`（引擎注释明确写了"内部无法裁剪"）**同口径**。

改造前的 refined 模式是 `build_from_bars(self.bars)` —— 用的是**被 `MAX_BARS` 裁剪过的窗口**，
于是「czsc 模式 = 全历史、refined 模式 = 裁剪窗口」在长期运行时口径不同。
S3 起两者一致。**首屏/面板不受影响**（面板每次新建引擎，K线数 = 5000 = `MAX_BARS`，不触发裁剪）。

> 为什么不做"跟着 `MAX_BARS` 裁剪"：包含合并**不可逆** —— 已并进 NewBar 的低周期K线拆不出来。
> 要跟窗口一致就只能每根全量重建，正好抵消增量的全部收益。

## 用法
```python
pipe = BiPipeline()
bis = pipe.build(bars)        # 冷启动：对完整序列全量重建
bis = pipe.append([bar])      # 每来一根新K线只做增量
pipe.feed(bars)               # 测试/脚本用：喂完整序列（自动判断该增量还是重建）
```
"""
from __future__ import annotations

from dataclasses import dataclass

from bi_build import MIN_GAP, Bi, build_bi
from bi_fx import FX, detect_fx, filter_fx
from bi_include import (
    MergeState,
    merge_include,
    merge_include_extend,
    merge_state_from_nb,
    merge_state_is_stale,
)


@dataclass
class PipelineStats:
    """增量效果自证（供 `scripts/verify_bi_incremental.py` / 测试断言）。"""
    full_rebuilds: int = 0        # 触发全量重建的次数（冷启动 / 序列被换 / 显式 reset）
    incremental: int = 0          # 走增量分支的次数
    bars_advanced: int = 0        # 累计"新增"消费的原始K线数
    nb_replayed: int = 0          # 累计重放的末组K线数（增量 L1 成本 ≈ 它）

    @property
    def avg_replayed(self) -> float:
        return self.nb_replayed / self.incremental if self.incremental else 0.0

    def __str__(self) -> str:
        return (f"全量 {self.full_rebuilds} 次 / 增量 {self.incremental} 次 / "
                f"新增K线 {self.bars_advanced} 根 / 累计重放 {self.nb_replayed} 根"
                f"（均值 {self.avg_replayed:.2f}）")


class BiPipeline:
    """三层笔流水线（L1/L2 增量 + L2筛选/L3 全量）。

    **不持锁** —— 由调用方（`ChanlunEngine`，持 `_struct_lock`）保证串行。
    """

    def __init__(self, min_gap: int = MIN_GAP):
        self.min_gap = min_gap
        self._st: MergeState | None = None
        self._nb: list = []
        self._fxs_detected: list[FX] = []      # L2-detect 的增量前缀
        self._fxs: list[FX] = []               # 筛选后的有效分型
        self._bis: list[Bi] = []
        self._consumed: int = 0                # 已消费的原始K线数（= 全历史长度）
        self.stats = PipelineStats()

    # ---------------------------------------------------------------- 对外
    def reset(self) -> None:
        """丢弃全部状态（下次 `build`/`append` 从零开始）。"""
        self._st = None
        self._nb = []
        self._fxs_detected = []
        self._fxs = []
        self._bis = []
        self._consumed = 0

    def build(self, bars) -> list[Bi]:
        """**冷启动全量重建**：对完整序列跑一遍。`bars` 会被完整持有（见模块头"窗口口径"）。"""
        self.reset()
        self._nb = merge_include(bars)
        self._st = merge_state_from_nb(self._nb, len(bars), bars[-1].dt if bars else None)
        self._consumed = len(bars)
        self._fxs_detected = detect_fx(self._nb)
        self.stats.full_rebuilds += 1
        self.stats.bars_advanced += len(bars)
        self._recompute_tail()
        return self._bis

    def append(self, new_bars) -> list[Bi]:
        """**追加**若干根新K线（增量）。`new_bars` 必须严格晚于已消费的最后一根。"""
        new_bars = list(new_bars)
        if not new_bars:
            return self._bis
        if self._st is None:
            return self.build(new_bars)        # 未初始化 → 等价于冷启动

        nb, self._st = merge_include_extend(self._st, new_bars)
        self._nb = nb
        self._consumed += len(new_bars)
        self.stats.incremental += 1
        self.stats.bars_advanced += len(new_bars)
        self.stats.nb_replayed += len(self._st.group_bars)
        # L2-detect 增量：`nb[:len(nb)-1]` 与上一轮逐值相同
        #   ⇒ 依赖 `nb[i+1]` 的分型里，`i+1 <= len(nb)-2` 的（即 `i <= len(nb)-3`）一字不变。
        keep_thru = len(nb) - 3
        seed = [f for f in self._fxs_detected if f.i <= keep_thru]
        self._fxs_detected = detect_fx(nb, from_i=keep_thru + 1, seed=seed)
        self._recompute_tail()
        return self._bis

    def feed(self, bars) -> list[Bi]:
        """喂入**完整**序列（测试 / 脚本用）。序列被换掉 → 自动全量重建。

        ⚠️ 只有"`bars` 就是本管线代表的那条序列"时才可用 —— 引擎的 `self.bars` 会被
        `MAX_BARS` 裁剪，**不要**拿它调本函数（引擎走 `append`）。
        """
        if merge_state_is_stale(self._st, bars):
            return self.build(bars)
        if self._st.n == len(bars):
            return self._bis
        return self.append(bars[self._st.n:])

    # ---------------------------------------------------------------- 只读
    @property
    def bis(self) -> list[Bi]:
        return self._bis

    @property
    def nb(self) -> list:
        return self._nb

    @property
    def fxs(self) -> list[FX]:
        return self._fxs

    @property
    def consumed(self) -> int:
        return self._consumed

    # ---------------------------------------------------------------- 内部
    def _recompute_tail(self) -> None:
        """L2 筛选 + L3 连笔（**全量重跑**，合计 ~2ms；单一实现保证零漂移）。"""
        self._fxs = filter_fx(self._fxs_detected)
        self._bis = build_bi(self._fxs, self._nb, self.min_gap)
