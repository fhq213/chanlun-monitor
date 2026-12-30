"""笔段共振：同一张图上「段级信号 × 笔级信号」的近邻同向判定 —— **单一真相源**。

## 概念（用户 2026-09-29 拍板）

⚠️ **原文依据与口径扩展（2026-12-14 审计 D11）**
  原文（第 17 课）：「不同级别同时出现**第一类买卖点**，也就是出现不同级别的同步共振」
  ⇒ 原文只明确「**第一类**买卖点」的多级别同步。
  本项目**有意扩展**到全部三类（段级 × 笔级），并把「同时」量化为 **±5 根窗口**
  （基于 11 组合 / 8800 根逐根回放实测）。属工程口径，不是原文直述。

「笔段共振」= 同一张图（同 symbol + interval）上，**段级买卖点信号**与**笔级买卖点信号**
在时间上紧邻、且**方向相同**。

级别语义（易混，务必分清）：段 = **本级别**（该周期走势类型）；笔 = **次级别走势的代理**
（见 `docs/02-审查与审计/缠论概念实现契合度审查报告_2026-09-29.md` §四「笔代理次级别走势」）。
⇒ 两者**不是同一级别**，而是「本级别 vs 次级别」—— 这正是缠论里最有价值的那类共振。

⚠️ 与项目既有 `resonance`（多级别共振）**不同**：那个是**段系统内部**的
（本级别段 vs 高级别段，靠同周期层级嵌套的「级别代理」）。两者层次不同，勿混名。

## 判定（实测依据）

`_scratch/probe_bi_seg_sync.py`（11 组合 / 8800 根逐根回放）实测：

| 关系 | 实测 |
|---|---|
| 严格同根且同向 | **1 例** |
| ±5 根内同向 | 4 例 |
| ±5 根内**反向** | **5 例**（比同向还多，全是「段级买点 vs 笔级卖点」） |
| 其余 | 多数相隔 >8 根（段级天然滞后于笔级） |

⇒ 用户拍板：窗口 **±5 根**；同向＝共振（`sync`，按强确认响铃）；
反向＝方向冲突（`conflict`，**仅警示、不抑制推送** —— 两条都是真实信号）。

## 为什么单独成模块

本判定要被**三条链路**共用，任何一处写岔都会让「图上标的」与「推送说的」各说各话：

1. 实时推送侧 —— `main._handle_segment_points`（记账在 `MonitorContext` 字段上）；
2. 面板回放 —— `panels/data._replay_seg_point_history`；
3. chartapi 回放 —— `chartapi/segpoints.py`。

故此处只放**无状态纯判定** + 给回放用的**极简记账器**，config 一律由调用方传入/读取。
"""
from __future__ import annotations

import config

SYNC = "sync"          # 同向共振
CONFLICT = "conflict"  # 方向冲突（仅警示）


def window() -> int:
    """判定窗口（根）。≤0 表示关闭该判定。"""
    try:
        return int(getattr(config, "BI_SEG_RESONANCE_BARS", 5) or 0)
    except (TypeError, ValueError):
        return 5


def enabled() -> bool:
    return bool(getattr(config, "BI_SEG_RESONANCE_ENABLED", True))


def classify(ago, bi_side, bi_type, seg_is_buy: bool,
             win: int | None = None) -> tuple[str, int, str | None] | None:
    """纯判定：返回 `(relation, bars, 对侧笔级信号类型)`；不参与则 `None`。

    参数（全部为值，无隐藏状态）：
        ago        段级信号触发根 与 最近一次笔级信号触发根 的**根距**（0＝同根）
        bi_side    对侧笔级信号方向："buy" / "sell"（None＝尚无笔级信号）
        bi_type    对侧笔级信号类型（buy3 / sell3 …），仅用于文案
        seg_is_buy 本次段级信号是否为买点
        win        窗口；缺省取 `config.BI_SEG_RESONANCE_BARS`

    规则：`0 <= ago <= win`（**闭区间**）才参与；同向 → `sync`，反向 → `conflict`。
    """
    if win is None:
        win = window()
    if win <= 0 or bi_side is None:
        return None
    if not isinstance(ago, int) or not (0 <= ago <= win):
        return None
    seg_side = "buy" if seg_is_buy else "sell"
    return (SYNC if seg_side == bi_side else CONFLICT), ago, bi_type


class BiSegTracker:
    """逐根维护「最近一次笔级信号」的极简记账器，供**回放**使用。

    用法（顺序不可颠倒，否则根距会偏）：

        tracker = BiSegTracker()
        for bar in bars[warm:]:
            eng.update(bar)
            tracker.tick()              # ① **每根**老化 —— 必须放在任何 `continue` 之前
            ...
            if <降频跳过>: continue      # ② 笔结构未变 ⇒ 笔级也不会新增，跳过是安全的
            tracker.touch(eng.check_buy_point(), eng.check_sell_point())   # ③ 登记本根
            rel = tracker.relation(seg_res)                                # ④ 判定并冻结

    ⚠️ ①与②的顺序是本模块唯一的坑：`tick()` 若放到 `continue` 之后，
    被降频跳过的那些根就不计数 ⇒ 根距系统性偏小（实测会少算约 4/5 的根）。
    """

    __slots__ = ("win", "ago", "side", "btype")

    def __init__(self, win: int | None = None):
        self.win = window() if win is None else int(win)
        self.ago: int | None = None
        self.side: str | None = None
        self.btype: str | None = None

    def tick(self) -> None:
        """过一根K线：根距 +1（尚无笔级信号时为 None，保持 None）。"""
        if isinstance(self.ago, int):
            self.ago += 1

    def touch(self, buy_res, sell_res) -> None:
        """登记本根的笔级信号（有则根距归 0）。买/卖同日出现时以**后者**为准。"""
        for side, r, attr in (("buy", buy_res, "buy_type"),
                              ("sell", sell_res, "sell_type")):
            if r is not None and getattr(r, "has_signal", False):
                self.side = side
                self.btype = getattr(r, attr, None)
                self.ago = 0

    def relation(self, seg_res):
        """对一条段级信号判定关系；返回值语义同 `classify`。"""
        if not enabled():
            return None
        return classify(self.ago, self.side, self.btype,
                        bool(getattr(seg_res, "is_buy", True)), self.win)
