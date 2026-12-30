"""📣 推送渠道 Tab（T3-1，从 web.py 侧栏「信息推送」expander 抽出）。

独立于价格预警的「信息推送」栏：默认接入指定 Telegram Bot，开关 + API 配置 + 测试。
I8/S5：保存凭据 / 切换开关均记 audit_log（bot_token 自动掩码）。
"""
from __future__ import annotations

import streamlit as st

import config
import storage
from alert import send_test_message


def render() -> None:
    """📣 推送渠道 Tab 入口。"""
    push_cfg = storage.get_push_settings()
    push_enabled = bool(push_cfg.get("enabled", 1))
    push_token = push_cfg.get("bot_token") or config.TELEGRAM_BOT_TOKEN
    push_chat = push_cfg.get("chat_id") or config.TELEGRAM_CHAT_ID

    def _commit(state: bool) -> None:
        """落库 + 审计（开关推送的唯一出口，确认与否都要走这里）。"""
        storage.save_push_settings(
            bot_token=push_token, chat_id=push_chat, enabled=state)
        storage.log_audit("toggle_push", target="enabled",
                          old_value=str(push_enabled), new_value=str(state),
                          source="panel")
        st.session_state["push_enabled_state"] = state

    # 「打开/关闭」：统一 key，用 help 表达当前状态（而非 if/else 切换按钮 key——
    # 切换 key 会增删控件，React reconcile 抛 removeChild NotFoundError）。
    if st.button("打开/关闭推送", key="push_toggle", use_container_width=True,
                 help=("当前已开启，点击关闭推送" if push_enabled
                       else "当前已关闭，点击开启推送")):
        new_state = not push_enabled
        # 2026-09-18（P2-15）：关闭推送是"所有预警从此不再发送"的重操作，加二次确认；
        # 开启则直接生效并给回执。原实现点一下静默切换，用户无法确认自己刚才开还是关。
        if new_state:
            _commit(new_state)
            st.toast("✅ 推送已开启")
            st.rerun()
        st.session_state["_confirm_push_off"] = True

    if st.session_state.get("_confirm_push_off"):
        st.warning("确认关闭推送？关闭后**所有预警都不会再发送**（信号仍会入库）。")
        _cy, _cn = st.columns(2)
        with _cy:
            if st.button("✅ 确认关闭", key="push_off_confirm",
                         use_container_width=True):
                st.session_state.pop("_confirm_push_off", None)
                _commit(False)
                st.toast("⚪ 推送已关闭")
                st.rerun()
        with _cn:
            if st.button("↩ 取消", key="push_off_cancel",
                         use_container_width=True):
                st.session_state.pop("_confirm_push_off", None)
                st.rerun()

    # 状态徽标
    status_txt = "🟢 已开启" if push_enabled else "⚪ 已关闭"
    st.caption(f"推送状态：{status_txt}")
    if push_token:
        st.caption(f"Bot：`{config.masked(push_token, 8)}`")
    else:
        st.caption("Bot：未配置（请在下方「Bot API 配置」填写，"
                   "或配置 .env 的 TELEGRAM_BOT_TOKEN）")

    # API 配置（用 expander 管理展开/收起，避免 if/else 增删控件触发 removeChild）
    with st.expander("🔑 Bot API 配置", expanded=False):
        new_token = st.text_input(
            "Bot Token", value=push_token, key="push_bot_token", type="password",
            help="留空则使用 .env 配置的 TELEGRAM_BOT_TOKEN，也可填写其他 Bot",
        )
        new_chat = st.text_input(
            "Chat ID", value=push_chat, key="push_chat_id",
            help="接收消息的 chat_id（你的 Telegram 用户/群 ID）",
        )
        col_save, col_test = st.columns(2)
        if col_save.button("💾 保存配置", key="push_save", use_container_width=True):
            if not storage.is_valid_bot_token(new_token):
                st.error(
                    "Bot Token 格式非法：应为 `<bot_id>:<secret>`（含冒号）。"
                    "留空则使用 .env 配置的完整 token。"
                )
            else:
                storage.save_push_settings(
                    bot_token=new_token.strip(), chat_id=new_chat.strip(),
                    enabled=push_enabled)
                # I8/S5：target="bot_token" 触发 log_audit 自动掩码，不落明文凭据
                storage.log_audit("save_push_credentials", target="bot_token",
                                  new_value=new_token.strip(), source="panel")
                st.success("API 配置已保存")
        if col_test.button("📤 发送测试消息", key="push_test",
                           use_container_width=True):
            _token = new_token.strip() or config.TELEGRAM_BOT_TOKEN
            _chat = new_chat.strip() or config.TELEGRAM_CHAT_ID
            ok, desc = send_test_message(
                "设置成功", token=_token, chat_id=_chat,
                proxy=config.TELEGRAM_PROXY or None)
            if ok:
                st.success(f"测试消息发送成功：{desc}")
            else:
                st.error(f"测试消息发送失败：{desc}")

    st.caption(
        "💡 生产环境建议优先用 .env 的 TELEGRAM_BOT_TOKEN（留空上方输入框即回退），"
        "避免明文落库（见 README「凭据存储」）。"
    )
