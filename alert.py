"""Telegram 推送模块。

修订点：
1. 支持代理（国内 api.telegram.org 不可直连）。
2. token / chat_id 未配置或非法时自动降级为"仅记日志"，绝不中断主程序。
3. 消息做 HTML 转义，避免价格/描述中的特殊字符破坏 parse_mode='HTML'。
"""
from __future__ import annotations

import contextlib
import html
import threading
from datetime import datetime, timedelta, timezone

import config
from logger import get_logger

logger = get_logger("alert")

import re as _re

_BR_RE = _re.compile(r"<br\s*/?>", _re.IGNORECASE)
_TAG_RE = _re.compile(r"</?(?:b|code|em|strong|i)\s*/?>", _re.IGNORECASE)


def strip_html(html_text: str) -> str:
    """Telegram HTML → 纯文本（钉钉等只支持文本的通道复用同一正文）。"""
    out = _BR_RE.sub(chr(10), html_text or "")
    out = _TAG_RE.sub("", out)
    return (out.replace("&lt;", "<").replace("&gt;", ">")
               .replace("&quot;", chr(34)).replace("&amp;", "&"))


try:  # 允许在未安装 python-telegram-bot 时仍能运行其余模块
    from telegram import Bot
    from telegram.error import TelegramError
    from telegram.request import HTTPXRequest

    _PTB_AVAILABLE = True
except Exception as _exc:  # noqa: BLE001
    Bot = None  # type: ignore
    TelegramError = Exception  # type: ignore
    HTTPXRequest = None  # type: ignore
    _PTB_AVAILABLE = False
    logger.warning("python-telegram-bot 未安装或导入失败(%s)，推送功能将禁用", _exc)


# 确认来源 → 中文名（v16 归因展示，2026-10-01 用户拍板「显示」）。
# 口径与 `main._CONFIRM_LADDER` 一一对应（顺序即强度），此处只做展示映射，
# **不参与任何判定** —— 是否"点亮"由 `config.ALERT_LOUD_SOURCES` 决定。
_CONFIRM_SRC_CN: dict[str, str] = {
    "nest": "跨周期嵌套确认（次级别已同向给出点）",
    "bi_seg_sync": "笔段共振（本图次级别同向）",
    "tentative": "本级别暂定 → 坐实",
    "resonance": "多级别趋势共振",
}


def _trigger_stamp() -> str:
    """当前「触发时间」行（2026-10-10 用户要求；2026-10-11 改为**北京时间**）。

    用户原话：「所有信号都要显示触发时间，不然我都不知道他什么时候触发的，
    和我接收到信息的时间差了多少」。

    语义＝**本条推送被引擎判定并送出的时刻**（信号根的时间另见 `_signal_time_line`）。
    用户拿它与手机上收到消息的时刻相减，即得端到端延迟。

    ⚠️ **时区口径**（2026-10-11 修正）：项目**内部**一律 naive UTC（MEMORY §8），
    但**给人看的推送文案用北京时间** —— 用户拿它减手机时间才是对的。
    实测教训：日志行首是北京时间 `08:00:00`，而文案原先写 `00:00 UTC`，
    两者本是同一刻，用户会**多算 8 小时**。与 `main._now_cn_str`（生命周期通知）
    的既有惯例保持一致。
    """
    return ("🕐 触发时间: "
            f"{datetime.now(timezone(timedelta(hours=8))):%Y-%m-%d %H:%M:%S}"
            "（北京时间）")


def _append_trigger_stamp(html_text: str) -> str:
    """统一在推送末尾追加「触发时间」；**幂等**（正文已带则不动）。

    放在 `_send_channels` 而非各 `send_*` 模板，是为了让**所有**信号（段级六类、
    补全、段背驰、笔级、片区、多周期共振、混合、撤回/作废通知）**零遗漏**地带上
    触发时间 —— 逐模板添加必然会漏掉某条链路。已显式带「信号K线」的模板不再重复。
    """
    if not html_text or "触发时间" in html_text:
        return html_text
    return f"{html_text.rstrip()}\n{_trigger_stamp()}"


def _notify_title(html_text: str) -> str:
    """从预警正文提取手机通知标题（首行、去 HTML 标签、截断）。

    Android 通知栏标题可视宽度有限（约 30 个中文字），过长会被系统截成省略号。
    这里主动截到 60 字符：品种 + 周期 + 类型都在首行开头，截断不丢关键信息。
    """
    plain = strip_html(html_text or "").strip()
    if not plain:
        return "缠论信号"
    first = plain.splitlines()[0].strip()
    return (first or "缠论信号")[:60]


def _local_chart_url(html_text: str) -> str:
    """信号通知的点击目标：品种+周期图表页（解析失败回退默认手机页）。"""
    try:
        from notifier import chart_open_url_from_text
        return chart_open_url_from_text(strip_html(html_text or ""))
    except Exception:  # noqa: BLE001
        return getattr(config, "TERMUX_NOTIFY_OPEN_URL", "")


