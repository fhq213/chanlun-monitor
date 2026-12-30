"""I9/S3/F3（2026-09-11）：面板 HTML 转义工具。

审查报告问题：web.py 有 3 处 `unsafe_allow_html=True` 拼接未转义内容
（_signal_card 的 message、alive_indicator 的状态文本、_render_data_error 的
str(exc)），其中信号 message、异常文本来自数据库/引擎。内容含 `<` `>` 时会
破坏页面结构；若将来接入外部数据源即构成 XSS 面。

本模块提供统一转义入口，所有 unsafe_allow_html 拼接前的动态内容都应过 esc()。
"""
from __future__ import annotations

from html import escape as _html_escape


def esc(text: object) -> str:
    """HTML 转义（用于 unsafe_allow_html 拼接前的兜底）。

    转义 & < > " '，防止动态内容（引擎消息 / 异常文本 / DB 字段）破坏页面结构
    或注入脚本。quote=True 连引号也转义，避免破坏 style="..." 属性边界。

    >>> esc("<script>alert(1)</script>")
    '&lt;script&gt;alert(1)&lt;/script&gt;'
    >>> esc("A & B")
    'A &amp; B'
    >>> esc(None)
    'None'
    """
    return _html_escape(str(text), quote=True)


def rich_text(body: object, hint: object | None = None,
              hint_color: str = "#888") -> str:
    """构造「正文 + 操作提示」的安全 HTML 片段（供信号卡片用）。

    body / hint 都先 esc() 转义，再用受控的 <br> 与 <span> 拼接。
    这样调用方传纯文本即可，不必自己拼 HTML（消除 F3 的注入面）。

    参数：
      body       正文（如引擎的 result['message']），会被转义
      hint       操作提示（如「谨慎追高，警惕回落」），None 则不拼接
      hint_color 提示文字颜色（代码受控的十六进制色值，非用户输入）
    """
    out = esc(body)
    if hint:
        out += (f'<br><span style="color:{hint_color};">'
                f'操作提示：{esc(hint)}</span>')
    return out
