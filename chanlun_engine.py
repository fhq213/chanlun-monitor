"""缠论计算引擎：CZSC 封装 + MACD 面积 + 背驰段检测。

相对原提示词的修订：
1. czsc 1.0+ 的笔对象是 BI（大写），且**没有 macd_area 属性**，
   `Bi.power` 只是价差（实测 = high - low），因此 MACD 与面积必须自行实现。
2. 笔方向是 Direction 枚举，不是中文字符串，必须用 Direction.Up / Direction.Down 比较。
3. 中枢必须过滤「未成型」的（实测 zs_list[-1] 可能只有 1 笔，其 zg/zd 等于最后一笔高低点）。
4. 引擎层强制拒绝重复/回退的K线（实测 update(旧K线) 不报错但会污染笔结构）。
"""
from __future__ import annotations

import contextlib
import copy
import threading
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any

from czsc import CZSC, Direction, Mark, RawBar

import bi_zs
import config
import segment
import segment_divergence
import segment_points
import segment_zs
import segment_zs_v3  # noqa: E402  # v3 旁路（默认不启用）
from logger import get_logger

logger = get_logger("chanlun")

# ---------------------------------------------------------------- 信号类型常量
# P3（2026-09-10 匹配度报告）：买卖点/背驰类型字符串收敛为**单一来源**，
# storage / alert / price_alert / chart / web / cli 一律引用本模块常量，
# 禁止再手写字面量 dict（历史上 5 个文件各维护一份映射，加类型必漏改）。
DIV_TOP = "top"        # 顶背驰段
DIV_BOT = "bot"        # 底背驰段
BUY1, BUY2, BUY3 = "buy1", "buy2", "buy3"
SELL1, SELL2, SELL3 = "sell1", "sell2", "sell3"
BUY_TYPES = (BUY1, BUY2, BUY3)
SELL_TYPES = (SELL1, SELL2, SELL3)
# 段体系背驰（2026-09-18，全栈审查 P1-1）：与笔级并列的第二套体系。
# 值取自 segment_divergence 而非二次声明 —— 避免同一常量两份实现（P2-10）。
SEG_TOP, SEG_BOT = segment_divergence.EV_SEG_TOP, segment_divergence.EV_SEG_BOT
# 段级买卖点（2026-09-19）：六类买卖点，与笔级 buy1..sell3 **刻意区分命名空间**——
# signals 表唯一键是 (symbol, interval, bar_dt, div_type)，段级与笔级信号必须能
# 同根K线共存。值 re-export 自 segment_points（同 SEG_TOP/SEG_BOT 的 P2-10 约定）。
(SEG_BUY1, SEG_BUY2, SEG_BUY3,
 SEG_SELL1, SEG_SELL2, SEG_SELL3) = (
    segment_points.SEG_BUY1, segment_points.SEG_BUY2, segment_points.SEG_BUY3,
    segment_points.SEG_SELL1, segment_points.SEG_SELL2, segment_points.SEG_SELL3,
)
SEG_BUY_TYPES = segment_points.SEG_BUY_TYPES
SEG_SELL_TYPES = segment_points.SEG_SELL_TYPES
SEG_POINT_TYPES = segment_points.SEG_POINT_TYPES
SEG_CONS_BUY = segment_points.SEG_CONS_BUY
SEG_CONS_SELL = segment_points.SEG_CONS_SELL
# div_level 取值（P2-10：LEVEL_TREND/LEVEL_CONSOLIDATION 与 segment_divergence
# 同值，改为 re-export 而非二次声明，避免两份实现漂移）
LEVEL_TREND = segment_divergence.LEVEL_TREND
LEVEL_CONSOLIDATION = segment_divergence.LEVEL_CONSOLIDATION
LEVEL_BUY = "buy"
LEVEL_SELL = "sell"
LEVEL_SEG_BUY = segment_points.LEVEL_SEG_BUY     # 段级买点
LEVEL_SEG_SELL = segment_points.LEVEL_SEG_SELL   # 段级卖点

# 段背驰「窗口」事件（2026-09-22 窗口/点分层）。
# 语义：**背驰段是持续态（窗口），一买/一卖是窗口内的点**——
#   · 窗口由**力度比**定义：比值 < 阈值开启、≥ 阈值（追平）关闭；
#   · 点由「端点分型成立」触发、由「价格越过该点锚定价位」作废。
# 窗口事件**只上图 + 落库，不推送**（用户 2026-09-22 拍板）；推送只留点触发/点作废。
# 落库口径：**一个窗口一行**，bar_dt = 窗口开启那一刻的K线时间；关闭时以同一
# (symbol, interval, bar_dt, div_type) 再写一次 → save_signal 的 ON CONFLICT
# 会原地刷新该行（message/ratio 等），于是「窗口时长」可直接从该行回查。
SEG_WIN_TOP = "seg_win_top"
SEG_WIN_BOT = "seg_win_bot"
SEG_WIN_TYPES = (SEG_WIN_TOP, SEG_WIN_BOT)

SIGNAL_TYPE_CN: dict[str, str] = {
    DIV_TOP: "顶背驰段", DIV_BOT: "底背驰段",
    BUY1: "一买", BUY2: "二买", BUY3: "三买",
    SELL1: "一卖", SELL2: "二卖", SELL3: "三卖",
    SEG_TOP: "段顶背驰", SEG_BOT: "段底背驰",
    # 段级六买卖点（2026-09-19）
    SEG_BUY1: "段一买", SEG_BUY2: "段二买", SEG_BUY3: "段三买",
    SEG_SELL1: "段一卖", SEG_SELL2: "段二卖", SEG_SELL3: "段三卖",
    # 2026-12-17（用户选 B）：盘整背驰候选（单中枢）≠ 一买/一卖
    SEG_CONS_BUY: "盘整背驰·买", SEG_CONS_SELL: "盘整背驰·卖",
    SEG_WIN_TOP: "段顶背驰窗口", SEG_WIN_BOT: "段底背驰窗口",
}
# 信号类型 → 预警开关列（alert_settings 表列名）映射。改进一（2026-09-11）：
# 各通道独立开关，收盘与心跳两条链路统一按本表门控。
# 2026-10-07 补齐 BUY2/SELL2：此前**故意不映射**（＝无开关、始终推送），
# 用户反馈「关了笔系统仍收到笔级推送」后补上，与一买/三买同权。
SIGNAL_ALERT_COL: dict[str, str] = {
    BUY1: "buy1_alert", SELL1: "sell1_alert",
    BUY2: "buy2_alert", SELL2: "sell2_alert",
    BUY3: "buy3_alert", SELL3: "sell3_alert",
    DIV_TOP: "div_alert", DIV_BOT: "div_alert",
    SEG_TOP: "seg_div_alert", SEG_BOT: "seg_div_alert",
    # 段级六买卖点共用一个通道开关 seg_bp_alert（2026-09-19）：段体系本身已有
    # SYS_SEGMENT_ENABLED 总闸 + seg_div_alert 背驰开关，买卖点再拆六个列会让
    # 面板通道清单膨胀且难以维护，故统一为一路，可整体关闭。
    SEG_BUY1: "seg_bp_alert", SEG_BUY2: "seg_bp_alert", SEG_BUY3: "seg_bp_alert",
    SEG_SELL1: "seg_bp_alert", SEG_SELL2: "seg_bp_alert", SEG_SELL3: "seg_bp_alert",
}

# 一键全开的通道列全集（UI 总控按钮写这些列；不含 trigger_mode 等旧字段）
ALL_ALERT_CHANNELS = ("div_alert", "buy1_alert", "sell1_alert",
                      "buy2_alert", "sell2_alert",
                      "buy3_alert", "sell3_alert",
                      "seg_div_alert", "seg_bp_alert")

SIGNAL_LEVEL_CN: dict[str, str] = {
    LEVEL_TREND: "趋势背驰", LEVEL_CONSOLIDATION: "盘整背驰",
    LEVEL_BUY: "买点", LEVEL_SELL: "卖点",
    # 段级买卖点（main.seg_point_event_payload 落库时写入）
    LEVEL_SEG_BUY: "段买点", LEVEL_SEG_SELL: "段卖点",
}


class _DictLikeMixin:
    """dict 式访问混入（2026-09-10 Review L1：消除两处逐字重复）。

    下游 storage / main / alert 长期按 `result["xxx"]` / `result.get("xxx")` 取值，
    为兼容既有调用保留 dict 语义。原先 `DivergenceResult` 与 `BuyPointResult`
    各自重复实现下面 4 个方法（逐字相同），抽到此处统一。

    刻意**不加** @dataclass 装饰器且放在 MRO 最前：这样它不含任何字段，
    不会干扰子类的 dataclass 字段收集。
    """

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def __getitem__(self, key: str):
        return getattr(self, key)

    def __contains__(self, key: str) -> bool:
        return hasattr(self, key)

    def keys(self):
        return asdict(self).keys()


@dataclass
class DivergenceResult(_DictLikeMixin):
    """背驰检测结果。

    保留 dict 式访问（`[]` / `.get()`）以兼容下游 storage/main/alert 的既有调用，
    同时用 dataclass 提供强类型字段与 IDE 补全。
    """

    has_divergence: bool = False
    div_type: str | None = None          # top / bot
    div_level: str | None = None         # trend / consolidation
    message: str = ""
    area_out: float = 0.0
    area_in: float = 0.0
    ratio: float | None = None
    zs_zd: float | None = None
    zs_zg: float | None = None
    last_bi_sdt: Any = None
    prev_bi_sdt: Any = None
    # —— 原则2/3：走势类型 + 同向中枢计数 + 中枢方向 ——
    same_dir_zs_count: int = 0       # 末尾连续同向(依次不重叠移动)中枢链长度：>=2=趋势
    zs_move: str | None = None       # 中枢链移动方向：'up'(依次上移)/'down'(依次下移)
    zs_direction: str | None = None  # 最后中枢的内部构造方向：'up'(上涨中枢)/'down'(下跌中枢)



@dataclass
class BuyPointResult(_DictLikeMixin):
    """买点检测结果（一买/二买/三买）。同样保留 dict 式访问。"""

    has_signal: bool = False
    buy_type: str | None = None          # buy1 / buy2 / buy3
    message: str = ""
    area_out: float = 0.0
    area_in: float = 0.0
    ratio: float | None = None
    zs_zd: float | None = None
    zs_zg: float | None = None
    signal_price: float | None = None
    bi_sdt: Any = None
    confidence: str = "中"               # 高/中/低（新增：买点置信度）
    # —— 原则2：买卖点所属走势类型 ——
    trend_type: str | None = None        # 'trend'(趋势) / 'consolidation'(盘整)
    same_dir_zs_count: int = 0           # 同向中枢链长度
    zs_move: str | None = None           # 中枢链移动方向：'up' / 'down'
    # 暂定身份（2026-09-29，对齐段级 `SegPointResult.provisional`）：
    # 笔级信号 **100% 锚在末笔**上，而末笔恒为「未确认（provisional）」⇒ 该信号
    # 天生是暂定性质。此处**如实标注**，由 `main._handle_side_point` 决定走
    # 「暂定推（不落库、可撤销）》还是「确认推」。**不改变任何判定结果**。
    provisional: bool = False


@dataclass
class SellPointResult(_DictLikeMixin):
    """卖点检测结果（一卖/二卖/三卖）。字段与 BuyPointResult 完全镜像。

    P0-2（2026-09-10 匹配度报告）：原文第 21 课「买卖点分析的完备性」要求
    三类买点 + 三类卖点构成完备体系；旧实现只有买点。本结构使卖点走与
    买点相同的 storage / alert / chart 链路（sell_type ↔ buy_type）。
    """

    has_signal: bool = False
    sell_type: str | None = None         # sell1 / sell2 / sell3
    message: str = ""
    area_out: float = 0.0
    area_in: float = 0.0
    ratio: float | None = None
    zs_zd: float | None = None
    zs_zg: float | None = None
    signal_price: float | None = None
    bi_sdt: Any = None
    confidence: str = "中"
    trend_type: str | None = None
    same_dir_zs_count: int = 0
    zs_move: str | None = None
    # 暂定身份：见 `BuyPointResult.provisional` 的说明（两者字段严格镜像）。
    provisional: bool = False



@dataclass
class MergedZS:
    """合并（扩展）后的中枢（原则3：结合律）。

    两个相邻中枢区间重叠时，按缠论结合律应合并为一个更大级别中枢。
    czsc 的 ZS 是 Rust 原生对象（不可变、不可动态加属性），故用本结构承载
    合并结果；它只暴露下游判定所需字段（zd/zg/sdt/edt/bis），
    与原始 ZS 鸭子类型兼容，无需改动 _find_enter_bi / check_divergence。
    """

    zd: float
    zg: float
    sdt: Any
    edt: Any
    bis: list


@dataclass
class DivergenceState:
    """背驰段状态机（2026-09-10 按需求重写：背驰段是**持续状态**，非一次性事件）。

    状态转换（对「当前离开段」逐根K线重估，见 ChanlunEngine.check_divergence）：
      进入：趋势前提满足（已确认中枢 ≥ TREND_MIN_ZS_COUNT）
            且 离开段力度 < 进入段力度（ratio < DIV_AREA_RATIO）
      保持：ratio 仍 < DIV_AREA_RATIO —— 背驰段持续有效
      脱离：ratio >= DIV_AREA_RATIO —— 离开段力度追平/反超进入段
      复位：离开段或进入段换笔（sdt 变化）→ 状态机整体重置

    字段：
      active          当前是否处于背驰段
      leave/enter_bi_sdt  当前跟踪的离开段/进入段标识（换段检测）
      area_in/out     进入段/离开段的「与段方向相同」MACD 面积绝对值之和
      peak_bar_delta  离开段内单根K线同向增量的历史峰值（力度递减观测）
      last_bar_delta  最新一根K线的同向增量
      decayed         段内是否已观测到力度递减（一经观测即保持，供一买/一卖判定）
      buy1_fired      本段一买是否已触发（去重：同一离开段只报一次）
      sell1_fired     本段一卖是否已触发（镜像，同一向上离开段只报一次）
    """

    active: bool = False
    leave_bi_sdt: Any = None
    enter_bi_sdt: Any = None
    area_in: float = 0.0
    area_out: float = 0.0
    ratio: float | None = None
    peak_bar_delta: float = 0.0
    last_bar_delta: float = 0.0
    decayed: bool = False
    buy1_fired: bool = False
    sell1_fired: bool = False

    def reset(self, leave_bi_sdt=None, enter_bi_sdt=None) -> None:
        """换段时整体复位（写入新的段标识）。"""
        self.active = False
        self.leave_bi_sdt = leave_bi_sdt
        self.enter_bi_sdt = enter_bi_sdt
        self.area_in = 0.0
        self.area_out = 0.0
        self.ratio = None
        self.peak_bar_delta = 0.0
        self.last_bar_delta = 0.0
        self.decayed = False
        self.buy1_fired = False
        self.sell1_fired = False


@dataclass
class SegWindowState:
    """段背驰**窗口**状态机（2026-09-22「窗口 / 点」分层）。

    与笔级 `DivergenceState` 同构——笔级本来就是「窗口（进入/保持/脱离）+ 点
    （一买/一卖）」，段级此前是**无状态每轮重算**，只有结论真假、没有窗口语义。
    本类把笔级已有的正确架构补齐到段级，统一两级语义。

    转换（对「当前离开段/进入段」逐根 K 线重估）：
      开启：力度比 < 阈值（此时形态门已全部通过）
      保持：比值仍 < 阈值
      关闭：比值 ≥ 阈值（**力度追平**）／ 结构否证（未突破/未创新极值/无进入段…）
            ／ 换段（离开段或进入段标识变化）
    ⚠️ 破极值**不关闭窗口**：创新极值 + 力度衰竭**正是**背驰的成立条件。
       破极值的正确落点是**点**（一买/一卖）的作废判据。

    字段：
      active      当前是否处于段背驰窗口
      div_type    seg_top / seg_bot（窗口方向，开启时写定）
      level       trend / consolidation（开启时写定，保持期间会刷新）
      leave_sdt / enter_sdt  当前跟踪的离开段 / 进入段标识（换段检测）
      opened_at / closed_at  窗口开启 / 关闭的 K 线时间（**落库键 = opened_at**）
      close_reason 关闭原因（力度追平 / 结构否证文案 / 换段）
      ratio       最近一次力度比（诊断与落库）
      revision    状态变更计数——供 main 侧按「快照差分」识别迁移，无需事件队列
    """

    active: bool = False
    div_type: str | None = None
    level: str | None = None
    leave_sdt: Any = None
    enter_sdt: Any = None
    opened_at: Any = None
    closed_at: Any = None
    close_reason: str = ""
    ratio: float | None = None
    revision: int = 0
    # 2026-11-17 R56：为「只高亮背驰段」提供结构身份；history 保留最近窗口。
    leave_idx: int | None = None
    enter_idx: int | None = None
    leave_segments: tuple = ()
    history: list[dict] = field(default_factory=list)

    def reset(self, leave_sdt=None, enter_sdt=None) -> None:
        """整体复位（写入新的段标识），保留 opened_at/closed_at 供落库读取。"""
        self.active = False
        self.leave_sdt = leave_sdt
        self.enter_sdt = enter_sdt
        self.div_type = None
        self.level = None
        self.ratio = None


def _macd_same_dir(h: float | None, is_up: bool) -> float:
    """「同向 MACD 柱」的贡献值（**口径单一来源**，O-6 / 阶段 3.1，2026-10-02）。

    口径（2026-09-10 需求明确**固定**）：上涨只计红柱（h > 0）、下跌只计绿柱
    （h < 0），均**取绝对值**；反向柱与 0 柱贡献 0。
    `h is None`（映射缺值）同样返回 0 —— 缺值由调用方单独计 `missed` 并告警
    （M3：缺值会低估面积 ⇒ 偏假背驰，必须可观测，不能混在这里静默吞掉）。

    收敛前这同一条判据在 `bi_macd_area` / `_bi_bar_deltas` / `_seg_macd_area`
    / `_seg_tail_area` 里**逐字复制了 4 份**（`(is_up and h > 0) or ((not is_up)
    and h < 0)`）——改一处漏三处是迟早的事（历史教训：M3 告警就只在其中两份里加过）。

    返回值 > 0 ⇔ 该柱被计入；调用方据此 `total += 返回值`、`count += 1`。
    """
    if h is None:
        return 0.0
    return abs(h) if ((h > 0) if is_up else (h < 0)) else 0.0


# ---------------------------------------------------------------- 背驰诊断原因归类（task-14，2026-11-13）
# 只用于 `engine.status()["diag"]` 的诊断聚合，**不参与任何判定**。
# 归类按 message 前缀/关键词做，兼容修复前后两版代码（诊断不绑定具体文案）。
_REASON_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("trend_gate", ("非趋势行情",)),
    ("no_zs", ("暂无已成型中枢", "暂无段中枢", "暂无已确认线段", "无线段", "暂无")),
    ("no_data", ("笔数不足",)),
    ("leave", ("未离开", "无离开段", "起于中枢之前", "不属于离开段")),
    ("breakout", ("未突破", "未跌破")),
    ("new_extreme", ("未创新高", "未创新低")),
    ("enter", ("找不到进入段", "无进入段")),
    ("area", ("MACD面积数据不足", "面积比", "力度未", "离开段力度", "数据不足")),
    ("retrace", ("DIF 未回抽", "回抽")),
)


_CATEGORY_NAMES: frozenset[str] = frozenset(
    name for name, _ in _REASON_RULES) | frozenset({"active", "other"})


def _reason_category(reason: object) -> str:
    """把背驰/段背驰的否证原因文本归到固定类别（诊断聚合用）。"""
    text = str(reason or "")
    for name, keys in _REASON_RULES:
        for key in keys:
            if key in text:
                return name
    return "other"


