"""价格预警引擎：时间段 + 双触发方式 + 多品种 + Telegram 推送。

由监控进程心跳调用：
- check_price_alerts(...)：价格触发（上破/下破）
- check_divergence_alerts(...)：背驰触发（进入背驰段）

两类触发都遵循：
1. 时间窗过滤：仅在配置的每日生效区间内触发；
2. 边沿去重：价格穿越阈值 / 背驰由假变真，只通知一次，回落/解除后才可再次触发；
3. 通知渠道：优先 Telegram（面板或 .env 配置的 token/chat_id），
   其次 webhook（企业微信/钉钉/飞书/通用）。Telegram 与 webhook 可同时生效。
"""
from __future__ import annotations

import contextlib
import html
import threading
from datetime import datetime, timedelta, timezone

import config
import storage
from logger import get_logger
from notifier import render_content, send_webhook

logger = get_logger("price_alert")

def _local_chart_url(text: str) -> str:
    """价格预警通知的点击目标：品种图表页（解析失败回退默认手机页）。"""
    try:
        from notifier import chart_open_url_from_text
        return chart_open_url_from_text(text or "")
    except Exception:  # noqa: BLE001
        return getattr(config, "TERMUX_NOTIFY_OPEN_URL", "")


# 已触发的预警状态：key=(symbol, direction, threshold) -> 是否已通知
# 用「最近一次成交价相对阈值的方向」做去重，避免价格在阈值附近反复横跳刷屏。
_fired: dict[str, bool] = {}
# 背驰已通知状态：key=symbol -> 是否已通知（解除后复位）
_div_fired: dict[str, bool] = {}
# 一买已通知状态：key=symbol -> 是否已通知（买点解除后复位）
_buy1_fired: dict[str, bool] = {}

# 统一的异步告警事件循环（由 main.py 启动时注入 AlertLoop 实例）。
# 价格/一买/背驰预警统一走它投递协程，避免心跳线程里 asyncio.run 新建事件循环
# 阻塞对账（原 P1-2：两套异步模型并存，价格告警卡住心跳）。
_alert_loop = None


def set_alert_loop(loop) -> None:
    """监控进程启动时注入 AlertLoop，使 _send_via_telegram 走统一异步路径。

    未注入时（独立脚本 / 测试）退回 asyncio.run 同步发送，保持兼容。
    """
    global _alert_loop
    _alert_loop = loop


# ---------------------------------------------------------------- 时间窗
def _in_time_window(settings: dict, now: datetime | None = None) -> bool:
    """判断当前是否在配置的预警生效时间窗内。

    time_window=0 → 全天生效；
    time_window=1 → 按 start_hour/end_hour 与 tz_offset 判定。
    时间用「本地时区」表达（默认 +8 北京），tz_offset 是相对 UTC 的偏移小时。
    支持跨午夜（如 22:00 → 次日 06:00）。
    """
    if not settings.get("time_window"):
        return True

    now = now or datetime.now(timezone.utc)
    # 把 UTC 转成配置时区的墙上时间
    local = now + timedelta(hours=int(settings.get("tz_offset", 8)))
    cur_min = local.hour * 60 + local.minute

    start = _hhmm_to_min(settings.get("start_hour", "08:00"))
    end = _hhmm_to_min(settings.get("end_hour", "22:00"))

    if start == end:
        return True  # 起止相同视为全天
    if start < end:
        return start <= cur_min < end
    # 跨午夜：22:00 -> 06:00
    return cur_min >= start or cur_min < end


def _local_now_str(settings: dict | None = None) -> str:
    """预警文案统一用**本地时间**（改进一样例「时间 2026-09-11 00:30」口径）。"""
    tz = 8
    if settings:
        try:
            tz = int(settings.get("tz_offset", 8))
        except (TypeError, ValueError):
            tz = 8
    local = datetime.now(timezone.utc) + timedelta(hours=tz)
    return local.strftime("%Y-%m-%d %H:%M")


def _hhmm_to_min(s: str) -> int:
    try:
        h, m = (s or "00:00").split(":")
        return int(h) * 60 + int(m)
    except (ValueError, TypeError):
        return 0


# ---------------------------------------------------------------- 去重
def sk(symbol: str, interval: str) -> str:
    """去重状态的统一 key（P1-8：必须含 interval）。"""
    return f"{symbol}|{interval}"


