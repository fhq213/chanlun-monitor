"""预警设置的统一终端视图（P2-1，2026-09-19）。

背景：`cli.py` 与 `bgctl.py` 曾各存一份 `_print_alert_settings` 与
`_secret` / `_to_int`，脱敏口径一度分叉（一处掩码、一处干脆不显示）。现把
**实现收敛为本模块唯一一份**，两个入口 import 复用，杜绝「同一份设置两处口径
漂移」。本模块**无 streamlit 依赖**，CLI / 后台控制台均可安全导入。

约定（与全栈审查 P1-8 / P2-1 一致）：
  · 凭据一律只报「是否配置 + 长度」，**不露任何前缀**（Telegram bot_id 前缀
    本身就是凭据的一半）；
  · webhook 用 `config.mask_url`（保留 host/path 便于排错、隐去 access_token）。
"""
from __future__ import annotations

import config
import storage


def to_int(value: object, default: int | None = None) -> int | None:
    """健壮的整数解析（P2-13）：脏输入返回 default 而非抛 ValueError。

    命令行/库内取来的整数（pid 等）一旦是脏值（空串、None、'abc'），直接
    `int()` 会栈回溯，而 status / stop 恰恰是**出故障时**才用的排障命令，
    命令本身先崩等于没法排障。这里统一按「未知」处理。
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def secret(value: object) -> str:
    """凭据的展示形式：只报「是否配置 + 长度」，**不露任何前缀**（P1-8）。

    为什么不用 `config.masked(v, keep)`：那会露出前 N 位，而 Telegram Token 的
    `bot_id` 前缀本身就是凭据的一半；chat_id 同理，属可直接推送的目标标识。
    审计表的既有口径也是长度（`<masked len=N>`，见 `storage._mask`），保持一致。
    """
    s = "" if value is None else str(value)
    if not s:
        return "未配置"
    return f"已配置(<masked len={len(s)}>)"


def print_alert_settings(s: dict) -> None:
    """打印预警设置（唯一实现：掩码口径不随入口漂移）。"""
    mode_cn = {"price": "价格", "divergence": "进入背驰段", "both": "两者都触发"}

    def on(v) -> str:
        return "开" if v else "关"

    print("=" * 62)
    print("预警设置（alert_settings）")
    print("=" * 62)
    print(f"  总开关        : {on(s.get('enabled'))}")
    print(f"  触发方式      : {mode_cn.get(s.get('trigger_mode'), s.get('trigger_mode'))}")
    print(f"  价格上破/下破 : {s.get('price_above')} / {s.get('price_below')}")
    if s.get("time_window"):
        print(f"  生效时间窗    : {s.get('start_hour')} - {s.get('end_hour')}"
              f"（UTC+{s.get('tz_offset')}）")
    else:
        print("  生效时间窗    : 关闭（全天生效）")
    print(f"  预警品种      : "
          f"{s.get('symbols') or f'（空 → 回退 config.SYMBOL = {config.SYMBOL}）'}")
    print("-" * 62)
    print("  信号通道开关（只控推送，信号始终入库并画图）")
    for key, label in (("div_alert", "进入背驰段"), ("buy1_alert", "一买"),
                       ("sell1_alert", "一卖"), ("buy3_alert", "三买"),
                       ("sell3_alert", "三卖"),
                       ("seg_div_alert", "段体系背驰"),
                       ("seg_bp_alert", "段级买卖点")):
        print(f"    {label:<14}: {on(s.get(key))}")
    print("-" * 62)
    # 凭据一律掩码（终端输出常被截图/贴群，不能出明文）。
    wh = s.get("webhook_url") or ""
    print(f"  Webhook       : {s.get('webhook_type')} "
          f"{config.mask_url(wh) if wh else '（未配置）'}")
    tg = s.get("tg_token") or config.TELEGRAM_BOT_TOKEN
    src = "库内 tg_token" if s.get("tg_token") else ".env"
    print(f"  Telegram      : {secret(tg)}  来源：{src}"
          f"{'' if tg else '（留空则只打日志、不推送）'}")
    print(f"  Chat ID       : {secret(s.get('tg_chat_id') or config.TELEGRAM_CHAT_ID)}")
    push = storage.get_push_settings()
    print(f"  信息推送      : {on(push.get('enabled'))}  "
          f"bot={secret(push.get('bot_token') or config.TELEGRAM_BOT_TOKEN)}  "
          f"chat={secret(push.get('chat_id') or config.TELEGRAM_CHAT_ID)}")
