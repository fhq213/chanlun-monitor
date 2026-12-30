"""第 44 课「小背驰-大转折定理」的必要条件校验（D10，用户 2026-12-14 拍板实现）。

原文（第 44 课《小级别背驰引发大级别转折》，逐字）：
  「唯一可能出现困难的，就是『**背驰级别小于当下的走势级别**』这种情况，
    也就是所谓的小级别转折引发大级别转折。」
  「**缠中说禅小背驰-大转折定理**：小级别顶背驰引发大级别向下的**必要条件**是该级别
    走势的**最后一个次级别中枢出现第三类卖点**；小级别底背驰引发大级别向上的**必要条件**
    是该级别走势的最后一个次级别中枢出现**第三类买点**。」
  「注意，关于这种情况，**只有必要条件，而没有充分条件**。」

层级映射（本项目）：
  · 「该级别」= 当下走势级别 = **段中枢级别**（操作级别，用户 2026-12-13 定）；
  · 「次级别中枢」= **笔中枢**（`bi_zs`，段中枢的次级别）；
  · 「第三类卖点 / 第三类买点」= **笔级**三类点（`sell3` / `buy3`）。

判定语义（必须强调，避免误用）：
  · 顶背驰（预期向下转折）+ 笔级最后中枢出现 `sell3` → **必要条件满足** ⇒ 可能小转大；
  · 顶背驰 + 未出现 `sell3` → 必要条件不满足 ⇒ **小转大概率低**（原文：能在最后
    次级别中枢正常震荡的，都不可能转化成大级别转折）；
  · **满足 ≠ 必然转折**（原文明确「只有必要条件，没有充分条件」）。

⚠️ 本模块**只读**：产出诊断标签，不否决、不新增买卖点信号。
"""
from __future__ import annotations

OUT_UP = "up"        # 预期向上转折（底背驰）
OUT_DOWN = "down"    # 预期向下转折（顶背驰）


def evaluate(*, div_type: str | None, sub_last_zs_present: bool,
             sub_point_type: str | None, sub_zs_after_point: bool) -> dict:
    """评估 44 课必要条件。

    参数
      div_type            : 本级别背驰类型（`seg_top` 顶背驰 / `seg_bot` 底背驰 / None）
      sub_last_zs_present : 次级别（笔级）最后一个中枢是否存在
      sub_point_type      : 次级别最近报出的三类点类型（`buy3` / `sell3` / None）
      sub_zs_after_point  : 该三类点是否**出现在最后一个次级别中枢上**（而非更早的中枢）

    返回 dict：
      expect      : 'up' / 'down' / None（背驰预期的转折方向）
      need        : 'buy3' / 'sell3' / None（原文要求的次级别三类点）
      satisfied   : bool（必要条件是否满足）
      status      : 'satisfied' / 'unsatisfied' / 'not_applicable'
      message     : 中文说明（含「必要条件≠充分条件」提醒）
    """
    d = str(div_type or "").strip().lower()
    if d == "seg_bot":
        expect, need = OUT_UP, "buy3"
    elif d == "seg_top":
        expect, need = OUT_DOWN, "sell3"
    else:
        return {"expect": None, "need": None, "satisfied": False,
                "status": "not_applicable",
                "message": "本级别无背驰 → 44 课定理不适用"}

    if not sub_last_zs_present:
        return {"expect": expect, "need": need, "satisfied": False,
                "status": "unsatisfied",
                "message": (f"次级别尚无中枢 → 44 课必要条件无法成立"
                            f"（需次级别最后中枢出现 {need}）")}

    ok = (str(sub_point_type or "").lower() == need) and bool(sub_zs_after_point)
    if ok:
        return {"expect": expect, "need": need, "satisfied": True,
                "status": "satisfied",
                "message": (f"次级别最后中枢出现 {need} → 44 课必要条件**满足**，"
                            f"可能小转大（⚠️ 必要条件≠充分条件，不必然转折）")}
    got = str(sub_point_type or "") or "无"
    return {"expect": expect, "need": need, "satisfied": False,
            "status": "unsatisfied",
            "message": (f"次级别最后中枢未出现 {need}（最近三类点为 {got}）→ "
                        f"44 课必要条件不满足，小转大概率低")}