def _cooldown_key(symbol: str, interval: str, direction: str,
                  threshold: float) -> str:
    """P1-8：key 必须含 interval。原实现只有 (symbol, direction, threshold)，
    同一品种在两个周期上同时监控时会互相抑制/误触发。
    """
    return f"{symbol}|{interval}:{direction}:{threshold}"


def _should_fire(key: str, condition: bool) -> bool:
    """只在条件「由假变真」的边沿触发一次；回落到另一侧后才允许再次触发。"""
    prev = _fired.get(key, False)
    if condition and not prev:
        _fired[key] = True
        return True
    if not condition:
        _fired[key] = False
    return False


# ---------------------------------------------------------------- Telegram
def _telegram_targets(settings: dict) -> tuple[str, str]:
    """取 Telegram 目标：面板设置优先，否则回退 config（.env）。

    防呆：面板曾保存过「被截断的 token」（缺 bot_id: 前缀），
    若表内 tg_token 无冒号（格式非法）则直接回退 .env 的完整 token，
    避免 404（错误 token 走 Telegram API 返回 Not Found）。
    """
    token = (settings.get("tg_token") or "").strip()
    if not token or ":" not in token:
        token = config.TELEGRAM_BOT_TOKEN
    chat_id = (settings.get("tg_chat_id") or "").strip() or config.TELEGRAM_CHAT_ID
    return token, chat_id


def _send_via_telegram(settings: dict, text: str) -> bool:
    """通过 Telegram 发送。

    两条路径**取 Bot 实例的方式必须不同**（都是实测踩出来的）：
      · 有 AlertLoop（监控进程常态）：复用 `get_alert()` 缓存单例 + 非阻塞投递，
        循环长期存活，客户端不会失配（P1-1：避免每条告警新建连接池且从不关闭）；
      · 无 AlertLoop（面板/脚本/独立调用）：每次**新建实例、用完 close**，
        因为缓存实例的 httpx 客户端绑在它第一次 `asyncio.run` 的那个已关闭循环上。
    """
    token, chat_id = _telegram_targets(settings)
    if not token or not chat_id:
        return False
    # ⚠️ 正文必须转义后再交给 parse_mode="HTML"。这条链路的文本来自「预警内容模板」
    # （面板只承诺 {symbol}/{price}/{type}/{message} 等占位符，是**纯文本**语义），
    # 而引擎文案里天然带裸 `<`（「离开段力度 8.16 < 进入段 13.91」）——Telegram 会报
    # `Can't parse entities: unsupported start tag` 把**整条预警丢掉**（2026-09-15 实测：
    # 钉钉收到、Telegram 静默丢失，看起来像"随机漏推"）。钉钉/webhook 收的是原始纯文本，
    # 不走这里，所以不受影响；alert.send() 里还有一层"解析失败→转义重发"的兜底。
    text = html.escape(text, quote=False)
    if _alert_loop is not None:
        # 非阻塞：投递到统一异步循环，真正的网络发送在那里完成。
        # 这条路径复用缓存单例是对的：AlertLoop 的循环长期存活，Bot 的客户端不会失配。
        from alert import get_alert

        bot = get_alert(token=token, chat_id=chat_id)
        if not bot.enabled:
            logger.info("[Telegram] 未启用，跳过推送")
            return False
        _alert_loop.submit(bot.send(text))
        return True
    # 兜底（无注入 AlertLoop 时同步发送）有两个坑，都得绕开：
    # ① **不能复用 get_alert() 的缓存实例**——它的 httpx.AsyncClient 绑在第一次
    #    asyncio.run 创建、随后已关闭的那个循环上，第二次调用就抛
    #    `RuntimeError('Event loop is closed')` 直接丢一条（2026-09-15 补发时实测连丢 2 条；
    #    alert.send_test_message 的注释里记的是同一结论）。所以这里**每次新建 + 用完 close**。
    # ② 也不能在"已有运行中的事件循环"里 asyncio.run（会抛 cannot be called from a
    #    running event loop，2026-09-15 实测丢 4 条）→ 丢给一次性工作线程执行，带上限等待。
    import asyncio

    from alert import TelegramAlert

    box: dict[str, bool] = {"ok": False}

    def _worker() -> None:
        once = TelegramAlert(token=token, chat_id=chat_id)
        if not once.enabled:
            logger.info("[Telegram] 未启用，跳过推送")
            return

        async def _send_and_close() -> bool:
            try:
                return bool(await once.send(text))
            finally:
                await once.close()

        # 自建事件循环发送：绝不用 asyncio.run——在「已有运行中的事件循环」的线程里
        # asyncio.run 会抛 RuntimeError: cannot be called from a running event loop
        # （2026-09-15 实测丢 4~5 条价格预警推送）。新建 loop 在任意线程都安全，
        # 发送完即 close，不污染调用方线程的事件循环状态。
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            box["ok"] = loop.run_until_complete(_send_and_close())
        except Exception as exc:  # noqa: BLE001
            logger.error("Telegram 推送异常: %s", config.scrub_urls(exc))
        finally:
            with contextlib.suppress(Exception):
                loop.close()
            asyncio.set_event_loop(None)

    try:
        asyncio.get_running_loop()
        running = True
    except RuntimeError:
        running = False
    if running:
        th = threading.Thread(target=_worker, daemon=True, name="tg-send-once")
        th.start()
        th.join(timeout=30)
        if th.is_alive():
            logger.error("Telegram 推送在 30s 内未完成（工作线程仍占用，已放弃等待）")
    else:
        _worker()
    return box["ok"]


