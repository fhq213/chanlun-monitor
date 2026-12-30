"""统一色板 —— 全项目**唯一**色彩真相源（审计 S2-3，2026-09-16）。

动因：审计发现同一批色值被硬编码在多处，靠人工对齐：
  - 红涨/绿跌在 4 个文件各写一遍（含 rgba 变体）
  - 买卖点 6 个语义色在 `chart.py` 与 `panels/signals.py` **各存一份**
  - 运维徽章 3 色、错误卡左边框色各成一套
后果是「改一处、另一处不动」→ 图上的颜色与列表里的不一致，而测试不会发现
（没有色值断言）。现全部收敛到本模块，改一处即全局生效。

UI 柔和重设计（2026-09-16，第二轮）：整套色板从高饱和改为**低饱和温和色调**，
降低视觉刺激。取值原则：
  - **语义不变**：红涨绿跌（中国股市惯例）、买卖点语义色与涨跌解耦、
    上涨中枢=琥珀系 / 下跌中枢=蓝系；
  - **正文文字对比度 ≥ 4.5:1**（在 #FFFFFF 卡片与 #F7F6F2 暖纸底上实测），
    图形元素（K线/标记/网格）≥ 3:1 —— 满足可读性要求；
  - 置信度徽章为「白字彩底」，底色明度压到白字对比 ≥ 4.5:1；
  - 暗色主题只做**半透明变体**（同色相降亮度），结构与亮色一一对应。

各常量的中文色名（便于沟通）：
  UP=柔砖红、DOWN=柔松绿；buy1=沙金、buy2=雾青、buy3=雾紫、
  sell1=灰玫、sell2=灰品红、sell3=雾靛；徽章=雾绿/暖沙/中性灰。
"""

from __future__ import annotations

# ============================================================ 涨跌（红涨绿跌）
UP = "#B25549"      # 涨 → 柔砖红（白底对比 ≈4.8:1，可作正文强调色）
DOWN = "#3D7A60"    # 跌 → 柔松绿（白底对比 ≈5.1:1）
# 暗色变体（2026-09-21 深色主题）：面板 base=dark 后，亮底调校的柔色在深底上
# 对比不足，K线/标记改用更亮的红绿。统一经 up_down(dark) / *_DARK 选择。
UP_DARK = "#F6465D"   # 涨 → 亮红（暗底对比 ≈4.5:1）
DOWN_DARK = "#0ECB81" # 跌 → 亮绿（暗底对比 ≈4.5:1）

# ============================================================ UI 设计令牌（DESIGN_TOKENS）
# 深色设计规范（2026-09-21，源自 Ardot 设计稿「缠论监测系统 UI 设计规范」）的
# 令牌层 —— 供 `.streamlit/config.toml` 的 [theme] 与 `panels/common.py` 的
# CSS 变量（:root）共同引用，是**界面骨架层**（背景/表面/边框/文字/品牌/语义）的
# 唯一真相源。与上面「涨跌 / 买卖点」图表语义色是**两个层面**：后者只管 K 线标记，
# 前者管界面 chrome；金融语境下品牌主色弃绿用靛紫（规避「跌绿」语义冲突）。
#
# 更新（2026-09-21）：图表侧已补齐暗色变体 —— UP_DARK/DOWN_DARK 经
# `up_down(dark)`、`signal_style(dark)` 与各 `_add_*(…, dark)` 渲染函数生效，
# `build_figure` 按 `_dark` 透传。故本令牌层与设计规范的语义色现已同向，
# 仅亮底仍保留原调校值（#B25549/#3D7A60）以维持浅色主题观感。
DESIGN_TOKENS: dict[str, str] = {
    # 品牌（靛紫主色 + 青蓝渐变尾）
    "primary": "#7C5CFF",
    "primary_hover": "#9B82FF",
    "primary_pressed": "#6244E8",
    "primary_light": "#B9A5FF",
    "accent": "#4CC3FF",
    # 语义（国内惯例：涨红跌绿）
    "up": "#F6465D",
    "down": "#0ECB81",
    "flat": "#B3B3B3",
    "warning": "#F0A42B",
    "info": "#539DF5",
    "danger": "#FF4D4F",
    # 中性（背景 / 表面 / 边框）
    "bg_base": "#121212",
    "surface_1": "#181818",
    "surface_2": "#1F1F1F",
    "elevated": "#252525",
    "border": "#3A3A3A",
    "border_strong": "#525252",
    # 文字
    "text_primary": "#FFFFFF",
    "text_secondary": "#B3B3B3",
    "text_tertiary": "#8C8C8C",
    "text_disabled": "#5A5A5A",
}