def _signal_time_line(payload) -> str:
    """「信号K线 …（距触发 N 根）」一行；字段缺失时返回空串（不制造噪音）。

    `signal_dt` = **结构给出信号的那一根**（段级＝锚定段终点 end_dt，与图上标记
    落点同源）；`bars_ago` = 该根距触发根的根数。两者由 main 侧注入 payload
    （2026-10-10）。用户报障场景：卖点信号价 86999.11 其实是 5 天前的段顶，
    这一行正是回答「为什么会差这么远」的关键。

    ⚠️ `signal_dt` 由 `main.fmt_dt` 产出，已是**北京时间**（2026-10-11 修正，
    与 `_trigger_stamp` 同基准 —— 两者相减才是正确间隔）。
    """
    if not isinstance(payload, dict):
        return ""
    sig = payload.get("signal_dt")
    if not sig:
        return ""
    _ago = payload.get("bars_ago")
    _suffix = (f"（距触发 {_ago:g} 根）" if isinstance(_ago, (int, float)) else "")
    return f"📍 信号K线: {sig}（北京时间）{_suffix}\n"


def _confirm_line(payload) -> str:
    """把 `confirm_source` 渲染成一行文案；无确认时返回空串（不制造噪音）。"""
    if not isinstance(payload, dict):
        return ""
    src = payload.get("confirm_source")
    if not src:
        return ""
    return f"\n🏷 确认来源：<b>{_CONFIRM_SRC_CN.get(src, src)}</b>"