# ---------------------------------------------------------------- 发送
def _dispatch(settings: dict, text: str, title: str) -> int:
    """按配置发送通知：Telegram + webhook + 钉钉可同时生效。返回成功渠道数。"""
    sent = 0
    # 1) Telegram
    token, chat_id = _telegram_targets(settings)
    if token and chat_id and _send_via_telegram(settings, text):
        sent += 1
    # 2) webhook
    url = (settings.get("webhook_url") or "").strip()
    if url and send_webhook(url, text, settings.get("webhook_type", "generic"),
                            title=title):
        sent += 1
    # 3) 钉钉（2026-09-11：替代企业微信 MCP）：.env 配了 URL 即启用，
    #    与 Telegram/webhook 并行；同一正文、【XX预警】前缀完全一致。
    #    本函数运行在心跳线程（非事件循环），与既有 webhook 一样同步发送即可；
    #    超时上限 notifier.TIMEOUT，且只在真正成功时计数。
    if config.DINGTALK_WEBHOOK_URL:
        from notifier import send_dingtalk_alert

        if send_dingtalk_alert(config.DINGTALK_WEBHOOK_URL, text,
                               config.DINGTALK_SECRET,
                               config.DINGTALK_KEYWORD):
            sent += 1
    # 4) 手机本地通知（2026-11-07）：心跳线程里同步写文件队列，微秒级开销。
    if getattr(config, "TERMUX_NOTIFY_ENABLED", False):
        try:
            from notifier import send_termux_notification

            if send_termux_notification(
                    title, text,
                    queue_dir=getattr(config, "TERMUX_NOTIFY_DIR", ""),
                    open_url=_local_chart_url(text),
                    max_queue=getattr(config, "TERMUX_NOTIFY_MAX_QUEUE", 200)):
                sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.error("手机本地通知投递异常: %s", exc)
    return sent


def _effective_symbols(settings: dict | None = None) -> tuple[list[str], str]:
    """生效品种 =「预警品种」∪（`ALERT_SCOPE=auto` 时）监控列表启用项 ∪ 兜底默认。

    为什么要把监控列表并进来：这一栏与「🖥 运维 → 🪙 监控交易对」长期各管一半——
    实时链路不看它、心跳链路看它，用户手填一个不在监控列表里的代码就等于把信号全静音
    （现网实测 `symbols=SOXLUSDT` 而实际监控 3 个 5m 标的，白名单一条都不命中）。
    想要"只认手填"的老语义，把 `ALERT_SCOPE` 设成 `strict`。
    返回 (品种列表, 范围说明)；说明给面板显示，不让用户猜。
    """
    settings = settings or storage.get_alert_settings()
    manual = storage.parse_alert_symbols(settings)
    scope = (getattr(config, "ALERT_SCOPE", "auto") or "auto").strip().lower()
    monitored: list[str] = []
    if scope != "strict":
        try:
            monitored = storage.get_enabled_monitor_symbols()
        except Exception:  # noqa: BLE001  # 读表失败不该让预警停摆
            logger.warning("读取监控列表失败，预警品种只用手填值", exc_info=True)
    out: list[str] = []
    for s in manual + monitored:
        s = (s or "").strip().upper()
        if s and s not in out:
            out.append(s)
    if out:
        return out, (f"手填 {len(manual)} 个 + 监控标的 {len(monitored)} 个"
                     if monitored else f"手填 {len(manual)} 个")
    # 两边都空 → 兜底（含 DEFAULT_SYMBOL；SOXLUSDT 必须在列是历史硬要求）
    return storage.default_alert_symbols(), "未配置，已回退默认预警品种"