# ============================================================ 分型（与涨跌同色，实心 + 深色描边提对比）
FX_TOP = UP
FX_BOT = DOWN
FX_TOP_EDGE = "#7A3A32"
FX_BOT_EDGE = "#27503F"

# ============================================================ 未收盘（LIVE）K线
LIVE_FILL_ALPHA = 0.35
LIVE_LINE = "#8C929B"   # 中性灰边框，避免与涨/跌色混淆

# ============================================================ 买卖点语义色（与涨跌解耦）
# 色值同时用于图上标记与卡片标题文字，故按文字对比度（≥4.5:1）取值；
# 饱和度整体比旧版（#B8860B/#0E7C86/… 一类）低约 40%。
SIGNAL_COLOR: dict[str, str] = {
    "buy1": "#8E6F2C", "buy2": "#48797B", "buy3": "#7566A0",
    "sell1": "#A05E4F", "sell2": "#96587E", "sell3": "#5C6B96",
    # P2-2（2026-09-19 段系统审计）：段级六买卖点。段紫系（与段中枢/段
    # 趋势背驰同属"段级=紫色"图例语言），买点雾蓝、卖点暗玫，
    # 与笔级六色、涨红跌绿均不冲突；对比度均按 ≥4.5:1 取值。
    "seg_buy1": "#41598F", "seg_buy2": "#3E6B94", "seg_buy3": "#4A5A9B",
    "seg_sell1": "#8E4160", "seg_sell2": "#7C4A8A", "seg_sell3": "#5E4A8F",
    # 补全买卖点（2026-10-05，segment_fill_points）：**灰调低饱和**——语义是
    # "撒网层 / 机械单候选"，刻意比段点（蓝紫）弱一档，避免抢走严苛点的注意力。
    "seg_fill_buy": "#5F7A72", "seg_fill_sell": "#8A6A72",
}
# 暗色变体：同色相提亮（保持「买=金/青/紫、卖=玫/品红/靛、段级=蓝紫系」语义，
# 仅把明度抬到深底可读）。
SIGNAL_COLOR_DARK: dict[str, str] = {
    "buy1": "#E0AC4B", "buy2": "#62B8B6", "buy3": "#A08BD8",
    "sell1": "#DB8A76", "sell2": "#D48AAD", "sell3": "#93A7D4",
    "seg_buy1": "#7D9AD6", "seg_buy2": "#73A9D4", "seg_buy3": "#8C9CD8",
    "seg_sell1": "#D87AA2", "seg_sell2": "#C58CD8", "seg_sell3": "#A18DD8",
    "seg_fill_buy": "#8FB3A8", "seg_fill_sell": "#C79AA4",
}
# 浅底填充（同色相的雾感浅色，供卡片/表格使用）
SIGNAL_BG: dict[str, str] = {
    "buy1": "#F5EEDC", "buy2": "#E6F0F0", "buy3": "#EFEBF6",
    "sell1": "#F7E9E4", "sell2": "#F6E9F0", "sell3": "#E9EDF5",
    "seg_buy1": "#E7ECF5", "seg_buy2": "#E5EEF4", "seg_buy3": "#E9EBF5",
    "seg_sell1": "#F5E6EB", "seg_sell2": "#F0E7F5", "seg_sell3": "#ECE8F4",
    "seg_fill_buy": "#E9F0EE", "seg_fill_sell": "#F4EAEC",
}
# 暗色变体：半透明同色相填充（与 zs_palette 的 rgba 填充同一手法）。
SIGNAL_BG_DARK: dict[str, str] = {
    "buy1": "rgba(224,172,75,0.14)", "buy2": "rgba(98,184,182,0.14)",
    "buy3": "rgba(160,139,216,0.14)", "sell1": "rgba(219,138,118,0.14)",
    "sell2": "rgba(212,138,173,0.14)", "sell3": "rgba(147,167,212,0.14)",
    "seg_buy1": "rgba(125,154,214,0.14)", "seg_buy2": "rgba(115,169,212,0.14)",
    "seg_buy3": "rgba(140,156,216,0.14)", "seg_sell1": "rgba(216,122,162,0.14)",
    "seg_sell2": "rgba(197,140,216,0.14)", "seg_sell3": "rgba(161,141,216,0.14)",
    "seg_fill_buy": "rgba(143,179,168,0.14)",
    "seg_fill_sell": "rgba(199,154,164,0.14)",
}
SIGNAL_LABEL: dict[str, str] = {
    "buy1": "一买", "buy2": "二买", "buy3": "三买",
    "sell1": "一卖", "sell2": "二卖", "sell3": "三卖",
    "seg_buy1": "段一买", "seg_buy2": "段二买", "seg_buy3": "段三买",
    "seg_sell1": "段一卖", "seg_sell2": "段二卖", "seg_sell3": "段三卖",
    "seg_fill_buy": "补全买", "seg_fill_sell": "补全卖",
}
# 图上标记形状与文字位置（买点画在下方、卖点画在上方，方向一眼可辨）
SIGNAL_MARKER: dict[str, str] = {
    "buy1": "circle", "buy2": "diamond", "buy3": "star",
    "sell1": "circle", "sell2": "diamond", "sell3": "star",
    # 段级用 `*-open-dot`（空心环 + 中心点）：与笔级同形族，但比笔级的纯描边环
    # 多一个中心点，缩到小图/密集区也能一眼辨层级。
    # 注意（2026-09-25）：plotly 的 `*-open` / `*-open-dot` 符号取色走 marker.color
    # （marker.line.color 对它们不出像素），chart._add_signal_markers 按符号族分流
    # 着色通道；此处若换成实心或纯 open 形状，观感会变但不会报错。
    "seg_buy1": "circle-open-dot", "seg_buy2": "diamond-open-dot",
    "seg_buy3": "star-triangle-up",
    "seg_sell1": "circle-open-dot", "seg_sell2": "diamond-open-dot",
    "seg_sell3": "star-triangle-down",
    # 补全点用**三角**（段点用圆/菱/星）——图形上一眼可分层级。
    "seg_fill_buy": "triangle-up-open-dot",
    "seg_fill_sell": "triangle-down-open-dot",
}
SIGNAL_TEXT_POS: dict[str, str] = {
    "buy1": "bottom center", "buy2": "bottom center", "buy3": "bottom center",
    "sell1": "top center", "sell2": "top center", "sell3": "top center",
    "seg_buy1": "bottom center", "seg_buy2": "bottom center",
    "seg_buy3": "bottom center",
    "seg_sell1": "top center", "seg_sell2": "top center",
    "seg_sell3": "top center",
    "seg_fill_buy": "bottom center", "seg_fill_sell": "top center",
}
SIGNAL_DESC: dict[str, str] = {
    "buy1": "向下离开中枢创新低 + 力度背驰",
    "buy2": "一买后首次回调不创新低",
    "buy3": "向上离开中枢后回试不破 ZG",
    "sell1": "向上离开中枢创新高 + 力度背驰",
    "sell2": "一卖后首次反抽不创新高",
    "sell3": "向下离开中枢后反抽不升破 ZD",
    **{k: "段级：" + v for k, v in {
        "seg_buy1": "向下离开段中枢创新低 + 段力度背驰",
        "seg_buy2": "段一买后首次回调不创新低",
        "seg_buy3": "向上离开段中枢后回试不破 ZG",
        "seg_sell1": "向上离开段中枢创新高 + 段力度背驰",
        "seg_sell2": "段一卖后首次反抽不创新高",
        "seg_sell3": "向下离开段中枢后反抽不升破 ZD",
        "seg_fill_buy": "相邻同向段力度衰竭（无中枢过滤的补全层）",
        "seg_fill_sell": "相邻同向段力度衰竭（无中枢过滤的补全层）",
    }.items()},
}
# 置信度徽章（白字彩底：底色明度已压到白字对比 ≥4.6:1）
CONF_BADGE: dict[str, str] = {"高": "#9E4638", "中": "#8E6F2C", "低": "#6E6E6E"}
CONF_FALLBACK = "#6E6E6E"
# 暗色变体：**白字压在徽章底上**，故约束是「白字对比 ≥4.5:1」——不是一味提亮。
# 2026-09-21 实测订正：初版把「中/低」也提亮（#B8893A / #7A7A7A），白字对比掉到
# 3.14:1 / 4.29:1（越亮越糟）；改为「高」可提亮、「中/低」反而压暗，现全部 ≥4.6:1。
# 改动任一项前先跑 `pytest tests/test_theme_dark_contrast.py`（对比度门禁）。
CONF_BADGE_DARK: dict[str, str] = {"高": "#C0503F", "中": "#8A6A24", "低": "#747474"}
CONF_FALLBACK_DARK = "#747474"