class TelegramAlert:
    """Telegram 告警推送。"""

    def __init__(self, token: str | None = None, chat_id: str | None = None,
                 proxy: str | None = None):
        # 显式传空字符串表示「未配置」，不回退到 config 默认；
        # 只有传 None 时才回退到 config（默认 Bot / 默认 chat_id）。
        self.token = (config.TELEGRAM_BOT_TOKEN if token is None else token).strip()
        self.chat_id = (config.TELEGRAM_CHAT_ID if chat_id is None else chat_id).strip()
        # P2-7：推送走独立的 TELEGRAM_PROXY，不再复用数据源代理变量
        self.proxy = (config.TELEGRAM_PROXY if proxy is None else proxy).strip() or None
        self.bot = None
        self.enabled = False

        # 2026-10-01 用户口径：**默认关闭 Telegram 信息通知**（改用钉钉）。
        # 只拦「默认通道」（token is None）——显式传 token 的调用方（面板手动测试推送 /
        # 价格预警 / verify 自检）是用户主动触发，不属于"自动信息通知"，不受本开关影响。
        if token is None and not getattr(config, "TELEGRAM_ENABLED", False):
            logger.info(
                "Telegram 推送已禁用（TELEGRAM_ENABLED=0，2026-10-01 用户口径：仅用钉钉）；"
                "恢复方式：.env 置 TELEGRAM_ENABLED=1 并重启进程")
            return

        if not _PTB_AVAILABLE:
            logger.warning("推送已禁用：依赖不可用")
            return
        if not self.token or not self.chat_id:
            logger.warning("推送已禁用：TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 未配置")
            return
        if ":" not in self.token:
            logger.warning(
                "推送可能失败：Bot Token 格式非法（应形如 123456789:AAHxxx，缺少冒号）"
            )

        try:
            common = dict(
                # 8 而非默认/旧值 4：同一根K线收盘时多标的会并发推送（背驰 + 买卖点 +
                # 片区各一条），4 条连接实测被占满并抛 Pool timeout 直接丢报警。
                connection_pool_size=8,
                read_timeout=15,
                write_timeout=15,
                connect_timeout=15,
            )
            request = HTTPXRequest(proxy=self.proxy, **common) if self.proxy \
                else HTTPXRequest(**common)
            self.bot = Bot(token=self.token, request=request)
            self.enabled = True
            logger.info(
                "Telegram 推送已启用（chat_id=%s，代理=%s）",
                self.chat_id, self.proxy or "无",
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Telegram Bot 初始化失败，推送已禁用: %s", config.scrub_urls(exc))
            self.enabled = False

    # ------------------------------------------------------------ 基础
    async def _send_channels(self, html_text: str, *, silent: bool = False) -> bool:
        """预警多通道发送（2026-09-11：钉钉替代企业微信 MCP）。

        silent=True → Telegram 走静默通知（轻提示）；钉钉/webhook 无静默概念，照常发。

        Telegram 收 HTML；钉钉收**同一正文**的去标签纯文本，保证两通道的
        消息文本、触发类型标注（【XX预警】）、标的信息完全一致。

        ⚠️ 钉钉走 asyncio.to_thread：send_dingtalk_alert 是阻塞的 requests，
        直接在事件循环里调会把整个告警循环卡住最长 TIMEOUT 秒，
        期间其它标的的推送全部排队。丢到线程池即互不影响。
        返回值（2026-10-01 修复）：**任一通道成功即 True**（与 push_notice_sync 的
        ok_any 语义一致）。旧实现只回传 Telegram 结果，Telegram 关闭时即使钉钉/
        webhook 成功也报「失败」，mark_pushed(False) 会误标已推送信号、可能重复推送。
        """
        import asyncio

        from notifier import send_dingtalk_alert

        # 触发时间统一注入（2026-10-10 用户要求，幂等）——
        # 放在此处而非逐模板添加，保证所有信号（段级六类 / 补全 / 段背驰 / 笔级 /
        # 片区 / 多周期共振 / 混合 / 撤回作废）零遗漏地带触发时间。
        html_text = _append_trigger_stamp(html_text)
        ok = await self.send(html_text, silent=silent)
        if config.DINGTALK_WEBHOOK_URL:
            try:
                if await asyncio.to_thread(
                        send_dingtalk_alert, config.DINGTALK_WEBHOOK_URL,
                        strip_html(html_text), config.DINGTALK_SECRET,
                        config.DINGTALK_KEYWORD):
                    ok = True
            except Exception as exc:  # noqa: BLE001
                logger.error("钉钉预警推送异常: %s", config.scrub_urls(exc))

        # P1-8（2026-09-17 审计修复）：webhook 此前**只在心跳链路**发送
        # （price_alert._dispatch 是 Telegram+webhook+钉钉三通道），而收盘链路
        # 走本函数时完全没有 webhook —— 配了 webhook_url 的信号只有心跳侧推得
        # 出，收盘触发的那一路永远丢。这里补齐，两链路通道集合对齐。
        try:
            from storage import get_alert_settings  # 局部导入：避免模块级循环依赖

            st = get_alert_settings() or {}
            wh_url = (st.get("webhook_url") or "").strip()
            if wh_url:
                from notifier import send_webhook

                if await asyncio.to_thread(
                        send_webhook, wh_url, strip_html(html_text),
                        st.get("webhook_type", "generic")):
                    ok = True
        except Exception as exc:  # noqa: BLE001
            logger.error("webhook 预警推送异常: %s", config.scrub_urls(exc))

        # ---------------------------------------- 手机本地通知（2026-11-07，默认关）
        # 用户口径：手机上跑本项目时**不要钉钉/Telegram**，只要系统通知栏。
        # 这里写文件队列，由 Termux 侧 notify_bridge.sh 轮询弹窗（跨 rootfs 的唯一
        # 交接方式）。silent=True（轻提示）→ 通知等级降为 normal 且不响铃。
        if getattr(config, "TERMUX_NOTIFY_ENABLED", False):
            try:
                from notifier import send_termux_notification

                if await asyncio.to_thread(
                        send_termux_notification,
                        _notify_title(html_text),
                        strip_html(html_text),
                        queue_dir=getattr(config, "TERMUX_NOTIFY_DIR", ""),
                        priority="normal" if silent else "high",
                        sound=not silent,
                        open_url=_local_chart_url(html_text),
                        max_queue=getattr(config, "TERMUX_NOTIFY_MAX_QUEUE", 200)):
                    ok = True
            except Exception as exc:  # noqa: BLE001
                logger.error("手机本地通知投递异常: %s", exc)
        return ok

    async def send(self, text: str, *, silent: bool = False) -> bool:
        """发送一条 Telegram 消息（parse_mode=HTML）；失败只记日志，绝不抛异常中断主程序。

        silent=True → `disable_notification=True`：消息照常送达但**不响铃/不震动**
        （监测系统"轻提示"：暂定/预判信号即时送达但不打扰，确认/共窗/共振才响）。

        两个**实测踩过的坑**（2026-09-15 排查"预警漏推"时定位）：

        1. 正文里有裸 `<` → Telegram 报 `Can't parse entities: unsupported start tag`
           → 整条预警在 Telegram 端丢掉，而钉钉走纯文本反而收到了，看起来就像
           "某通道随机漏推"。而引擎文案**本来就带** `<`（「离开段力度 8.16 **<**
           进入段 13.91」），所以这是常态不是极端情况。这里捕获该错误后把正文
           **整体转义**重发一次（模板/文案是纯文本语义，转义不丢信息，只是不再加粗）。
        2. 同一根K线收盘多标的并发推送把连接池打满
           （`Pool timeout: All connections in the connection pool are occupied`）
           → 旧实现直接判失败。现按次数退避重试。
        """
        import asyncio

        if not self.enabled or self.bot is None:
            logger.info("[推送已禁用] %s", text.replace("\n", " | "))
            return False

        body = text
        escaped_retry = False
        max_attempts = 3

        def _transient(detail: str) -> bool:
            """瞬时故障（值得重试）与确定性错误（重试无意义）的分界。

            2026-09-15 现网有 3 条预警是 `httpx.ConnectError` 直接丢掉的——它不是
            TelegramError，旧代码落到通用分支一次就判失败。代理抖动/读超时/连接池
            占满都属于这类，退避后重试一次基本就过。
            """
            return any(k in detail for k in (
                "pool timeout", "connecterror", "connect error", "timed out",
                "timeout", "readerror", "read error", "connection reset",
                "remote end closed"))

        for attempt in range(1, max_attempts + 1):
            try:
                await self.bot.send_message(
                    chat_id=self.chat_id, text=body, parse_mode="HTML",
                    disable_notification=silent
                )
                logger.info("Telegram 推送成功（第 %d 次尝试）", attempt)
                return True
            except TelegramError as exc:
                low = str(exc).lower()
                if "can't parse entities" in low and not escaped_retry:
                    body = html.escape(text, quote=False)
                    escaped_retry = True
                    logger.warning(
                        "Telegram HTML 解析失败（正文含裸 < 或 >），已转义重发: %s",
                        config.scrub_urls(exc))
                    continue
                if _transient(low) and attempt < max_attempts:
                    await asyncio.sleep(0.8 * attempt)   # 退避，避开收盘洪峰/代理抖动
                    logger.warning("Telegram 瞬时故障，第 %d 次尝试后重试: %s",
                                   attempt, config.scrub_urls(exc))
                    continue
                logger.error("Telegram 推送失败（第 %d 次尝试）: %s",
                             attempt, config.scrub_urls(exc))
                return False
            except Exception as exc:  # noqa: BLE001
                low = str(exc).lower()
                if _transient(low) and attempt < max_attempts:
                    await asyncio.sleep(0.8 * attempt)
                    logger.warning("Telegram 网络抖动，第 %d 次尝试后重试: %s",
                                   attempt, config.scrub_urls(exc))
                    continue
                logger.error("Telegram 推送异常（第 %d 次尝试）: %s",
                             attempt, config.scrub_urls(exc))
                return False
        return False

    @staticmethod
    def _esc(value) -> str:
        return html.escape(str(value), quote=False)

    # ------------------------------------------------------------ 业务
    async def send_divergence_alert(
        self, symbol: str, interval: str, div_result: dict, current_price: float,
        *, silent: bool = False
    ) -> bool:
        dtype = div_result.get("div_type") or ""
        # 2026-09-18（P1-1）：段背驰（seg_top/seg_bot）也复用本模板。原来硬判
        # `div_type == "top"` 会把 seg_top 判成底背驰、文案全错；改为按名称包含
        # "top"，并优先用 SIGNAL_TYPE_CN 取中文名（段背驰 → 「段顶背驰」）。
        is_top = "top" in dtype
        # 局部导入：alert 与 chanlun_engine 互相不依赖，避免顶层形成导入环
        from chanlun_engine import SEG_BOT, SEG_TOP, SIGNAL_TYPE_CN  # noqa: PLC0415

        type_cn = SIGNAL_TYPE_CN.get(dtype) or ("顶背驰段" if is_top else "底背驰段")
        # 消除「段一买显示歧义」（2026-09-19）：段底背驰≡段一买、段顶背驰≡段一卖是
        # 同一事件；收盘链路段背驰 handler 先跑，孪生去重后事件多以「段背驰」文案推送，
        # 标题看不出它同时是第一类买卖点。故段级背驰标题显式带出买卖点等价，无论哪个
        # handler 命中都能一眼分辨。笔级 top/bot 不受影响。
        # 2026-12-19：盘整背驰不是一买/一卖（R121）。仅趋势背驰保留「=段一买/卖」
        # 等价提示；盘整背驰标题不再写「=段一卖」，避免量化/用户误当买卖点。
        _is_trend = div_result.get("div_level") == "trend"
        if dtype == SEG_BOT:
            type_cn = "段底背驰（=段一买）" if _is_trend else "段底背驰"
        elif dtype == SEG_TOP:
            type_cn = "段顶背驰（=段一卖）" if _is_trend else "段顶背驰"
        emoji = "🔔" if is_top else "🟢"
        level_cn = ("趋势背驰" if div_result.get("div_level") == "trend"
                    else "盘整背驰")
        # 2026-09-22 修 P1-3（当下模式）：段背驰此前**完全没有**暂定/升级标记——
        # 一条建立在「还没走完的线」上的预判，推给用户的文案与确认信号毫无区别。
        # 现与段级买卖点推送（send_segment_point_alert）同款：暂定带警示、
        # 由暂定转确认的这一次带「已确认」升级。
        provisional = bool(div_result.get("provisional"))
        status = div_result.get("tentative_status")
        if provisional:
            type_cn = f"{type_cn}·暂定"
            warn = "\n⚠️ 未确认·可能重绘（段未走完的当下即产出）"
        elif status == "confirmed":
            type_cn = f"{type_cn}·已确认"
            warn = "\n✅ 该暂定信号已确认"
        else:
            warn = ""

        zd = div_result.get("zs_zd")
        zg = div_result.get("zs_zg")
        zs_range = f"{zd:.4f} ~ {zg:.4f}" if zd is not None and zg is not None else "-"
        area_in = div_result.get("area_in") or 0.0
        area_out = div_result.get("area_out") or 0.0
        ratio = div_result.get("ratio")
        decay = f"{(1 - ratio) * 100:.1f}%" if ratio is not None else "-"

        # 消息分类（2026-09-21 方向一）：标题第一字段=所属系统（段/笔），用户一眼分流。
        sys_tag = "段系统" if dtype.startswith("seg_") else "笔系统"
        text = (
            f"<b>【{sys_tag}·{type_cn}预警】{emoji}</b>\n\n"
            f"{symbol} 触发{type_cn}（{level_cn}），当前价格 {current_price:.4f}\n"
            f"📊 交易对: <code>{self._esc(symbol)}</code>\n"
            f"⏱ 周期: {self._esc(interval)}\n"
            f"💰 当前价: <code>{current_price:.4f}</code>\n"
            f"🎯 类型: {level_cn}\n"
            f"{_signal_time_line(div_result)}"
            f"\n中枢区间: {self._esc(zs_range)}\n"
            f"进入段面积: {area_in:.4f}\n"
            f"离开段面积: {area_out:.4f}\n"
            f"力度衰减: {decay}\n"
            f"{_confirm_line(div_result)}\n\n"
            f"{self._esc(div_result.get('message', ''))}\n"
            f"{warn}\n\n"
            f"⚠️ 请关注后续走势确认信号"
        )
        return await self._send_channels(text, silent=silent)

    async def send_buy_point_alert(
        self, symbol: str, interval: str, result: dict, *, silent: bool = False
    ) -> bool:
        """推送买点（一买/二买/三买）告警。result 来自 check_buy_point()。

        `silent`（2026-09-29，笔级暂定生命周期）：暂定信号传 True ⇒ 静默送达。
        """
        return await self._send_side_point_alert(symbol, interval, result, True,
                                                 silent=silent)

    async def send_sell_point_alert(
        self, symbol: str, interval: str, result: dict, *, silent: bool = False
    ) -> bool:
        """推送卖点（一卖/二卖/三卖）告警。result 来自 check_sell_point()。

        P0-2（2026-09-10 匹配度报告）：与买点镜像；类型中文名复用
        chanlun_engine.SIGNAL_TYPE_CN 单一来源，不再手写字面量 dict。
        `silent` 同 `send_buy_point_alert`。
        """
        return await self._send_side_point_alert(symbol, interval, result, False,
                                                 silent=silent)

    async def _send_side_point_alert(
        self, symbol: str, interval: str, result: dict, is_buy: bool,
        *, silent: bool = False,
    ) -> bool:
        from chanlun_engine import BUY1, BUY2, BUY3, SELL1, SELL2, SELL3, SIGNAL_TYPE_CN
        stype = result.get("buy_type" if is_buy else "sell_type")
        side_cn = "买" if is_buy else "卖"
        label = SIGNAL_TYPE_CN.get(stype, f"{side_cn}点")
        emoji = {BUY1: "🔵", BUY2: "🟢", BUY3: "🟣",
                 SELL1: "🔴", SELL2: "🟠", SELL3: "⚪"}.get(stype, "🔔")
        # 笔级暂定生命周期（2026-09-29，对齐段级 `send_segment_point_alert`）：
        # 暂定（锚定末笔未确认、可能重绘）/ 已确认（暂定→确认升级）。
        provisional = bool(result.get("provisional"))
        status = result.get("tentative_status")
        if provisional:
            title_tag = f"{label}·暂定"
            warn = "\n⚠️ 未确认·可能重绘（末笔尚未被后续走势确认）"
        elif status == "confirmed":
            title_tag = f"{label}·已确认"
            warn = "\n✅ 该暂定信号已确认"
        else:
            title_tag = label
            warn = ""

        zd = result.get("zs_zd")
        zg = result.get("zs_zg")
        zs_range = f"{zd:.4f} ~ {zg:.4f}" if zd is not None and zg is not None else "-"
        sig_price = result.get("signal_price")
        price_txt = f"{sig_price:.4f}" if sig_price is not None else "-"

        _kind_cn = ({"一": "第一类", "二": "第二类", "三": "第三类"}
                    .get(label[:1], "") + ("买点" if is_buy else "卖点"))
        text = (
            f"<b>{emoji}【笔系统·{title_tag}预警】</b>\n\n"
            f"{symbol} 触发{_kind_cn}，当前价格 {price_txt}\n"
            f"📊 交易对: <code>{self._esc(symbol)}</code>\n"
            f"⏱ 周期: {self._esc(interval)}\n"
            f"🎯 信号价: <code>{price_txt}</code>\n"
            f"{_signal_time_line(result)}"
            f"中枢区间: {self._esc(zs_range)}\n\n"
            f"{self._esc(result.get('message', ''))}\n"
            f"{warn}\n\n"
            f"⚠️ 请结合后续走势确认信号"
        )
        return await self._send_channels(text, silent=silent)

    async def send_segment_point_alert(
        self, symbol: str, interval: str, result: dict, current_price: float,
        *, silent: bool = False
    ) -> bool:
        """推送**段级买卖点**（段一/二/三买 + 段一/二/三卖，2026-09-19）。

        result 由 `main.seg_point_event_payload()` 构造（div_type ∈ seg_buy1..
        seg_sell3，div_level ∈ seg_buy/seg_sell）。与笔级买卖点（`_send_side_point_alert`）
        刻意分开成两套模板：段级要带段中枢区间与段级力度（area/ratio），且类型名
        必须显示「段一买」而非「一买」，否则用户无法区分两级信号。

        ⚠️ 段一买 ≡ 段底背驰、段一卖 ≡ 段顶背驰（同一事件），推送层由
        main._FAMILY_TWINS 做孪生去重，本函数不做去重。
        """
        # 局部导入：alert 与 chanlun_engine 不互相依赖，避免顶层形成导入环
        from chanlun_engine import (
            SEG_BUY1,
            SEG_BUY2,
            SEG_BUY3,
            SEG_SELL1,
            SEG_SELL2,
            SEG_SELL3,
            SIGNAL_TYPE_CN,
        )

        stype = result.get("div_type") or ""
        label = SIGNAL_TYPE_CN.get(stype, "段级买卖点")
        emoji = {SEG_BUY1: "🔵", SEG_BUY2: "🟢", SEG_BUY3: "🟣",
                 SEG_SELL1: "🔴", SEG_SELL2: "🟠", SEG_SELL3: "⚪"}.get(stype, "🔔")
        # 当下模式标记：暂定（未确认、可能重绘）/ 已确认（暂定→确认升级）
        provisional = bool(result.get("provisional"))
        status = result.get("tentative_status")
        if provisional:
            title_tag = f"{label}·暂定"
            warn = "\n⚠️ 未确认·可能重绘（段未走完的当下即产出）"
        elif status == "confirmed":
            title_tag = f"{label}·已确认"
            warn = "\n✅ 该暂定信号已确认"
        else:
            title_tag = label
            warn = ""

        zd = result.get("zs_zd")
        zg = result.get("zs_zg")
        zs_range = f"{zd:.4f} ~ {zg:.4f}" if zd is not None and zg is not None else "-"
        sig_price = result.get("signal_price")
        price_txt = f"{sig_price:.4f}" if sig_price is not None else "-"
        ratio = result.get("ratio")
        ratio_txt = f"{ratio:.3f}" if isinstance(ratio, (int, float)) else "-"
        _side_cn = "买" if "buy" in stype else "卖"
        level_cn = "段" + _side_cn + "点"

        # 笔段共振 / 方向冲突（2026-09-29 用户口径）：同一张图上，本图段级信号与
        # **最近一次本图笔级信号**的根距 ≤ `BI_SEG_RESONANCE_BARS` 时标注。
        #   · sync     → 同向：本级别与次级别同向，按**强确认**处理（标题带 ★、正常响铃）
        #   · conflict → 反向：两级信号打架，**仅警示、不抑制推送**（两条都是真实信号）
        # 判定在 `main._bi_seg_relation()`，本函数只负责文案。
        rel = result.get("bi_seg_relation")
        rel_bars = result.get("bi_seg_bars")
        rel_type = str(result.get("bi_seg_type") or "")
        rel_name = {"buy1": "一买", "buy2": "二买", "buy3": "三买",
                    "sell1": "一卖", "sell2": "二卖", "sell3": "三卖"}.get(
                        rel_type, rel_type or "笔级信号")
        if rel == "sync":
            head = "★笔段共振·"
            rel_line = (f"\n★ <b>笔段共振</b>：本图笔级【{rel_name}】在 {rel_bars} 根前"
                        f"同向成立 —— 本级别与次级别方向一致\n")
        elif rel == "conflict":
            head = "⚠方向冲突·"
            rel_line = (f"\n⚠️ <b>方向冲突</b>：本图笔级【{rel_name}】在 {rel_bars} 根前"
                        f"给出<b>相反</b>方向的信号，两级打架、请谨慎\n")
        else:
            head = ""
            rel_line = ""

        text = (
            f"<b>{emoji}【段系统·{head}{title_tag}预警】</b>\n\n"
            f"{symbol} 触发{level_cn}（线段级别），当前价格 {current_price:.4f}\n"
            f"📊 交易对: <code>{self._esc(symbol)}</code>\n"
            f"⏱ 周期: {self._esc(interval)}\n"
            f"💰 当前价: <code>{current_price:.4f}</code>\n"
            f"🎯 信号价: <code>{price_txt}</code>\n"
            f"📐 段中枢区间: {self._esc(zs_range)}\n"
            f"📉 力度比(离开/进入): {ratio_txt}\n"
            f"{_signal_time_line(result)}"
            f"{rel_line}{_confirm_line(result)}\n"
            f"{self._esc(result.get('message', ''))}\n"
            f"{warn}\n\n"
            f"⚠️ 请结合笔级别与后续走势确认信号"
        )
        return await self._send_channels(text, silent=silent)

    async def send_segment_point_retract(
        self, symbol: str, interval: str, div_type: str,
        signal_price: float | None, current_price: float,
        reason: str = "structure", system: str = "段系统",
    ) -> bool:
        """当下模式：某「暂定」买卖点未确认即失效 → 补发「已撤销 / 已作废」通知。

        reason（2026-09-22 窗口/点分层）：
          · "structure"  —— 结构否证 / 端点重锚：标注因结构变化而收回；
          · "price_break" —— **点作废**：价格越过该点锚定价位。一买/一卖是「点」，
            宣称「此处是转折点」，价格越过该价位就是这句断言的直接否证——
            这是**唯一**以「破极值」为失效依据的判定（窗口不因破极值关闭）。

        `system`（2026-09-29）：文案所属体系 —— "段系统"（默认）/ "笔系统"。
        段级与笔级的暂定生命周期机制同构，**共用本模板**，只换体系名。
        """
        from chanlun_engine import SIGNAL_TYPE_CN  # noqa: PLC0415

        label = SIGNAL_TYPE_CN.get(div_type or "", "级买卖点")
        price_txt = (f"{signal_price:.4f}" if signal_price is not None else "-")
        if reason == "price_break":
            head = f"⚠️【{system}·{label}·已作废】"
            body = (f"{symbol} 此前标注的「{label}」所锚定的价位已被价格越过，"
                    f"该点所宣称的转折未成立，标记作废。\n")
            tail = "ℹ️ 作废为风险提示：该价位不再是有效转折位，需等待新的结构锚点。"
        else:
            head = f"⛔【{system}·{label}·暂定 已撤销】"
            body = (f"{symbol} 此前标注的「{label}（暂定）」在确认前被后续走势否证，"
                    f"信号撤销。\n")
            tail = "ℹ️ 撤销为保护性提示，无需操作（当下标注会随走势重绘）。"
        text = (
            f"<b>{head}</b>\n\n"
            f"{body}"
            f"📊 交易对: <code>{self._esc(symbol)}</code>\n"
            f"⏱ 周期: {self._esc(interval)}\n"
            f"🎯 原信号价: <code>{price_txt}</code>\n"
            f"💰 当前价: <code>{current_price:.4f}</code>\n\n"
            f"{tail}"
        )
        return await self._send_channels(text)

    async def send_startup_notification(self, symbol: str, interval: str) -> bool:
        text = (
            "🚀 <b>行情检测已启动</b>\n\n"
            f"📊 交易对: <code>{self._esc(symbol)}</code>\n"
            f"⏱ 周期: {self._esc(interval)}\n"
            f"🌐 数据源: <code>{self._esc(config.BINANCE_REST_URL)}</code>"
        )
        return await self.send(text)

    async def test_connection(self) -> bool:
        if not self.enabled or self.bot is None:
            return False
        try:
            me = await self.bot.get_me()
            logger.info("Telegram 连接正常: @%s", getattr(me, "username", "?"))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("Telegram 连接测试失败: %s", exc)
            return False


    async def close(self) -> None:
        """关闭底层 HTTPX 传输。P1-1：不关会泄漏连接池与句柄。"""
        if self.bot is None:
            return
        try:
            await self.bot.shutdown()
        except Exception as exc:  # noqa: BLE001
            logger.debug("关闭 Telegram Bot 失败: %s", exc)


# ---------------------------------------------------------------- 实例复用
# P1-1：每条告警都 `TelegramAlert(...)` 会新建 Bot + HTTPXRequest
# （connection_pool_size=4）且从不关闭 → 连接池/传输泄漏，日志里表现为
# `asyncio Exception in callback _ProactorBasePipeTransport._call_connection_lost`，
# 且每次都要重新 TLS 握手。改为按 (token, chat_id, proxy) 复用单例。
_ALERT_CACHE: dict[tuple[str, str, str], TelegramAlert] = {}
_CACHE_LOCK = threading.Lock()


def _resolve(token, chat_id, proxy) -> tuple[str, str, str]:
    return (
        (config.TELEGRAM_BOT_TOKEN if token is None else token or "").strip(),
        (config.TELEGRAM_CHAT_ID if chat_id is None else chat_id or "").strip(),
        (config.TELEGRAM_PROXY if proxy is None else proxy or "").strip(),
    )


def get_alert(
    token: str | None = None,
    chat_id: str | None = None,
    proxy: str | None = None,
) -> TelegramAlert:
    """按 (token, chat_id, proxy) 复用 TelegramAlert 实例。"""
    key = _resolve(token, chat_id, proxy)
    with _CACHE_LOCK:
        inst = _ALERT_CACHE.get(key)
        if inst is None:
            inst = TelegramAlert(*key)
            _ALERT_CACHE[key] = inst
        return inst


async def shutdown_all() -> None:
    """关闭全部缓存实例的传输（进程退出时调用）。"""
    with _CACHE_LOCK:
        items = list(_ALERT_CACHE.values())
        _ALERT_CACHE.clear()
    for inst in items:
        with contextlib.suppress(Exception):
            await inst.close()


def _ignore_conn_reset(loop, context) -> None:
    """asyncio 异常处理器：静默忽略「连接被远端重置」的已知噪音。

    Windows proactor 事件循环在连接被重置时，`_call_connection_lost` 会因 socket
    已关闭而抛 `ConnectionResetError(WinError 10054)`，被记成 "Exception in callback"
    + 完整 traceback，污染日志但非致命（不影响推送结果）。这里直接丢弃，其余异常走默认处理。
    """
    exc = context.get("exception")
    if isinstance(exc, ConnectionResetError):
        return
    loop.default_exception_handler(context)


def _run_sync(coro):
    """在独立事件循环里运行协程并返回结果，抑制 ConnectionResetError 噪音。

    等价于 asyncio.run()，但允许挂自定义 exception_handler；循环用完即关。
    """
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.set_exception_handler(_ignore_conn_reset)
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def send_test_message(
    text: str,
    token: str | None = None,
    chat_id: str | None = None,
    proxy: str | None = None,
) -> tuple[bool, str]:
    """同步发送一条测试消息，返回 (是否成功, 描述)。

    供面板「设置成功」反馈、看门狗告警等**一次性同步发送**场景使用。

    关键：**不复用 get_alert() 的缓存单例**——其底层 httpx.AsyncClient 绑定到
    上一次 asyncio.run() 创建的已关闭事件循环，第二次起会抛
    「RuntimeError: Event loop is closed」（2026-09-09 实测复现）。这里改为
    **新建实例 + 单次事件循环内 send+close**，保证每次调用独立、可重复。
    """
    bot = TelegramAlert(token=token, chat_id=chat_id, proxy=proxy)
    if not bot.enabled:
        return False, "推送未启用：Token 或 Chat ID 缺失/非法"
    if bot.bot is None:
        return False, "Bot 初始化失败"

    async def _send_and_close() -> bool:
        try:
            return await bot.send(text)
        finally:
            await bot.close()

    try:
        ok = _run_sync(_send_and_close())
        if ok:
            return True, "发送成功"
        return False, "发送失败（请查看日志）"
    except Exception as exc:  # noqa: BLE001
        return False, f"发送异常: {exc}"


def push_notice_sync(title: str, plain_text: str) -> tuple[bool, str]:
    """生命周期/配置类通知：Telegram + 钉钉 同步双通道。

    与信号预警通道的区别：**不依赖 AlertLoop 是否存活**（进程退出路径上
    事件循环往往已经 stop，协程投进去就丢了）。Telegram 走 send_test_message
    （新建实例 + 单次事件循环 + 用完即关），钉钉直接同步 POST。
    任一通道失败只记日志并汇总进返回值，绝不抛异常中断调用方。

    ⚠️ 须在非事件循环线程调用（主线程 / 心跳线程 / WS 回调线程 / 面板脚本）。
    格式：首行【title】，符合改进一的"必须标注触发源"规范。
    """
    text = f"【{title}】\n{plain_text}"
    results: list[tuple[str, bool, str]] = []

    if config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID:
        try:
            ok, desc = send_test_message(text)
        except Exception as exc:  # noqa: BLE001
            ok, desc = False, str(exc)
        results.append(("Telegram", bool(ok), desc))

    if config.DINGTALK_WEBHOOK_URL:
        try:
            from notifier import send_dingtalk_alert
            ok = send_dingtalk_alert(
                config.DINGTALK_WEBHOOK_URL, text,
                config.DINGTALK_SECRET, config.DINGTALK_KEYWORD)
            results.append(("钉钉", bool(ok), "errcode!=0（见日志）" if not ok else ""))
        except Exception as exc:  # noqa: BLE001
            results.append(("钉钉", False, str(exc)))

    # 手机本地通知（2026-11-07）：进程启停这类生命周期通知在手机上最有用——
    # 一眼确认服务是真的起来了。纯文件写入，同步调用即可。
    if getattr(config, "TERMUX_NOTIFY_ENABLED", False):
        try:
            from notifier import send_termux_notification

            ok = send_termux_notification(
                title, plain_text,
                queue_dir=getattr(config, "TERMUX_NOTIFY_DIR", ""),
                open_url=getattr(config, "TERMUX_NOTIFY_OPEN_URL", ""),
                max_queue=getattr(config, "TERMUX_NOTIFY_MAX_QUEUE", 200))
            results.append(("本地通知", bool(ok), "" if ok else "写队列失败（见日志）"))
        except Exception as exc:  # noqa: BLE001
            results.append(("本地通知", False, str(exc)))

    if not results:
        logger.info("[无推送通道] %s", text.replace("\n", " | "))
        return False, "未配置任何推送通道"

    desc = "; ".join(f"{ch}:" + ("成功" if ok else f"失败({d or '未知'})")
                     for ch, ok, d in results)
    ok_any = any(ok for _, ok, _ in results)
    (logger.info if ok_any else logger.warning)("生命周期通知[%s] → %s",
                                                 title, desc)
    return ok_any, desc


def get_bot_identity(
    token: str | None = None, proxy: str | None = None
) -> tuple[bool, str]:
    """校验 Token 是否有效，返回 (是否有效, 描述)。"""
    # 校验用实例不进缓存（chat_id="0" 是占位值），用完即关，避免泄漏连接
    bot = TelegramAlert(token=token, chat_id="0", proxy=proxy)
    if bot.bot is None:
        return False, "Bot 初始化失败"
    try:
        me = _run_sync(bot.bot.get_me())
        name = getattr(me, "username", None) or getattr(me, "first_name", "?")
        return True, f"@{name}"
    except Exception as exc:  # noqa: BLE001
        return False, f"Token 校验失败: {exc}"
    finally:
        with contextlib.suppress(Exception):
            _run_sync(bot.close())