def alert_gate(symbol: str, family: str = "price",
               settings: dict | None = None) -> tuple[bool, str]:
    """统一「这条信号到底该不该推」的闸门，**实时链路与心跳链路共用一份实现**。

    family: `price`＝价格上/下破；`divergence`＝背驰段、一买/一卖、片区背离及其取消
    （即所有非价格触发类）。此前只有心跳链路查 `trigger_mode` 与品种白名单，
    收盘实时链路压根不查，同一份设置两条路径行为不一致（"设了不生效 / 没设却照推"）。

    返回 `(放行?, 被挡原因)`；原因会进日志与面板，一眼看出被哪一栏挡住。
    """
    settings = settings if settings is not None else storage.get_alert_settings()
    if not settings.get("enabled"):
        return False, "预警总开关已关闭"
    mode = settings.get("trigger_mode", "price")
    if family == "price" and mode not in ("price", "both"):
        return False, f"触发方式={mode}，价格类预警已静音"
    if family == "divergence" and mode not in ("divergence", "both"):
        return False, f"触发方式={mode}，背驰/买卖点/片区类预警已静音"
    syms, _src = _effective_symbols(settings)
    if symbol not in syms:
        return False, f"{symbol} 不在预警品种范围内（共 {len(syms)} 个）"
    if not _in_time_window(settings):
        return False, "当前不在生效时间窗内"
    return True, ""


def describe_gate(settings: dict | None = None) -> dict:
    """面板用：把生效范围说清楚（品种、来源、触发方式、哪几类被静音）。"""
    settings = settings or storage.get_alert_settings()
    syms, source = _effective_symbols(settings)
    mode = settings.get("trigger_mode", "price")
    return {
        "symbols": syms, "source": source, "mode": mode,
        "price_on": mode in ("price", "both"),
        "divergence_on": mode in ("divergence", "both"),
        "enabled": bool(settings.get("enabled")),
        "scope": (getattr(config, "ALERT_SCOPE", "auto") or "auto").strip().lower(),
    }


def _target_symbols(settings: dict, fallback: str | None = None) -> list[str]:
    """[兼容壳] 旧调用点的品种解析，现统一委托 `_effective_symbols`。"""
    if fallback:
        syms, _ = _effective_symbols(settings)
        fb = [s.strip().upper() for s in fallback.replace("，", ",").split(",")
              if s.strip()]
        return syms or fb or storage.default_alert_symbols()
    return _effective_symbols(settings)[0]


# ---------------------------------------------------------------- 价格触发
def check_price_alerts(
    symbol: str,
    interval: str,
    price: float,
    message: str = "",
) -> int:
    """检查价格上破/下破预警。返回实际发送的通知数。

    仅当 trigger_mode 含价格、且当前时间在时间窗内、且 symbol 在生效品种范围内才评估。
    判定统一走 `alert_gate`（与收盘实时链路同一份实现，不再两处各写一套）。
    """
    settings = storage.get_alert_settings()
    ok, _why = alert_gate(symbol, "price", settings)
    if not ok:
        return 0

    sent = 0
    above = settings.get("price_above")
    below = settings.get("price_below")
    tpl = settings.get("content_tpl", "")

    if above is not None:
        key = _cooldown_key(symbol, interval, "above", float(above))
        if _should_fire(key, price >= float(above)):
            text = render_content(
                tpl, symbol=symbol, interval=interval, price=f"{price:.4f}",
                time=_local_now_str(settings), type="价格上破", message=message,
            )
            sent += _dispatch(settings, text, f"{symbol} 价格上破 {above}")

    if below is not None:
        key = _cooldown_key(symbol, interval, "below", float(below))
        if _should_fire(key, price <= float(below)):
            text = render_content(
                tpl, symbol=symbol, interval=interval, price=f"{price:.4f}",
                time=_local_now_str(settings), type="价格下破", message=message,
            )
            sent += _dispatch(settings, text, f"{symbol} 价格下破 {below}")

    return sent


