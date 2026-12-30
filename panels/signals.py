"""信号卡片渲染（T3-1，从 web.py 抽出）。

买点语义色：与「红涨绿跌」解耦，避免买点绿色与下跌K线绿色冲突。
  一买=琥珀/金，二买=青蓝，三买=紫。背驰方向仍沿用涨跌语义色。
P0-2：卖点样式与买点镜像（砖红/品红/靛蓝，与买点三色及红涨绿跌均不重复）。

I9/S3/F3（2026-09-11）：卡片内容经 web_utils.esc 转义，调用方传纯文本。
"""
from __future__ import annotations

import streamlit as st

import theme
from web_utils import esc, rich_text


# 买/卖点样式统一取自 theme.py（审计 S2-3，2026-09-16）。
# 此前 BUY_STYLE/SELL_STYLE 与 chart.py 的 side_style 各存一份 6 色表、靠人工对齐，
# 改色只改一处就会「图上与列表不一致」。现与图表同源，并按主题选择明/暗色
# （2026-09-21 深色化：经 theme.signal_style(dark) 取暗色变体）。
def signal_styles(dark: bool = False) -> tuple[dict, dict]:
    """返回 (买点样式表, 卖点样式表)，按主题选择明/暗色。"""
    st = theme.signal_style(dark)
    buy = {k: v for k, v in st.items() if k.startswith("buy")}
    sell = {k: v for k, v in st.items() if k.startswith("sell")}
    return buy, sell

# 买卖点操作建议（M2：原散在 web.py _render 的字典，抽到此处供卡片复用；
# 阶段四 signal_text.py 会进一步统一 CLI/推送/面板三处文案）
BUY_ACTIONS = {
    "buy1": "可关注分批建仓，止损设于创新低点下方",
    "buy2": "回抽确认，可考虑介入，止损设于一买低点下方",
    "buy3": "强势回调企稳，可考虑介入，止损设于 ZG 下方",
}
SELL_ACTIONS = {
    "sell1": "上涨动能衰竭，持仓者考虑分批止盈，止损设于创新高上方",
    "sell2": "反抽确认走弱，减仓机会，止损设于一卖高点上方",
    "sell3": "反弹不升破 ZD，弱势确认，反弹离场机会",
}


def signal_card(kind: str, title: str, body: str,
                hint: str | None = None,
                confidence: str | None = None,
                accent: str = theme.CARD_ACCENT_DEFAULT,
                bg: str = theme.CARD_BG_DEFAULT,
                text_color: str = theme.CARD_TEXT_FALLBACK,
                dark: bool = False) -> None:
    """渲染一张分级信号卡片（方向 + 类型 + 置信度 + 操作说明）。

    用纯 HTML/CSS 呈现，避免 st.error/st.info 整块色块无层级的问题。
    bg / text_color 由调用方按主题传入，暗色主题下用半透明背景 + 浅色文字（D2）；
    dark=True 时置信度徽章用暗色变体（2026-09-21 深色化）。

    I9/S3/F3：body / hint / title / kind / confidence 全部经 esc 转义后再拼接，
    调用方传**纯文本**即可（不再自己拼 <br>/<span>），消除注入面。
    """
    conf_html = ""
    if confidence:
        _badge = theme.CONF_BADGE_DARK if dark else theme.CONF_BADGE
        _fallback = theme.CONF_FALLBACK_DARK if dark else theme.CONF_FALLBACK
        c = _badge.get(confidence, _fallback)
        conf_html = (
            f'<span style="display:inline-block;padding:1px 8px;'
            f'border-radius:10px;background:{c};color:#fff;'
            f'font-size:12px;margin-left:6px;">置信度 {esc(confidence)}</span>'
        )
    body_html = rich_text(body, hint)
    st.markdown(
        f"""
        <div style="border-left:4px solid {accent};background:{bg};
             border-radius:6px;padding:10px 14px;margin:6px 0;">
          <div style="font-weight:600;color:{accent};font-size:15px;">
            {esc(kind)} · {esc(title)}{conf_html}
          </div>
          <div style="color:{text_color};font-size:13px;line-height:1.5;
               margin-top:4px;">{body_html}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