# ============================================================ 中性 / 提示色
WHITE = "#FFFFFF"
GRID = "#EBE8E1"            # 暖调浅网格
BORDER_SOFT = "#E9E5DD"     # 卡片/表格/分隔线柔边（P2-2：从 _BASE_CSS 硬编码收敛）
TEXT_ON_DARK = "#E3E6EA"
TEXT_MUTED_DARK = "#A6ACB5"
TEXT_STRONG_LIGHT = "#353D45"   # 强文字：白底对比 ≈10:1
TEXT_MUTED_LIGHT = "#626873"    # 次要文字：白底 ≈5.7:1 / 暖纸底 ≈5.2:1
CARD_TEXT_DARK = "#E3E6EA"
CARD_TEXT_LIGHT = "#4C5660"     # 卡片正文：白底 ≈7:1
CARD_TEXT_FALLBACK = "#4C5660"
CARD_ACCENT_DEFAULT = "#8C8F96"   # signal_card 的兜底色条（柔中性）
CARD_BG_DEFAULT = "#F4F2ED"       # signal_card 的兜底底色（暖纸）

ERROR_ACCENT = "#B25549"    # 错误卡左侧色条（与涨色同族的柔红）
ERROR_BG_LIGHT = "#F6E3DF"
ERROR_BG_DARK = "rgba(178,85,73,0.14)"
ERROR_TEXT_LIGHT = "#7E3B34"   # 浅红底上对比 ≈7:1