# ---------------------------------------------------------------- 背驰触发
def check_divergence_alerts(
    symbol: str,
    interval: str,
    div_result: dict,
    price: float,
    *,
    already_sent: bool = False,
) -> int:
    """检查「进入背驰段」预警。返回实际发送的通知数。

    div_result 由 chanlun_engine.check_divergence() 产出；
    仅当 has_divergence=True 且触发方式含背驰、时间窗内、品种命中时发送。
    边沿去重：同一 symbol 进入背驰只报一次，解除（无背驰）后再次进入才重新报。

    already_sent（2026-09-16）：**收盘链路已就该笔推送过、或仍在收盘侧冷却内**。
    两条链路的去重状态此前互不相通——同一个背驰段可能先由收盘链路推一条、
    再被本函数（心跳巡检，最长 5 分钟延迟）补推一条；且收盘链路的
    `ALERT_COOLDOWN_SECONDS` 冷却对心跳完全无效（实测：收盘侧"冷却中，仅入库
    不推送"的信号，4 分钟后被心跳推了出去）。传入 True 时仍完成边沿记账
    （保证背驰持续期间不再反复评估），但不发送。
    """
    settings = storage.get_alert_settings()
    if not settings.get("enabled"):
        return 0

    mode = settings.get("trigger_mode", "price")
    if mode not in ("divergence", "both"):
        return 0
    if symbol not in _target_symbols(settings):
        return 0
    if not _in_time_window(settings):
        return 0

    if not div_result.get("has_divergence"):
        # 解除：复位边沿，允许下次再次触发
        _div_fired[sk(symbol, interval)] = False
        return 0
    # 改进一（2026-09-11）：「进入背驰段」通道开关（默认开=维持旧行为）
    if not settings.get("div_alert", 1):
        return 0
    if _div_fired.get(sk(symbol, interval)):
        return 0

    _div_fired[sk(symbol, interval)] = True
    if already_sent:
        # 收盘链路已处理过这次背驰（已推送 / 仍在冷却）→ 只记账，不重复推
        logger.info("背驰段预警跳过：收盘链路已就该笔推送过或仍在冷却（%s %s）",
                    symbol, interval)
        return 0
    div_type = div_result.get("div_type")
    level = div_result.get("div_level")
    type_cn = "顶背驰段" if div_type == "top" else "底背驰段"
    level_cn = "趋势背驰" if level == "trend" else "盘整背驰"
    tpl = settings.get("content_tpl", "")
    text = render_content(
        tpl, symbol=symbol, interval=interval, price=f"{price:.4f}",
        time=_local_now_str(settings), type=type_cn,
        message=f"{level_cn}：{div_result.get('message', '')}",
    )
    sent = _dispatch(settings, text, f"{symbol} {type_cn} 预警")
    if sent:
        logger.signal("★ 背驰段预警已发送: %s %s", symbol, type_cn)
    return sent


# ---------------------------------------------------------------- 一买/一卖触发
def check_buy1_alerts(
    symbol: str,
    interval: str,
    buy_result,
    price: float,
    *,
    already_sent: bool = False,
) -> int:
    """检查「一买（第一类买点）」触发预警。返回实际发送的通知数。

    判定规则：一买 = 向下离开中枢创新低 + 力度背驰（等价于底背驰 bot）。
    复用 ChanlunEngine.check_buy_point() 的结果，仅当 buy_type=='buy1' 且
    has_signal=True 时触发。

    触发条件（需同时满足）：
      1. 预警总开关 enabled 开启；
      2. 额外开关 buy1_alert 开启（独立于 trigger_mode，可与价格/背驰并行）；
      3. symbol 命中监控品种；
      4. 在生效时间窗内；
      5. buy_result 判定为一买（buy_type=='buy1'）。

    边沿去重：同一 symbol 的一买只通知一次；买点解除（非一买）后再次成立才重新通知。
    通知方式：复用 _dispatch（Telegram + webhook 可同时生效），文案带一买信号价/中枢区间。
    """
    return _check_side_alerts(symbol, interval, buy_result, price, True,
                              already_sent=already_sent)


