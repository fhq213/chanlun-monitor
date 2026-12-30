"""线段背驰（Segment Divergence）——原教旨派实现（背驰总论 15 / 24 / 27 课）。

纯计算模块：结构发现（段/中枢定位、突破与创新极值校验）由引擎侧完成后以
布尔/标量传入，本模块只做**裁决**；**不 import czsc / 数据库 / Streamlit**。

判定（方案 §1.3，决策②：三要素综合，主 MACD 面积）：
  · 形态条件（必须同时满足，任一不满足直接不判）：
      ① 离开段突破中枢（向上破 ZG / 向下破 ZD）；
      ② 离开段创新高/新低（极值超越进入段）。
  · 主判据：`ratio = area_out / area_in < 阈值`（段方向同向 MACD 面积比，
    阈值默认 1.0 = 标准缠论口径「离开段力度弱于进入段即背驰」）；
  · 价格高度（height_out/height_in）为形态量化佐证，入结果与文案；
  · 成交量为**辅助确认**（信息性、不否决）：量能同衰 → 文案标注三要素齐衰；
    量能未配合 → 文案警示；缺量（vol_in<=0）→ 按 MACD+价格判定（漏报优先，
    绝不因缺量报假信号，也绝不因缺量漏掉成立的形态）。

事件类型 `seg_top` / `seg_bot` 与笔级 `top`/`bot`、片区 `zone_top`/`zone_bot`
天然分离，跨体系互不覆盖（方案 §11 规则 4）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

EV_SEG_TOP = "seg_top"                  # 线段顶背驰
EV_SEG_BOT = "seg_bot"                  # 线段底背驰
SEG_DIVERGE_KINDS = (EV_SEG_TOP, EV_SEG_BOT)
LEVEL_TREND = "trend"                   # 段趋势背驰（末尾段中枢链 >=2 个依次同向）
LEVEL_CONSOLIDATION = "consolidation"   # 段盘整背驰（单一段中枢离开）


@dataclass
class SegmentDivergenceResult:
    """一次线段背驰判定的完整结果（含力度三要素明细，便于图表/审计）。"""

    has_divergence: bool
    div_type: str | None = None        # seg_top / seg_bot（仅 has_divergence 时非空）
    div_level: str | None = None       # trend / consolidation
    area_out: float = 0.0              # 离开段 MACD 同向面积
    area_in: float = 0.0               # 进入段 MACD 同向面积
    ratio: float = 0.0                 # area_out / area_in
    height_out: float = 0.0            # 离开段价格高度
    height_in: float = 0.0             # 进入段价格高度
    vol_out: float = 0.0               # 离开段成交量
    vol_in: float = 0.0                # 进入段成交量
    zs_zd: float = 0.0                 # 段中枢下沿
    zs_zg: float = 0.0                 # 段中枢上沿
    enter_seg_idx: int = -1            # 进入段下标
    leave_seg_idx: int = -1            # 离开段下标（连接段模式下可能只是 span 末端）
    # 引擎侧回填：**实际参与背驰计算的离开段对象**（SEG_SEG_CONNECTION 时是
    # 多个段合成的鸭子类型连接段，方向/高低点可能不等于 segs[leave_seg_idx]）。
    # segment_points 必须用它取价格/极值时间，不能再用 leave_seg_idx 回取。
    leave_seg: Any = None
    # 契约 §2（2026-11-15）：离开段集合与离开方向（=进入段方向）。
    # leave_segments_idx 是参与离开力度的**原始段下标集合**（span 内按时间）。
    leave_segments_idx: tuple = ()
    leave_direction: str | None = None
    # 2026-12-17 用户拍板「方案 A」：进入侧与离开侧**对称** —— 进入侧也取连接段
    # A→B（[A.leave_idx .. B.enter_idx]）。这三个字段只做审计/对照，不参与裁决：
    #   enter_segments_idx = 实际参与进入力度的原始段下标（span 内同向段；单段回退=(enter_seg_idx,)）
    #   enter_span         = 连接段闭区间 (lo, hi)；无连接段（回退单段）时 None
    #   area_in_single     = 旧口径（仅 zss[-1].enter_idx 单段）进入面积，供 A/B 对照
    enter_segments_idx: tuple = ()
    enter_span: tuple | None = None
    area_in_single: float = 0.0
    message: str = ""
    provisional: bool = False          # 当下模式：离开段为未确认暂定末段（可能重绘）
    # ---- 多级别走势共振（2026-09-23 用户需求）----
    resonance: bool = False            # 本级别与高级别同为趋势、同向，且本背驰方向一致 → 特别标识
    resonance_level: int | None = None  # 共振级别：2＝高级别层／3＝第 3 层（2026-09-24 用户裁决）
    base_trend: str | None = None      # 本级别走势类型 trend/consolidation/none
    high_trend: str | None = None      # 高级别走势类型 trend/consolidation/none
    trend_move: str | None = None      # 共振/本级别移动方向 up/down/None


def compute(
    *,
    seg_dir: str,
    level: str,
    breakout: bool,
    new_extreme: bool,
    area_out: float,
    area_in: float,
    height_out: float,
    height_in: float,
    vol_out: float = 0.0,
    vol_in: float = 0.0,
    area_ratio_thr: float = 1.0,
    use_volume: bool = True,
    zs_zd: float = 0.0,
    zs_zg: float = 0.0,
    enter_seg_idx: int = -1,
    leave_seg_idx: int = -1,
    dif_retrace_zero: bool = True,
) -> SegmentDivergenceResult:
    """线段背驰裁决（纯函数）。

    seg_dir     —— 离开段方向 "up"/"down"（决定 div_type 语义）；
    level       —— LEVEL_TREND / LEVEL_CONSOLIDATION（引擎按末尾同向中枢链判定）；
    breakout    —— 离开段是否突破中枢（向上破 ZG / 向下破 ZD）；
    new_extreme —— 离开段极值是否超越进入段（创新高/新低）；
    area_*      —— 段方向同向 MACD 面积（引擎按段内全部 K 线累加；2026-12-17 起
                   进入侧默认取连接段 A→B 内同向段之和，与离开侧对称，见 SEG_ENTER_SPAN）；
    height_*    —— 段价格高度（high - low）；
    vol_*       —— 段内成交量之和（缺失传 0，自动退回 MACD+价格）；
    area_ratio_thr —— 面积比阈值（默认 1.0 = 标准缠论口径）；
    dif_retrace_zero —— 进入段与离开段之间 DIF 是否回抽 0 轴（24/25 课前置，
                        引擎侧算好传入；False 即判不构成背驰形态，默认 True=不启用）。
    """
    # 异构字典：字段类型不一（float/int/str|None），mypy 无法在 ** 展开时逐字段校验，
    # 标 Any 明确「由 dataclass 构造器做运行时类型收敛」。
    base: dict[str, Any] = dict(
        area_out=float(area_out), area_in=float(area_in),
        height_out=float(height_out), height_in=float(height_in),
        vol_out=float(vol_out), vol_in=float(vol_in),
        zs_zd=float(zs_zd), zs_zg=float(zs_zg),
        enter_seg_idx=enter_seg_idx, leave_seg_idx=leave_seg_idx,
        div_level=level,
    )

    def _no(reason: str) -> SegmentDivergenceResult:
        return SegmentDivergenceResult(has_divergence=False, message=reason, **base)

    # ---- 形态条件（方案 §1.3：必须同时满足）----
    if not breakout:
        return _no("离开段未突破中枢（ZG/ZD），不构成背驰形态")
    if not new_extreme:
        return _no("离开段未创新高/新低（未超越进入段极值），不构成背驰形态")
    # 形态③（2026-09-24，合规审查 P0#2 / 24/25 课）：进入段与离开段之间 DIF 须先
    # 回抽 0 轴——前一波趋势真正走完，此时的中途减速才可判背驰。默认 dif_retrace_zero
    # 恒 True（不启用），由引擎按 SEG_DIV_REQUIRE_DIF_RETRACE 决定是否传入真实判定。
    if not dif_retrace_zero:
        return _no("进入段与离开段之间 DIF 未回抽 0 轴，不构成背驰形态")

    # ---- 力度数据充分性（漏报优先：数据不足宁可跳过也不误判）----
    if area_in <= 0 or area_out <= 0:
        return _no(
            f"MACD 面积数据不足（进入段 {area_in:.4f} / 离开段 {area_out:.4f}），"
            f"跳过判定（漏报优先）")

    ratio = area_out / area_in
    has = ratio < area_ratio_thr
    div_type = EV_SEG_TOP if seg_dir == "up" else EV_SEG_BOT

    # ---- 成交量辅助确认（信息性，不否决；缺量退回 MACD+价格）----
    vol_note = ""
    if use_volume and vol_in > 0 and vol_out > 0:
        if vol_out < vol_in:
            vol_note = "，量能同衰（三要素齐弱）"
        else:
            vol_note = "，⚠️ 量能未配合（离开段量 ≥ 进入段）"
    elif use_volume:
        vol_note = "（缺量数据，按 MACD+价格判定）"

    if has:
        msg = (f"线段{'顶' if seg_dir == 'up' else '底'}背驰"
               f"（{'趋势' if level == LEVEL_TREND else '盘整'}）："
               f"面积比 {area_out:.4f}/{area_in:.4f}={ratio:.3f} < {area_ratio_thr:g}"
               f"，高度 {height_out:.4g}/{height_in:.4g}{vol_note}")
    else:
        msg = (f"非背驰：面积比 {ratio:.3f} >= {area_ratio_thr:g}"
               f"（离开段力度未衰竭）{vol_note}")

    return SegmentDivergenceResult(
        has_divergence=has,
        div_type=div_type if has else None,
        ratio=ratio,
        message=msg,
        **base,
    )