# 运维状态徽章（与涨跌语义无关，单列；暖纸底上对比 ≥4.7:1）
BADGE_OK = "#3F7455"
BADGE_WARN = "#8A6629"
BADGE_IDLE = "#6E6E6E"
# 暗色变体（深卡底 #181818 上对比 ≥6.7:1；亮底那套在暗底下只有 ≈3.2:1，会糊）
BADGE_OK_DARK = "#5EBD8C"
BADGE_WARN_DARK = "#D4A24C"
BADGE_IDLE_DARK = "#9AA1AB"

# 监控态背景（亮主题：雾感浅底，配 TEXT_STRONG_LIGHT 文字对比 ≥9:1）
MON_BG_NEVER_LIGHT = "#EFEDE7"
MON_BG_RUNNING_LIGHT = "#E1EFE6"
MON_BG_WARN_LIGHT = "#F4EBD7"
MON_BG_ERROR_LIGHT = "#F5E2DE"
# 监控态背景（暗主题，半透明）
MON_BG_NEVER_DARK = "rgba(166,172,181,0.14)"
MON_BG_RUNNING_DARK = "rgba(99,163,129,0.14)"
MON_BG_WARN_DARK = "rgba(190,150,70,0.14)"
MON_BG_ERROR_DARK = "rgba(178,85,73,0.15)"

# 背驰卡片底色
DIV_TOP_BG_LIGHT = "#F7E9E5"
DIV_BOT_BG_LIGHT = "#E6F0EB"
DIV_TOP_BG_DARK = "rgba(178,85,73,0.13)"
DIV_BOT_BG_DARK = "rgba(61,122,96,0.13)"

# ============================================================ 笔序号徽章 / 图上注释
BI_NUM_BADGE_DARK = "#4A5B8C"
BI_NUM_BADGE_LIGHT = "#5C6B96"
ANNO_FG_DARK = "#B9B2E0"
ANNO_FG_LIGHT = "#7566A0"
SUMMARY_FG_DARK = "#DDE0E5"
SUMMARY_FG_LIGHT = "#4C5660"
ANNO_BG_DARK = "rgba(0,0,0,0.55)"
ANNO_BG_LIGHT = "rgba(255,255,255,0.78)"
SUMMARY_BG_DARK = "rgba(0,0,0,0.45)"
SUMMARY_BG_LIGHT = "rgba(255,255,255,0.80)"