def check_sell1_alerts(
    symbol: str,
    interval: str,
    sell_result,
    price: float,
    *,
    already_sent: bool = False,
) -> int:
    """检查「一卖（第一类卖点）」触发预警（P0-2 镜像实现，语义同一买取反）。

    一卖 = 向上离开中枢创新高 + 力度背驰（顶背驰段内力度递减），
    复用 check_sell_point() 结果；第一类卖点受独立开关 sell1_alert 控制，
    二/三类卖点与二/三买一样直接进入本函数发送（沿用旧行为，见 main 调用点）。
    """
    return _check_side_alerts(symbol, interval, sell_result, price, False,
                              already_sent=already_sent)


def _sk_side(symbol: str, interval: str, is_buy: bool) -> str:
    """买/卖边沿去重键分离（旧实现买卖共用 key 会互相压制）。"""
    return f"{symbol}|{interval}|{'B' if is_buy else 'S'}"


def _check_side_alerts(
    symbol: str, interval: str, result, price: float, is_buy: bool,
    *, already_sent: bool = False,
) -> int:
    """一买/一卖（及二/三类买卖点）预警的公共实现（买=镜像卖）。

    already_sent：收盘链路已就该笔推送过（`ctx.last_alerted_bi`）→ 只记账、不重推，
    避免「收盘链路 + 心跳巡检」各发一条（2026-09-16 实测到的重复推送）。
    """
    from chanlun_engine import BUY1, SELL1, SIGNAL_TYPE_CN  # noqa: PLC0415
    settings = storage.get_alert_settings()
    if not settings.get("enabled"):
        return 0

    stype = getattr(result, "buy_type" if is_buy else "sell_type", None)
    side_key = _sk_side(symbol, interval, is_buy)
    if not getattr(result, "has_signal", False) or stype is None:
        # 解除：复位边沿，允许下次再次触发
        _buy1_fired[side_key] = False
        return 0
    # ⚠️ 语义保持（修正 2026-09-10 自查发现的回归）：本函数只服务**第一类**
    # 买卖点——旧 check_buy1_alerts 对二/三买一律早退（has_buy1 判定），
    # 二/三买的推送发生在 on_kline_close 的 _handle_side_point。
    # 若此处放行二/三类，同一信号会被收盘链路与心跳链路各推一条（重复推送）。
    first_side = (is_buy and stype == BUY1) or ((not is_buy) and stype == SELL1)
    if not first_side:
        _buy1_fired[side_key] = False
        return 0
    # 第一类信号受独立开关（buy1_alert / sell1_alert）控制
    if not settings.get("buy1_alert" if is_buy else "sell1_alert"):
        return 0
    if symbol not in _target_symbols(settings):
        return 0
    if not _in_time_window(settings):
        return 0

    if _buy1_fired.get(side_key):
        return 0

    _buy1_fired[side_key] = True
    if already_sent:
        logger.info("%s预警跳过：收盘链路已就该笔推送过（%s %s）",
                    "一买" if is_buy else "一卖", symbol, interval)
        return 0
    zs_zd = getattr(result, "zs_zd", None)
    zs_zg = getattr(result, "zs_zg", None)
    sig_price = getattr(result, "signal_price", None)
    ratio = getattr(result, "ratio", None)
    zs_range = (f"{zs_zd:.4f} ~ {zs_zg:.4f}"
                if zs_zd is not None and zs_zg is not None else "-")
    ratio_txt = f"{ratio:.3f}" if ratio is not None else "-"
    side_cn = "买" if is_buy else "卖"
    label = SIGNAL_TYPE_CN.get(stype, f"{side_cn}点")
    detail = (
        f"{label}："
        + ("向下离开中枢创新低且力度背驰。" if is_buy
           else "向上离开中枢创新高且力度背驰。")
        + f"信号价 {sig_price:.4f}，中枢 {zs_range}，面积比 {ratio_txt}"
        if sig_price is not None else str(getattr(result, "message", label))
    )
    tpl = settings.get("content_tpl", "")
    text = render_content(
        tpl, symbol=symbol, interval=interval, price=f"{price:.4f}",
        time=_local_now_str(settings), type=label,
        message=detail,
    )
    sent = _dispatch(settings, text, f"{symbol} {label}预警")
    if sent:
        logger.signal("★ %s预警已发送: %s（信号价 %s）", label, symbol,
                      f"{sig_price:.4f}" if sig_price is not None else "-")
    return sent


def reset_state() -> None:
    """清空去重状态（测试 / 重载配置时用）。"""
    _fired.clear()
    _div_fired.clear()
    _buy1_fired.clear()
