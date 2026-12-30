"""信号 kind → 展示名 / 阵营 —— **唯一来源**，供所有 chartapi 出口共用。

为什么单独成一个模块
--------------------
`kind` 是 DB `signals.div_type` 与引擎判定结果的公共字典。此前有两份消费口径：

  · `/api/m/signals`（移动端）自己查表补 `label` / `side` 下发；
  · `/api/structures`、`/api/signals`（图表页用）**只下发 `kind`**，让前端自己解释。

结果是同一个信号在两套界面上文案不一致，且 JSSide 需要在前端再抄一份中文表 ——
实测漏抄就出现图上标记文字显示 `undefined`。现在统一到这里：所有出口都带上
`label`（中文短名）与 `side`（buy/sell/info），前端一律直接读，不再自带字典。

⚠️ 本模块**只 import theme**，不得引入 streamlit / engine ——
   `tests/test_chartapi_no_streamlit.py` 锁死 chartapi 不依赖面板。
"""
from __future__ import annotations

from theme import SIGNAL_LABEL

# `theme.SIGNAL_LABEL` 只覆盖**要画到图上**的买卖点（面板 marker 用）。
# 背驰 / 片区 / 段背驰窗口这几类 DB 里也落了库但不上图，故在此补齐展示名。
_LABEL_EXTRA: dict[str, str] = {
    "top": "笔顶背驰", "bot": "笔底背驰",
    "seg_top": "段顶背驰", "seg_bot": "段底背驰",
    "zone_top": "片区顶背离", "zone_bot": "片区底背离",
    "zone_cnl_top": "片区顶背离·取消", "zone_cnl_bot": "片区底背离·取消",
    "seg_win_top": "段背驰窗·顶", "seg_win_bot": "段背驰窗·底",
    # 2026-12-17（用户选 B）：盘整背驰候选（单中枢，非一买/一卖）
    "seg_cons_buy": "盘整背驰·买", "seg_cons_sell": "盘整背驰·卖",
}

# kind → 阵营。决定卡片左侧色条与涨跌配色：
#   buy  = 买点 / 见底信号（用「跌」色，因为它是下跌末端的产物）
#   sell = 卖点 / 见顶信号
#   info = 取消类（不表方向）
_SIDE: dict[str, str] = {}
for _k in ("buy1", "buy2", "buy3", "seg_buy1", "seg_buy2", "seg_buy3",
           "seg_fill_buy", "seg_cons_buy", "bot", "seg_bot", "zone_bot", "seg_win_bot"):
    _SIDE[_k] = "buy"
for _k in ("sell1", "sell2", "sell3", "seg_sell1", "seg_sell2", "seg_sell3",
           "seg_fill_sell", "seg_cons_sell", "top", "seg_top", "zone_top", "seg_win_top"):
    _SIDE[_k] = "sell"
for _k in ("zone_cnl_top", "zone_cnl_bot"):
    _SIDE[_k] = "info"


def kind_label(kind: str) -> str:
    """信号类型 → 中文短名。未知类型原样返回（不吞掉，便于发现新类型）。"""
    k = str(kind or "")
    return SIGNAL_LABEL.get(k) or _LABEL_EXTRA.get(k) or k


def kind_side(kind: str) -> str:
    """信号类型 → 阵营（buy / sell / info）。未知按 info，不猜方向。"""
    return _SIDE.get(str(kind or ""), "info")


def tag(item: dict) -> dict:
    """就地给信号项补 `label` / `side`，返回同一对象（便于 map 链式调用）。"""
    # `item.get()` 的静态类型是 `Any | None`，但两个函数自身已做 `str(... or "")` 归一，
    # 这里显式转一次只为让 mypy 满意（运行时行为完全一致）。
    kind = str(item.get("kind") or "")
    item["label"] = kind_label(kind)
    item["side"] = kind_side(kind)
    return item