# ============================================================ 片区（DIF）与十字光标
DIF_LINE = "#5A7FA6"
SPIKE = "#8C929B"


def zs_palette(dark: bool) -> dict:
    """中枢配色（亮边框 + 半透明填充，日/夜双主题可读）。

    方向约定：上涨中枢 = 琥珀系、下跌中枢 = 蓝色系（与红/绿K线零冲突）。
    边框**完全不透明**（hex），填充**半透明**（rgba 低 alpha）——透明度只作用于
    填充层、不影响边框，黑/白底下均保证对比度。
    柔和版边框降饱和（沙金 / 钢蓝），线宽对比 ≥3:1。
    """
    if dark:  # 夜间（黑底）：柔金 / 柔蓝
        return {
            "up_line": "#D9B36A", "down_line": "#8FB3D9",
            "up_fill": "rgba(217,179,106,0.10)",
            "down_fill": "rgba(143,179,217,0.10)",
            "ext_line": "rgba(185,178,224,0.75)",
        }
    # 日间（白底）：沙金 / 钢蓝（低饱和，白底上仍 ≥4:1）
    return {
        "up_line": "#9C7434", "down_line": "#4A7098",
        "up_fill": "rgba(156,116,52,0.08)",
        "down_fill": "rgba(74,112,152,0.08)",
        "ext_line": "rgba(117,102,160,0.50)",
    }


def seg_palette(dark: bool) -> dict:
    """线段层配色（P2-3：从 chart.py 收敛到此，避免色板两份实现）。

    与笔 red/green 同系但更深更粗（宽 3.5），视觉上「压在笔之上」仍能一眼区分层级。
    """
    if dark:
        return {"up_line": "#E88A93", "down_line": "#57C08E"}
    return {"up_line": "#A03A44", "down_line": "#1F7A54"}


def seg_zs_palette(dark: bool) -> dict:
    """段中枢配色（P2-3）：紫/青系，与笔中枢的琥珀/蓝零冲突（独立图层）。"""
    if dark:
        return {
            "up_line": "#B9A7E8", "down_line": "#5EC8B8",
            "up_fill": "rgba(185,167,232,0.10)",
            "down_fill": "rgba(94,200,184,0.10)",
            "ext_line": "rgba(185,167,232,0.70)",
        }
    return {
        "up_line": "#6B4FA0", "down_line": "#0F766E",
        "up_fill": "rgba(107,79,160,0.08)",
        "down_fill": "rgba(15,118,110,0.08)",
        "ext_line": "rgba(107,79,160,0.45)",
    }


def rgba(hex_color: str, alpha: float) -> str:
    """#RRGGBB → rgba(r,g,b,alpha)。无效输入原样返回。"""
    h = (hex_color or "").lstrip("#")
    if len(h) != 6:
        return hex_color
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return hex_color
    return f"rgba({r},{g},{b},{alpha})"


def up_down(dark: bool = False) -> tuple[str, str]:
    """涨跌主色 (up, down)：暗底用亮红绿，亮底用柔砖红/柔松绿。"""
    return (UP_DARK, DOWN_DARK) if dark else (UP, DOWN)


def badge_colors(dark: bool = False) -> tuple[str, str, str]:
    """运维状态徽章三色 (ok, warn, idle)：暗底用提亮变体，亮底用柔和版。"""
    if dark:
        return (BADGE_OK_DARK, BADGE_WARN_DARK, BADGE_IDLE_DARK)
    return (BADGE_OK, BADGE_WARN, BADGE_IDLE)


def signal_style(dark: bool = False) -> dict[str, dict[str, str]]:
    """买卖点完整样式表（原分散在 chart.py 与 panels/signals.py 两份）。

    dark=True 时 color/bg 用暗色变体（深色主题下 K线标记与信号卡 accent 可读）。
    """
    colors = SIGNAL_COLOR_DARK if dark else SIGNAL_COLOR
    bgs = SIGNAL_BG_DARK if dark else SIGNAL_BG
    return {
        k: {
            "label": SIGNAL_LABEL[k],
            "color": colors[k],
            "bg": bgs[k],
            "marker": SIGNAL_MARKER[k],
            "textposition": SIGNAL_TEXT_POS[k],
            "desc": SIGNAL_DESC[k],
        }
        for k in colors
    }