def _dir_is_up(d: object) -> bool:
    """鸭子类型判方向（S2 补）：兼容 czsc 的 pyo3 `Direction`（`.name == 'Up'`）、
    自研 `bi_build.Direction`、以及测试用字符串（"up"/"向上"/"上涨"）。

    用途：`_zs_direction` 的归一化 —— 自研笔上线后中枢首笔可能是自研对象，
    其方向必须转成 czsc 枚举，否则调用方的 `== Direction.Up` 会静默误判。
    `segment.py` 里有一份同语义的 `_bi_dir_up`（模块间刻意零依赖，不共用）。
    """
    name = getattr(d, "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower() == "up"
    return str(d).strip().lower() in ("up", "向上", "上涨")


# O-5（2026-10-02）：MACD 是**一切力度判定的上游**（笔面积 / 段面积 / 尾段面积
# 都从这里取 hist）。它是全库最热的纯函数之一，却连参数类型都没有 ——
# mypy 无法校验调用方传的到底是收盘价序列还是 bar 序列，这类错误只能靠运行时炸。
def _macd_step(closes: Sequence[float],
               state: tuple[float, float, float] | None = None,
               ) -> tuple[list[float], list[float], tuple[float, float, float]]:
    """纯 Python 版 MACD，支持增量。

    P1-6：原实现每来一根新K线就把全部 bars 丢给 pandas ewm 重算一遍（O(n)）。
    EMA 是前向递归，只要记住上一根末尾的 (ema_fast, ema_slow, dea) 三个状态，
    新K线就能 O(1) 递推，结果与全量重算完全一致（浮点误差可忽略）。

    返回 (hist 列表, dif 列表, 末尾状态)。state=None 表示从序列首元素冷启动。
    dif 列表与 hist 列表等长、逐根对齐，供片区级 DIF 背离引擎使用。
    """
    # 周期经 config.macd_periods() 夹到 ≥1：period=-1 会让 2.0/(period+1) 除零，
    # 一处非法配置就能让全部标的的引擎构造失败，故在读取侧兜底。
    fast, slow, signal = config.macd_periods()
    a_fast = 2.0 / (fast + 1)
    a_slow = 2.0 / (slow + 1)
    a_dea = 2.0 / (signal + 1)
    mult = config.MACD_HIST_MULT

    hists: list[float] = []
    difs: list[float] = []
    if state is None:
        if not closes:
            return hists, difs, None
        ema_f = ema_s = float(closes[0])
        dea = 0.0
        dif = ema_f - ema_s
        difs.append(dif)
        hists.append((dif - dea) * mult)
        rest = closes[1:]
    else:
        ema_f, ema_s, dea = state
        rest = closes

    for c in rest:
        c = float(c)
        ema_f = a_fast * c + (1 - a_fast) * ema_f
        ema_s = a_slow * c + (1 - a_slow) * ema_s
        dif = ema_f - ema_s
        dea = a_dea * dif + (1 - a_dea) * dea
        difs.append(dif)
        hists.append((dif - dea) * mult)
    return hists, difs, (ema_f, ema_s, dea)


class ChanlunEngine:
    """缠论引擎封装。

    ── 线程契约（P0-2，2026-09-15，见 docs/legacy/obsolete/项目全面检视报告_2026-09-15.md §12）──
    监控进程里有两类线程碰同一个引擎对象：WS 回调线程（`main.on_kline_close` →
    `update()` **写**）与心跳线程（`check_divergence` / `check_buy_point` /
    `zone_divergence` / `status` **读**）。二者原先没有任何互斥，会偶发地让心跳
    拿着一半旧一半新的结构判信号（漏报且不可复现）。现在所有「读结构 + 填缓存」
    的入口统一走本引擎的 `_struct_lock`（**每个引擎一把**，多标的并行度不受影响）。

    持锁约定（新增调用点前请先读这几条，历史上顺序一乱就是自锁死锁）：
    1. 嵌套顺序固定为 `main.contexts_lock` → `engine._struct_lock`，**永不反向**；
       `_divergence_lock`（背驰段状态机）永远在最内层。
    2. 锁内**禁止任何网络/磁盘 I/O**：`init_engine()`、`backfill()` 里的
       `fetch_klines`、以及 `storage` 写入，一律在锁外做完再把结果喂进来。
       否则一次慢 REST 会把该标的的所有判定卡住。
    3. 兜底开关 `ENGINE_LOCK=0`（见 config）让所有取锁点退化成空上下文，
       即回到加锁前的行为——万一出现死锁，运维改一个环境变量即可，不必回滚代码。
    """

    def __init__(self, symbol: str, interval: str, bars: list[RawBar], *,
                 seg_mode: str | None = None, seg_strict: bool | None = None,
                 seg_layered: bool | None = None):
        """seg_mode / seg_strict / seg_layered：段口径的实例级覆盖（默认 None=读全局 config）。

        `seg_mode="feature_seq", seg_strict=True` = 严格 67 课档（关掉非原文的
        「紧毁坏笔 / 假段吞并 / 1 笔毁坏段」，终点钳回段内极值）。生产引擎不传，
        行为完全不变。
        `seg_layered=True` = 时间分层（确认段 strict + 虚拟段 race）。
        **实例级锁定**（不是每次重建读全局），避免多个引擎并存时全局 config 互相污染。
        """
        if not bars:
            raise ValueError("初始化K线不能为空")
        self.symbol = symbol
        self.interval = interval
        self._seg_mode_override = seg_mode
        self._seg_strict_override = seg_strict
        self._seg_layered_override = seg_layered
        # P0-2（2026-09-15）：结构读写锁，**每个引擎一把**。必须在访问任何受锁保护的
        # 属性之前就建好（本方法末尾的 logger.info 就会读 bi_list / valid_zs_list）。
        self._struct_lock = threading.RLock()
        # 「一买一卖状态闸」（2026-09-27 用户规则原话）：
        #   「一旦报出了段的一买一卖，没有被新的价格极值打破，以及没有新的中枢重置
        #     一买一卖的状态，这个一买一卖就不再重报。」
        # 键 = 点类型（`seg_buy1` / `seg_sell1`），值 = {"zs": 中枢标识, "price": 已报极值,
        # "seg": 已报离开段的 start_dt}。**每个引擎实例一份**：回放每跑一次都会新建引擎，
        # 所以回放结果仍是确定性的；实时引擎则跨 K 线持有（这正是"状态"的本意）。
        self._seg1_state: dict[str, dict] = {}
        # 「一类点**按中枢**登记」（2026-10-04 用户口径）：供**二类前提门**查询
        # `_seg1_broken_for_zs`。键 = 点类型（`seg_buy1` / `seg_sell1`），
        # 值 = **dict[zs标识 → {"seg": 离开段 start_dt, "price": 锚定价位}]**
        #   —— 每个中枢**各留一条**（不是全局只留最后一条！）。
        # ⚠️ 为什么必须"按中枢分桶"而不是单记录：实测（BTCUSDT 15m 离线 5000 根）
        #    一卖只报在 1 个中枢（2026-08-13），二卖候选却横跨 3 个中枢
        #    （2026-08-04 / 08-13 / 08-21）⇒ 单记录会被后报的一类点覆盖到别的中枢，
        #    导致"同中枢"判据 **0/97 命中**、前提门恒不触发（纯装饰）。
        # ⚠️ 与 `_seg1_state` **不是同一份**：后者键用**末段中枢**（`zss[-1]`），服务
        #    「同中枢不重报」闸；本表键用 `_zs_before(一类候选段)`，与二类候选段的中枢
        #    同口径（一类候选段 ≡ 二类候选段）。
        self._seg1_by_zs: dict[str, dict[str, dict]] = {}
        # 「二类点同中枢不重报」闸（2026-10-05 用户口径 C / 方案 A）：
        # 与 `_seg1_state` **同构**（一类点早就有的闸，二类点此前一直缺）。
        # 键 = 点类型（`seg_buy2` / `seg_sell2`），值 = {"zs": 中枢标识, "seg": 锚定段
        # start_dt, "price": 已报回调段极值}。
        # ⚠️ 为什么二类必须单独一份：`_seg1_state` 只对 `seg_buy1`/`seg_sell1` 读写
        #   （见 `_seg_points_impl`），二类点此前**完全没有去重** ⇒ 实测 BTC 15m 上
        #   同一中枢被反复报出 72 次二卖、最终在图上留下 14 个（10-05 用户报障）。
        self._seg2_state: dict[str, dict] = {}
        self.bars: list[RawBar] = list(bars)
        # CZSC 只接受位置参数，传 bars= 会报 unexpected keyword argument。
        # max_bi_num：czsc 1.0.1 默认仅保留 50 笔及其所需 K 线（实测 999 根只留
        # 537 根），导致前 ~46% K 线无笔/段/中枢、图表只画后半段。按 K 线数量
        # 放大上限，保证全量 K 线都有缠论结构（笔数随数据自然饱和，不会凭空多产）。
        max_bi = config.MAX_BI_NUM
        if max_bi <= 0:
            # P1-7（2026-09-17 审计修复）：旧实现用 `len(self.bars)` 推算上限，
            # 于是**初始 K 线根数不同 → max_bi_num 不同 → 笔/中枢结构不同**：
            # 监控侧 HISTORY_LIMIT=500 → max_bi=125，面板侧 CHART_COMPUTE_BARS=2000
            # → max_bi=500，两边看到的 ZG/ZD 与片区判定天生对不上。
            # 改为按引擎恒定窗口 MAX_BARS 推算，与「这次喂进来多少根」无关。
            max_bi = max(50, int(config.MAX_BARS) // 4)
        self.analyzer = CZSC(self.bars, max_bi_num=max_bi)
        # ---------------------------------------------------------- 自研笔（双轨开关，2026-09-26）
        # `config.BI_ENGINE == "refined"` 时，`bi_list` 改由自研三层笔系统产出
        # （bi_include → bi_fx → bi_build）。**czsc 的 analyzer 始终保留**，
        # 所以切回 "czsc" 就是"立刻回到改造前"，无需重建任何东西。
        # 缓存的键是 (K线根数, 末根时间) —— K线一变就自动失效，无需显式清理。
        # S3：自研笔增量流水线（自持全部历史K线 + L1/L2 增量状态）。懒建，czsc 模式下永不创建。
        # 不再需要 `_bi_refined_cache/_key` —— 管线的 `bis` 就是唯一真相源。
        self._bi_pipe = None
        # S2：自研笔中枢缓存（`_zs_from_bis`）。key = (用到的笔数, 末笔终点时间)
        self._bi_zs_cache = None
        self._bi_zs_key = None
        self._last_dt: datetime = self.bars[-1].dt
        # ---- 时序缺口观测（验收 F4）—— 纯计数，不参与任何判定 ----
        self.gap_count: int = 0                 # 累计检测到的缺口次数
        self.gap_missing_bars: int = 0          # 累计缺失根数
        self.last_gap: dict | None = None       # 最近一次缺口 {prev_dt, dt, missing}

        self._macd_map: dict[datetime, float] | None = None

        # 已映射的末尾 dt（增量路径的尾部锚，2026-09-21）：
        # 旧实现每次 `max(self._macd_map)` + 整表正向过滤找新K线，O(n)；
        # 长序列逐根回放（面板历史买卖点计算）/长期监控下是实测热点。
        self._macd_tail_dt: datetime | None = None
        self._dif_map: dict[datetime, float] | None = None   # 逐根 DIF（片区背离引擎用）
        self._macd_len = -1
        # 增量 MACD 状态：末尾 (ema_fast, ema_slow, dea)，见 _macd_step（P1-6）
        self._macd_state: tuple[float, float, float] | None = None
        # 已裁剪掉、但仍保留在 MACD 映射中的K线数量（仅用于状态展示）
        self._macd_trimmed = 0
        # 背驰段状态机 + 保护锁（2026-09-10 需求重写，见 DivergenceState）
        self._divergence_state = DivergenceState()
        self._divergence_lock = threading.RLock()
        # 段背驰窗口状态机（2026-09-22）：与笔级 DivergenceState 同构的持续态。
        # 读写都在 _struct_guard 内（它的唯一更新点是 _check_segment_divergence_impl，
        # 该函数由 check_segment_divergence 在结构锁内调用）→ 不再另起一把锁。
        self._seg_window = SegWindowState()
        # S_c/P3（2026-09-11）：结构属性缓存。valid_zs_list 每次访问都重算，
        # 而一次渲染里被访问多次（指标 3 处 + 图表若干）。
        # None = 未计算/已失效；update() 喂新K线后置 None 触发重算。
        self._valid_zs_cache: list | None = None
        # 段体系缓存（P2，2026-09-18）：seg_list / seg_zs_list / check_segment_divergence
        # 三级级联（段→段中枢→段背驰），update() 喂新K线时一并失效。
        # SYS_SEGMENT_ENABLED=0（默认）时恒为 None，零开销。
        self._seg_cache: list | None = None
        self._seg_zs_cache: list | None = None
        # 高级别中枢**分层**缓存（2026-09-22 双层 / 2026-09-24 三层）。
        # ⚠️ 必须与 `_high_zs_layers()` 读写的是**同一个名字**：2026-09-28 审查发现
        #    此前声明/失效用的是 `_high_zs_cache`，而属性读写的是 `_high_zs_layers_cache`
        #    ⇒ 该缓存**永不失效**，增量喂K线后高级别中枢/共振/图表序列化拿到冻结值。
        #    回归锁：`tests/test_high_zs_cache_invalidation.py`。
        self._high_zs_layers_cache: dict | None = None
        self._seg_div_cache: segment_divergence.SegmentDivergenceResult | None = None
        # 29 课「反弹必触 DD」跟踪（用户 2026-12-13 拍板：只做这一条，只读不否决）
        self._buy1_dd_state: dict | None = None
        # 段级六买卖点缓存（2026-09-19）：键 True=买点 / False=卖点。
        # 与上面三级同生命周期：update() 喂新K线时一并失效。
        self._seg_bp_cache: dict[bool, object] = {}

        # ---- 背驰前置诊断（task-14，2026-11-13）----
        # 按 K 线 dt 记录：本根笔级/段级背驰的结论与**否证原因类别**、段级买卖点命中类型。
        # 只为 `status()["diag"]` / 运维日志服务：**不参与任何判定、不改变信号**。
        # 上限 = config.DIAG_WINDOW_BARS（默认 500 根），超出 FIFO 淘汰，内存有界。
        self._diag: dict[datetime, dict] = {}
        self._diag_cap = max(60, int(getattr(config, "DIAG_WINDOW_BARS", 500) or 500))

        logger.info(
            "缠论引擎初始化: %s %s | K线 %d 根 | 笔 %d | 有效中枢 %d",
            symbol, interval, len(self.bars),
            len(self.bi_list), len(self.valid_zs_list),
        )
        logger.info(
            "缠论口径: BI_ENGINE=%s SEG_MODE=%s TREND_CRITERION=%s "
            "SEG_SEG_BREAK_USE_GGDD=%s SEG_SEG_REF_ALL_DIRS=%s "
            "BI_ZS_UPGRADE_AT=%s PREREQ_LOOSE_DIV=%s",
            getattr(config, "BI_ENGINE", "czsc"),
            getattr(config, "SEG_MODE", "feature_seq"),
            getattr(config, "TREND_CRITERION", "ggdd"),
            getattr(config, "SEG_SEG_BREAK_USE_GGDD", True),
            getattr(config, "SEG_SEG_REF_ALL_DIRS", True),
            getattr(config, "BI_ZS_UPGRADE_AT", 0),
            getattr(config, "PREREQ_LOOSE_DIV", False),
        )
        if str(getattr(config, "SEG_MODE", "feature_seq")) != "feature_seq":
            logger.info(
                "段划分口径提示：当前 SEG_MODE=%s（**自定义成段**，非 67 课特征序列）；"
                "段级信号的级别语义以此为准",
                getattr(config, "SEG_MODE", ""),
            )

    # ------------------------------------------------------------ 结构锁（P0-2）
    def _get_struct_lock(self) -> threading.RLock:
        """取（并按需懒建）本引擎的结构锁。

        懒建是为了兼容 tests 里用 `ChanlunEngine.__new__` 直接构造引擎的场景
        （不经过 __init__，同 _get_div_state 的缘由）；正常路径下 __init__ 已建好。
        用 RLock 而非 Lock：`check_buy_point → _first_side_signal → check_divergence`
        以及「已持锁的判据内部再读 bi_list / valid_zs_list 属性」都是同线程重入。
        """
        lk = getattr(self, "_struct_lock", None)
        if lk is None:
            lk = threading.RLock()
            self._struct_lock = lk
        return lk

    def _struct_guard(self):
        """`with self._struct_guard():` —— ENGINE_LOCK=0 时退化成空上下文。

        开关在**取用时**才读 config（不是 import 时冻结），因此测试可
        `monkeypatch.setattr(config, "ENGINE_LOCK", False)`，运维改环境变量后
        重启进程即生效。关掉后就是加锁前的原行为（判据逻辑本身完全不受影响）。
        """
        if not getattr(config, "ENGINE_LOCK", True):
            return nullcontext()
        return self._get_struct_lock()

    # ------------------------------------------------------------ 背驰前置诊断（task-14）
    def _diag_note(self, kind: str, value: str) -> None:
        """记录本根 K 线的一个诊断结论（幂等：同根同类只记首次）。

        kind ∈ {"bi_div", "seg_div", "seg_point"}；value 为原始 message 或点类型。
        调用于 `check_divergence` / `check_segment_divergence` / 段级买卖点入口，
        均在结构锁内，纯 dict 操作（无 IO、无判定影响）。
        """
        dt = getattr(self, "_last_dt", None)
        if dt is None:
            return
        diag = getattr(self, "_diag", None)
        if diag is None:
            diag = {}
            self._diag = diag
        rec = diag.get(dt)
        if rec is None:
            rec = {}
            diag[dt] = rec
            cap = int(getattr(self, "_diag_cap", 500) or 500)
            while len(diag) > cap:
                diag.pop(next(iter(diag)))
        if kind == "seg_point":
            pts = rec.setdefault("seg_point", [])
            if value and value not in pts:
                pts.append(value)
        elif kind in ("bi_div", "seg_div"):
            rec.setdefault(kind, value)      # 同根重复调用保留首次结论

    def _diag_summary(self, window: int | None = None) -> dict:
        """近 N 根背驰诊断聚合（供 status()/日志；**只读**）。

        返回：bars（窗口内根数）、bi_div/seg_div（active 根数 + 原因分布）、
        seg_points（各点类型命中根数）、config（当前口径快照）。
        """
        diag = getattr(self, "_diag", None) or {}
        n = int(window if window is not None else
                getattr(self, "_diag_cap", 500) or 500)
        dts = list(diag)[-n:]
        out: dict = {
            "bars": len(dts),
            "bi_div": {"active": 0, "reasons": {}},
            "seg_div": {"active": 0, "reasons": {}},
            "seg_points": {},
            "config": {
                "BI_ENGINE": getattr(config, "BI_ENGINE", "czsc"),
                "SEG_MODE": getattr(config, "SEG_MODE", "feature_seq"),
                "seg_mode_custom": str(
                    getattr(config, "SEG_MODE", "feature_seq")) != "feature_seq",
                "TREND_CRITERION": getattr(config, "TREND_CRITERION", "ggdd"),
                "SEG_SEG_BREAK_USE_GGDD": getattr(
                    config, "SEG_SEG_BREAK_USE_GGDD", True),
                "SEG_SEG_REF_ALL_DIRS": getattr(
                    config, "SEG_SEG_REF_ALL_DIRS", True),
                "BI_ZS_UPGRADE_AT": getattr(config, "BI_ZS_UPGRADE_AT", 0),
                "PREREQ_LOOSE_DIV": getattr(config, "PREREQ_LOOSE_DIV", False),
            },
        }
        for dt in dts:
            rec = diag.get(dt) or {}
            for key, bucket in (("bi_div", out["bi_div"]),
                                ("seg_div", out["seg_div"])):
                val = rec.get(key)
                if not val:
                    continue
                if val == "active":          # 结论=成立（不是否证原因，不参与归类）
                    bucket["active"] += 1
                    continue
                reasons = bucket["reasons"]
                # 兼容两种存法：调用方已归类（"blocked:trend_gate"）或存原始 message
                cat = (val.split(":", 1)[1] if val.startswith("blocked:")
                       else _reason_category(val))
                if cat not in _CATEGORY_NAMES:
                    cat = "other"
                reasons[cat] = reasons.get(cat, 0) + 1
            for ptype in rec.get("seg_point") or ():
                pts = out["seg_points"]
                pts[ptype] = pts.get(ptype, 0) + 1
        return out

    def snapshot_structures(self) -> dict:
        """一次持锁取回当前缠论结构的**浅拷贝列表**（绘图/面板用）。

        锁内只做取引用 + `list(...)`，不做任何计算：调用方拿到的是同一批 BI/ZS
        活对象（CZSC 是有状态 Rust 对象，深拷贝既做不到也没必要），但保证
        「这一批笔/中枢/分型属于同一根K线」，不会读到 update() 改到一半的混合态。
        """
        with self._struct_guard():
            return {
                "bars": len(self.bars),
                "last_dt": self._last_dt,
                "bi_list": list(self.bi_list),
                "zs_list": list(self.zs_list),
                "valid_zs_list": list(self.valid_zs_list),
                "fx_list": list(self.analyzer.fx_list),
                # 段体系（P2，2026-09-18）：走缓存（首访重算后零成本）；
                # SYS_SEGMENT_ENABLED=0 时为空列表，快照结构不变。
                "seg_list": list(self.seg_list),
                "seg_zs_list": list(self.seg_zs_list),
            }

    # ------------------------------------------------------------ 更新
    @property
    def last_dt(self) -> datetime:
        with self._struct_guard():
            return self._last_dt

    def _note_bar_gap(self, prev_dt: datetime, dt: datetime) -> None:
        """记录一次 K 线时序缺口（验收 F4，**只观测不改行为**）。

        背景：引擎只做 `dt <= _last_dt` 单调守卫，**从不校验 dt 是否正好差一个周期**。
        断流/限流/交易所缺推时，缺的那几根就永久消失，后续K线被拼成"相邻周期"——
        笔/段/MACD 因此建立在错误的时间轴上，而系统表面完全正常（无声失败）。
        本方法只累计计数与最近一次缺口，供对账日志与面板观察；对账补齐
        （`main.reconcile`）与全量重建（`RESYNC_REBUILD_MULTIPLIER`）仍是修复缺口的手段。

        1M 周期的 `interval_seconds` 是 30 天近似值（`intervals.py:29-32`），
        故月线不做缺口判定（避免误报）。
        """
        if not bool(getattr(config, "DATA_GAP_DETECT", True)):
            return
        try:
            from intervals import interval_seconds
            ivs = interval_seconds(self.interval)
        except Exception as exc:  # noqa: BLE001
            # O-1（2026-10-02）：原先是静默 `ivs = 0.0`，缺口检测就此**永久关闭**
            # 且无任何痕迹 —— 表现为"图上缺了一整段 K 线却没人知道"。
            logger.warning("取周期秒数失败，本轮跳过缺口检测（%s）: %s",
                           self.interval, exc)
            ivs = 0.0
        if not ivs or self.interval == "1M":
            return
        delta = (dt - prev_dt).total_seconds()
        # 容差 5%：允许交易所时间戳抖动 / 夏令时类偏移，只报真正的缺周期。
        missing = round(delta / ivs) - 1
        if missing <= 0:
            return
        self.gap_count += 1
        self.gap_missing_bars += missing
        self.last_gap = {"prev_dt": prev_dt, "dt": dt, "missing": missing}
        _min = int(getattr(config, "DATA_GAP_LOG_MIN_BARS", 1) or 1)
        _msg = ("K线时序缺口：%s %s 由 %s → %s，缺 %d 根"
                "（后续结构基于拼接后的时间轴，建议核对断流/对账）")
        if missing >= _min:
            logger.warning(_msg, self.symbol, self.interval, prev_dt, dt, missing)
        else:
            logger.debug(_msg, self.symbol, self.interval, prev_dt, dt, missing)

    def update(self, bar: RawBar) -> bool:
        """增量更新。重复或回退的K线一律丢弃，返回是否真正更新。

        P0-2：整个改写过程持结构锁——`bars`/`_last_dt`/MACD 映射/`analyzer`/两个
        缓存是一个整体，读侧必须要么看到更新前、要么看到更新后，不能看到中间态。
        锁内只做纯计算（`fetch_klines` 等网络 I/O 都在调用方锁外完成）。
        """
        with self._struct_guard():
            if bar.dt <= self._last_dt:
                logger.debug("丢弃重复/回退K线: %s (最后: %s)", bar.dt, self._last_dt)
                return False

            # ---- 时序缺口检测（验收 F4，2026-09-29；**纯可观测性，不改判定行为**）----
            # 此前引擎完全不校验 dt 连续性：断流期间缺的那几根永远补不回来，后面来的
            # K线被静默拼成"相邻周期"，于是笔/段/MACD 全部建立在**错误的时间轴**上，
            # 而系统表面看一切正常。这里只记日志 + 累计计数，供对账/面板观察。
            if self._last_dt is not None:
                self._note_bar_gap(self._last_dt, bar.dt)

            self.bars.append(bar)
            self._last_dt = bar.dt

            # P2-5 + M1（2026-09-10 Review）：**先增量补算 MACD，再裁剪 self.bars**。
            # analyzer（CZSC，内部无法裁剪）仍持有全部K线，笔的 raw_bars 会引用被裁掉的
            # bar；MACD 映射按 dt 只增不删，故裁剪后旧 dt 仍能被 bi_macd_area() 取到。
            #
            # ⚠️ 旧实现在这里调 _ensure_macd(remember=trimmed)，而 _ensure_macd 只要
            # remember 非空就走**全量**分支：① 每根新K线 O(n) 重算，P1-6 的 O(1) 增量
            # 优化在长期运行（bars 达 MAX_BARS）后被彻底绕过；② 全量分支用 state=None
            # 冷启动，把最老约 MACD_WARMUP 根的 MACD 覆盖成"以被裁K线为序列起点"的值，
            # 与真实历史 EMA 不一致（静默漂移）。改为「先补算后裁剪」后两个问题一并消除。
            if len(self.bars) > config.MAX_BARS:
                overflow = len(self.bars) - config.MAX_BARS
                self._ensure_macd()
                self.bars = self.bars[overflow:]
                # _ensure_macd 已按裁剪前的长度记账，这里同步为裁剪后的长度
                self._macd_len = len(self.bars)
                self._macd_trimmed += overflow

            self.analyzer.update(bar)
            # S3：自研笔管线走**增量 append**（管线自持全历史，与 analyzer 同口径；
            #     所以**在裁剪之外**调用，不受 MAX_BARS 影响）。
            _pipe = getattr(self, "_bi_pipe", None)
            if _pipe is not None:
                _pipe.append([bar])
            # S_c/P3：新K线改变笔/中枢结构，失效结构属性缓存，下次访问重算
            self._valid_zs_cache = None
            # 自研笔中枢同样失效（键其实已变，这里显式清掉以免持有旧对象）
            self._bi_zs_cache = None
            # 段体系三级缓存一并失效（P2，2026-09-18）
            self._seg_cache = None
            self._seg_zs_cache = None
            self._high_zs_layers_cache = None
            self._seg_div_cache = None
            self._seg_bp_cache = {}
            return True

    @property
    def current_price(self) -> float:
        with self._struct_guard():
            return float(self.bars[-1].close)

    # ------------------------------------------------------------ 结构
    def _refined_bis(self):
        """自研三层笔系统的产出（`config.BI_ENGINE == "refined"` 时使用）。

        口径：`docs/00-规范与口径/自研笔系统_三层递进逻辑规范_2026-09-26.md`（P0–P7）。
        **唯一真相源 = `self._bi_pipe.bis`**（不再有 `(K线根数, 末根时间)` 缓存键
        —— 管线自己就是增量状态，`update()` 直接喂它）。

        ## 增量（S3，2026-09-26）
        走 `bi_pipeline.BiPipeline`：**L1 包含处理 + L2 分型识别 增量，L2 筛选 + L3 连笔 全量重跑**。
        实测 5000 根：全量重算 29.9ms → 增量 **p50 1.1ms / p99 2.5ms**（L1 独占 26ms，是唯一真瓶颈）。
        不全增量的理由见 `bi_pipeline` 模块头（后两层合计 2ms，抵不上重写两个回溯状态机的风险）。

        ⚠️ **窗口口径**：管线持有**全部历史K线**，与 czsc 的 `analyzer`（不裁剪）一致；
        改造前的 refined 用的是被 `MAX_BARS` 裁剪过的窗口。详见 `bi_pipeline` 模块头。
        因此这里**读 `pipe.bis`，不再传 `self.bars`** —— 新K线由 `update()` 用 `append()` 喂入。
        """
        with self._struct_guard():
            pipe = getattr(self, "_bi_pipe", None)
            if pipe is None:
                from bi_pipeline import BiPipeline  # 局部导入：czsc 模式下不加载
                pipe = self._bi_pipe = BiPipeline()
                pipe.build(self.bars)
            return pipe.bis

    def _invalidate_bi_dependent_caches(self) -> None:
        """失效**所有依赖笔**的结构缓存（段 / 段中枢 / 高级别 / 段背驰 / 段买卖点 / 笔中枢 / 片区）。

        ⚠️ 切换笔引擎时必须调用 —— 否则段与中枢会继续用**旧笔**算出的缓存，
        而 `bi_list` 已经是新口径 ⇒ 出现"笔是新笔、段是旧段"的静默不一致。

        注：`_bi_pipe` **不在**失效清单里 —— 它与 `BI_ENGINE` 无关（无论当前用哪套笔，
        管线都在增量维护自研笔），且 `update()` 会持续喂它，因此永远是当前的。
        """
        for name in ("_bi_zs_cache", "_bi_zs_key",
                     "_valid_zs_cache", "_seg_cache", "_seg_zs_cache",
                     "_high_zs_layers_cache", "_seg_div_cache", "_seg_bp_cache",
                     "_seg_area_cache"):
            with contextlib.suppress(Exception):   # 兼容 __new__ 直接构造的测试引擎
                setattr(self, name, None)
        # 段一类点的「按中枢登记表」同样依赖段划分 ⇒ 换笔引擎必须清空
        # （2026-10-02 审查 C-7 的同源项：`_seg1_state` / `_seg1_by_zs` 键含
        #  `start_dt`，跨口径残留会让二类前提门按旧结构误判）。`_seg1_state` 另有
        # 池化语义，这里一并清；两处都是 dict，用 clear 而非置 None（保持类型）。
        for _name in ("_seg1_state", "_seg1_by_zs", "_seg2_state"):
            with contextlib.suppress(Exception):
                _d = getattr(self, _name, None)
                if isinstance(_d, dict):
                    _d.clear()

    def set_bi_engine(self, mode: str) -> str:
        """切换笔引擎（`czsc` / `refined`）并失效依赖笔的缓存。返回切换后的值。

        ⚠️ 生产环境的切换方式是**改 `.env` 的 `BI_ENGINE` + 重启**（该配置来自环境变量，
        进程级生效），重启后缓存天然是新的。本方法供**测试与热切换**使用。
        """
        mode = (mode or "").strip().lower()
        if mode not in ("czsc", "refined"):
            raise ValueError(f"非法 BI_ENGINE: {mode!r}（只允许 'czsc' / 'refined'）")
        config.BI_ENGINE = mode
        self._invalidate_bi_dependent_caches()
        return mode

    @property
    def bi_list(self):
        """笔列表。**由 `config.BI_ENGINE` 决定来源**（czsc / 自研）—— 回退开关的唯一入口。

        · `"czsc"`（默认）：czsc 1.0.1 的 `bi_list`，与改造前**完全一致**；
        · `"refined"`：自研三层笔系统。
        两者对象都满足下游的鸭子类型契约（`direction/high/low/sdt/edt/fx_a/fx_b/raw_bars/length`）。
        """
        with self._struct_guard():
            if getattr(config, "BI_ENGINE", "czsc") == "refined":
                return self._refined_bis()
            return self.analyzer.bi_list

    @property
    def zs_list(self):
        """笔中枢列表。**与 `bi_list` 同源** —— 由当前选用的笔算出，消除口径双轨。

        S2（2026-09-26）**已完成**。原计划"复用 czsc 的 `get_zs_seq` 对自研笔算中枢"
        不成立：`czsc._native.get_zs_seq` 有 pyo3 类型检查，喂自研 Bi 直接
        `TypeError: 'Bi' object is not an instance of 'BI'`。

        解法 = **S2-B 自研中枢 `bi_zs.build_zs`**，它是 czsc `get_zs_seq` 的逐行等价移植
        （源码：`crates/czsc-core/src/analyze/utils.rs` + `objects/zs.rs`）。
        对拍证据 `scripts/probe_zs_cmp.py`：同一份 czsc 笔 → **50/50 条中枢，
        逐字段（起止笔/成员数/zg/zd/zz/gg/dd）+ 逐笔归属全部一致**。

        · `BI_ENGINE == "czsc"`（默认）→ 直接用 `analyzer.zs_list`（与改造前逐字节一致）；
        · `BI_ENGINE == "refined"` → `bi_zs.build_zs(self.bi_list)`，即**用自研笔算中枢**。
        两条分支共用**同一套中枢划分语义**，下游（笔级背驰/买卖点/趋势链）
        的阈值无需重标定，只有输入笔的口径变了。
        """
        with self._struct_guard():
            if getattr(config, "BI_ENGINE", "czsc") == "refined":
                return self._zs_from_bis()
            return self.analyzer.zs_list

    def _zs_from_bis(self):
        """用**当前 `bi_list`** 构建笔中枢（自研中枢算法），带缓存。

        ⚠️ **必须复刻 czsc 的末笔裁切**（2026-09-26 读 czsc 源码发现的口径不一致）：
            · `CZSC.bi_list`      = `self.bi_list.to_vec()`               ← **原始**笔列表
            · `CZSC.zs_list`      = `get_zs_seq(get_finished_bis())`     ← **已确认**笔列表
            · `get_finished_bis()`：`bars_ubi.len() < 5` 时 `bi_list[..len-1]`
        ⇒ czsc 自己就有「笔列表含未确认末笔、中枢不含」的不对称。若此处直接喂全量笔，
        自研模式的末中枢会比 czsc 多吸收一根笔（1600 夹具实测：11 笔 vs 12 笔）。
        故用**同一个判据**（`len(analyzer.bars_ubi) < 5`，该值只依赖原始K线，与笔引擎无关），
        保证两种模式的中枢口径严格一致。

        缓存键 = `(笔数, 末笔终点时间)`。`update()` 会把 `_bi_zs_cache` 置 None。
        """
        bis = list(self.bi_list)
        if bis and len(self.analyzer.bars_ubi) < 5:
            bis = bis[:-1]                      # 末笔未确认 → 不参与中枢（对齐 czsc）
        key = (len(bis), bis[-1].edt if bis else None,
               int(getattr(config, "BI_ZS_UPGRADE_AT", 0) or 0),
               int(getattr(config, "BI_ZS_MAX_EXTEND", 0) or 0))
        cache = getattr(self, "_bi_zs_cache", None)
        if cache is not None and getattr(self, "_bi_zs_key", None) == key:
            return cache
        # task-14：笔中枢延伸上限 / 9 段升级（默认 config.BI_ZS_UPGRADE_AT=9）。
        # BI_ZS_UPGRADE_AT=0 时与修复前「czsc 逐行等价」口径完全一致（可一键回退）。
        _upgrade_at = int(getattr(config, "BI_ZS_UPGRADE_AT", 0) or 0)
        _max_extend = int(getattr(config, "BI_ZS_MAX_EXTEND", 0) or 0)
        zss = bi_zs.build_zs(bis, upgrade_at=_upgrade_at,
                             max_extend=_max_extend or None)
        self._bi_zs_cache = zss
        self._bi_zs_key = key
        return zss

    @property
    def valid_zs_list(self):
        """只保留已成型的中枢（至少包含 MIN_ZS_BI_COUNT 笔）。

        S_c/P3：结果缓存到 _valid_zs_cache（update() 喂新K线时失效）。
        getattr 兜底兼容 tests 用 __new__ 直接构造（不经 __init__）的引擎。

        ⚠️ P0-2：「重算 + 写回缓存」必须与 update() 互斥。旧实现裸奔时存在这样
        一条坏时序：读侧先拿 `zs_list`（旧 analyzer）→ WS 线程 update() 完成并把
        缓存置 None → 读侧随后才重算写回 → **失效被吃掉**，此后若干根K线一直在
        过期中枢上判背驰/买卖点。持锁后这类"用新缓存装旧结构"不再可能。
        """
        with self._struct_guard():
            cache = getattr(self, "_valid_zs_cache", None)
            if cache is None:
                cache = [z for z in self.zs_list
                         if len(z.bis) >= config.MIN_ZS_BI_COUNT]
                self._valid_zs_cache = cache
            return cache

    @property
    def zs_directions(self) -> list[str]:
        """各有效中枢的方向（依据内部构造 = 第一笔方向）。

        返回 ['up', 'down', ...]：'up'=上涨中枢，'down'=下跌中枢。
        ⚠️ 这是**中枢内部构造**方向，与"趋势移动方向"（依次上移/下移）是两个独立
        维度——下跌趋势常由「上涨中枢依次下移」构成，勿据此直接判断趋势方向。
        """
        with self._struct_guard():
            return [
                "up" if self._zs_direction(z) == Direction.Up else "down"
                for z in self.valid_zs_list
            ]

    @property
    def fx_list(self) -> list:
        """分型列表（czsc 已在合成K线时完成包含关系处理，这里直接透出）。

        每个 FX 有 `mark`（Mark.G=顶分型 / Mark.D=底分型）、`fx`（分型价）、
        `dt`（分型时间）。

        ⚠️ 坑：czsc 1.0.1 的 `Mark` 是 Rust 原生枚举（`repr` 为 `Mark.D`/`Mark.G`），
        **不是**中文字符串。它和 `Direction`（中文 str 枚举）不是同一套实现，
        因此不能按 `fx.mark == '顶分型'` 比较，必须用 `fx.mark == Mark.D` 对象比较。
        语义实测确认：Mark.D=底分型（恒为向上笔的起点）、Mark.G=顶分型。
        """
        with self._struct_guard():
            return self.analyzer.fx_list

    def fractals(self, lookback: int | None = None) -> list[dict]:
        """结构化分型列表，供图表绘制：[{dt, price, kind(top/bot)}, ...]。

        lookback: 只保留最近 N 根K线之后出现的分型；None 表示全部。

        P0-2：`self.bars` 与 `fx_list` 必须同一持锁周期内取——update() 触到
        MAX_BARS 会把 bars 换成切片，裸奔时这里可能拿旧 fx_list 配新 bars 算 cutoff。
        """
        with self._struct_guard():
            out: list[dict] = []
            n = len(self.bars)
            start = 0 if lookback is None else max(0, n - lookback)
            cutoff_dt = self.bars[start].dt if n and start < n else None
            for fx in self.analyzer.fx_list:
                # Mark 是原生枚举，必须对象比较（写成字符串会静默全部落空）
                if fx.mark == Mark.G:
                    kind = "top"
                elif fx.mark == Mark.D:
                    kind = "bot"
                else:
                    continue
                if cutoff_dt is not None and fx.dt < cutoff_dt:
                    continue
                out.append({
                    "dt": fx.dt,
                    "price": float(fx.fx),
                    "kind": kind,
                })
            return out

    # ------------------------------------------------------------ MACD
    def _ensure_macd(self) -> None:
        """持结构锁地保证 MACD 映射覆盖当前全部 bar（真正逻辑见 _ensure_macd_locked）。

        P0-2：本函数会**改写** `_macd_map`/`_dif_map`/`_macd_state`/`_macd_len`，
        所以它不只是"读侧顺便算一下"——心跳线程经 `macd_series()`/`dif_series()`/
        `zone_divergence()` 走到这里时，与 WS 线程 `update()` 里的补算是**写-写**
        竞争（增量状态 `_macd_state` 一旦被交错推进，MACD 柱就会静默漂移）。
        update() 等已持锁的调用方走到这里是同线程重入，不产生额外开销。
        """
        with self._struct_guard():
            self._ensure_macd_locked()

    def _ensure_macd_locked(self) -> None:
        """保证 MACD 映射覆盖当前全部 bar（增量 O(Δn)，仅首次全量冷启动）。

        ⚠️ 调用方必须已持有 `_struct_guard()`（内部函数，勿直接调）。

        ⚠️ 2026-09-10 Review M1：本函数**已移除** `remember` 参数。
        旧签名 `_ensure_macd(remember=被裁K线)` 会导致：
          ① 只要 remember 非空就跳过增量分支、走 O(n) 全量重算 —— 长期运行
             （bars 达到 MAX_BARS 后每根新K线都裁剪）时增量优化被完全绕过；
          ② 全量分支用 `_macd_step(state=None)` **冷启动**，把序列起点重置为被裁
             K线，使最老约 MACD_WARMUP 根的 MACD 被覆盖成不同值（静默漂移）。
        正确做法见 `update()`：先补算（此时旧K线仍在 self.bars 里，增量状态连续），
        再裁剪；映射按 dt 只增不删，裁剪后旧 dt 依然可取。
        """
        if self._macd_len == len(self.bars) and self._macd_map is not None:
            return

        # ---- 增量路径（P1-6）：只算 dt 晚于已知末尾的新K线 ----
        if self._macd_map is not None and self._macd_state is not None:
            tail_dt = self._macd_tail_dt
            if tail_dt is None:
                tail_dt = max(self._macd_map) if self._macd_map else None
            if tail_dt is not None:
                # 新K线只会出现在序列尾部（时间升序）：从尾部反向收集增量，
                # O(Δn)；旧实现的整表正向过滤在逐根回放/长期监控下是热点。
                new_bars = []
                for b in reversed(self.bars):
                    if b.dt <= tail_dt:
                        break
                    new_bars.append(b)
                new_bars.reverse()
                if not new_bars:
                    # 只是被裁剪了旧K线：映射不变，仅同步长度
                    self._macd_len = len(self.bars)
                    return
                hists, difs, state = _macd_step([b.close for b in new_bars],
                                                self._macd_state)
                if self._dif_map is None:
                    self._dif_map = {}
                for b, h, dv in zip(new_bars, hists, difs, strict=False):
                    self._macd_map[b.dt] = float(h)
                    self._dif_map[b.dt] = float(dv)
                self._macd_state = state
                self._macd_len = len(self.bars)
                self._macd_tail_dt = new_bars[-1].dt
                self._cap_macd_map()
                return

        # ---- 全量路径：仅首次冷启动（映射或状态尚未建立） ----
        if not self.bars:
            return
        hists, difs, state = _macd_step([b.close for b in self.bars], None)
        computed = {b.dt: float(h)
                    for b, h in zip(self.bars, hists, strict=False)}
        computed_dif = {b.dt: float(dv)
                        for b, dv in zip(self.bars, difs, strict=False)}
        if self._macd_map is None:
            self._macd_map = computed
        else:
            # 防御性合并：正常走不到这里（映射为空才会进全量分支），
            # 保留合并语义以免万一映射里还留着已裁掉的旧 dt 被误清。
            self._macd_map.update(computed)
        if self._dif_map is None:
            self._dif_map = computed_dif
        else:
            self._dif_map.update(computed_dif)
        self._macd_state = state
        self._macd_len = len(self.bars)
        self._macd_tail_dt = self.bars[-1].dt
        self._cap_macd_map()

    def _cap_macd_map(self) -> None:
        """有界化：最多保留 2×MAX_BARS 个条目，防止长期运行内存无上限增长。

        O-4（2026-10-02）：原先 `sorted(self._macd_map)[-cap:]` **每次超限都要全量
        排序**（O(n log n)）+ 建一个 set + 重建两个 dict。实测 2.5ms/根 —— 在
        5000 根深度下这是纯浪费。
        `_macd_map` 的键是**按 K 线顺序插入**的（`_ensure_macd` 逐根 push），
        dict 保插入序 ⇒ 直接取末尾 `cap` 个即可，等价于"保留最近的"，且是 O(n)。
        ⚠️ 若将来出现乱序写入，这里必须改回排序 —— `tests/test_macd_map_cap.py`
        锁了「插入序 == 时间序」这个前提。
        """
        assert self._macd_map is not None
        cap = max(config.MAX_BARS * config.ENGINE_MACD_MAP_FACTOR,
                  config.ENGINE_MACD_MAP_MIN)
        if len(self._macd_map) <= cap:
            return
        keep = list(self._macd_map)[-cap:]
        self._macd_map = {k: self._macd_map[k] for k in keep}
        if self._dif_map is not None:
            self._dif_map = {k: self._dif_map[k] for k in keep if k in self._dif_map}

    def macd_series(self):
        """返回 (时间列表, MACD柱列表)，供图表绘制副图。

        P0-2：`_ensure_macd()`（可能改写映射）与「按当前 bars 取 dt 列表」两步必须
        在同一持锁周期内完成，否则 update() 夹在中间推进/裁剪时 dts 与映射会错位。
        """
        with self._struct_guard():
            self._ensure_macd()
            dts = [b.dt for b in self.bars]
            assert self._macd_map is not None
            return dts, [self._macd_map.get(d) for d in dts]

    def dif_series(self):
        """返回 (时间列表, DIF 列表)，供片区级 DIF 背离引擎与副图 DIF 线绘制。"""
        with self._struct_guard():
            self._ensure_macd()
            dts = [b.dt for b in self.bars]
            assert self._dif_map is not None
            return dts, [self._dif_map.get(d) for d in dts]

    def seg_macd_area(self, seg) -> tuple[float, int]:
        """段「与段方向相同的 MACD 柱面积绝对值之和」。返回 (面积, 参与根数)。

        用于第 39 课「Ai 与 Ai+2 比较力度」的看图标注
        （原文：「用**盘整背驰**的方法决定买卖点」，盘整背驰的力度判据即 MACD 面积，
        见第 24 / 27 课；口径与 `bi_macd_area` 一致：只统计同向柱，反向柱不计入）。

        实现：把段覆盖的所有笔的 `raw_bars` 拼起来，按段方向累加同向柱。
        ⚠️ 不能简单把成员笔的 `bi_macd_area` 相加 —— 每笔按**自身**方向取柱，
        反向笔会把力气算到反方向去，与「整段的力度」不符。
        """
        with self._struct_guard():
            self._ensure_macd()
            assert self._macd_map is not None
            is_up = str(getattr(seg, "direction", "")).lower() in ("up", "向上", "上涨")
            total = 0.0
            count = 0
            missed = 0
            i0, i1 = seg.bi_indices
            bis = self.bi_list
            for k in range(i0, min(i1 + 1, len(bis))):
                for bar in getattr(bis[k], "raw_bars", ()) or ():
                    h = self._macd_map.get(bar.dt)
                    if h is None:
                        missed += 1
                        continue
                    c = _macd_same_dir(h, is_up)
                    if c:
                        total += c
                        count += 1
            if missed:
                logger.warning("段MACD面积不完整：段 bi[%d,%d] 有 %d 根取不到 MACD",
                               i0, i1, missed)
            return total, count

    def bi_macd_area(self, bi) -> tuple[float, int]:
        """计算某笔「与段方向相同的 MACD 柱面积绝对值之和」。返回 (面积, 参与根数)。

        口径（2026-09-10 需求明确**固定**，不再受 config.AREA_MODE 影响）：
          - 上涨段（Direction.Up）  ：只统计红柱（hist > 0），取绝对值累加；
          - 下跌段（Direction.Down）：只统计绿柱（hist < 0），取绝对值累加。
        与段方向相反的柱一律不计入，避免反向柱稀释力度衡量。

        P0-2：`_ensure_macd()` 与遍历 `self._macd_map` 必须同一持锁周期——映射被
        `_cap_macd_map()` 整体替换后，旧引用取不到新值，会让面积静默低估、
        ratio 偏小，故障方向是「更爱报假背驰」（即下面 M3 告警的那条路径）。
        """
        with self._struct_guard():
            self._ensure_macd()
            assert self._macd_map is not None
            is_up = bi.direction == Direction.Up

            total = 0.0
            count = 0
            missed = 0
            for bar in bi.raw_bars:
                h = self._macd_map.get(bar.dt)
                if h is None:
                    missed += 1
                    continue
                # O-6：同向柱判据收敛到 `_macd_same_dir`（原为逐字复制的 4 份之一）
                _c = _macd_same_dir(h, is_up)
                if _c:
                    total += _c
                    count += 1

        # M3（2026-09-10 Review）：缺失会**低估**面积。而面积偏小会让
        # ratio = area_out / area_in 更容易跌破 DIV_AREA_RATIO —— 也就是说
        # 这个静默分支的故障方向是「更爱报假背驰」，必须显式告警而非 continue 了事。
        if missed:
            logger.warning(
                "MACD面积不完整：笔 %s~%s 有 %d/%d 根K线取不到 MACD 值"
                "（映射未覆盖，可能已被 _cap_macd_map 淘汰或裁剪过快），"
                "面积 %.4f 被低估，可能产生假背驰",
                getattr(bi, "sdt", "?"), getattr(bi, "edt", "?"),
                missed, len(bi.raw_bars), total,
            )
        return total, count

    def _bi_bar_deltas(self, bi) -> list[float]:
        """段内每根K线「与段方向相同」的 MACD 增量（绝对值）序列，按时间序。

        用于背驰段期间的**力度递减观测**：若段内单根同向增量已从峰值回落
        （deltas[-1] < 此前峰值），说明离开段动能在衰减 —— 这是一买的触发依据。
        与 bi_macd_area 同口径：上涨段只取红柱、下跌段只取绿柱，均取绝对值。
        P0-2：与 bi_macd_area 同理，取映射 + 遍历持同一把结构锁。
        """
        with self._struct_guard():
            self._ensure_macd()
            macd_map = self._macd_map or {}
            is_up = bi.direction == Direction.Up
            deltas: list[float] = []
            missed = 0
            for bar in bi.raw_bars:
                h = macd_map.get(bar.dt)
                if h is None:
                    # P2-11（2026-09-17 审计修复）：旧实现对缺值**完全静默**，
                    # 与上面的 bi_macd_area 不对称（那处会计数并记日志）。
                    # 结果是"力度递减"判定在 MACD 缺失时悄悄少算几根，
                    # 一买触发条件因此偏松/偏紧却无从察觉。这里补齐可观测性。
                    missed += 1
                    continue
                _c = _macd_same_dir(h, is_up)
                if _c:
                    deltas.append(_c)
            if missed:
                logger.warning(
                    "_bi_bar_deltas：%s 段有 %d/%d 根K线缺 MACD 值，"
                    "力度递减判定基于不完整样本", bi.direction, missed,
                    len(bi.raw_bars))
            return deltas

    # ------------------------------------------------------------ 线段体系桥接（P2-P4，2026-09-18）
    # 判定逻辑在纯函数模块 segment / segment_zs / segment_divergence（可脱网单测），
    # 引擎只做「门控 + 缓存 + 锁」，镜像 valid_zs_list / _zone_cache 的分层。
    # 门控（方案第二部分）：SYS_SEGMENT_ENABLED=0（默认）→ 不计算零开销；
    # SYS_CHANLUN_ENABLED=0 → 段体系级联停用（依赖笔结构，不改用户配置）。
    @property
    def seg_list(self) -> list:
        """线段列表（65/67/404 课）。末段 confirmed=False（404 后验）。

        结果缓存到 _seg_cache（update() 失效）；取用时才读 config 开关，
        测试可 monkeypatch、运维改 .env 重启即生效（同 ENGINE_LOCK 模式）。
        """
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            return []
        if not getattr(config, "SYS_CHANLUN_ENABLED", True):
            return []
        with self._struct_guard():
            cache = getattr(self, "_seg_cache", None)
            if cache is None:
                # ---- 段端点口径（2026-09-27）：tail = 末笔（虚拟笔）终点 = 段的终点 ----
                # 与 `SEG_ANCHOR_EXTREME`（把端点钳到段内极值）**互斥**：同为真时按 tail
                # 处理并告警，避免两个开关打架产生"半新半旧"的端点。
                _end_tail = bool(config.seg_end_at_tail())
                _anchor = bool(getattr(config, "SEG_ANCHOR_EXTREME", False))
                if _anchor and _end_tail:
                    logger.warning(
                        "SEG_ANCHOR_EXTREME=1 与 SEG_ENDPOINT_MODE=tail 互斥，"
                        "已按 tail 处理（段端点 = 末笔/虚拟笔终点）；"
                        "如需极值端点请设 SEG_ENDPOINT_MODE=extreme")
                    _anchor = False
                # ---- 时间分层（2026-12-12 用户拍板）：确认段 strict + 虚拟段 race ----
                # 仅在「无显式 seg_mode/seg_strict 覆盖」时生效（覆盖用于 A/B 对拍，
                # 分层是生产口径）。分层时确认段正确（strict 特征序列）、虚拟段及时
                # （race 三笔成段 + anchor_extreme 钳极值）。
                _layered = (self._seg_layered_override
                            if self._seg_layered_override is not None
                            else bool(getattr(config, "SEG_LAYERED", False)))
                _layered = (_layered
                            and self._seg_mode_override is None
                            and self._seg_strict_override is None)
                if _layered:
                    cache = segment.derive_layered(
                        list(self.bi_list),
                        min_bi=int(getattr(config, "SEG_MIN_BI", 3)),
                        end_at_tail=_end_tail,
                    )
                else:
                    cache = segment.derive_segments(
                        list(self.bi_list),
                        min_bi=int(getattr(config, "SEG_MIN_BI", 3)),
                        anchor_extreme=_anchor,
                        mode=(self._seg_mode_override
                              or str(getattr(config, "SEG_MODE", "feature_seq"))),
                        end_at_tail=_end_tail,
                        strict_fx=self._seg_strict_override,
                    )
                # 尾巴极值（2026-09-22 窗口/点分层）：活段的「结构端点之后、尚未
                # 成笔」的行情极值。仅在缓存重建时算一次（尾部倒扫，代价极小），
                # 写入独立字段，不动 bi_indices/end_px/end_dt 的笔对齐语义。
                segment.annotate_tail_extreme(cache[-1] if cache else None,
                                              self.bars)
                self._seg_cache = cache
            return cache

    @property
    def seg_zs_list(self) -> list:
        """段中枢列表（17-20 课；含延伸与扩展合并）。

        ⚠️ **成员范围由开关决定，不是"仅用已确认段"**（2026-10-01 更正：原 docstring
        如此写，与实现不符）：`allow_tentative = SEG_TENTATIVE_ENABLED`
        —— **生产 `.env` 为 1 ⇒ 末段虚线段也参与成枢**，含虚段的中枢会被标 `tentative`。
        段数门槛另由 `SEG_ZS_MIN_SEG`（≥3，硬校验）与 `SEG_ZS_REQUIRE_ENTER`
        （进入段 a 须存在且与箱体有交集）共同约束。
        """
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            return []
        if not getattr(config, "SYS_CHANLUN_ENABLED", True):
            return []
        with self._struct_guard():
            cache = getattr(self, "_seg_zs_cache", None)
            if cache is None:
                _common = dict(
                    min_seg=int(getattr(config, "SEG_ZS_MIN_SEG", 3)),
                    # 2026-09-18：延伸升级阈值原为 segment_zs 内部常量（不可调），
                    # 上提到 config.SEG_ZS_UPGRADE_AT（默认 9，行为不变）。
                    upgrade_at=int(getattr(config, "SEG_ZS_UPGRADE_AT",
                                           segment_zs.UPGRADE_SEG_COUNT)),
                    mark_expanded=True,
                    # 成立条件（2026-09-22 用户口径定稿）：**进入段 + 连续三段重叠区**；
                    # 离开段**不参与成立判定**（它只是后置标签 + 可选的筛选开关）。
                    require_enter=bool(getattr(
                        config, "SEG_ZS_REQUIRE_ENTER", True)),
                    # 「触及」口径：**恒按段内真极值 [low, high]**。
                    # 原 `SEG_ZS_TOUCH_DRAWN` 开关已于 2026-10-03 删除（用户拍板「废」）：
                    # ① tail 端点档下绘制区间与 [low,high] 恒等 ⇒ 早已是无操作；
                    # ② 离开段口径修订后「既是构成段又是离开段」的矛盾已从结构上消掉
                    #    （离开段必须触及 [zd,zg] 且本身就是最后一根延伸段、必为成员）。
                    # ⚠️ SEG_ENDPOINT_MODE=extreme 回退档下不再回看绘制端点，翻档须重跑对拍。
                    # 虚线段参与成枢（当下模式）：与段背驰/段买卖点同一开关同源；
                    # 含虚线段的中枢会被标 tentative（暂定·可重绘），下游须带暂定身份。
                    allow_tentative=bool(getattr(
                        config, "SEG_TENTATIVE_ENABLED", False)),
                    only_exited=bool(getattr(
                        config, "SEG_ZS_EXITED_ONLY", False)),
                )
                _zs_engine = str(getattr(config, "SEG_ZS_ENGINE", "v2") or "v2").lower()
                if _zs_engine == "v3":
                    # v3（2026-11-15 用户口径，旁路）：初始体→向前找进入段→向后等离开段。
                    # 段使用账本在 v3 内部完成；v2 参数不传入，避免语义混用。
                    cache = segment_zs_v3.derive_segment_zs_v3(
                        self.seg_list,
                        min_seg=int(getattr(config, "SEG_ZS_MIN_SEG", 3)),
                        allow_tentative=bool(getattr(
                            config, "SEG_TENTATIVE_ENABLED", False)),
                        upgrade_at=int(getattr(config, "SEG_ZS_UPGRADE_AT",
                                               segment_zs.UPGRADE_SEG_COUNT)),
                        mark_expanded=True,
                    )
                elif bool(getattr(config, "SEG_ZS_STATE_MACHINE", False)):
                    # 四结构状态机版（2026-09-24 用户口径）：段身份按结局、候选/确认/
                    # 作废链、方向=进入段。canonical_connector/reject_data_edge 在
                    # 状态机下由「离开段兼进入段 + 候选须确认」天然覆盖，不单独传参。
                    # 条件⑤（2026-10-04 用户口径）：进入段必须与本体重叠，否则中枢不成立。
                    cache = segment_zs.derive_segment_zs_v2(
                        self.seg_list,
                        skip_unoverlapped_enter=bool(getattr(
                            config, "SEG_ZS_ENTER_MUST_OVERLAP", True)),
                        **_common)
                else:
                    cache = segment_zs.derive_segment_zs(
                        self.seg_list,   # 锁内重入（RLock）
                        # 「规范共用段」（2026-09-22 用户拍板）：上一离开段 = 下一进入段，
                        # 下一本体从离开段之后起；置 0 回退 k=j 旧行为。
                        canonical_connector=bool(getattr(
                            config, "SEG_ZS_CANONICAL_CONNECTOR", True)),
                        reject_data_edge=bool(getattr(
                            config, "SEG_ZS_REJECT_DATA_EDGE", True)),
                        **_common,
                    )
                self._seg_zs_cache = cache
            return cache

    @property
    def _high_zs_layers(self) -> dict:
        """分层高级别中枢 {2: [...], 3: [...]}（2026-09-24 用户裁决「增加第三层」）。

        第 2 层＝级别齐整的高级别单位（升级枢 / 扩张对 / 未升级 run 升格）；
        第 3 层＝由**同级合并**升级而来的更大级别单位；**只到第 3 层**，第 3 层内部允许重叠。
        关闭 `SEG_HIGH_LAYERED` 时退化为单层（第 2 层即旧 `high_level_zs_list`）。
        """
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            return {2: [], 3: []}
        with self._struct_guard():
            cache = getattr(self, "_high_zs_layers_cache", None)
            if cache is None:
                kwargs = dict(
                    # 口径 1：按段触及延伸（巨枢化）。2026-09-23 用户改判默认**关**——开则与
                    # 合并叠加成全域巨枢、高级趋势判定失效；关后高级枢分离、趋势可辨。
                    extend_by_segment=bool(getattr(
                        config, "SEG_HIGH_EXTEND_BY_SEGMENT", False)),
                    # 延伸时箱体是否跟着长大（2026-09-23 用户口径：默认**关**＝箱体形成即锁定）
                    extend_grows_box=bool(getattr(
                        config, "SEG_HIGH_EXTEND_GROWS_BOX", False)),
                    # 扩张对升格（2026-09-24 用户口径）：相邻本级别中枢波动重叠＝扩张 →
                    # 这一对升格为高级别中枢，与 n≥9 升级枢/同级合并枢同权参与高级别判定
                    high_from_expansion=bool(getattr(
                        config, "SEG_HIGH_FROM_EXPANSION", False)),
                    # 同级合并是否取包络（2026-09-24 裁决 B 补充）：同级 → 包络
                    same_level_envelope=bool(getattr(
                        config, "SEG_HIGH_SAME_LEVEL_ENVELOPE", True)),
                    # 口径 2：同级合并 + 升级锚定（默认开）
                    merge_same_level=bool(getattr(
                        config, "SEG_HIGH_MERGE_SAME_LEVEL", True)),
                    # 未升级合并后达此段数即升格为高级枢（与本级别升级阈值同源）
                    upgrade_at=int(getattr(
                        config, "SEG_ZS_UPGRADE_AT",
                        segment_zs.UPGRADE_SEG_COUNT)),
                )
                if bool(getattr(config, "SEG_HIGH_LAYERED", True)):
                    cache = segment_zs.derive_high_zs_layers(
                        self.seg_list, self.seg_zs_list, max_level=3, **kwargs)
                    cache.setdefault(2, [])
                    cache.setdefault(3, [])
                else:
                    cache = {2: segment_zs.derive_high_level_zs(
                        self.seg_list, self.seg_zs_list, **kwargs), 3: []}
                self._high_zs_layers_cache = cache
            return cache

    @property
    def high_level_zs_list(self) -> list:
        """**第 2 层**高级别中枢（级别齐整：升级枢 / 扩张对 / 未升级 run 升格）。

        2026-09-24 起改为「分层」产出：由同级合并升级而来的更大单位不再混在本层，
        而是进入第 3 层（`higher_level_zs_list`）。原级别中枢本体延伸**不受影响**。
        """
        return self._high_zs_layers.get(2, [])

    @property
    def higher_level_zs_list(self) -> list:
        """**第 3 层**中枢（同级合并升级而来；只到第 3 层，层内允许重叠）。"""
        return self._high_zs_layers.get(3, [])

    def high_level_trend(self) -> tuple[int, str | None]:
        """高级别中枢链的同向趋势判定（复用 dd/gg 同向链逻辑）。

        返回 (链长度, 移动方向)：链长度 ≥2 → 高级别趋势；==1 → 高级别盘整。
        移动方向 "up"/"down"/None。
        """
        hzs = self.high_level_zs_list
        return segment_zs.high_level_same_direction_chain(hzs)

    # ================= 走势类型 / 级别 / 多级别共振（2026-09-23 用户需求） =================

    @staticmethod
    def _classify_trend(n_same: int) -> str:
        """同向中枢链长度 → 走势类型（委托 segment_zs 纯判据，单一来源）。"""
        return segment_zs.classify_trend_type(n_same)

    @staticmethod
    def _norm_move(mv) -> str | None:
        """把 czsc Direction 枚举或字符串统一成 "up"/"down"/None。"""
        if mv is None:
            return None
        s = (getattr(mv, "name", None) or str(mv)).lower()
        if "up" in s:
            return "up"
        if "down" in s:
            return "down"
        return None

    def market_state(self) -> dict:
        """当下走势类型快照：**本级别（段中枢）／第 2 层（升级中枢）／第 3 层**各自独立判定。

        级别口径绝不混用中枢——本级别比 `seg_zs_list` 的箱体 [zd,zg]，第 2 层比
        `high_level_zs_list` 的波动区间 [dd,gg]，第 3 层比 `higher_level_zs_list`。
        返回：
          {"base": {...}, "high": {...}, "higher": {...}}
          type ∈ "trend"（≥2）/ "consolidation"（==1）/ "none"（0）；move ∈ up/down/None。
          多级走势类型可同时存在（如「第 3 层上涨趋势 + 本级别下跌趋势」）。
        """
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            e = {"n": 0, "move": None, "type": "none"}
            return {"base": dict(e), "high": dict(e), "higher": dict(e)}
        n_b, mv_b = self._count_same_direction_zs(self.seg_zs_list)
        n_h, mv_h = segment_zs.high_level_same_direction_chain(self.high_level_zs_list)
        n_h3, mv_h3 = segment_zs.high_level_same_direction_chain(
            getattr(self, "higher_level_zs_list", []) or [])
        return {
            "base": {"n": n_b, "move": self._norm_move(mv_b),
                     "type": self._classify_trend(n_b)},
            "high": {"n": n_h, "move": mv_h,
                     "type": self._classify_trend(n_h)},
            # 第 3 层（2026-09-24 用户裁决「让第 3 层也进入判定」）
            "higher": {"n": n_h3, "move": mv_h3,
                       "type": self._classify_trend(n_h3)},
        }

    def _resonance(self, signal_dir: str | None,
                   ms: dict | None = None) -> bool:
        """多级别趋势共振：本级别与高级别**同为趋势、移动方向一致**，且
        **信号自身方向与该方向一致**（顶背驰/卖点=上，底背驰/买点=下）→ True。

        受 config.SEG_RESONANCE_ENABLED 门控（默认开）；段体系关闭时恒 False。
        判据委托 segment_zs.is_multi_level_resonance（纯函数，单一来源）。
        ⚠️ 2026-09-24 用户裁决：**第 2 层无趋势时，用第 3 层的趋势参与共振**
        （开关 `SEG_RESONANCE_USE_L3`，默认开）。
        """
        if not getattr(config, "SEG_RESONANCE_ENABLED", True):
            return False
        ms = ms if ms is not None else self.market_state()
        return segment_zs.is_multi_level_resonance(
            ms["base"], ms["high"], signal_dir,
            higher=ms.get("higher"),
            allow_l3=bool(getattr(config, "SEG_RESONANCE_USE_L3", True)))

    def resonance_level(self, signal_dir: str | None,
                        ms: dict | None = None) -> int | None:
        """共振级别：2＝高级别层共振／3＝第 3 层共振／None＝无共振（供图与推送文案）。"""
        if not getattr(config, "SEG_RESONANCE_ENABLED", True):
            return None
        ms = ms if ms is not None else self.market_state()
        return segment_zs.resonance_level(
            ms["base"], ms["high"], signal_dir,
            higher=ms.get("higher"),
            allow_l3=bool(getattr(config, "SEG_RESONANCE_USE_L3", True)))

    def _seg_window_close(self, closed_at, reason: str) -> None:
        """关闭窗口并写入 history（只高亮背驰段所需的结构身份）。

        调用方已持 _struct_guard（RLock 可重入）。同一窗口只 append 一次。
        """
        with self._struct_guard():
            st = self._seg_window
            if not st.active:
                return
            st.active = False
            st.closed_at = closed_at
            st.close_reason = reason
            st.revision += 1
            if st.opened_at is not None:
                st.history.append({
                    "div_type": st.div_type,
                    "level": st.level,
                    "opened_at": st.opened_at,
                    "closed_at": closed_at,
                    "close_reason": reason,
                    "ratio": st.ratio,
                    "leave_idx": st.leave_idx,
                    "enter_idx": st.enter_idx,
                    "leave_segments": tuple(st.leave_segments or ()),
                })
                st.history = st.history[-5:]

    def _seg_window_negate(self, reason: str) -> None:
        """结构否证 → 关闭段背驰窗口（锁内；幂等：未开启时不做任何事）。"""
        with self._struct_guard():
            if not self._seg_window.active:
                return
            self._seg_window_close(self._last_dt, reason)

    def _seg_window_apply(self, leave, enter,
                          res: segment_divergence.SegmentDivergenceResult) -> None:
        """按本轮裁决更新窗口状态机（开启 / 保持 / 关闭），并处理换段复位。

        **换段复位**在开启判定之前：离开段或进入段标识一变，旧窗口立即作废
        （原因「换段」），新窗口按本轮裁决决定是否开启。
        """
        with self._struct_guard():
            st = self._seg_window
            now = self._last_dt
            _ls = getattr(leave, "start_dt", None)
            _es = getattr(enter, "start_dt", None)
            switched = (st.leave_sdt != _ls or st.enter_sdt != _es)
            if st.active and switched:
                self._seg_window_close(now, "换段")
            if switched:
                st.leave_sdt, st.enter_sdt = _ls, _es

            _ratio = getattr(res, "ratio", None)
            if _ratio is not None:
                st.ratio = float(_ratio)
            if getattr(res, "has_divergence", False):
                st.level = getattr(res, "div_level", None)
                st.div_type = getattr(res, "div_type", None)
                # 结构身份：当前窗口实际参与力度的离开段集合（原始段下标）
                _ls_idx = getattr(res, "leave_segments_idx", ()) or ()
                if not _ls_idx:
                    _one = getattr(res, "leave_seg_idx", -1)
                    _ls_idx = (_one,) if isinstance(_one, int) and _one >= 0 else ()
                st.leave_segments = tuple(int(x) for x in _ls_idx)
                _ei = getattr(res, "enter_seg_idx", -1)
                st.enter_idx = int(_ei) if isinstance(_ei, int) and _ei >= 0 else None
                _li = getattr(res, "leave_seg_idx", -1)
                st.leave_idx = int(_li) if isinstance(_li, int) and _li >= 0 else None
                if not st.active:
                    st.active = True
                    st.opened_at = now
                    st.closed_at = None
                    st.close_reason = ""
                    st.revision += 1
            elif st.active:
                # 关闭原因分辨：面积数据不足（compute 的漏报优先分支）与「力度追平」
                # 是两回事——前者是数据问题，后者才是背驰失效。混为一谈会误导排查。
                _m = str(getattr(res, "message", ""))
                self._seg_window_close(
                    now, "面积数据不足" if "面积数据不足" in _m else "力度追平")

    def seg_window(self) -> dict:
        """段背驰窗口快照（背驰段＝持续态，非一次性事件）。

        调用方（main）按 `revision` 差分识别迁移：开启 → 落库一行（bar_dt=
        opened_at）；关闭 → 以同一 bar_dt 再写一次（ON CONFLICT 原地刷新，含时长）。
        """
        with self._struct_guard():
            st = self._seg_window
            dur = None
            if st.opened_at is not None and st.closed_at is not None:
                try:
                    dur = (st.closed_at - st.opened_at).total_seconds()
                except TypeError:
                    dur = None
            return {
                "active": bool(st.active),
                "div_type": st.div_type,
                "level": st.level,
                "ratio": st.ratio,
                "opened_at": st.opened_at,
                "closed_at": st.closed_at,
                "close_reason": st.close_reason,
                "duration_seconds": dur,
                "revision": int(st.revision),
                "leave_idx": st.leave_idx,
                "enter_idx": st.enter_idx,
                "leave_segments": list(st.leave_segments or ()),
                "history": list(st.history or ()),
            }

    def check_segment_divergence(self) -> segment_divergence.SegmentDivergenceResult:
        """线段背驰检测（P4，check_divergence 的段级镜像，方案 §2.3）。

        判定链：末段中枢 + 最后**已确认**段（离开段，须位于末段中枢之后）+
        中枢前紧邻同向已确认段（进入段）→ 形态（突破 ZG/ZD + 创新高/低）→
        三要素力度（主判据 = 段级同向 MACD 面积比，决策②）。
        末端 provisional 段不参与（漏报优先，方案 §6）。
        结果缓存到 _seg_div_cache（update() 失效）。
        """
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            self._seg_window_negate("段体系未启用")
            return segment_divergence.SegmentDivergenceResult(
                has_divergence=False, message="段体系未启用（SYS_SEGMENT_ENABLED=0）")
        if not getattr(config, "SYS_CHANLUN_ENABLED", True):
            self._seg_window_negate("缠论体系停用")
            return segment_divergence.SegmentDivergenceResult(
                has_divergence=False,
                message="缠论体系已停用，段体系级联停用（不改配置，仅降级）")
        with self._struct_guard():
            cache = getattr(self, "_seg_div_cache", None)
            if cache is None:
                cache = self._check_segment_divergence_impl()
                self._seg_div_cache = cache
            # task-14 诊断：本根段级背驰结论/否证原因（只读，不参与判定）
            self._diag_note(
                "seg_div",
                "active" if cache.has_divergence
                else f"blocked:{_reason_category(cache.message)}")
            return cache

    def _check_segment_divergence_impl(
            self) -> segment_divergence.SegmentDivergenceResult:
        """check_segment_divergence 的锁内实现（调用方已持 _struct_guard）。"""
        segs = self.seg_list
        zss = self.seg_zs_list

        def _no(reason: str) -> segment_divergence.SegmentDivergenceResult:
            # 2026-09-22：这些早退分支全是**结构否证**（无段/无段中枢/未突破/
            # 未创新极值/无进入段/面积不足）→ 段背驰窗口据此关闭并记录原因。
            self._seg_window_negate(reason)
            return segment_divergence.SegmentDivergenceResult(
                has_divergence=False, message=reason)

        if not segs:
            return _no("无线段（笔数不足或未成段）")
        if not zss:
            return _no("暂无段中枢（连续 3 段无公共重叠区）")
        # P0-3（2026-09-19 段系统审计）：离开段与 segment_points.usable_indices
        # 同口径排除退化段——否则单笔毁坏段会被当"离开段"做突破+创新极值+面积比
        # 判定（缠论上无意义），且段背驰成立推送而段一买（first_point 拒绝同一根）
        # 使孪生等价关系破裂。2026-09-21 收敛：此处历史内联副本（confirmed + kind
        # 过滤 + tentative 末段特判）已上提为 segment_points.usable_indices 单一来源。
        # 当下模式（SEG_TENTATIVE_ENABLED）：允许未确认的末段 provisional（活段）作
        # 离开段候选，使背驰/一买在段还没走完的当下即产出（结果标 provisional、可重绘）。
        allow_tentative = bool(getattr(config, "SEG_TENTATIVE_ENABLED", False))
        confirmed_idx = segment_points.usable_indices(segs, allow_tentative)
        if not confirmed_idx:
            return _no("暂无已确认线段（404 后验未完成）")
        zs = zss[-1]
        _v3_mode = (str(getattr(config, "SEG_ZS_ENGINE", "v2") or "v2").lower()
                    == "v3")
        # ---- v3：进入/离开段直接取本中枢字段（2026-11-15 R43）----
        # v3 的中枢已经是「初始体 + 进入段 + 离开段」的后验产物，不能再从全段序列
        # 向前扫描另一条“同向段”代替它的进入段；方向不同就是不比较背驰。
        if _v3_mode:
            _v3_enter_idx = int(getattr(zs, "enter_idx", -1) or -1)
            _v3_leave_idx = int(getattr(zs, "leave_idx", -1) or -1)
            if (_v3_enter_idx < 0 or _v3_leave_idx < 0
                    or not bool(getattr(zs, "formal", False))):
                return _no("v3 末中枢尚无离开段/进入段，不比较背驰")
            if not (0 <= _v3_enter_idx < len(segs)
                    and 0 <= _v3_leave_idx < len(segs)):
                return _no("v3 中枢进入/离开段下标越界")
            enter = segs[_v3_enter_idx]
            enter_idx = _v3_enter_idx
            leave = segs[_v3_leave_idx]
            leave_idx = _v3_leave_idx
            leave_provisional = not bool(getattr(leave, "confirmed", False))
            if str(getattr(enter, "direction", "")) != str(getattr(leave, "direction", "")):
                return _no("v3 进入段与离开段方向相反，不比较背驰")
            _conn_span = None
            _conn_enter_idx = -1
        # ---- 中枢连接段（2026-10-04 用户口径，开关 SEG_SEG_CONNECTION）----
        # 「离开段」不再取"最后一条可用段"（往往是延伸中的半活段、力度天然偏小 ⇒ 必然
        # 误判背驰），而是取**中枢连接段**：A 的离开段(含) → B 的进入段(含) 的全部段。
        # 详见 `_seg_connection_leave` 与 `segment_zs.connection_span` 的口径注释。
        #
        # 🔴 **构造不出连接段时退回旧口径**（2026-10-04 定稿）：`_conn_span is None`
        #   有两种含义 —— ① 开关关（走旧逻辑）；② 开关开但**构造失败**
        #   （中枢无确定离开段，如仍在构造中/测试替身）⇒ 此时**同样走旧逻辑**，
        #   绝不可 `return _no(...)`：那会把"中枢尚未离开"误判成"无背驰"（漏报），
        #   也会让所有"单中枢+替身"的历史用例在翻默认后集体变红（实测已踩）。
        #   语义：连接段是**增强**、不是**替代**。
        _conn_span = None
        _conn_enter_idx = -1
        if not _v3_mode:
            if bool(getattr(config, "SEG_SEG_CONNECTION", False)):
                _conn, _conn_span, _conn_enter_idx = self._seg_connection_leave(segs, zss)
                if _conn is not None:
                    leave = _conn
                    # 连接段内含活段 ⇒ 结论带暂定身份；连接段停止于末段且末段未确认时成立。
                    leave_idx = confirmed_idx[-1]
                    if _conn_span is not None:
                        leave_idx = int(_conn_span[1])
                else:
                    _conn_span = None       # 显式标注：本次走的是旧口径（形态② 要恢复扫描）
                    leave_idx = confirmed_idx[-1]
                    leave = segs[leave_idx]
            else:
                leave_idx = confirmed_idx[-1]
                leave = segs[leave_idx]
            leave_provisional = not bool(getattr(leave, "confirmed", False))
        # 🔴 必须用 `body_end_idx`（本体+延伸的末段，**不含离开段**）：
        # 「离开段 ∈ 成员」后 `seg_indices[-1]` 就是离开段自己，
        # 此处会变成 `leave_idx <= leave_idx`（恒真）⇒ 段背驰被全否（2026-10-03 实测）。
        if leave_idx <= segment_zs.body_end_of(zs):
            return _no("最后确认段未离开末段中枢，无离开段可比")

        is_up = leave.direction == "up"
        # 形态①：离开段突破中枢。
        #   档 A（默认，2026-10-04 用户口径）＝**突破全波动区间 gg/dd**
        #     「创新高＝中枢离开段（最后的延伸段）突破当前中枢的 gg/dd」——
        #     中枢的定义就是反复重叠：只破箱体 zg 而没过中枢内部历史最高 gg，
        #     行情仍在**中枢体内**晃（属延伸），根本不算离开，更谈不上背驰。
        #     实测（末 5000 根 15m，旧→新）：BTC 120→63 / ETH 188→26 / BNB 110→110。
        #   档 B（回退）＝旧的「突破箱体 zd/zg」（`SEG_SEG_BREAK_USE_GGDD=0`）。
        #   ⚠️ `gg/dd` 恒为 float（`SegmentZS.__post_init__` 兜底为 zg/zd），
        #      直接构造的测试替身不会因此炸；但**替身若未显式给 gg/dd**，
        #      会退化为 zg/zd ⇒ 与旧口径等价（这正是回退档的语义，安全）。
        _use_ggdd = bool(getattr(config, "SEG_SEG_BREAK_USE_GGDD", True))
        if _use_ggdd:
            _up_lim = float(getattr(zs, "gg", zs.zg) or zs.zg)
            _dn_lim = float(getattr(zs, "dd", zs.zd) or zs.zd)
            _tag = "GG"
            _tag2 = "DD"
        else:
            _up_lim = float(zs.zg)
            _dn_lim = float(zs.zd)
            _tag = "ZG"
            _tag2 = "ZD"
        if is_up and not (leave.high > _up_lim):
            return _no(f"离开段未突破 {_tag}={_up_lim:.4f}（段高 {leave.high:.4f}）")
        if (not is_up) and not (leave.low < _dn_lim):
            return _no(f"离开段未跌破 {_tag2}={_dn_lim:.4f}（段低 {leave.low:.4f}）")

        # 进入段：中枢前紧邻同向已确认段（镜像 _find_enter_bi 的衔接语义）。
        # 缺陷1 修复（2026-09-19）：与离开段/segment_points._enter_seg 同口径，
        # 排除退化段（kind∈SEG_SKIP_KINDS）——否则单笔毁坏段当进入段会让 area_in
        # 极小/为0（漏报或 ratio 失真），且与二买进入段基准不一致。
        if not _v3_mode:
            enter = None
            enter_idx = -1
            # 连接段模式：进入段＝上一中枢的进入段（`zss[-1].enter_idx`，＝上一个连接段的代表），
            # 它天然是「中枢之前紧邻的同向段」，无需再扫（且扫描区间用 `seg_indices[0]-1`
            # 在连接段已把中间段吞掉后可能扫错）。
            if _conn_span is not None and 0 <= _conn_enter_idx < len(segs):
                _e = segs[_conn_enter_idx]
                if segment_points._usable(_e, True) and _e.direction == leave.direction:
                    enter, enter_idx = _e, _conn_enter_idx
            if enter is None:
                for i in range(zs.seg_indices[0] - 1, -1, -1):
                    s = segs[i]
                    # 2026-09-21 收敛：`_usable(s)`（allow_tentative=False）即「confirmed 且
                    # kind ∉ SEG_SKIP_KINDS」的严格口径，与段买卖点侧 _enter_seg 同一谓词。
                    if segment_points._usable(s) and s.direction == leave.direction:
                        enter, enter_idx = s, i
                        break
            if enter is None:
                return _no("找不到进入段（中枢前无同向已确认段），无法比较力度")

        # 2026-11-19 R71：背驰只在「进入段与离开段同向」时比较。
        # v3 早已有此门，v2 缺失 —— 实测 ETHUSDT 15m 出现「上涨中枢（进入段向上）
        # 却把向下段当离开段」的比较，方向相反时面积比没有力度含义，必判错。
        # 方向相反意味着行情从中枢的另一侧离开（反转/三类点场景），不是背驰。
        if str(getattr(enter, "direction", "")) != str(getattr(leave, "direction", "")):
            return _no(
                f"进入段方向（{getattr(enter, 'direction', '?')}）与离开段方向"
                f"（{getattr(leave, 'direction', '?')}）相反，不比较背驰")

        # 2026-12-17 用户拍板「方案 A」：进入侧与离开侧**对称** —— 进入段取连接段
        # A→B（[A.leave_idx .. B.enter_idx]）的**同向段面积之和**，形态参照也改用
        # 连接段全区间极值；回退时保持单段旧口径（见 `_seg_enter_side`）。
        (_enter_conn, _enter_span, area_in, _enter_segments_idx,
         _enter_hi, _enter_lo, _enter_mode) = self._seg_enter_side(
            segs, zss, enter_idx, enter, leave.direction)

        # 形态②：创新高/新低。参照**不只**"进入段极值"，还要并入
        # **中枢之后、离开段之前已经出现过的同向段极值**（2026-09-27 用户方案 A）。
        #
        # 为什么必须并入：`leave_idx` 取"最后一条可用段"，`enter_idx` 取"中枢**之前**
        # 紧邻的同向段" —— 中枢**之后**的中间段（同方向的再次上冲/下探）**不参与比较**，
        # 于是同一个"离开"会被反复判成第一类买卖点。实测 BTCUSDT 15m：
        #   中枢(67..70) ZG=76304 → 71(up, 81741) 已突破中枢＝真正的离开段；
        #   之后 72 回抽未回中枢、73 再上冲只到 81373 / 80668（都低于 71），
        #   却因参照恒为中枢之前的 79600，在 09-19~09-20 **连报三次段一卖**。
        # 语义上这条 ≡ 用户规则「一旦报出，没被新的价格极值打破（也没有新中枢）就不再重报」：
        # 参照取"中枢之后出现过的最高极值"，只有真的创新高、新低才放行。
        #
        # ★ 2026-10-04 用户口径修正（`SEG_SEG_REF_ALL_DIRS`，默认开）：参照集**不再按方向
        #   过滤** —— 「创新高」必须是突破**中枢之后所有段**（含反向段）的最高价，
        #   而不只是「同向段」的最高价。
        #   原因（用户截图报障 BTC 15m 09-21 两根段一卖）：向上离开段 81849 被放行，
        #   但**真实近期最高点 81951 是 seg[65] 这个「向下段」的高点**（＝该下跌段的起点价），
        #   因 `direction != leave.direction` 被 continue 掉、从不进入参照 ⇒ 参照停在
        #   81741（seg[64]，同向段）⇒ 81849 > 81741 通过。用户看图认定「没创新高」是对的：
        #   突破前面所有高点（不论那个高点属于哪个方向的段）才算创新高。
        #   实测（末 5000 根 15m，同向→任意方向）：BTC 120→89 / ETH 188→139 / BNB 110→110。
        # ⚠️ 不要改成"上一个同向段"：经典趋势里那条常在中枢**内部**、比进入段还低，
        #    会把门放**松**（反而多报）。
        _ref_all_dirs = bool(getattr(config, "SEG_SEG_REF_ALL_DIRS", True))
        _ref = float(_enter_hi) if is_up else float(_enter_lo)
        # 扫描区间＝「中枢之后（body_end_idx+1）、离开段之前」——同样必须用
        # `body_end_idx`：用 `seg_indices[-1]` 会从离开段之后起扫，区间恒空、参照退化。
        # ⚠️ 连接段模式（`_conn_span` 非 None）：参照区间**已经在连接段内部**（连接段
        #    `high/low` 就是其全区间极值），无需再扫 —— 再扫会把连接段**之后**的段
        #    也并进参照，语义重复且偏严。故此时直接跳过扫描，参照 = 进入段极值。
        # 2026-11-15 R34：即使走连接段，也必须把「中枢本体之后、离开段之前」
        # 已经出现过的行情极值并入参照；否则同一中枢震荡里的次高点会被当成一卖。
        # 连接段模式下扫描到连接段**之前**；非连接段扫描到 leave 之前（原逻辑）。
        _scan_end = int(_conn_span[0]) if _conn_span is not None else int(leave_idx)
        for _s in segs[segment_zs.body_end_of(zs) + 1:_scan_end]:
            if _ref_all_dirs:
                # 任意方向：向上取该段高点、向下取该段低点（含反向段创出的极值）
                _ref = (max(_ref, float(_s.high)) if is_up
                        else min(_ref, float(_s.low)))
                continue
            if _s.direction != leave.direction:
                continue
            if not segment_points._usable(_s, True):   # 排除退化段（毁坏笔单笔段等）
                continue
            _ref = (max(_ref, float(_s.high)) if is_up
                    else min(_ref, float(_s.low)))
        _ref_desc = ("任意方向段极值" if _ref_all_dirs else "同向段极值")
        if is_up and not (leave.high > _ref):
            return _no(
                f"向上离开但未创新高（离开段高 {leave.high:.4f} <= "
                f"参照高 {_ref:.4f}＝max(进入段 {_enter_hi:.4f}, 中枢后{_ref_desc})）")
        if (not is_up) and not (leave.low < _ref):
            return _no(
                f"向下离开但未创新低（离开段低 {leave.low:.4f} >= "
                f"参照低 {_ref:.4f}＝min(进入段 {_enter_lo:.4f}, 中枢后{_ref_desc})）")

        # 级别：末尾依次同向中枢链 ≥2 且与离开段同向 → 趋势背驰；否则盘整背驰
        level = self._seg_div_level(zss, leave)
        # ---- 力度三要素（段级口径，方案 §1.3 决策②；2026-11-15 契约 §2 修订）----
        # 连接段模式：area_out = span 内**方向与进入段方向相同**的段面积之和（helper 单测）；
        # 无 span：回退旧口径（合成连接段面积 + P3 尾部延伸），保证不漏报。
        _ext_on = bool(getattr(config, "SEG_EXT_IN_AREA", True))
        _ext_area = 0.0
        if _conn_span is not None:
            area_out, _n_out, _leave_segments_idx = self._seg_span_leave_area(
                segs, _conn_span, enter.direction)
        else:
            area_out, _n_out, _ext_area = self._seg_legacy_leave_area(leave)
            _leave_segments_idx = (int(leave_idx),)
        # 2026-12-17 方案 A：area_in 已在 `_seg_enter_side` 按连接段 A→B 算好
        # （span 内同向段之和；回退时＝_seg_macd_area(enter) 单段旧口径）。
        # 形态 high/low 仍按现有连接段对象（契约 §2：不改形态/信号价口径）
        if _ext_on:
            _hi_o, _lo_o = segment.seg_extreme(leave, use_tail=True)
        else:
            _hi_o, _lo_o = float(leave.high), float(leave.low)
        # 形态③（2026-09-24，合规审查 P0#2）：DIF 回抽 0 轴前置门（默认关）。
        # 关闭时恒传 True（不启用），开启时才算真实判定，交给 compute 作形态门。
        _require_retrace = bool(getattr(config, "SEG_DIV_REQUIRE_DIF_RETRACE", False))
        _dif_retrace = (self._seg_dif_retrace_zero(enter, leave)
                        if _require_retrace else True)
        _res = segment_divergence.compute(
            seg_dir=leave.direction,
            level=level,
            breakout=True,
            new_extreme=True,
            area_out=area_out,
            area_in=area_in,
            height_out=_hi_o - _lo_o,
            height_in=_enter_hi - _enter_lo,
            vol_out=self._seg_volume(leave),
            vol_in=self._seg_volume(enter),
            area_ratio_thr=float(getattr(config, "SEG_DIV_AREA_RATIO", 1.0)),
            use_volume=bool(getattr(config, "SEG_DIV_USE_VOLUME", True)),
            zs_zd=float(zs.zd),
            zs_zg=float(zs.zg),
            enter_seg_idx=enter_idx,
            leave_seg_idx=leave_idx,
            dif_retrace_zero=_dif_retrace,
        )
        # 2026-09-22（用户要求：暂定中枢也参与背驰计算）：结论的**暂定身份**要同时
        # 覆盖「中枢箱体可能重绘」这一来源 —— 仅看离开段是否确认是不够的：箱体若由
        # 虚线段构成（zs.tentative），背驰结论同样可能随行情重绘，必须走同一条
        # 暂定生命周期（推送标「暂定·可能重绘」、消失补撤销、确认升级）。
        # 2026-09-22（五段模型）追加第三来源：**临时中枢**（formal=False = 离开段
        # 尚未走出）同样参与背驰判定，但其结论带暂定身份——临时中枢派生的背驰
        # 须等离开段真正走出（formal→True）才升级为确认结论。
        _res.provisional = bool(leave_provisional
                                or getattr(zs, "tentative", False)
                                or not getattr(zs, "formal", True))
        # v11/2026-11-14：把真实离开对象带下去；连接段模式下 leave_seg_idx 指向
        # span 末端、可能是反向段，segment_points 若用下标回取会取错段。
        _res.leave_seg = leave
        # 契约 §2：记录离开段集合（原始段下标，按时间）与离开方向（=进入段方向）。
        _res.leave_segments_idx = _leave_segments_idx
        _res.leave_direction = (str(getattr(enter, "direction", "") or "")
                                or None)
        # 2026-12-17 方案 A：进入侧连接段审计字段（不参与裁决，供 A/B 对照）
        _res.enter_segments_idx = tuple(_enter_segments_idx)
        _res.enter_span = _enter_span
        _res.area_in_single = float(self._seg_macd_area(enter)[0])
        # 人工抽查用凭证：力度确实含尾部延伸时，在文案里写明加了多少（否则无从分辨
        # 「窗口为何关闭」是延伸纳入的结果还是行情真的追平）。
        if _ext_on and _ext_area > 0:
            _res.message = f"{_res.message}（力度含尾部延伸 +{_ext_area:.4f}）"
        # 2026-09-22（窗口/点分层）：本轮裁决落到段背驰窗口状态机。
        # ⚠️ 破极值（尾部极值越过结构极值）**不**关闭窗口——创新极值＋力度衰竭
        # 正是背驰的成立条件；破极值的正确落点是「点」（一买/一卖）的作废判据。
        self._seg_window_apply(leave, enter, _res)
        # ---- 多级别走势共振回填（2026-09-23 用户需求）----
        # 顶背驰(seg_top, 离开段向上) → 信号方向"up"；底背驰 → "down"。仅当确有背驰
        # 且为**趋势背驰**时才可能共振（盘整背驰不在特别标识范围）。
        _ms = self.market_state()
        _res.base_trend = _ms["base"]["type"]
        _res.high_trend = _ms["high"]["type"]
        _res.trend_move = _ms["base"]["move"]
        if _res.has_divergence and level == segment_divergence.LEVEL_TREND:
            _dir = "up" if is_up else "down"
            _res.resonance = self._resonance(_dir, _ms)
            _res.resonance_level = (self.resonance_level(_dir, _ms)
                                    if _res.resonance else None)
        return _res

    def _seg_div_level(self, zss: list, leave) -> str:
        """段背驰级别（方案 §1.3）：末尾依次同向中枢链与离开段同向且 ≥2 → 趋势。

        复用 `_count_same_direction_zs` → `_is_same_direction_move`，后者按
        `config.TREND_CRITERION` 读**波动区间 GG/DD**（默认 `ggdd`，原文 20 课中心定理二）。
        ⚠️ 旧注释写「只读 zd/zg」与实现不符（2026-12-13 审计 D8 修正）——
           若照旧注释去"改回 zd/zg"，会重新引入 D3（位移判据用错区间、50% 趋势虚报）。
        """
        if not zss:
            return segment_divergence.LEVEL_CONSOLIDATION
        n_same, move = self._count_same_direction_zs(zss)
        move_s = ("up" if move == Direction.Up
                  else "down" if move == Direction.Down else None)
        # 2026-09-18：阈值从硬编码 2 上提到 config.SEG_TREND_MIN_ZS（默认 2，行为不变）
        if n_same >= int(getattr(config, "SEG_TREND_MIN_ZS", 2)) \
                and move_s == leave.direction:
            return segment_divergence.LEVEL_TREND
        return segment_divergence.LEVEL_CONSOLIDATION

    def _seg_span_leave_area(self, segs, span, direction: str
                             ) -> tuple[float, int, tuple]:
        """契约 §2：连接段离开力度 = span 内与 `direction`（进入段方向）**同向**的段面积之和。

        为什么不再用合成连接段整体算：合成段只有一个方向标签（取首段方向），
        旧口径会把离开途中**反向折返段**里"恰好同向的 MACD 柱"也算进离开力度，
        使 ratio 偏大、背驰被判掉。现在逐段过滤方向（反向段整段不计）。
        · span 为闭区间原始段下标；`range(lo, hi+1)` 每段只遍历一次
          ⇒ A.leave / B.enter 同一段**不会重复计算**；
        · 虚拟段（confirmed=False）不做过滤、照常参与（契约要求）；
        · 返回 `(area, n_bars, 覆盖的段下标 tuple)`，第三项写入结果 `leave_segments_idx`。
        """
        lo, hi = int(span[0]), int(span[1])
        if not (0 <= lo <= hi):
            return 0.0, 0, ()
        total = 0.0
        n_total = 0
        idxs: list[int] = []      # R71：只记录**真正参与力度**的同向段
        for k in range(lo, hi + 1):
            if k >= len(segs):
                continue
            seg = segs[k]
            if str(getattr(seg, "direction", "")) != str(direction):
                continue
            area, n = self._seg_macd_area(seg)
            total += area
            n_total += n
            idxs.append(k)
        return total, n_total, tuple(idxs)

    def _seg_enter_side(self, segs, zss, enter_idx, enter, direction: str):
        """进入侧的力度与形态参照（2026-12-17 用户拍板「方案 A」：与离开侧**对称**）。

        返回 `(enter_obj, enter_span, area_in, enter_used, enter_hi, enter_lo, mode)`：
          · `mode="span"`：有前中枢且 `connection_span(zss, len-2)` = [A.leave, B.enter]
            可用、方向一致 ⇒ 进入侧取**连接段 A→B**：
              `area_in` = span 内**与 direction 同向**的段面积之和
                          （`_seg_span_leave_area`，与 `area_out` **同一函数/同一口径**）
              `enter_hi/lo` = 连接段全区间极值（= `_make_connection_seg` 的 high/low）
          · 否则回退 `mode="single"`：`area_in = _seg_macd_area(enter)`；
              `enter_hi/lo = enter.high/low`；`enter_used=(enter_idx,)`。

        原文：24 课「A、B、C 段」是**同向趋势** ——「B 的中枢级别比 A、C 里的中枢级别
        都要大」⇒ A/C 内部可以含中枢、可以多段；27 课「第一、三段看成两个走势类型
        之间的比较」。用户 2026-10-04 口径：「进入段应该是中枢A的离开段的起点到中枢A
        的下一个中枢B的进入段终点的**全距离**，不管中间有多少段，全部算成是进入段」。
        （旧实现只取 `zss[-1].enter_idx` 单段 = 连接段的最后一段，与离开侧 span 累加
        不对称 —— 2026-12-17 审计发现并修正。）

        回退条件（任一不满足 ⇒ 单段旧口径，保证不漏报、不误改）：
          SEG_ENTER_SPAN=False / 无前中枢 / connection_span 不可得 /
          span 端点不等于本中枢 enter_idx / span 首段方向 ≠ 离开方向 / 面积算不出。
        """
        single = (enter, None, self._seg_macd_area(enter)[0],
                  (int(enter_idx),), float(enter.high), float(enter.low), "single")
        if not bool(getattr(config, "SEG_ENTER_SPAN", True)):
            return single
        if enter is None or len(zss) < 2:
            return single
        sp = segment_zs.connection_span(zss, len(zss) - 2)
        if sp is None:
            return single
        try:
            lo, hi = int(sp[0]), int(sp[1])
        except (TypeError, ValueError):
            return single
        if not (0 <= lo <= hi < len(segs)):
            return single
        if hi != int(enter_idx):          # 连接段必须止于本中枢的进入段
            return single
        if str(getattr(segs[lo], "direction", "")) != str(direction):
            return single                 # 方向门（R71）：连接段方向须与离开方向一致
        _conf = all(bool(getattr(segs[k], "confirmed", False))
                    for k in range(lo, hi + 1))
        try:
            conn = self._make_connection_seg(segs, (lo, hi), str(direction), _conf)
            area_in, _n, used = self._seg_span_leave_area(
                segs, (lo, hi), str(direction))
        except Exception:  # noqa: BLE001  替身段缺字段 ⇒ 回退单段
            return single
        if area_in <= 0 or not used:
            return single
        return (conn, (lo, hi), float(area_in),
                tuple(int(x) for x in used),
                float(conn.high), float(conn.low), "span")

    def _seg_legacy_leave_area(self, leave) -> tuple[float, int, float]:
        """无 span 时的**回退旧口径**力度：合成连接段面积 + （可选）P3 尾部延伸。

        契约 §2「无 span 时保持旧行为，保证不漏报」：这里保留 2026-10-04 之前的
        完全同款计算（`_seg_macd_area(leave)`，`SEG_EXT_IN_AREA` 开启时再加
        `_seg_tail_area(leave)`）。返回 `(area_out, n_bars, 尾部延伸面积)`。
        """
        area, n = self._seg_macd_area(leave)
        ext = 0.0
        if bool(getattr(config, "SEG_EXT_IN_AREA", True)):
            ext = self._seg_tail_area(leave)
            area += ext
        return area, n, ext

    def _seg_macd_area(self, seg) -> tuple[float, int]:
        """段级 MACD 同向面积：段内**唯一 dt** 的K线按**段方向**过滤红/绿柱累加。

        ⚠️ 与 bi_macd_area（按笔方向过滤）口径不同：段内反向笔的同向柱也计入
        ——粒度放大到整段（方案 §1.3 决策②）。调用方须已持 _struct_guard。

        🔴 2026-11-13（task-14）修复：段内相邻笔**共享端点无包含K线组**，其
        `raw_bars` 重叠 ⇒ 旧实现逐笔累加会把端点K线**重复计入**（实测 100% 段膨胀，
        单段面积中位 +11%、最大 +46%，相邻段对 ratio 曾因此跨 1.0 阈值翻转）。
        现在按 `bar.dt` 去重；口径仍是「段内全部K线按段方向过滤」，只是不再重复。

        2026-10-05（补全层 R7）：加**完整值缓存** `_seg_area_cache`。
        理由：补全层要对"每根全部相邻段对"判面积比（严苛层只看末中枢那一对），
        逐根重算会让回放慢数倍；而**段的面积一旦算完整就不再变**
        （`_macd_map` 里已收录 K 线的柱值由历史决定、因果不变）。
        🔴 **只缓存 `missed == 0` 的结果** —— 不完整的面积是被**低估**的，
        缓存它会把"映射尚未补齐"的中间态固化下来（那正是补全点早报/漏报的来源）。
        切笔引擎（`_macd_map` 重建）时由 `_invalidate_bi_dependent_caches` 清空。
        """
        _key = None
        try:
            _key = (str(seg.start_dt), str(seg.end_dt), tuple(seg.bi_indices))
            _cache = getattr(self, "_seg_area_cache", None)
            if _cache is None:
                _cache = {}
                self._seg_area_cache = _cache
            _hit = _cache.get(_key)
            if _hit is not None:
                return _hit
        except Exception:  # noqa: BLE001  替身段缺字段 ⇒ 退化为不缓存
            _key = None
        self._ensure_macd_locked()
        assert self._macd_map is not None
        bis = self.bi_list
        i0, i1 = seg.bi_indices
        is_up = seg.direction == "up"
        total = 0.0
        count = 0
        missed = 0
        n_bars = 0
        seen_dts: set = set()          # task-14：相邻笔共享端点K线 → 按 dt 去重
        for bi in bis[i0:i1 + 1]:
            for bar in bi.raw_bars:
                if bar.dt in seen_dts:
                    continue
                seen_dts.add(bar.dt)
                n_bars += 1
                h = self._macd_map.get(bar.dt)
                if h is None:
                    missed += 1
                    continue
                # O-6：同向柱判据收敛到 `_macd_same_dir`（原为逐字复制的 4 份之一）
                _c = _macd_same_dir(h, is_up)
                if _c:
                    total += _c
                    count += 1
        if missed:
            # 与 bi_macd_area 的 M3 告警同向：缺失→低估面积→偏假背驰，必须可观测
            logger.warning(
                "段级MACD面积不完整：段 %s~%s 有 %d/%d 根K线缺 MACD 值"
                "（映射未覆盖），面积 %.4f 被低估，可能产生假背驰",
                seg.start_dt, seg.end_dt, missed, n_bars, total)
        elif _key is not None:
            with contextlib.suppress(Exception):
                self._seg_area_cache[_key] = (total, count)
        return total, count

    def _seg_tail_area(self, seg) -> float:
        """段尾**延伸段**的同向 MACD 面积（P3，2026-09-22）。

        延伸段 = 段结构端点**之后**、尚未成笔的那些 K 线（`dt > seg.end_dt`）。
        口径与 `_seg_macd_area` **完全一致**（按段方向过滤红/绿柱、取绝对值累加）
        ——只多一段区间，不引入第二套口径。自尾倒扫、命中结构端点即停（O(尾部)）。
        """
        self._ensure_macd_locked()
        assert self._macd_map is not None
        # ⚠️ 口径（2026-09-27 段端点切换）：`end_dt` 现在是**段的终点**（末笔/虚拟笔终点），
        #    不再是"区间内极值笔终点"。尾部延伸区间 = 段终点之后的 K 线 ⇒ 起点右移、
        #    区间变短 ⇒ `area_out` 偏小、力度比随之变化（见方案 §3.2「力度消费处」）。
        _edt = getattr(seg, "end_dt", None)
        if _edt is None:
            return 0.0
        is_up = seg.direction == "up"
        total = 0.0
        for i in range(len(self.bars) - 1, -1, -1):
            bar = self.bars[i]
            if bar.dt <= _edt:
                break
            h = self._macd_map.get(bar.dt)
            if h is None:
                continue
            total += _macd_same_dir(h, is_up)
        return total

    def _seg_dif_retrace_zero(self, enter, leave) -> bool:
        """进入段与离开段之间（中枢震荡区）的 DIF 是否回抽 0 轴（24/25 课前置）。

        缠论用 MACD 判背驰要求「黄白线先回抽 0 轴」——即前一波趋势真正走完、DIF
        回到中位附近，此时的中途减速才可判背驰。窗口取 enter.end_dt < dt <
        leave.start_dt（中枢本体震荡区间，不含进入/离开两段自身）。

        判据（见 docs/缠论实现程度评估与改进方案 P0 节）：
          · 穿越零轴：窗口内相邻两根 DIF 异号；
          · 或 min(|DIF|) < MACD_ZERO_TOL（默认 0 → 只认穿越，跨品种可比的严格口径）。
        数据不足（窗口为空或映射缺失）→ False（保守：不因此新增假背驰）。
        """
        self._ensure_macd_locked()
        assert self._dif_map is not None
        sdt = getattr(leave, "start_dt", None)
        edt = getattr(enter, "end_dt", None)
        if sdt is None or edt is None:
            return False
        difs: list[float] = []
        for b in self.bars:
            if edt < b.dt < sdt:
                dv = self._dif_map.get(b.dt)
                if dv is not None:
                    difs.append(float(dv))
        if not difs:
            return False
        crossed = any(difs[i] * difs[i + 1] < 0 for i in range(len(difs) - 1))
        tol = float(getattr(config, "MACD_ZERO_TOL", 0.0) or 0.0)
        near_zero = tol > 0 and min(abs(d) for d in difs) < tol
        return crossed or near_zero

    def _seg_volume(self, seg) -> float:
        """段内成交量之和（**唯一 dt**，raw_bars.vol；无量品种返回 0）。

        task-14（2026-11-13）：与 `_seg_macd_area` 同一修复 —— 相邻笔共享端点K线，
        旧实现重复计入导致量能辅助判断失真；现按 `bar.dt` 去重。
        """
        bis = self.bi_list
        i0, i1 = seg.bi_indices
        total = 0.0
        seen_dts: set = set()
        for bi in bis[i0:i1 + 1]:
            for bar in bi.raw_bars:
                if bar.dt in seen_dts:
                    continue
                seen_dts.add(bar.dt)
                total += float(getattr(bar, "vol", 0.0) or 0.0)
        return total

    # ------------------------------------------------ 中枢连接段（2026-10-04 用户口径）
    @staticmethod
    def _make_connection_seg(segments, span, direction: str, confirmed: bool):
        """把 `[lo, hi]` 区间的**多段**合成一个鸭子类型的「连接段」对象。

        用户口径：「中枢连接段」＝ A 的离开段（含）到 B 的进入段（含）之间的**全部段**，
        不分方向、一段不落。用它替代旧实现里"最后一条可用段"当离开段。

        ⚠️ 为什么用**鸭子类型替身**而不是新建 dataclass：
          连接段要被 `_seg_macd_area` / `_seg_tail_area` / `_seg_volume` / `_seg_div_level`
          / 形态门 / `segment_points.first_point` **原样消费** —— 这些只用到
          `direction / high / low / end_px / bi_indices / confirmed / kind / start_dt / end_dt`。
          构造同接口的对象即可零改动复用全部下游口径（含 MACD 面积按**段方向**过滤）。
        ⚠️ `kind` 取 `"normal"`：连接段**恒可参与**（它由已确认段组成；活段由
          `confirmed=False` 表达暂定身份，与既有的 `usable_indices` 口径一致）。
        ⚠️ `bi_indices` 取 `(首段.bi_indices[0], 末段.bi_indices[1])` —— 段列表连续，
          于是 `bis[i0:i1+1]` 恰好覆盖连接段全区间（`_seg_macd_area` 直接可用）。
        🔴 `end_px` **必须取「连接段方向侧的全区间极值」**，不能取 `last.end_px`
          （2026-10-04 修正）：连接段是**多段合并体**，其组成段方向交替
          （实测 [10..16]＝UDUDUDU、[64..69]＝UDUDUD），末段自己朝哪一侧**与连接段
          方向无关**。实测 5 个连接段里 3 个取错侧：`中枢[1]→[2]`（dir=up 但
          end_px=79862.15 < high 79877.07）、`中枢[3]→[4]`（dir=up 但 end_px=77504.01
          < high 79890.00，差 2400）、`中枢[4]→[5]`（dir=up 但 end_px=83500.01
          < high 87395.67）。
          影响面：`end_px` 是**信号锚定价位**（图上标记价、破位判据 `point_broken` 的
          基准）⇒ 取错侧会让"作废"提前/滞后触发。形态门用 `high/low`、力度用
          `bi_indices`，二者不受影响 —— 故此前矩阵计数未暴露该缺陷。
        """
        import types as _types
        lo, hi = int(span[0]), int(span[1])
        first, last = segments[lo], segments[hi]
        # 全区间极值（不随 direction 变化 —— 高/低就是高/低）
        hi_px = max(float(s.high) for s in segments[lo:hi + 1])
        lo_px = min(float(s.low) for s in segments[lo:hi + 1])
        # 终点价＝连接段方向侧的区间极值（向上连接段→最高点，向下→最低点）
        end_px = hi_px if direction == "up" else lo_px
        b0 = int(getattr(first, "bi_indices", (0, 0))[0])
        b1 = int(getattr(last, "bi_indices", (0, 0))[1])
        # 连接段的极值时间：向上取区间内 high 最大的段，向下取 low 最小的段；
        # `first_point` 的卖/买标记必须落在这个极值时间，而不是连接段首/尾。
        if direction == "up":
            best = max(segments[lo:hi + 1], key=lambda s: float(s.high))
            ext_px = float(best.high)
            ext_dt = getattr(best, "ext_dt", None) or getattr(best, "end_dt", None)
        else:
            best = min(segments[lo:hi + 1], key=lambda s: float(s.low))
            ext_px = float(best.low)
            ext_dt = getattr(best, "ext_dt", None) or getattr(best, "end_dt", None)
        return _types.SimpleNamespace(
            direction=direction,
            high=hi_px, low=lo_px,
            end_px=end_px,
            bi_indices=(b0, b1),
            confirmed=bool(confirmed),
            # 连接段含未确认末段时必须保持 provisional，否则 `_usable(..., True)`
            # 会因 kind=normal + confirmed=False 直接拒绝，第一类点被静默吞掉。
            kind=("normal" if confirmed else "provisional"),
            start_dt=getattr(first, "start_dt", None),
            end_dt=getattr(last, "end_dt", None),
            ext_dt=ext_dt, ext_px=ext_px,
            tail_ext_dt=None, tail_ext_px=None,
            # 追迹用（非下游依赖）：连接段覆盖的段下标区间
            conn_span=(lo, hi),
            conn_n_seg=hi - lo + 1,
        )

    def _seg_connection_leave(self, segs, zss):
        """为「末段中枢」构造**连接段**作为离开段候选（`SEG_SEG_CONNECTION`，默认关）。

        判定链（用户口径 = "错报总比滞后好"，**不等第三个中枢**）：
          1. 若有相邻中枢对（`len(zss) >= 2`）：连接段 A→B 已**走完**，
             区间 = `[zss[-2].leave_idx, zss[-1].enter_idx]`；
          2. 否则（只有一个中枢 / B 的进入段还没出来）：从 `zss[-1].leave_idx` 起
             **持续吸收**到最后一个可用段 —— 即"离开段之后继续出现的段也要累加"。
        返回 `(conn_seg, span, enter_idx)`；无法构造 ⇒ `(None, None, -1)`。

        🔴 **回退（2026-10-04 定稿，关键）**：构造不出连接段时**不判"无信号"**，而是
          退回旧口径「最后一条可用段」——调用方据 `span is None` 区分路径。
          为什么必须回退（实测踩到）：
            · `leave_idx is None` 是**合法状态**：中枢尚在构造中/尚未确定离开段
              （`derive_segment_zs_v2` 只在 `exited` 时才赋 `leave_idx`）；
            · 更普遍的是**测试替身**：`SegmentZS(...)` 直接构造时不给 `leave_idx`
              ⇒ 桩恒拿 None。若不回退，翻默认会让所有"单中枢+替身"的历史用例
              集体变红（实测 `test_segment_divergence.py::test_enter_segment_skips_break_kind`
              即因此失败），且**真实场景里"中枢未离开"也会被误判成"无背驰"**——
              那是**漏报**，比旧行为更差。
          ⇒ 语义：连接段是**增强**，不是**替代**。能构造就用它（更宽视野），
            构造不出就退回旧行为（保持原有覆盖面）。

        ⚠️ **进入段**同样按用户口径理解：`zss[-1].enter_idx`（＝上一个连接段的代表段）。
           无相邻中枢时退回 `_enter_seg`（中枢前紧邻同向段）。

        🔴 **情形1 校验修复（2026-11-13 task-14，理论验收复盘）**
        ------------------------------------------------------
        情形1 的 `connection_span(zss, len-2)` 是 **A→B 的连接段**（B 的**进入**段），
        它按定义落在 **B 的本体之前/体内**，不可能是"从 B 离开"的段。旧实现把它当
        离开段直接返回，随后 `_check_segment_divergence_impl` 会判
        `leave_idx(=span[1]=B.enter_idx) <= body_end(B)` ⇒ **恒为"未离开末段中枢"**，
        段背驰永久 0 次（实测 BTC 15m 5000 根 4500 根回放 0 次段背驰，
        `seg_zs=7` / `body_end=76` / `enter_idx=73` / `span=(73,73)`）。
        ⇒ 拿到 span 后必须校验 `span[1] > body_end_of(zss[-1])`（确实离开末中枢）；
        不满足则**不返回**，继续走情形2 / 旧口径回退（最后一条可用段），
        避免把"进入段"当"离开段"而永久静默。
        """
        _usable = segment_points.usable_indices(segs, True)
        if not _usable:
            return None, None, -1
        last_idx = _usable[-1]
        zs = zss[-1]
        body_end = int(segment_zs.body_end_of(zs))
        # ---- 情形 1：相邻中枢对已成立 ⇒ 连接段走完、边界确定 ----
        if len(zss) >= 2:
            sp = segment_zs.connection_span(zss, len(zss) - 2)
            if sp is not None:
                lo, hi = sp
                # 末端段必须是可用的（活段也可），且区间完整；
                # 🔴 且必须确实**离开末中枢本体**（否则这是 B 的进入段，不是离开段）
                if 0 <= lo <= hi < len(segs) and hi <= last_idx and hi > body_end:
                    direction = segs[lo].direction
                    confirmed = all(bool(getattr(segs[k], "confirmed", False))
                                    for k in range(lo, hi + 1))
                    conn = self._make_connection_seg(segs, (lo, hi), direction,
                                                     confirmed)
                    return conn, (lo, hi), int(zs.enter_idx) \
                        if getattr(zs, "enter_idx", None) is not None else -1
        # ---- 情形 2：B 未形成 ⇒ 从 A 的离开段起持续吸收到末段 ----
        la = getattr(zs, "leave_idx", None)
        if la is None:
            # 🔴 中枢无确定离开段（构造中/替身）⇒ **不放弃**，退回旧口径：
            #    `(None, None, -1)` 让调用方走"最后一条可用段"分支，覆盖面不缩水。
            return None, None, -1
        lo = int(la)
        if not (0 <= lo <= last_idx):
            return None, None, -1
        direction = segs[lo].direction
        # 持续吸收：从确定离开段起一直取到**最后一个可用段**（含折返段、含活段）。
        # 注意：这里**不做**"越出中枢本体就停"的判断 —— 用户口径是
        # 「只要还没产生新的中枢，离开段以后的段也要累加」，而"产生了新中枢"
        # 已经由**情形 1**（相邻中枢对的 span）自然覆盖；此处若再自行截断，
        # 会把"折返但未回中枢"的那几段漏掉（正是要修的旧缺陷）。
        hi = last_idx
        confirmed = all(bool(getattr(segs[k], "confirmed", False))
                        for k in range(lo, hi + 1))
        conn = self._make_connection_seg(segs, (lo, hi), direction, confirmed)
        ent = getattr(zs, "enter_idx", None)
        return conn, (lo, hi), (int(ent) if ent is not None else -1)

    # ------------------------------------------------------------ 段级买卖点（2026-09-19）
    # 与段背驰同款分层：判定全部在纯函数模块 `segment_points`（可脱网单测），
    # 引擎只做「门控 + 缓存 + 锁 + 力度取数」。门控同 seg_list：段体系关闭 → 零开销。
    def _seg_points_gate(self, is_buy: bool):
        """段买卖点体系门控：不通过时返回"无信号"结果，通过时返回 None。"""
        if not getattr(config, "SYS_SEGMENT_ENABLED", False):
            return segment_points.SegPointResult(
                has_signal=False, is_buy=is_buy,
                message="段体系未启用（SYS_SEGMENT_ENABLED=0）")
        if not getattr(config, "SYS_CHANLUN_ENABLED", True):
            return segment_points.SegPointResult(
                has_signal=False, is_buy=is_buy,
                message="缠论体系已停用，段体系级联停用（不改配置，仅降级）")
        if not getattr(config, "SEG_BP_ENABLED", True):
            return segment_points.SegPointResult(
                has_signal=False, is_buy=is_buy,
                message="段级买卖点已关闭（SEG_BP_ENABLED=0）")
        return None

    @staticmethod
    def _zs_identity(zs, segs) -> str:
        """段中枢的**稳定标识**：其首段（`seg_indices[0]`）的 `start_dt` 字符串。

        ⚠️ 与 `_seg_points_impl` 里「一买一卖状态闸」的 `_zs_key` **必须同一算法**
        —— 状态闸登记的键就是本函数对 `zss[-1]` 的产出，二类前提门要拿它比对
        「候选段所属中枢」与「一买一卖报出时所在中枢」是否同一个。
        用 `seg_indices` 元组当键不行：段列表每根重算、下标整体平移，同一个中枢
        会看起来像换了新的（见状态闸处的同款注释）。取不到时返回 ""。
        """
        try:
            i0 = int(zs.seg_indices[0])
        except Exception:  # noqa: BLE001  替身无 seg_indices / 空元组
            return ""
        return str(segs[i0].start_dt) if 0 <= i0 < len(segs) else ""

    def _seg1_broken_for_zs(self, is_buy: bool, zs) -> bool:
        """「一类点是否已作废」回调（**二类前提门**用，2026-10-04 用户口径）。

        用户规则：「二卖必须要以一卖为前提……如果一类买卖点被作废了，**同一个中枢**的
        二类买卖点也不允许成立，直到**下一个中枢刷新**。但三类买卖点不受影响。」

        判定三步（全部先决条件不满足即返回 False = **不否决**，漏报优先）：
          ① 该侧的一类点**报出过**（`_seg1_by_zs` 有记录）—— 没报过一卖，谈不上"以它为前提"；
          ② 报出时所在中枢与**候选段所属中枢**（回调入参 `zs`）是**同一个**
             —— 比对 `_zs_identity`。不同 ⇒ 已换中枢（"下一个中枢刷新"）⇒ 前提失效；
          ③ 该一类点**当前**处于作废态 —— 用最新 K 线极值对**登记的锚定价位**复算
             `segment_points.point_broken`（判据**单一来源**，与图上回放/实时推送同一把尺子）。
             ⚠️ 只取**最新一根**的极值：口径是"二卖产出那一刻一卖当前是否作废"，
             即**两态、可恢复**（价格回到锚定侧即解封），不是 ever-broken 永久否决。

        ⚠️ 分母是「该侧的**一类**点」而非"所有段点"：本门只问一买/一卖。
        ⚠️ 查 `_seg1_by_zs` 而非 `_seg1_state`：后者键是**末段中枢**（服务"同中枢不重报"
          闸），与二类候选的中枢口径（`_zs_before(候选段)`）不同 —— 实测 0/97 命中，
          用它会让本门恒不触发。详见 `_seg_points_impl` 的登记处注释。
        ⚠️ 只在二类分支被调用（见 `_seg_points_impl` 的注入点）⇒ **三类天然不受影响**。
        """
        if zs is None:
            return False
        pt = (segment_points.SEG_BUY1 if is_buy
              else segment_points.SEG_SELL1)
        bucket = (getattr(self, "_seg1_by_zs", None) or {}).get(pt)
        if not bucket:
            return False
        segs = self.seg_list
        # ① + ② 该中枢下**报出过**一类点才谈前提：按中枢标识直查（换中枢 ⇒ 查不到 ⇒ 不否决）
        rec = bucket.get(self._zs_identity(zs, segs))
        if not rec:
            return False
        anchor = rec.get("price")
        if anchor is None:
            return False
        # ③ 当下是否作废：最新一根 K 线的极值 vs 登记的锚定价位
        try:
            bar = self.bars[-1]
            return bool(segment_points.point_broken(
                pt, anchor,
                getattr(bar, "high", None), getattr(bar, "low", None), 0.0))
        except Exception:  # noqa: BLE001  取数失败 → 按「不否决」退回
            return False

    def _seg1_exist_for_zs(self, is_buy: bool, zs) -> bool:
        """「该中枢下是否曾报出过同类一类点」——**二类存在性前提门**用（2026-10-05 口径 B）。

        用户原话「二卖必须要以一卖为前提」的**字面读法**：一卖是二卖的**存在前提**。
        返回 False ⇒ `second_point` 直接否掉该二类点。

        实现＝查 `_seg1_by_zs`（一类点**按中枢分桶**的登记表，2026-10-04 建）：
        该表只在**一类点真的报出时**写入（见 `_seg_points_impl` 的登记处），
        故「查不到」精确等价于「这个中枢下从来没报出过一卖」。

        ⚠️ 与 `_seg1_broken_for_zs` 的分工：那条判「报出过、但**现在作废了**」；
        本条判「**压根没报出过**」。两者互补，可分别开关。
        ⚠️ 取数失败 / 引擎没有该表（`__new__` 直构的测试引擎）→ 返回 True（**不否决**），
        避免把取数故障放大成静默漏报。
        """
        pt = (segment_points.SEG_BUY1 if is_buy
              else segment_points.SEG_SELL1)
        # ⚠️ 区分两种"查不到"：
        #   ① **引擎根本没有这张表**（`__new__` 直构的测试替身等）⇒ 视为"前提门不适用"
        #      → 返回 True（**不否决**），避免测试替身被全量误杀；
        #   ② **有表但无该中枢的记录** ⇒ 这才是 B 的本意：该中枢从未报出一类点 ⇒ 否决。
        bucket_all = getattr(self, "_seg1_by_zs", None)
        if not isinstance(bucket_all, dict):
            return True
        bucket = bucket_all.get(pt)
        if not bucket:
            return False
        try:
            key = self._zs_identity(zs, self.seg_list)
        except Exception:  # noqa: BLE001
            return True
        if not key:
            return True
        return key in bucket

    def _seg1_gate_and_register(self, res, is_buy, segs, zss, leave_seg):
        """一类点「同中枢不重报」闸 + 「按中枢登记」（供二类前提门查询）。

        ⚠️ 2026-12-13 D9 修复：原逻辑内联在 `_seg_points_impl` 的结构路径里，
        **分型触发候选**（SEG_BP_TRIGGER=fractal）在那之前就 `return` 了，
        导致一买从不登记 → 二买前提门永远查不到 → 二买/二卖 0 次。
        抽成方法后两条路径都调用，判据完全一致。
        """
        if (getattr(res, "has_signal", False)
                and str(getattr(res, "trigger_mode", None)) != "fractal"):
            # 2026-12-15：R70 把结构点 price_dt 覆写成报出根后，回放算出的
            # gap_bars（标记K→报出根）恒为 0 —— 真实滞后被隐藏了。
            # 这里先把真正的极值时间存进 `anchor_dt`（仅显示/审计用），
            # 再按 R70 口径覆写 price_dt。
            if getattr(res, "anchor_dt", None) is None:
                res.anchor_dt = getattr(res, "price_dt", None)
            res.price_dt = self._last_dt
        # ---- 第三类点「同一中枢只报一次」（R36）----
        # 第一次回抽失败（回到中枢）不登记；只有真正报出三买/三卖才锁定该中枢。
        # 防止同一中枢延伸过程中，后续每次离开/回抽都重复标三买/三卖。
        # R123（2026-12-17 用户拍板）：**分型三买/三卖候选**不写此闸 —— 它按回试低点
        # 移动（回试继续新低：旧候选被跌破打×、按新低再报；见 `_seg_fractal_third_candidate`）；
        # 只有**结构确认**的三买/三卖才锁定本中枢（同中枢只报一次）。
        if (getattr(res, "has_signal", False)
                and str(getattr(res, "point_type", "")) in (
                    "seg_buy3", "seg_sell3")
                and str(getattr(res, "trigger_mode", None)) != "fractal"):
            _state3 = getattr(self, "_third_state", None)
            if not isinstance(_state3, dict):
                _state3 = self._third_state = {}
            _side3 = "buy" if is_buy else "sell"
            _zs3 = zss[-1]
            _key3 = self._zs_identity(_zs3, segs)
            # R125（2026-12-18）：原实现「报出即锁死**整个中枢**」过严 —— 原文 20 课
            # 「必须是第一次」指的是「**每一次离开**之后的第一次回抽/反抽」，不是
            # 「每个中枢只能报一次」。若该三买/三卖随后被打破、价格回到中枢（中枢
            # 延伸），之后**再次离开**后的第一次回抽仍可构成新的三买/三卖。
            # ⇒ 闸门键从「同中枢」细化为「**同中枢 + 同一离开段**」：
            #   同一离开段（= 回抽段的前一段，`res.seg_idx - 1`）只报一次；
            #   新离开段（中枢延伸后再次离开）重新计「第一次」。
            # 实测 DOGEUSDT 15m 2026-12-17：12-11 三卖（0.04771）后价格回中枢、
            # 12-14→12-16 再次向下离开（低 0.0426）、12-16→12-17 反抽高点 0.04802
            # 不破 ZD 0.04827 —— 旧闸门用「同一中枢已报出过」把它挡掉了。
            _prev3 = _state3.get(_side3)
            _prev_zs3 = (_prev3.get("zs") if isinstance(_prev3, dict)
                         else _prev3)
            _prev_dep3 = (_prev3.get("dep") if isinstance(_prev3, dict)
                          else None)
            _prev_px3 = (_prev3.get("price") if isinstance(_prev3, dict)
                         else None)
            _dep3 = int(getattr(res, "seg_idx", -1)) - 1   # 离开段 = 回抽段前一段
            _px3 = getattr(res, "signal_price", None)
            _same3 = bool(_key3 and _prev_zs3 == _key3
                          and _prev_dep3 == _dep3)
            # 同一中枢、同一离开段：默认不重复；但若回抽/反抽段仍在延伸、本点被
            # **更极端的价**打破（三买更低 / 三卖更高，仍不破 ZG/ZD）→ 旧点作废、
            # 按新极值再报（同"一买一卖被新极值打破后可再报"口径）。KORU 之外的
            # DOGE 15m 实例：反抽段 12-16→12-17 虚拟延伸，三卖点随成立分型高点
            # 0.04616 → 0.04625 → 0.04802 上移，最终落在反抽段真正的高点。
            _beyond3 = False
            if _same3 and _prev_px3 is not None and _px3 is not None:
                _beyond3 = ((float(_px3) < float(_prev_px3)) if is_buy
                            else (float(_px3) > float(_prev_px3)))
            if _same3 and not _beyond3:
                res = segment_points.SegPointResult(
                    has_signal=False, is_buy=is_buy,
                    message="同一中枢、同一离开段已报出过第三类买卖点，不重复")
            elif _key3:
                _state3[_side3] = {
                    "zs": _key3,
                    "dep": _dep3,
                    "price": (float(_px3) if _px3 is not None else None),
                }

        # ---- 第一类点的「状态闸」（2026-09-27 用户规则）----
        # 「一旦报出了段的一买一卖，没有被新的价格极值打破，以及没有新的中枢重置
        #   一买一卖的状态，这个一买一卖就不再重报。」
        #
        # 上面的方案 A（形态② 参照并入「中枢之后的同向段极值」）已能压掉同一个"离开"
        # 的重复，但实测仍留一个漏网的：BTCUSDT 15m #4415 的离开段高 81849 < 先前的
        # 81951、且**同一中枢**(67..70) → 参照是 71 的 81741，81849>81741 仍然放行。
        # ⇒ 必须按"**已报出的那个极值**"再兜一道。
        #
        # ⚠️ **幂等**：同一个离开段（`leave_seg.start_dt` 相同）重复查询一律放行 ——
        #    `panels/data._replay_seg_point_history` 与 `main.py` 每根都会各查一次，
        #    若闸门在第二次查询上翻脸，会出现"同一根两种结论"。
        # ⚠️ 2026-12-13 D9 修复：原条件要求 `leave_seg is not None`，导致
        #   **分型触发候选**（SEG_BP_TRIGGER=fractal，非原文路径但保留）产出的一买
        #   完全不登记 → 二买前提门永远查不到该中枢的一买 → **二买/二卖 0 次**（实测
        #   BTCUSDT 4h 4600 根回放：buy1 19 次、buy3 5 次、buy2 零次）。
        #   现改为：锚定极值优先取离开段极值，没有离开段时回退到结果自带判据极值
        #   `signal_price`；「同一段」标记回退到 `seg_start_dt` / `price_dt`。
        if (getattr(res, "has_signal", False)
                and str(getattr(res, "point_type", "")) in ("seg_buy1", "seg_sell1")
                and zss):
            _pt = str(res.point_type)
            if leave_seg is not None:
                _ext = float(leave_seg.low) if is_buy else float(leave_seg.high)
                _seg_mark = getattr(leave_seg, "start_dt", None)
            else:
                _p = getattr(res, "signal_price", None)
                _ext = float(_p) if _p is not None else None
                _seg_mark = (getattr(res, "seg_start_dt", None)
                             or getattr(res, "price_dt", None))
            if _ext is None or _seg_mark is None:
                _ext, _seg_mark = None, None
            # 中枢标识用**首段起点时间**，不用 `seg_indices` 元组：段列表每根重算、
            # 下标整体平移，拿元组当键会让"同一个中枢"看起来像换了新的 → 闸门失效。
            _i0 = int(zss[-1].seg_indices[0])
            _zs_key = (str(segs[_i0].start_dt) if 0 <= _i0 < len(segs) else "")
            _st = self._seg1_state.get(_pt)
            _same_zs = _st is not None and _st["zs"] == _zs_key
            if _same_zs and _st["seg"] != _seg_mark:
                _beyond = (_ext < _st["price"]) if is_buy else (_ext > _st["price"])
                if not _beyond:
                    _cn = "买" if is_buy else "卖"
                    return segment_points.SegPointResult(
                        has_signal=False, is_buy=is_buy,
                        message=(f"同一中枢内已报过段一{_cn}（锚定价 "
                                 f"{_st['price']:.4f}），当前离开段极值 {_ext:.4f} "
                                 f"未创新{'低' if is_buy else '高'} → 不重报"))
            # 记状态：同中枢内取更极的一端；换中枢则重置为新值（= 「新的中枢重置状态」）
            self._seg1_state[_pt] = {
                "zs": _zs_key,
                "seg": _seg_mark,
                "price": (_ext if not _same_zs else
                          (min(_st["price"], _ext) if is_buy
                           else max(_st["price"], _ext))),
            }
            # ---- 一类点「按中枢登记」（2026-10-04 用户口径，供二类前提门查询）----
            # ⚠️ 与上面 `_seg1_state` 的键**刻意不同**：那里用 `zss[-1]`（末段中枢，服务
            #    「同中枢不重报」闸），而二类前提门要问的是「**二类候选所属的那个中枢**下
            #    有没有已报出的一类点」——二者是 `_zs_before(候选段)` 这同一种口径
            #    （一类点的候选段 == 二类候选段，见 `segment_points.second_point`）。
            #    实测（BTCUSDT 15m 离线 5000 根）：一卖只落 1 个中枢、二卖候选横跨 3 个
            #    ⇒ 单记录必然被覆盖 ⇒ 本门恒不触发。**必须按中枢分桶累积**。
            #    每桶存「锚定价位」（同中枢取更极的一端）；查询侧再用最新 K 线极值复算
            #    broken（两态可恢复）。
            _czs = segment_points._zs_before(zss, int(res.seg_idx))
            _czs_key = self._zs_identity(_czs, segs) if _czs is not None else ""
            if _czs_key:
                _bucket = self._seg1_by_zs.setdefault(_pt, {})
                _prev_c = _bucket.get(_czs_key)
                _bucket[_czs_key] = {
                    "seg": _seg_mark,
                    "price": (_ext if _prev_c is None else
                              (min(float(_prev_c["price"]), _ext) if is_buy
                               else max(float(_prev_c["price"]), _ext))),
                }
        return res

    def _seg_fractal_candidate(self, is_buy: bool):
        """分型触发候选（R31）。只做临时候选，结构确认仍由 scan_points/main 完成。"""
        if str(getattr(config, "SEG_BP_TRIGGER", "")) != "fractal":
            return None
        try:
            bars = self.bars
            segs = self.seg_list
            zss = self.seg_zs_list
            fx = self.fx_list[-1] if self.fx_list else None
            if len(bars) < 3 or not segs or not zss or fx is None:
                return None
            mark = str(getattr(fx, "mark", "") or "").lower()
            want_top = not is_buy
            if want_top and not ("顶" in mark or "top" in mark):
                return None
            if (not want_top) and not ("底" in mark or "bot" in mark):
                return None
            cur_i = len(bars) - 1
            _fx_s = str(getattr(fx, "dt", ""))
            fx_i = None
            for i in range(cur_i, -1, -1):
                if str(getattr(bars[i], "dt", "")) == _fx_s:
                    fx_i = i
                    break
            if fx_i is None or cur_i - fx_i != 1:
                return None
            last_idx = len(segs) - 1
            last = segs[last_idx]
            want_dir = "up" if not is_buy else "down"
            if str(getattr(last, "direction", "")) != want_dir:
                return None
            # R68：虚拟段「成立」的时刻是末笔终点分型 end_fx_dt，而不是段内
            # 极值笔 end_dt。end_dt 常在极值点，可能比虚拟段成立早 10~20 根；
            # 用它做门会把分型候选拖到结构确认之后（+19/+23/+58 的根因）。
            _virtual_end = (getattr(last, "end_fx_dt", None)
                            or getattr(last, "end_dt", None))
            if str(_virtual_end) != _fx_s:
                return None
            # 用户口径：只在该虚拟段成立的那一根分型上触发；
            # 已确认段已有结构点，不再冒充分型候选。
            if bool(getattr(last, "confirmed", False)):
                return None
            if str(getattr(last, "kind", "normal")) not in ("provisional", "normal"):
                return None
            # R36：三买/三卖候选只允许「离开段之后的第一次回试分型」。
            # 同一离开段上后续的每个回抽/回试顶底分型都不再重复出候选。
            _same_mark = ("顶" in mark or "top" in mark)
            _prior_retest = [
                f for f in self.fx_list[:-1]
                if str(getattr(f, "dt", "")) > str(_virtual_end or "")
                and (("顶" in str(getattr(f, "mark", "")).lower()
                      or "top" in str(getattr(f, "mark", "")).lower()) == _same_mark)
            ]
            if _prior_retest:
                return None
            zs = zss[-1]
            enter_idx = getattr(zs, "enter_idx", None)
            if not isinstance(enter_idx, int) or not (0 <= enter_idx < len(segs)):
                return None
            enter = segs[enter_idx]
            if str(getattr(enter, "direction", "")) != want_dir:
                return None
            # 当前段必须是 A 之后的 n：不能用 body_end_of（它含延伸段，会把合法的 n 拒掉）。
            _body_idxs = getattr(zs, "body_indices", ()) or ()
            if _body_idxs:
                _body_last = max(int(x) for x in _body_idxs)
            else:
                _si = getattr(zs, "seg_indices", ()) or ()
                _body_last = int(_si[2]) if len(_si) >= 3 else int(segment_zs.body_end_of(zs))
            if last_idx <= _body_last:
                return None
            # R34：最近中枢本体之后、当前触发段之前，已经出现过更高/更低点 ⇒
            # 这只是同一中枢震荡里的次高/次低，不是「最近中枢后行情的新高/新低」。
            _prior_hi = max((float(x.high) for x in segs[_body_last + 1:last_idx]),
                            default=float("-inf"))
            _prior_lo = min((float(x.low) for x in segs[_body_last + 1:last_idx]),
                            default=float("inf"))
            # 2026-12-17 用户拍板「方案 A」：进入侧与离开侧**对称**，两侧都按连接段口径：
            #   · 进入侧 = 连接段 A→B 内同向段面积之和（`_seg_enter_side`，回退单段）；
            #   · 离开侧 = 从本中枢 `leave_idx` 起到当前触发段（= 结构侧情形2 span）的
            #     同向段面积之和；无 leave / 算不出时回退当前段单段（与结构侧回退一致）。
            # 注：此前候选侧 out 只算当前虚拟段、in 只算 enter 单段，与结构侧不一致。
            (_enter_conn, _enter_span, in_a, _enter_used,
             _enter_hi, _enter_lo, _enter_mode) = self._seg_enter_side(
                segs, zss, enter_idx, enter, want_dir)
            _leave_span = None
            _lv_i = getattr(zs, "leave_idx", None)
            if bool(getattr(config, "SEG_ENTER_SPAN", True)) \
                    and isinstance(_lv_i, int) and 0 <= _lv_i <= last_idx:
                _out_a, _no, _ous = self._seg_span_leave_area(
                    segs, (_lv_i, last_idx), want_dir)
                if _out_a > 0 and _ous:
                    out_a = float(_out_a)
                    _leave_span = (_lv_i, last_idx)
            if _leave_span is None:
                out_a, _n = self._seg_macd_area(last)
            if in_a <= 0 or out_a <= 0 or out_a >= in_a:
                return None
            # R33（2026-11-15 用户口径）：一类点的触发段必须真正突破中枢波动极值：
            #   一卖 = 新高段超越 GG；一买 = 新低段跌破 DD。只比 enter 不够。
            _gg = float(getattr(zs, "gg", getattr(zs, "zg", 0.0)) or 0.0)
            _dd = float(getattr(zs, "dd", getattr(zs, "zd", 0.0)) or 0.0)
            if is_buy:
                if float(last.low) >= float(_enter_lo):
                    return None
                if float(last.low) >= _dd:
                    return None
                if float(last.low) >= _prior_lo:
                    return None
                price = float(last.low)
                msg_head = "分型触发候选：底分型已确认，且新低跌破 DD（最近中枢后最低）"
            else:
                if float(last.high) <= float(_enter_hi):
                    return None
                if float(last.high) <= _gg:
                    return None
                if float(last.high) <= _prior_hi:
                    return None
                price = float(last.high)
                msg_head = "分型触发候选：顶分型已确认，且新高突破 GG（最近中枢后最高）"
            lvl = self._seg_div_level(zss, last)
            # R35 的正式一买趋势门保留在结构层；R67 分型候选不再被它延后。
            # 虚拟段成立当根，后续中枢链尚不可能已确认 trend；这里默认放行，
            # 让候选先带 provisional 身份报出，结构确认/撤销由 main 的生命周期处理。
            if bool(getattr(config, "SEG_BP_FRACTAL_REQUIRE_TREND", False)) and \
                    lvl != segment_divergence.LEVEL_TREND:
                return None
            # 2026-12-17（用户选 B）：**盘整背驰不冒充一买/一卖**。
            #   原文 27 课：「如果在第一个中枢就出现背驰，那不会是真正意义上的
            #   背驰，只能算是盘整背驰」→ 单中枢（consolidation）改报
            #   `seg_cons_buy/seg_cons_sell`（独立类型、不算 seg_buy1/seg_sell1、
            #   不进一卖登记/二类前提门、不落库不推送，只作图上提示）；
            #   只有趋势背驰（同向中枢链≥2）才是分型一买/一卖候选。
            _is_trend = (lvl == segment_divergence.LEVEL_TREND)
            _ptype = (
                (segment_points.SEG_BUY1 if is_buy else segment_points.SEG_SELL1)
                if _is_trend
                else (segment_points.SEG_CONS_BUY if is_buy
                      else segment_points.SEG_CONS_SELL)
            )
            _cand_kind = ("分型触发候选" if _is_trend
                          else "盘整背驰候选（单中枢，非一买一卖）")
            _msg_body = msg_head.split("：", 1)[-1]
            return segment_points.SegPointResult(
                has_signal=True,
                point_type=_ptype,
                is_buy=is_buy, level=lvl,
                message=(f"{_cand_kind}：{_msg_body}；离开段/进入段 MACD 面积 "
                         f"{out_a:.4f}/{in_a:.4f}={out_a / in_a:.3f}，"
                         f"结构确认前先推临时候选"),
                signal_price=price,
                ref_end_px=float(getattr(last, "end_px", price) or price),
                price_dt=_virtual_end,
                seg_start_dt=getattr(last, "start_dt", None),
                seg_idx=last_idx,
                zs_zd=float(getattr(zs, "zd", 0.0) or 0.0),
                zs_zg=float(getattr(zs, "zg", 0.0) or 0.0),
                zs_start_dt=(getattr(segs[int(zs.seg_indices[0])], "start_dt", None)
                             if getattr(zs, "seg_indices", None)
                             and 0 <= int(zs.seg_indices[0]) < len(segs) else None),
                area_in=float(in_a), area_out=float(out_a),
                ratio=float(out_a / in_a),
                confidence="低", provisional=True,
                trigger_mode="fractal",
            )
        except Exception as exc:  # noqa: BLE001  候选层绝不影响主链路
            logger.debug("分型触发候选异常（忽略）：%s", exc)
            return None

    def _seg_fractal_third_candidate(self, is_buy: bool):
        """第三类买卖点的「回试低点」早候选（2026-12-17 按原文重做，R123）。

        原文（第 20 课）：
          「第三类买卖点定理：一个次级别走势类型向上离开缠中说禅走势中枢，然后以
            一个次级别走势类型回试，其低点不跌破 ZG，则构成第三类买点；一个次级别
            走势类型向下离开缠中说禅走势中枢，然后以一个次级别走势类型回抽，其高点
            不升破 ZD，则构成第三类卖点。」
          「注意，第三类买卖点比第一、二类要后知后觉……并不是任何回调回抽都是
            第三类买卖点，必须是第一次。」
        ⇒ 真正确认（回试＝一个次级别走势类型＝一段）仍由结构侧 `third_point` 负责；
          本函数只做**图上候选**（不推送/不落库，main.seg_point_event_payload 返回 None）：
            · 离开段：中枢本体之后第一根方向正确且突破 ZG（三卖：跌破 ZD）的可用段，
              且它仍是最后一根可用段（回试还没成为独立段——成了就交给结构判定）；
            · 回试：底（顶）分型刚确认，且是离开段终点之后的**反向笔终点**（候选层
              用「次次级别一笔」近似「回试已开始」；否则离开段上涨途中的小回调也会
              被误当回试——R36 旧候选的毛病）；
            · 低点 ≥ ZG（三卖：高点 ≤ ZD）—— 用户 2026-12-17 口径「不跌破」取等号；
            · 回试途中曾跌破 ZG（三卖：升破 ZD）⇒ 本轮形态失败（"必须是第一次"）→ 不出；
            · 候选不写 `_third_state`（该闸门只锁结构三买/三卖）⇒ 回试继续创新低
              （仍 ≥ ZG）时旧候选被跌破打×、按新低再报（价随回试低点移动）。
        """
        if str(getattr(config, "SEG_BP_TRIGGER", "")) != "fractal":
            return None
        if not bool(getattr(config, "SEG_TENTATIVE_ENABLED", False)):
            return None
        if not bool(getattr(config, "SEG_THIRD_FRACTAL_TRIGGER_ENABLED", True)):
            return None
        try:
            bars = self.bars
            segs = self.seg_list
            zss = self.seg_zs_list
            fx = self.fx_list[-1] if self.fx_list else None
            if len(bars) < 3 or not segs or not zss or fx is None:
                return None
            want_top = not is_buy
            mark = str(getattr(fx, "mark", "") or "").lower()
            if want_top and not ("顶" in mark or "top" in mark):
                return None
            if (not want_top) and not ("底" in mark or "bot" in mark):
                return None
            cur_i = len(bars) - 1
            _fx_s = str(getattr(fx, "dt", ""))
            fx_i = None
            for i in range(cur_i, -1, -1):
                if str(getattr(bars[i], "dt", "")) == _fx_s:
                    fx_i = i
                    break
            if fx_i is None or cur_i - fx_i != 1:
                return None
            zs = zss[-1]
            want_leave = "up" if is_buy else "down"       # 三买离开向上；三卖离开向下
            base = int(segment_zs.body_end_of(zs))
            # 离开段：中枢本体之后第一根方向正确、突破 ZG/ZD 的可用段
            leave_idx = None
            for i in range(base + 1, len(segs)):
                s = segs[i]
                if not segment_points._usable(s, True) or s.direction != want_leave:
                    continue
                broke = (float(s.high) > float(zs.zg)) if is_buy \
                    else (float(s.low) < float(zs.zd))
                if broke:
                    leave_idx = i
                    break
            if leave_idx is None:
                return None
            # 候选阶段：回试还没成为独立段 —— 最后一根可用段仍是离开段
            # （回试段一旦成立 → 结构侧 third_point 接管；候选让位）
            if leave_idx != segment_points._last_usable_idx(segs, True):
                return None
            leave = segs[leave_idx]
            # 分型必须出现在离开段终点之后（= 回试时间内）
            if _fx_s < str(getattr(leave, "end_dt", "")):
                return None
            # 「必须是第一次」：本轮离开后的回试若曾回到中枢内 → 形态失败，不再出候选
            _post = [b for b in bars
                     if str(getattr(b, "dt", "")) > str(getattr(leave, "end_dt", ""))]
            if is_buy:
                _los = [float(b.low) for b in _post
                        if getattr(b, "low", None) is not None]
                if _los and min(_los) < float(zs.zg):
                    return None
            else:
                _his = [float(b.high) for b in _post
                        if getattr(b, "high", None) is not None]
                if _his and max(_his) > float(zs.zd):
                    return None
            # 回试至少走出反向一笔，且本分型正是该笔终点（候选层用次次级别一笔近似
            # 「回试已开始」；原文要求的「次级别走势类型=段」仍由结构侧确认）
            bis = getattr(self, "bi_list", None) or []
            if not bis:
                return None
            last_bi = bis[-1]
            _bi_up = segment._bi_dir_up(last_bi)
            if _bi_up == is_buy:          # 三买要向下笔；三卖要向上笔
                return None
            if str(getattr(last_bi, "edt", "")) != _fx_s:
                return None
            if str(getattr(last_bi, "sdt", "")) < str(getattr(leave, "end_dt", "")):
                return None
            # 回试笔必须**破坏前一笔的起点**（三买：向下笔跌破前一根向上笔的起点；
            # 三卖镜像：向上笔升破前一根向下笔的起点）—— 否则只是离开段上涨里的浅回调，
            # 不是回试（KORU 5m 实例：12-16 19:40 低点 6.133 > 前向上笔起点 5.866，
            # 属离开段内部回调，应当排除；01:15 的 5.969 < 前向上笔起点 6.133 ✓）。
            if len(bis) < 2:
                return None
            prev_bi = bis[-2]
            if is_buy:
                _pl = getattr(prev_bi, "low", None)
                _ll = getattr(last_bi, "low", None)
                if _pl is None or _ll is None or float(_ll) >= float(_pl):
                    return None
            else:
                _ph = getattr(prev_bi, "high", None)
                _lh = getattr(last_bi, "high", None)
                if _ph is None or _lh is None or float(_lh) <= float(_ph):
                    return None
            if is_buy:
                low = getattr(fx, "low", None)
                if low is None or float(low) < float(zs.zg):   # 低点 ≥ ZG（不跌破，取等号）
                    return None
                price = float(low)
                msg_head = "三买回试低点候选：底分型已确认且低点未跌破 ZG"
            else:
                high = getattr(fx, "high", None)
                if high is None or float(high) > float(zs.zd):  # 高点 ≤ ZD
                    return None
                price = float(high)
                msg_head = "三卖反抽高点候选：顶分型已确认且高点未升破 ZD"
            return segment_points.SegPointResult(
                has_signal=True,
                point_type=(segment_points.SEG_BUY3 if is_buy
                            else segment_points.SEG_SELL3),
                is_buy=is_buy, level=None,
                message=(f"{msg_head}；候选价 {price:.4f}（分型极值），"
                         f"回试段成立后由结构确认"),
                signal_price=price,
                price_dt=getattr(fx, "dt", None),
                seg_start_dt=getattr(leave, "end_dt", None),
                seg_idx=leave_idx,
                zs_zd=float(getattr(zs, "zd", 0.0) or 0.0),
                zs_zg=float(getattr(zs, "zg", 0.0) or 0.0),
                zs_start_dt=(getattr(segs[int(zs.seg_indices[0])], "start_dt", None)
                             if getattr(zs, "seg_indices", None)
                             and 0 <= int(zs.seg_indices[0]) < len(segs) else None),
                confidence="低", provisional=True,
                trigger_mode="fractal",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("三买/三卖分型候选异常（忽略）：%s", exc)
            return None

    def _seg_end_fx(self, seg):
        """回试段终点分型（「成立分型」）—— R124（2026-12-18 用户口径）。

        在 `fx_list` 里按回试段终点时间（优先 `end_fx_dt`，回退 `end_dt`）取分型对象；
        取不到返回 None。三买/三卖标记的价位 = 该分型的低点（三卖：高点）。
        """
        if seg is None:
            return None
        _t = getattr(seg, "end_fx_dt", None) or getattr(seg, "end_dt", None)
        if _t is None:
            return None
        _s = str(_t)
        for f in reversed(getattr(self, "fx_list", None) or []):
            if str(getattr(f, "dt", "")) == _s:
                return f
        return None

    def _third_point_fx_anchor(self, res, segs, is_buy: bool):
        """R124：三买/三卖标记改锚「成立分型」极值（回试段终点分型）。

        用户 2026-12-18 口径：三买/三卖判据 = **第三笔成立**（回试虚拟段成立）
        + 回调没有任何极值回到中枢（低点 ≥ ZG / 高点 ≤ ZD），**由成立分型触发、
        标记成立分型的低点/高点**。
        触发根仍是回试段成立当根（结构 `third_point`）；本方法只把
        `signal_price` / `price_dt` 从「回试段极值 + 极值时间」改成「成立分型极值 +
        分型时间」。随后 `_seg1_gate_and_register` 的 R70 规则把**报出根**写进
        `price_dt`、分型时间存进 `anchor_dt` → 图上 `+N根` = 分型确认 → 报出
        （KORU 5m 2026-12-17 三买：成立分型 03:35 低 5.981，报出 03:45 → +2 根；
         回试段最低点 5.969 在第 1 笔 01:15，不再作为标记）。
        """
        try:
            if not getattr(res, "has_signal", False):
                return res
            if str(getattr(res, "point_type", "")) not in (
                    "seg_buy3", "seg_sell3"):
                return res
            if str(getattr(res, "trigger_mode", None)) == "fractal":
                return res          # 分型候选（R123，已停用）自带分型锚
            _si = getattr(res, "seg_idx", -1)
            _seg = (segs[_si]
                    if isinstance(_si, int) and 0 <= _si < len(segs) else None)
            _fx = self._seg_end_fx(_seg)
            if _fx is None:
                return res
            _ext = (getattr(_fx, "low", None) if is_buy
                    else getattr(_fx, "high", None))
            if _ext is None:
                return res
            res.signal_price = float(_ext)
            res.price_dt = getattr(_fx, "dt", None) or res.price_dt
            return res
        except Exception:  # noqa: BLE001  锚改写失败不影响主判定
            return res

    def _seg_points_impl(self, is_buy: bool) -> segment_points.SegPointResult:
        """段级买卖点判定的锁内实现（调用方已持 _struct_guard）。"""
        segs = self.seg_list
        if not segs:
            return segment_points.SegPointResult(
                has_signal=False, is_buy=is_buy, message="无线段（笔数不足或未成段）")
        zss = self.seg_zs_list
        if not zss:
            return segment_points.SegPointResult(
                has_signal=False, is_buy=is_buy,
                message="暂无段中枢（连续 3 段无公共重叠区）")

        # R69：虚拟段成立当根的分型候选优先于结构点。
        # 之前 candidate 只在 scan_points 无结果时才调用；结构层若同一根返回
        # 二/三类点，就把一类分型候选吞掉了，回放里只剩 triggerMode=None。
        # 用户口径：一买的分型候选必须在虚拟段成立当根先报，后续再确认/撤销。
        if str(getattr(config, "SEG_BP_TRIGGER", "")) == "fractal":
            _cand_first = self._seg_fractal_candidate(is_buy)
            if _cand_first is not None:
                _cand_first = self._seg1_gate_and_register(_cand_first, is_buy, segs, zss, None)
                return _cand_first

        # 第一类：直接复用段背驰的形态 + 力度裁决（一买≡底背驰 / 一卖≡顶背驰）。
        # 段背驰自身有缓存，此处零重复计算。
        sdiv = self.check_segment_divergence()
        leave_seg, leave_idx = None, -1
        if getattr(sdiv, "has_divergence", False):
            li = getattr(sdiv, "leave_seg_idx", -1)
            # 优先使用背驰计算实际消费的 leave 对象（连接段可能是合成对象）；
            # 仅在没有对象时才回退到 segs[leave_idx]。
            _leave_obj = getattr(sdiv, "leave_seg", None)
            if _leave_obj is not None:
                leave_seg = _leave_obj
                leave_idx = li if isinstance(li, int) else -1
            elif isinstance(li, int) and 0 <= li < len(segs):
                leave_seg, leave_idx = segs[li], li
        # 2026-11-18 R70：一类点禁止后验回填（`price_dt = 报出根`、`anchor_dt = 真实极值`）。
        # R127（2026-12-18 用户拍板「放大虚拟段权限」）：原实现还要求「离开段对象就是
        # 当前最末虚拟段（`segs[-1]` 且未确认）」；放大后背驰的离开侧常常是**连接段**
        # （合成对象，span 从本中枢离开段到当前最末可用段）—— 改为按「**离开侧是否止于
        # 当前最后一个可用段**」判「当前虚拟段参与」：
        #   `sdiv.leave_seg_idx == 最后可用段下标` ⇒ 离开/连接段覆盖当前虚拟尾 → 允许；
        #   若背驰来自早已走完的旧段（leave 止于历史段）仍拒绝（避免 7:30 才发现 1:45
        #   极值那类回填）。结果带 provisional / tentative，由暂定生命周期与回溯对账纠正。
        _lu_idx = (segment_points._last_usable_idx(segs, True) if segs else -1)
        _tail_leave_ok = bool(
            segs and leave_seg is not None and _lu_idx >= 0
            and int(getattr(sdiv, "leave_seg_idx", -1)) == _lu_idx)
        if getattr(sdiv, "has_divergence", False) and not _tail_leave_ok:
            sdiv = replace(
                sdiv, has_divergence=False,
                message="背驰离开侧不是当前末段（旧段），禁止后验回填一类点")
            leave_seg, leave_idx = None, -1

        # ---- 二类前提门（2026-10-04 用户口径）：一类点作废 ⇒ 同中枢的二类点不成立 ----
        # 「二卖必须要以一卖为前提……如果一类买卖点被作废了，同一个中枢的二类买卖点
        #   也不允许成立，直到下一个中枢刷新。但三类买卖点不受影响。」
        # 语义见 `_seg1_broken_for_zs`；**只传给第二类**（第一类/第三类不接收）⇒
        # 三类点天然不受此门影响。开关关闭时传 None（＝退回旧行为，零开销）。
        _seg1_broken_fn = None
        if bool(getattr(config, "SEG_BP2_REQUIRE_SEG1_ALIVE", True)):
            def _seg1_broken_fn(_zs, _b=is_buy):   # noqa: E306  闭包绑定当根 is_buy
                return self._seg1_broken_for_zs(_b, _zs)
        # ---- 存在性前提门（2026-10-05 用户口径 B）：该中枢下无一类点 ⇒ 无二类点 ----
        # 与上面 `_seg1_broken_fn` 互补（那条管"存在但作废"，这条管"根本不存在"）。
        # 开关关闭时传 None（＝退回旧行为，零开销）。
        _seg1_exist_fn = None
        if bool(getattr(config, "SEG_BP2_REQUIRE_SEG1_EXIST", True)):
            def _seg1_exist_fn(_zs, _b=is_buy):    # noqa: E306
                return self._seg1_exist_for_zs(_b, _zs)
        # R35：二类直接取一类点的实际锚定价，不再要求“三段夹心”。
        _pt1 = (segment_points.SEG_BUY1 if is_buy
                else segment_points.SEG_SELL1)
        def _seg1_info_fn(_zs):                    # noqa: E306
            bucket = getattr(self, "_seg1_by_zs", {}).get(_pt1) or {}
            try:
                key = self._zs_identity(_zs, segs)
            except Exception:  # noqa: BLE001
                return None
            return bucket.get(key) if key else None

        res = segment_points.scan_points(
            segs, zss, is_buy,
            sdiv=sdiv, leave_seg=leave_seg, leave_idx=leave_idx,
            # 第二类判定需要「一买候选 vs 进入段」的力度比较，注入段级面积取数
            area_fn=lambda s: self._seg_macd_area(s)[0],
            require_trend=bool(getattr(config, "SEG_BP1_REQUIRE_TREND", False)),
            require_div=bool(getattr(config, "SEG_BP2_REQUIRE_DIV", True)),
            allow_tentative=bool(getattr(config, "SEG_TENTATIVE_ENABLED", False)),
            seg1_broken_fn=_seg1_broken_fn,
            seg1_exist_fn=_seg1_exist_fn,
            seg1_info_fn=_seg1_info_fn,
        )
        # R124（2026-12-18 用户口径）：三买/三卖标记 = 成立分型极值（回试段终点分型）。
        # 须在 R70 覆写之前调用：此处 price_dt 仍=分型时间 → gate 存 anchor_dt、写报出根。
        res = self._third_point_fx_anchor(res, segs, is_buy)
        # 2026-11-18 R70：结构点时刻 = 当前报出根，不许回填到更早的极值。
        # 分型候选的 price_dt 是虚拟段端点分型（当前/前一根），保留不覆盖。
        res = self._seg1_gate_and_register(res, is_buy, segs, zss, leave_seg)

        # ---- 二类点「同一中枢不重报」闸（2026-10-05 用户口径 C / 方案 A）----
        # 一类点早有此闸（上面 `_seg1_state`），**二类点此前一直缺** ⇒ 用户报障：
        # BTC 15m 同一中枢被反复报出 72 次二卖、图上留下 14 个标记。本闸补齐对称性。
        #
        # 规则（与 `_seg1_state` 同构）：
        #   · 键 = (点类型, 中枢稳定标识 `res.zs_start_dt`)；
        #   · 同一中枢内已报过 ⇒ 仅当本次**回调段极值**更极端才放行（二卖看更高点、
        #     二买看更低点）；否则"不重报"；
        #   · 换新中枢 ⇒ 重置为新值（＝"新的中枢刷新状态"）。
        # ⚠️ **幂等**：同一个锚定段（`seg_start_dt` 相同）重复查询一律放行 ——
        #    `panels.data` 回放与 `main.py` 实时链路每根各查一次，闸门若在第二次翻脸，
        #    会出现"同一根 K 线两种结论"（`_seg1_state` 处同款注释）。
        if (getattr(res, "has_signal", False)
                and str(getattr(res, "point_type", "")) in ("seg_buy2", "seg_sell2")
                and bool(getattr(config, "SEG_BP2_SAME_ZS_ONCE", True))):
            _state2 = getattr(self, "_seg2_state", None)
            _pt2 = str(res.point_type)
            _zs_key2 = str(getattr(res, "zs_start_dt", "") or "")
            _anchor2 = (segs[res.seg_idx]
                        if isinstance(getattr(res, "seg_idx", -1), int)
                        and 0 <= res.seg_idx < len(segs) else None)
            if isinstance(_state2, dict) and _zs_key2 and _anchor2 is not None:
                try:
                    _ext2 = (float(_anchor2.high) if not is_buy
                             else float(_anchor2.low))
                except Exception:  # noqa: BLE001  取不到极值 → 不参与本闸
                    _ext2 = None
                if _ext2 is not None:
                    _st2 = _state2.get(_pt2)
                    _same2 = (_st2 is not None and _st2.get("zs") == _zs_key2)
                    _new_seg2 = (_st2 is None
                                 or _st2.get("seg") != res.seg_start_dt)
                    if _same2 and _new_seg2:
                        _prev2 = float(_st2.get("price", _ext2))
                        _beyond2 = (_ext2 < _prev2) if is_buy else (_ext2 > _prev2)
                        if not _beyond2:
                            _cn = "买" if is_buy else "卖"
                            return segment_points.SegPointResult(
                                has_signal=False, is_buy=is_buy,
                                message=(f"同一中枢内已报过段二{_cn}（回调极值 "
                                         f"{_prev2:.4f}），当前回调极值 {_ext2:.4f} "
                                         f"未创新{'低' if is_buy else '高'} → 不重报"))
                    _state2[_pt2] = {
                        "zs": _zs_key2,
                        "seg": res.seg_start_dt,
                        "price": (_ext2 if not _same2 else
                                  (min(float(_st2["price"]), _ext2) if is_buy
                                   else max(float(_st2["price"]), _ext2))),
                    }

        # 末端虚线段（2026-09-19 双模式）：provisional 预判信号仅在【结束分型成型】
        # 时触发——锚定段（虚线段）的最后一笔方向必须与段方向**相反**（反向分型出现）；
        # 末笔仍顺段方向延伸 = 分型未成型/已被新极值破坏 → 不触发（已推送的由 main
        # 的暂定撤销链路收回）。六类买卖点共用此门；确认信号不受影响。
        #
        # ⚠️ 2026-09-26：本门**按 `config.SEG_BP_TRIGGER` 分流**（用户拍板加档位开关）：
        #   · "reversed_bi"（默认）= 上面的原语义：等锚定段之后**走完一根反向笔**。
        #   · "segment_formed"     = **段一成型即触发**：只要锚定段已成立（3 笔齐、
        #       端点分型已是**成立的笔**的端点），就允许出信号并即时提醒。
        #
        # 为什么要有这一档（实测，BTCUSDT 15m / ETHUSDT 1h / BNBUSDT 15m）：
        #   段端点的等待链是「① 分型成立 →(中位 1 根)→ ② 段成型 →(中位 8~11 根)→ ③ 反向笔走完」。
        #   原语义卡在 ③，实际比"分型成立"多等了整整一根笔 ⇒ 段点晚报 8~11 根。
        #   改到 ② 可提前 8~11 根，且**不动笔/段划分**（因此中枢/背驰/历史都不受影响）。
        # 代价（实测）：点量 +42~56%，且新增点里多数锚定段最终会被重锚 ⇒ **撤销变多**。
        #   缓解：早触发的点仍走"暂定"通道（不落库、不记账，带「已撤销」补发与「已确认」升级）。
        # 评估依据与分档理由见 `docs/03-方案与实施/段买卖点触发时机_提前方案_2026-09-26.md`。
        if (getattr(res, "has_signal", False)
                and getattr(res, "provisional", False)
                and str(getattr(config, "SEG_BP_TRIGGER", "reversed_bi")) == "reversed_bi"):
            anchor = (segs[res.seg_idx]
                      if 0 <= res.seg_idx < len(segs) else None)
            last_bi = (self.bi_list[-1]
                       if self.bi_list else None)
            if anchor is not None and last_bi is not None:
                anchor_up = anchor.direction == "up"
                last_up = segment._bi_dir_up(last_bi)
                if last_up == anchor_up:
                    return segment_points.SegPointResult(
                        has_signal=False, is_buy=is_buy,
                        message="末端虚线段结束分型未成型（末笔仍顺段延伸），暂不触发")
        # ---- R31：分型触发候选（结构无结果时补候选）----
        if not getattr(res, "has_signal", False):
            _cand = self._seg_fractal_candidate(is_buy)
            if _cand is None:
                _cand = self._seg_fractal_third_candidate(is_buy)
            if _cand is not None:
                # ⚠️ 2026-12-15 修复：R36 的「同中枢只报一次」闸门只在结构路径
                #    （下方 `_seg1_gate_and_register`）调用；分型三类候选在这里
                #    才赋值 → 绕过了闸门 ⇒ 打开 SEG_THIRD_FRACTAL_TRIGGER_ENABLED
                #    会每个回试分型都出候选（实测 BABABUSDT 15m 3000 根：52 个
                #    seg_sell3 vs 结构口径 1 个）。现在补走同一闸门。
                res = self._seg1_gate_and_register(_cand, is_buy, segs, zss, None)

        # ---- 多级别走势共振回填（2026-09-23 用户需求）----
        # 买点（一/二/三买，锚在向下离开/底背驰）→ 信号方向"down"；卖点 → "up"。
        if getattr(res, "has_signal", False):
            _ms = self.market_state()
            res.base_trend = _ms["base"]["type"]
            res.high_trend = _ms["high"]["type"]
            res.trend_move = _ms["base"]["move"]
            _dir = "down" if is_buy else "up"
            res.resonance = self._resonance(_dir, _ms)
            res.resonance_level = (self.resonance_level(_dir, _ms)
                                   if res.resonance else None)
        return res

    def check_segment_buy_point(self) -> segment_points.SegPointResult:
        """检测段级一买/二买/三买，返回 SegPointResult（优先级：一 → 三 → 二）。

        与 `check_buy_point()`（笔级）完全独立的命名空间：段级结果不写
        buy1_fired 等笔级状态，两者可同根K线各自成立、各自推送。
        """
        gate = self._seg_points_gate(True)
        if gate is not None:
            return gate
        with self._struct_guard():
            cache = getattr(self, "_seg_bp_cache", None) or {}
            if True not in cache:
                cache[True] = self._seg_points_impl(True)
                self._seg_bp_cache = cache
            _r = cache[True]
            if getattr(_r, "has_signal", False):
                self._diag_note("seg_point", str(getattr(_r, "point_type", "")))
                self._track_buy1_dd(_r)
        return _r

    def _track_buy1_dd(self, res) -> None:
        """一买成立时记录「最后一个中枢的 DD」用于 29 课反弹校验（只读）。"""
        try:
            if str(getattr(res, "point_type", "")) != "seg_buy1":
                return
            zss = self.seg_zs_list
            if not zss:
                return
            dd = float(getattr(zss[-1], "dd", getattr(zss[-1], "zd", 0.0)))
            sdt = getattr(res, "t", None) or getattr(self, "_last_dt", None)
            cur = getattr(self, "_buy1_dd_state", None)
            # 同一根信号K线只记一次；新的一买覆盖旧状态
            if cur and cur.get("signal_dt") == sdt:
                return
            self._buy1_dd_state = {"dd": dd, "signal_dt": sdt}
        except Exception:  # noqa: BLE001
            pass

    @property
    def buy1_dd_validation(self) -> dict | None:
        """29 课：一买之后的反弹**必然触及最后一个中枢的 DD**。

        返回 `segment_points.buy1_dd_validation` 的结果（含 status:
        touched / pending / weak / no_data）。**只读**，不参与信号否决
        （用户 2026-12-13 拍板「只做 ①」）。
        """
        st = getattr(self, "_buy1_dd_state", None)
        if not st:
            return None
        return segment_points.buy1_dd_validation(
            signal_dt=st.get("signal_dt"), dd=float(st.get("dd") or 0.0),
            bars=self.bars)

    def small_to_large_44(self) -> dict:
        """第 44 课「小背驰-大转折定理」必要条件校验（用户 2026-12-14 拍板实现）。

        原文：「小级别顶背驰引发大级别向下的**必要条件**是该级别走势的**最后一个次级别
        中枢出现第三类卖点**；小级别底背驰引发大级别向上的必要条件是该级别走势的
        最后一个次级别中枢出现第三类买点。」「只有必要条件，没有充分条件。」

        本项目层级映射：本级别=段中枢级别；次级别=**笔**（笔中枢 + 笔级三类点）。
        **只读诊断**，不否决、不新增信号。
        """
        try:
            import same_level_44 as sl44
            sdiv = self.check_segment_divergence()
            if not bool(getattr(sdiv, "has_divergence", False)):
                return sl44.evaluate(div_type=None, sub_last_zs_present=False,
                                     sub_point_type=None, sub_zs_after_point=False)
            d = str(getattr(sdiv, "div_type", "") or "")
            zss_bi = list(self.valid_zs_list or [])
            last_zs = zss_bi[-1] if zss_bi else None
            r = (self.check_sell_point() if d == "seg_top"
                 else self.check_buy_point())
            has = bool(getattr(r, "has_signal", False))
            pt = None
            if has:
                pt = (getattr(r, "sell_type", None)
                      or getattr(r, "buy_type", None))
            on_last = False
            if pt and last_zs is not None:
                try:
                    _zd = float(getattr(r, "zs_zd", 0) or 0)
                    _zg = float(getattr(r, "zs_zg", 0) or 0)
                    on_last = (abs(_zd - float(last_zs.zd)) < 1e-9
                               and abs(_zg - float(last_zs.zg)) < 1e-9)
                except Exception:  # noqa: BLE001
                    on_last = False
            return sl44.evaluate(div_type=d,
                                 sub_last_zs_present=last_zs is not None,
                                 sub_point_type=pt, sub_zs_after_point=on_last)
        except Exception as exc:  # noqa: BLE001
            return {"expect": None, "need": None, "satisfied": False,
                    "status": "failed", "message": f"44课校验异常：{exc}"}

    def check_segment_sell_point(self) -> segment_points.SegPointResult:
        """检测段级一卖/二卖/三卖（与买点完全镜像）。"""
        gate = self._seg_points_gate(False)
        if gate is not None:
            return gate
        with self._struct_guard():
            cache = getattr(self, "_seg_bp_cache", None) or {}
            if False not in cache:
                cache[False] = self._seg_points_impl(False)
                self._seg_bp_cache = cache
            _r = cache[False]
            if getattr(_r, "has_signal", False):
                self._diag_note("seg_point", str(getattr(_r, "point_type", "")))
        return _r

    # ------------------------------------------------------------ 背驰段状态机
    def _get_div_state(self) -> DivergenceState:
        """取（并按需懒建）背驰段状态机。

        懒建是为了兼容 tests 里用 `ChanlunEngine.__new__` 直接构造引擎的场景
        （不经过 __init__）；正常路径下 __init__ 已初始化。
        """
        st = getattr(self, "_divergence_state", None)
        if st is None:
            st = DivergenceState()
            self._divergence_state = st
        return st

    def _get_div_lock(self) -> threading.RLock:
        """背驰段状态机的保护锁（可重入：check_buy_point 内部会再调 check_divergence）。

        监控进程中 on_kline_close（WS 回调线程）与 heartbeat（心跳线程）都会
        调用这两个方法；状态机是共享可变状态，必须串行化访问。

        P0-2 定位：这把锁只管 `DivergenceState`（跨调用持久、会写 active/ratio/
        buy1_fired 等字段），**嵌套在 `_struct_lock` 之内**。两层分工明确：
        结构锁保证"读到的是同一根K线的结构"，状态机锁保证"状态推进不交错"。
        ⚠️ 它**不受 ENGINE_LOCK 开关影响**——即使关掉结构锁，状态机也必须串行，
        所以 ENGINE_LOCK=0 是"退回加锁前的行为"，不是"关掉所有同步"。
        """
        lk = getattr(self, "_divergence_lock", None)
        if lk is None:
            lk = threading.RLock()
            self._divergence_lock = lk
        return lk

    # ------------------------------------------------------------ 背驰检测
    def _empty_result(self, reason: str) -> DivergenceResult:
        return DivergenceResult(message=reason)

    # ---- 中枢方向 / 走势类型（原则1：趋势=≥2个依次同向中枢；原则3：中枢方向看内部构造）----
    @staticmethod
    def _zs_direction(zs) -> Direction:
        """中枢方向：依据中枢**内部构造**（构成中枢的第一笔方向）。

        上涨中枢：第一笔为向上笔(Direction.Up)；下跌中枢：第一笔为向下笔(Direction.Down)。

        ⚠️ 与「趋势移动方向」是两个**独立维度**：实证中「上涨中枢依次下移」构成的
        是**下跌趋势**（下跌途中的反弹中枢），切勿把二者混为一谈。

        ⚠️ S2 补：返回值**归一化为 czsc 的 `Direction`**。中枢的第一笔可能是自研
        `bi_build.Bi`（`BI_ENGINE=refined` 时），其 `direction` 是自研枚举；若不归一化，
        调用方 `== Direction.Up`（czsc 枚举）会因 pyo3 侧不认外部对象而误判为 False。
        """
        d = zs.bis[0].direction
        return Direction.Up if _dir_is_up(d) else Direction.Down

    @staticmethod
    def _zs_overlap(prev_zs, cur_zs) -> bool:
        """两个中枢的**箱体区间 [zd,zg] 是否重叠** —— 中枢扩张/扩展的合并判据。

        ⚠️ 2026-09-23 P0-1 解耦：本函数与趋势链判据 `_is_same_direction_move` 彻底分离。
        二者历史共用同一函数，语义却不同（合并问「是否重叠」，趋势问「是否依次不重叠」）
        → 改一处会炸另一处。解耦后两判据可独立演进。

        🔴 **2026-09-29 P1-1：生产路径已不再调用本函数** —— 扩张改为**非破坏式标注**
        （`_mark_expanded_zs`，用 **GG/DD** 原文口径）。`_merge_expanded_zs` 现只服务
        对拍脚本与应急回退（`SEG_ZS_EXPAND_NONDESTRUCTIVE=0`）。
        本函数保留"固定箱体维度"的旧语义，**不要**据它做新的扩张判据。

        注：合并放大出的「巨枢」是**用户拍板保留的口径**（2026-09-23 二次确认，
        扩张合并型 / 本级别长延伸型 / 高级别延伸雪球型三类巨枢化一律保留），
        本函数的目的**不是**防巨枢，而是保证趋势判据改动不会误伤合并口径。
        """
        return not (prev_zs.zg < cur_zs.zd or prev_zs.zd > cur_zs.zg)

    @staticmethod
    def _zs_extremes(zs) -> tuple[float, float]:
        """取中枢波动区间 (dd, gg)；缺失（笔级 MergedZS / 旧替身）时退化为箱体 [zd,zg]。"""
        dd = getattr(zs, "dd", None)
        gg = getattr(zs, "gg", None)
        zd, zg = float(zs.zd), float(zs.zg)
        return (float(dd) if dd is not None else zd,
                float(gg) if gg is not None else zg)

    @staticmethod
    def _is_same_direction_move(prev_zs, cur_zs) -> Direction | None:
        """判定 cur_zs 相对 prev_zs 是否构成「依次、同向、不重叠」的移动。

        返回：
          Direction.Up   —— 依次上移（箱体口径 prev.zg < cur.zd ／ GG/DD 口径 prev.gg < cur.dd）
          Direction.Down —— 依次下移（箱体口径 prev.zd > cur.zg ／ GG/DD 口径 prev.dd > cur.gg）
          None           —— 区间重叠（属中枢扩展，不构成依次同向移动）

        ⚠️ 只用于**趋势链**判定。扩张标注请用 `_mark_expanded_zs`（GG/DD 口径、
        非破坏式）；`_zs_overlap` 现仅服务已停用的破坏式合并（应急回退）。

        档位由 `config.TREND_CRITERION` 决定（三档，详见 config 注释）：
          "ggdd"（默认·原文最严）—— 后 DD > 前 GG ／ 后 GG < 前 DD；
          "moderate"（折中）—— 后 DD > 前 ZG ／ 后 GG < 前 ZD（波动不入侵前一本体）；
          "box"（旧现状）—— 后 ZD > 前 ZG ／ 后 ZG < 前 ZD（本体不挨着）。
        """
        mode = str(getattr(config, "TREND_CRITERION", "ggdd") or "ggdd").strip().lower()
        if mode != "box":
            pdd, pgg = ChanlunEngine._zs_extremes(prev_zs)
            cdd, cgg = ChanlunEngine._zs_extremes(cur_zs)
            if mode == "moderate":
                # 波动不入侵前一中枢本体：上涨看后 DD 是否越过前 ZG；下跌镜像。
                if cdd > prev_zs.zg:
                    return Direction.Up
                if cgg < prev_zs.zd:
                    return Direction.Down
                return None
            # ggdd（最严）：连波动区间都不重叠
            if pgg < cdd:
                return Direction.Up
            if pdd > cgg:
                return Direction.Down
            return None
        if prev_zs.zg < cur_zs.zd:
            return Direction.Up
        if prev_zs.zd > cur_zs.zg:
            return Direction.Down
        return None

    @classmethod
    def _mark_expanded_zs(cls, zss: list) -> list:
        """**非破坏式**中枢扩张标注（2026-09-29 P1-1，对齐 `segment_zs.py` 的 F3）。

        原文第 20 课：「两个都完全走出来的同级别中枢，其震荡高低点 GG/DD 有瞬间
        重合 → 扩张为高一级别中枢」，且**原低级别中枢仍在**（层级关系，**非替换**）。

        ⇒ 本方法只**打标记**：不合并、不替换箱体，返回列表与入参**等长**。

        判据用 **GG/DD 波动区间重叠**（与段中枢 `segment_zs.py:23-30` 同口径），
        而非箱体 `[zd,zg]` —— 原文明确说扩张看的是"震荡高低点 GG/DD"。

        ⚠️ **为什么不再合并**（旧 `_merge_expanded_zs` 的两处问题）：
          ① 语义：合并会把原中枢**删掉**，与原文"原低级别中枢仍在"冲突；
          ② 后果：合并后箱体被撑大 → 会把"依次趋势的中枢"并成万点巨枢
             （段级实测过 16k），于是才需要"用箱体口径收紧"来兜底。
        ✅ 实测（5 数据集 / 118 个有效中枢，2026-09-29）：**箱体重叠 0 次** ⇒ 旧的
          破坏式合并在真实数据上**恒为空操作**（与其 docstring 自述的"幂等"一致）；
          而按 GG/DD 口径有 **94%** 的相邻对构成扩张 —— **标记**才是正确的表达方式。

        ⚠️ **返回副本**（`dataclasses.replace`）：入参中枢**不被修改**，重复调用结果
          一致（幂等）。`bi_zs._new_zs` 产出的原始中枢标记恒为 False，故对拍脚本
          `scripts/probe_zs_cmp.py` 的逐字段比较不受影响。
        """
        n = len(zss)
        if n < 2:
            return list(zss)
        flagged = [False] * n
        next_pair = [False] * n
        for i in range(n - 1):
            # ⚠️ `_zs_extremes` 返回 **(dd, gg)** 顺序（勿按 (gg, dd) 解包）
            a_dd, a_gg = cls._zs_extremes(zss[i])
            b_dd, b_gg = cls._zs_extremes(zss[i + 1])
            # GG/DD 波动区间有重叠 ⇒ 构成扩张对（第 20 课）
            if not (a_gg < b_dd or a_dd > b_gg):
                flagged[i] = flagged[i + 1] = True
                next_pair[i] = True
        out: list = []
        for i, z in enumerate(zss):
            if not flagged[i]:
                out.append(z)
                continue
            out.append(cls._with_expand_flags(z, expanded=True,
                                              expands_next=next_pair[i]))
        return out

    @staticmethod
    def _with_expand_flags(z, *, expanded: bool, expands_next: bool):
        """给中枢打扩张标记，**返回副本、不改入参**。

        三级退化（消费方一律 `getattr(z, "expanded", False)` 容错，取不到即当未扩张）：
          1. `dataclasses.replace` —— 生产对象 `bi_zs.ZS` 是 dataclass（正常路径）；
          2. `copy.copy` + `setattr` —— 普通对象 / 测试替身；
          3. 原样返回 —— 不可复制的原生对象（如 czsc 的 pyo3 `ZS`）。
        """
        try:
            return replace(z, expanded=expanded, expands_next=expands_next)
        except TypeError:
            pass
        try:
            c = copy.copy(z)
            c.expanded = expanded
            c.expands_next = expands_next
            return c
        except Exception:  # noqa: BLE001 —— 兜底：不因标注失败而打断判定
            return z

    @classmethod
    def _merge_expanded_zs(cls, zss: list) -> list:
        """中枢扩展合并（结合律）：相邻中枢区间重叠 → 合并为一个更大中枢。

        🔴 **2026-09-29 起：生产路径已不再调用本方法**（改用非破坏式 `_mark_expanded_zs`）。
        留存原因：① `scripts/replay_compare.py` / `scripts/trend_ggdd_compare.py` 等
        对拍脚本以它为"旧口径基线"；② 应急回退（`SEG_ZS_EXPAND_NONDESTRUCTIVE=0`）。

        ⚠️ 已知问题（保留仅为兼容）：**破坏式** —— 合并会删除原中枢、箱体取包络，
        与原文第 20 课「原低级别中枢仍在」冲突，且是"巨枢"的根因。
        实测：真实数据上箱体重叠 0 次 ⇒ 本方法实际恒为空操作（幂等）。
        """
        if not zss:
            return []
        merged: list = [zss[0]]
        for cur in zss[1:]:
            prev = merged[-1]
            if cls._zs_overlap(prev, cur):
                # 重叠 → 扩展：按结合律合并为包络中枢
                merged[-1] = MergedZS(
                    zd=min(float(prev.zd), float(cur.zd)),
                    zg=max(float(prev.zg), float(cur.zg)),
                    sdt=prev.sdt,
                    edt=cur.edt,
                    bis=list(prev.bis) + list(cur.bis),
                )
            else:
                merged.append(cur)
        return merged

    def _zs_for_judgement(self) -> list:
        """**判定用**中枢序列（2026-09-29 P1-1）。

        默认原样返回**真实**有效中枢 —— 扩张已改为"标注"（`_mark_expanded_zs`）
        而非"合并"，判定必须基于真实箱体（原文：中枢区间由前三段锁定后固定）。

        置 `SEG_ZS_EXPAND_NONDESTRUCTIVE=0` 可回退到旧的破坏式合并（应急用；
        该口径会把重叠中枢并成一个包络、进而放大"离开中枢"的难度）。

        ⚠️ 消费方必须是 **判定类**（背驰/买卖点/角标）；**展示类**（图表矩形、
        面板序列化）应改用 `_mark_expanded_zs`，以便呈现真实箱体 + 扩张标记。
        """
        if bool(getattr(config, "SEG_ZS_EXPAND_NONDESTRUCTIVE", True)):
            return list(self.valid_zs_list)
        return self._merge_expanded_zs(self.valid_zs_list)

    @classmethod
    def _count_same_direction_zs(cls, zss: list) -> tuple[int, Direction | None]:
        """统计末尾「连续依次同向（不重叠）」的中枢链长度与其移动方向。

        返回 (链长度, 移动方向)。链长度 >= 2 → 趋势；== 1 → 盘整。
        """
        if not zss:
            return 0, None
        chain = [zss[-1]]
        move: Direction | None = None
        for i in range(len(zss) - 2, -1, -1):
            d = cls._is_same_direction_move(zss[i], zss[i + 1])
            if d is None or (move is not None and d != move):
                break
            move = d
            chain.insert(0, zss[i])
        return len(chain), move

    def _detect_level(self, zss: list) -> tuple[str, int, str | None]:
        """按同向中枢链判定走势类型（原则1/2）。

        返回 (trend_type, same_dir_zs_count, zs_move)：
          trend_type        : 'trend'（同向中枢>=2） / 'consolidation'（1个）
          same_dir_zs_count : 末尾连续同向中枢链长度
          zs_move           : 'up'(依次上移) / 'down'(依次下移) / None
        """
        n_same, move = self._count_same_direction_zs(zss)
        trend_type = "trend" if n_same >= 2 else "consolidation"
        zs_move = ("down" if move == Direction.Down
                   else "up" if move == Direction.Up else None)
        return trend_type, n_same, zs_move

    def _find_enter_bi(self, bis: list, last_bi, last_zs) -> Any:
        """定位「进入中枢段」：中枢第一笔之前、与离开段同向、直接衔接中枢的那一笔。

        经典缠论要求比较的是「进入中枢的次级别走势」与「离开中枢的次级别走势」的力度，
        因此进入段必须紧邻中枢起点，而非任意回溯的同向笔。

        策略：
        1. 找到中枢的第一笔（last_zs.bis[0]），其起点 sdt 即中枢起点；
        2. 在该第一笔之前，取与离开段同向、且终点 edt 恰好等于/贴近中枢起点的那一笔；
        3. 若无严格衔接（edt 早于中枢起点较多），退化为「中枢前最后一笔同向笔」——
           但此时标记为弱衔接，宁可保守跳过也不把中枢内的笔误当进入段。
        """
        zs_first_bi = last_zs.bis[0]
        zs_start = zs_first_bi.sdt

        # 中枢第一笔之前的候选：与离开段同向、且 edt <= 中枢起点
        candidates = [
            b for b in bis
            if b.direction == last_bi.direction and b.edt <= zs_start
        ]
        if not candidates:
            return None

        # 严格衔接：进入段的终点就是中枢起点（或紧邻）
        strict = [b for b in candidates if b.edt == zs_start]
        if strict:
            return strict[-1]

        # 退而求其次：取 edt 最接近中枢起点的同向笔（但仍要求其在前，避免取到中枢内笔）
        candidates.sort(key=lambda b: b.edt)
        return candidates[-1]

    def check_divergence(self) -> DivergenceResult:
        """检测背驰段（2026-09-10 按需求重写为**状态机**）。

        ── 每根新 K 线到来时的更新顺序（由 main.on_kline_close 驱动）──
          1) engine.update(bar)：追加K线 → 增量计算 MACD → 更新 CZSC 笔/中枢；
          2) 本方法用更新后的结构重估（幂等，同一根K线重复调用结果一致）：
             a. 趋势前提：已确认中枢数（合并后）≥ TREND_MIN_ZS_COUNT，否则不参与判断；
             b. 定位当前离开段（最后一笔，须突破 ZG/ZD）与进入段（紧邻中枢起点的同向笔）；
             c. 按「与段方向相同」口径重算两段 MACD 面积绝对值之和（bi_macd_area）；
             d. 更新背驰段状态机：ratio < DIV_AREA_RATIO → 进入/保持；
                ratio >= DIV_AREA_RATIO → 脱离；离开段/进入段换笔 → 整体复位；
             e. 更新力度递减观测（peak/last 单根增量），供一买判定使用。

        ── 力度口径（固定，不受 AREA_MODE 影响）──
          上涨段只统计红柱（hist>0）、下跌段只统计绿柱（hist<0），一律取绝对值累加。

        结果中 div_level 恒为 'trend'（能走到力度比较即已满足趋势前提）；
        非趋势/未离开中枢等场景提前返回，has_divergence=False 但仍携带
        same_dir_zs_count / zs_move 等诊断信息。

        门控（2026-09-18，方案第二部分）：SYS_CHANLUN_ENABLED=0 → 不计算、返回空结果。
        """
        if not getattr(config, "SYS_CHANLUN_ENABLED", True):
            return DivergenceResult(
                has_divergence=False,
                message="缠论体系已停用（SYS_CHANLUN_ENABLED=0）")
        # P0-2：外层结构锁与 update() 互斥（本函数会通读 bars / MACD 映射 / 笔 / 中枢
        # 并回填 _valid_zs_cache、_divergence_state）；内层沿用原有的状态机锁。
        # 固定顺序「结构锁 → 状态机锁」，永不反向。
        with self._struct_guard(), self._get_div_lock():
            res = self._check_divergence_impl()
            # task-14 诊断：本根笔级背驰结论/否证原因（只读，不参与判定）
            self._diag_note(
                "bi_div",
                "active" if res.has_divergence
                else f"blocked:{_reason_category(res.message)}")
            return res

    def _check_divergence_impl(self) -> DivergenceResult:
        bis = self.bi_list
        state = self._get_div_state()

        if len(bis) < config.MIN_BI_COUNT:
            state.active = False
            return self._empty_result(f"笔数不足（{len(bis)} < {config.MIN_BI_COUNT}）")

        # 走势类型判定（诊断信息）；中枢序列 = **真实**有效中枢
        # （2026-09-29 P1-1：扩张改非破坏式标注，判定不再基于合并后的包络箱体）
        zss = self._zs_for_judgement()
        if not zss:
            state.active = False
            return self._empty_result("暂无已成型中枢")
        trend_type, n_same, zs_move = self._detect_level(zss)

        def _diag(reason: str) -> DivergenceResult:
            """非背驰结论，但仍携带走势类型/同向中枢数等诊断信息。"""
            r = DivergenceResult(message=reason,
                                 same_dir_zs_count=n_same, zs_move=zs_move)
            r.div_level = trend_type
            return r

        last_bi = bis[-1]
        last_zs = zss[-1]
        is_up = last_bi.direction == Direction.Up

        # 1) 趋势前提（P1-1，2026-09-10 匹配度报告）：
        #    原文「趋势背驰」要求**至少两个依次同向**的中枢，旧口径
        #    len(zss)>=2（中枢总数）会把「一下一上」交错的盘整误当趋势。
        #    改用 _detect_level 的同向中枢链长度 n_same 作为门槛。
        if n_same < config.TREND_MIN_ZS_COUNT:
            state.active = False
            return _diag(
                f"非趋势行情（末尾同向中枢链 {n_same} < "
                f"{config.TREND_MIN_ZS_COUNT}，已确认中枢共 {len(zss)} 个），"
                f"不参与背驰段判断"
            )

        # 2) 离开段校验（用**合并后**的 ZG/ZD）：最后一笔须真正离开中枢
        if last_bi.sdt < last_zs.sdt:
            state.active = False
            return _diag("最后一笔起于中枢之前，不属于离开段")
        if is_up and last_bi.high <= last_zs.zg:
            state.active = False
            return _diag(
                f"未突破中枢上沿 ZG={last_zs.zg:.4f}（笔高 {last_bi.high:.4f}）")
        if (not is_up) and last_bi.low >= last_zs.zd:
            state.active = False
            return _diag(
                f"未跌破中枢下沿 ZD={last_zs.zd:.4f}（笔低 {last_bi.low:.4f}）")

        # 3) 进入段：严格衔接中枢起点的同向笔
        prev_bi = self._find_enter_bi(bis, last_bi, last_zs)
        if prev_bi is None:
            state.active = False
            return _diag("找不到进入中枢段，无法比较力度")

        # 3b) 创新低/创新高校验（P1-2，2026-09-10 匹配度报告）：
        #     原文趋势背驰的形态特征是「价格创新低（高）而力度不创新高（低）」。
        #     旧口径只要求离开段突破 ZD/ZG，未要求极值超越进入段——不创新低的
        #     弱离开段只要 MACD 面积小也会进背驰段，那更接近中枢内震荡。
        if is_up and float(last_bi.high) <= float(prev_bi.high):
            state.active = False
            return _diag(
                f"向上离开但未创新高（离开段高 {float(last_bi.high):.4f} <= "
                f"进入段高 {float(prev_bi.high):.4f}），不构成趋势顶背驰")
        if (not is_up) and float(last_bi.low) >= float(prev_bi.low):
            state.active = False
            return _diag(
                f"向下离开但未创新低（离开段低 {float(last_bi.low):.4f} >= "
                f"进入段低 {float(prev_bi.low):.4f}），不构成趋势底背驰")

        # 4) 换段复位：离开段/进入段任一变化，状态机整体重置
        if (state.leave_bi_sdt != last_bi.sdt
                or state.enter_bi_sdt != prev_bi.sdt):
            state.reset(leave_bi_sdt=last_bi.sdt, enter_bi_sdt=prev_bi.sdt)

        # 5) 力度对比：与段方向相同的 MACD 面积绝对值之和
        area_out, n_out = self.bi_macd_area(last_bi)
        area_in, n_in = self.bi_macd_area(prev_bi)
        if n_out == 0 or n_in == 0 or area_out <= 0 or area_in <= 0:
            state.active = False
            return _diag(
                f"MACD面积数据不足（离开段 {n_out} 根 / 进入段 {n_in} 根），跳过判定")
        ratio = area_out / area_in
        state.area_in, state.area_out, state.ratio = area_in, area_out, ratio

        # 6) 状态机：进入 / 保持 / 脱离
        if ratio < config.DIV_AREA_RATIO:
            if not state.active:
                logger.info(
                    "★ 进入背驰段：离开段力度 %.4f < 进入段 %.4f（ratio %.3f）",
                    area_out, area_in, ratio)
            state.active = True
        else:
            if state.active:
                logger.info(
                    "脱离背驰段：离开段力度 %.4f >= 进入段 %.4f（ratio %.3f）",
                    area_out, area_in, ratio)
            state.active = False

        # 7) 力度递减观测（一买/一卖触发依据）：离开段内单根同向增量序列
        deltas = self._bi_bar_deltas(last_bi)
        if deltas:
            state.last_bar_delta = deltas[-1]
            state.peak_bar_delta = max(state.peak_bar_delta, max(deltas))
            if (not state.decayed and len(deltas) >= 2
                    and deltas[-1] < max(deltas[:-1])):
                state.decayed = True
        # P2-3（2026-09-10 匹配度报告）：删除旧「取不到增量 → 直接视为已衰减」的
        # 兜底分支。数据缺失（raw_bars 为空 / MACD 未覆盖）时应当**不触发**一买/一卖
        # （宁可漏报不误报），而不是反向放宽成无条件置真。

        result = DivergenceResult(
            area_out=area_out, area_in=area_in, ratio=ratio,
            zs_zd=float(last_zs.zd), zs_zg=float(last_zs.zg),
            last_bi_sdt=last_bi.sdt, prev_bi_sdt=prev_bi.sdt,
            same_dir_zs_count=n_same, zs_move=zs_move,
            zs_direction=(
                "up" if self._zs_direction(last_zs) == Direction.Up else "down"
            ),
        )
        # P1-1（2026-09-10 匹配度报告）：不再硬编码 "trend"。
        # 门槛已收紧为「同向中枢链 >= TREND_MIN_ZS_COUNT」，默认配置下此处恒为
        # trend；但若把 TREND_MIN_ZS_COUNT 调成 1（允许盘整背驰），div_level
        # 必须如实反映 _detect_level 的结果，否则下游会把盘整背驰当趋势背驰推送。
        result.div_level = trend_type

        if not state.active:
            result.message = (
                f"已离开中枢但离开段力度未弱于进入段"
                f"（ratio {ratio:.3f} >= {config.DIV_AREA_RATIO}），不构成背驰段"
            )
            return result

        div_type = "top" if is_up else "bot"
        dir_cn = "顶背驰段" if is_up else "底背驰段"
        result.has_divergence = True
        result.div_type = div_type
        result.message = (
            f"{'向上' if is_up else '向下'}离开中枢，"
            f"离开段力度 {area_out:.4f} < 进入段 {area_in:.4f}"
            f"（ratio {ratio:.3f}），已确认中枢 {len(zss)} 个，"
            f"处于{dir_cn}（背驰段持续有效，直至离开段力度追平进入段）"
        )
        return result

    # ------------------------------------------------------------ 买卖点检测
    # 通达信「一买/二买/三买」的等价实现（对齐 chanlun-engine 的 marks_v2 语义）。
    # 参考：一买=中枢后向下离开段创新低+力度背驰；二买=一买后回抽不创新低；
    #       三买=向上离开中枢后回试不破 ZG。
    def _empty_buy_result(self, reason: str) -> BuyPointResult:
        return BuyPointResult(message=reason)

    def _is_first_side_candidate(self, cand, priors: list, is_down: bool) -> bool:
        """判断笔 cand 是否具备「第一类买卖点离开笔」的形态（二买/二卖的前置资格）。

        一买候选 = 向下笔、相对更早同向笔**创新低**且**力度衰竭**（同向 MACD 面积更小）；
        一卖候选镜像（创新高 + 衰竭）。顶层一买/一卖用背驰状态机对「当前最后一笔」
        精确判定；但回溯历史（回答"此前是否出现过一买/一卖"）需逐笔重放状态机，
        成本高，故这里保留轻量启发式。

        ⚠️ P0-1（2026-09-10 匹配度报告）：旧实现 `_find_last_buy1` 固定返回
        「最后一根同向笔」，而二买拿它和 current 最后一笔（与其共享同一分型端点）
        比大小——真实 czsc 笔中恒相等，条件恒假。新实现改由调用方显式传入
        「最后一笔之外的最近同向笔」（_prev_side_bi），并把判定拆成本函数。
        """
        if not priors:
            return False
        if is_down:
            cur = float(cand.low)
            ref = min(float(b.low) for b in priors)
            if cur >= ref:
                return False
        else:
            cur = float(cand.high)
            ref = max(float(b.high) for b in priors)
            if cur <= ref:
                return False
        prev = priors[-1]
        try:
            area_c, n_c = self.bi_macd_area(cand)
            area_p, n_p = self.bi_macd_area(prev)
        except Exception as exc:  # noqa: BLE001
            logger.debug("第一类候选力度校验取面积失败，退回宽松判定: %s", exc)
            return True
        # M5-b 语义保留：面积可比时要求衰竭；数据不可得（n==0）时退回宽松，
        # 不因取数失败而丢信号。
        if n_c and n_p and area_c >= area_p:
            logger.debug(
                "第一类候选力度未衰竭（%.4f >= %.4f），不作为一买/一卖候选",
                area_c, area_p)
            return False
        return True

    @staticmethod
    def _prev_side_bi(bis: list, direction: Direction):
        """最后一笔**之外**、最近的一根同向笔，及其更早的同向笔列表。

        二买/二卖资格判定用，返回 (候选笔, 更早同向笔列表)。
        czsc 笔严格交替，候选笔与最后一笔之间恰好隔一根反向笔——
        即原文「一买后反弹 → 第一次回调」结构里的回调段前置。
        """
        for i in range(len(bis) - 2, -1, -1):
            if bis[i].direction == direction:
                priors = [b for b in bis[:i] if b.direction == direction]
                return bis[i], priors
        return None, []

    # ---- 第三类买卖点的「首次离开 + 紧邻回试」定位 --------------------------------
    @staticmethod
    def _first_leave_idx(bis: list, last_zs, is_up: bool) -> int | None:
        """中枢结束之后，第一根真正离开中枢（上破 ZG / 下破 ZD）的同向笔索引。

        P2-2（2026-09-10 匹配度报告）：旧 `_has_up_breakout` 用 `b.edt >= zs_end`
        且不限「第一根」，中枢自身最后一笔若恰向上突破 ZG 也会被当作离开段前置。
        新实现要求笔整体在中枢结束之后（sdt >= zs_end），并只取**第一根**满足者，
        对齐原文「第一次离开中枢」。
        """
        zs_end = last_zs.edt
        for i, b in enumerate(bis):
            if b.sdt < zs_end:
                continue
            if is_up and b.direction == Direction.Up and float(b.high) > float(last_zs.zg):
                return i
            if (not is_up) and b.direction == Direction.Down and float(b.low) < float(last_zs.zd):
                return i
        return None

    def _third_side_bi(self, bis: list, last_zs, last_bi, is_buy: bool):
        """校验最后一笔是否构成第三类买卖点的「回试/反抽」笔，是则返回该笔。

        结构要求（第 20 课三买定理 + P2-1 首次唯一性）：
          买点：中枢后第一次向上离开（突破 ZG）→ **紧邻的下一笔**向下回试，低点 > ZG；
          卖点：镜像——第一次向下离开（跌破 ZD）→ 紧邻向上反抽，高点 < ZD。
        「紧邻下一笔」即保证只认第一次回试；第二次、第三次回试不再报（旧实现会重复报）。
        """
        leave_idx = self._first_leave_idx(bis, last_zs, is_up=is_buy)
        if leave_idx is None or leave_idx + 1 != len(bis) - 1:
            return None
        pb = last_bi
        if is_buy:
            if (pb.direction == Direction.Down
                    and pb.sdt >= last_zs.edt
                    and float(pb.low) > float(last_zs.zg)):
                return pb
        else:
            if (pb.direction == Direction.Up
                    and pb.sdt >= last_zs.edt
                    and float(pb.high) < float(last_zs.zd)):
                return pb
        return None

    # ---- 第一/二类买卖点 -----------------------------------------------------------
    def _first_side_signal(self, is_buy: bool):
        """一买/一卖：复用背驰段状态机（方向 bot→买 / top→卖），触发需 decayed。

        与 check_divergence 共享同一保护锁与去重标志（buy1_fired / sell1_fired）。
        """
        # 顺序同 check_divergence：结构锁在外、状态机锁在内（经 check_buy_point 进来时
        # 两层都是同线程重入，单独调用本方法时才是真正的加锁点）。
        with self._struct_guard(), self._get_div_lock():
            div = self.check_divergence()
            state = self._get_div_state()
            want_type = DIV_BOT if is_buy else DIV_TOP
            fired_attr = "buy1_fired" if is_buy else "sell1_fired"
            hit = (div.has_divergence
                   and div.div_type == want_type
                   and state.decayed
                   and not getattr(state, fired_attr))
            if hit:
                setattr(state, fired_attr, True)
        return div if hit else None

    def _second_side_bi(self, bis: list, is_buy: bool):
        """二买/二卖资格：返回（确认笔, 第一类候选笔），不满足返回 None。

        P0-1（2026-09-10 匹配度报告）**重写**：
          原文二买 = 一买（次级别上涨结束）后**再次下跌的那个次级别走势的结束点**，
          即一买之后的第一次**回调（向下）笔**，其低点不破一买低点。
          旧实现拿「向上笔的低点」与「前一根向下笔的低点」比大小——真实 czsc
          笔里向上笔的 low 就是前一根向下笔的端点（两值恒等），条件恒假。
          新实现把比较对象换成**两根向下笔**（候选一买笔 vs 其后的回调笔），
          与原文结构一致且可真正成立。二卖镜像为两根向上笔比高点。
        """
        last_bi = bis[-1]
        want_dir = Direction.Down if is_buy else Direction.Up
        if last_bi.direction != want_dir:
            return None
        cand, priors = self._prev_side_bi(bis, want_dir)
        if cand is None:
            return None
        if not self._is_first_side_candidate(cand, priors, is_down=is_buy):
            return None
        if is_buy:
            ok = float(last_bi.low) > float(cand.low)
        else:
            ok = float(last_bi.high) < float(cand.high)
        return (last_bi, cand) if ok else None

    def _side_result(self, cls, is_buy: bool, stype: str, message: str,
                     *, last_zs, trend_type, n_same, zs_move,
                     signal_price, bi_sdt, confidence="中",
                     area_out=0.0, area_in=0.0, ratio=None,
                     zs_zd=None, zs_zg=None, provisional=False):
        """构造买点/卖点结果（字段镜像，消除四份重复的构造代码）。

        `provisional`（2026-09-29）：该信号所锚的末笔尚未被后续走势确认 ⇒
        信号带暂定身份（走 `main` 的暂定推送通道）。**不影响任何判定**。
        """
        kw = dict(
            has_signal=True, message=message,
            zs_zd=float(zs_zd if zs_zd is not None else last_zs.zd),
            zs_zg=float(zs_zg if zs_zg is not None else last_zs.zg),
            signal_price=float(signal_price), bi_sdt=bi_sdt,
            confidence=confidence, trend_type=trend_type,
            same_dir_zs_count=n_same, zs_move=zs_move,
            area_out=area_out, area_in=area_in, ratio=ratio,
            provisional=bool(provisional),
        )
        kw["buy_type" if is_buy else "sell_type"] = stype
        return cls(**kw)

    def _empty_sell_result(self, reason: str) -> SellPointResult:
        return SellPointResult(message=reason)

    # ---- 三类买卖点检测骨架（买/卖共用，方向镜像） --------------------------------
    def _scan_side_points(self, is_buy: bool):
        cls = BuyPointResult if is_buy else SellPointResult
        bis = self.bi_list
        if len(bis) < config.MIN_BI_COUNT:
            return (self._empty_buy_result if is_buy else self._empty_sell_result)(
                f"笔数不足（{len(bis)} < {config.MIN_BI_COUNT}）"
            )
        # 2026-09-29 P1-1：中枢序列用**真实**有效中枢（扩张已改为非破坏式标注）
        zss = self._zs_for_judgement()
        if not zss:
            return (self._empty_buy_result if is_buy else self._empty_sell_result)(
                "暂无已成型中枢")
        trend_type, n_same, zs_move = self._detect_level(zss)
        last_bi = bis[-1]
        last_zs = zss[-1]
        # 暂定身份（2026-09-29，对齐段级）：笔级三类买卖点**全部锚在末笔**上
        # （一买=离开笔、二买=回调笔、三买=回试笔），而末笔恒为 provisional
        # ⇒ 信号天生暂定。实测 114/114 命中此判断。此处只**如实标注**，
        # 由 main 侧决定走暂定推还是确认推，**不改变判定结果集**。
        # ⚠️ `getattr` 容错：单测用**假笔**（无 provisional 属性）时退化为 False
        #    （= 旧行为：按确认信号推送），绝不影响既有链路。
        _prov = bool(getattr(last_bi, "provisional", False))

        # 第一类：背驰段状态机（bot→一买 / top→一卖）+ decayed + 同段去重。
        # P1-1：trend_type 取 _detect_level 真实结果，不再硬编码 "trend"
        #（门槛已收紧为同向中枢链，此处值域本就一致；配置调低时仍如实反映）。
        div = self._first_side_signal(is_buy)
        if div is not None:
            side = "买" if is_buy else "卖"
            return self._side_result(
                cls, is_buy, BUY1 if is_buy else SELL1,
                (f"一{side}：趋势{'底' if is_buy else '顶'}背驰段内力度递减"
                 f"（离开段力度 {div.area_out:.4f} < 进入段 {div.area_in:.4f}，"
                 f"ratio {div.ratio:.3f}；段内单根力度峰值 "
                 f"{self._get_div_state().peak_bar_delta:.4f} → "
                 f"最新 {self._get_div_state().last_bar_delta:.4f}）"),
                last_zs=last_zs, trend_type=trend_type, n_same=n_same,
                zs_move=zs_move,
                signal_price=(float(last_bi.low) if is_buy else float(last_bi.high)),
                bi_sdt=last_bi.sdt, confidence="高",
                area_out=div.area_out, area_in=div.area_in, ratio=div.ratio,
                zs_zd=div.zs_zd, zs_zg=div.zs_zg,
                provisional=_prov,
            )

        # 第三类：中枢后第一次离开 → 紧邻回试/反抽不破 ZG（买）/ 不升破 ZD（卖）
        pb = self._third_side_bi(bis, last_zs, last_bi, is_buy)
        if pb is not None:
            side = "买" if is_buy else "卖"
            if is_buy:
                msg = (f"三买：向上离开中枢后首次回试不破 ZG（回试低点 "
                       f"{float(pb.low):.4f} > ZG {float(last_zs.zg):.4f}）")
                price = float(pb.low)
            else:
                msg = (f"三卖：向下离开中枢后首次反抽不升破 ZD（反抽高点 "
                       f"{float(pb.high):.4f} < ZD {float(last_zs.zd):.4f}）")
                price = float(pb.high)
            return self._side_result(
                cls, is_buy, BUY3 if is_buy else SELL3, msg,
                last_zs=last_zs, trend_type=trend_type, n_same=n_same,
                zs_move=zs_move, signal_price=price, bi_sdt=pb.sdt,
                provisional=_prov,
            )

        # 第二类：第一类候选之后的第一次回调/反抽笔，不破候选极值
        # P0-1 重写：比较对象为两根同向笔（候选 vs 回调），修复旧恒假式
        got = self._second_side_bi(bis, is_buy)
        if got is not None:
            pb2, cand = got
            side = "买" if is_buy else "卖"
            if is_buy:
                msg = (f"二{side}：一{side}候选后首次回调不创新低（回调低点 "
                       f"{float(pb2.low):.4f} > 一{side}低点 {float(cand.low):.4f}）")
                price = float(pb2.low)
            else:
                msg = (f"二{side}：一{side}候选后首次反抽不创新高（反抽高点 "
                       f"{float(pb2.high):.4f} < 一{side}高点 {float(cand.high):.4f}）")
                price = float(pb2.high)
            return self._side_result(
                cls, is_buy, BUY2 if is_buy else SELL2, msg,
                last_zs=last_zs, trend_type=trend_type, n_same=n_same,
                zs_move=zs_move, signal_price=price, bi_sdt=pb2.sdt,
                provisional=_prov,
            )

        return (self._empty_buy_result if is_buy else self._empty_sell_result)(
            f"当前无{'买' if is_buy else '卖'}点信号")

    def check_buy_point(self) -> BuyPointResult:
        """检测一买/二买/三买，返回结构化结果。

        一买：趋势底背驰段 + 力度递减（复用 check_divergence 状态机）；
        二买（2026-09-10 P0-1 重写）：一买候选后的第一根**向下回调笔**，
             低点不破一买低点——旧实现比较向上笔低点与前一笔端点，恒假；
        三买：中枢后第一次向上离开（突破 ZG）→ 紧邻回试笔低点 > ZG。

        P0-2：入口整体持结构锁——`_scan_side_points` 会通读笔/中枢并回填缓存，
        内部再进 `_first_side_signal → check_divergence` 时是同线程重入。
        """
        with self._struct_guard():
            return self._scan_side_points(True)

    def check_sell_point(self) -> SellPointResult:
        """检测一卖/二卖/三卖（P0-2 补齐：与买点完全镜像的卖点链路）。

        一卖：趋势顶背驰段 + 力度递减（顶背驰自此由"仅提示"升格为卖点信号）；
        二卖：一卖候选后的第一根**向上反抽笔**，高点不超一卖高点；
        三卖：中枢后第一次向下离开（跌破 ZD）→ 紧邻反抽笔高点 < ZD。

        P0-2：与 check_buy_point 同理，入口整体持结构锁。
        """
        with self._struct_guard():
            return self._scan_side_points(False)

    # ------------------------------------------------------------ 状态
    def status(self) -> dict:
        """运行状态快照（心跳存库、面板角标、--scan 摘要都用它）。

        P0-2：整段持锁取一次一致快照——各字段原本各自抢锁，可能拼出「K线数已含
        新根、笔数还是旧的」这种自相矛盾的读数，恰好是最容易误导运维的一类假象。
        """
        with self._struct_guard():
            return {
                "symbol": self.symbol,
                "interval": self.interval,
                "bars": len(self.bars),
                "last_bar_dt": self._last_dt,
                "bi_count": len(self.bi_list),
                "zs_count": len(self.zs_list),
                "valid_zs_count": len(self.valid_zs_list),
                # 段体系（P2）：段数（关闭时恒 0，走缓存零成本）
                "seg_count": len(self.seg_list),
                "price": self.current_price,
                # task-14（2026-11-13）：背驰前置诊断（近 DIAG_WINDOW_BARS 根）——
                # 只读聚合，不参与判定；运维/面板可据此判断「背驰沉默」卡在哪道门。
                "diag": self._diag_summary(),
            }
