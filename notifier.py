"""通用通知通道：Webhook / 钉钉 / 飞书 / 企业微信（群机器人 webhook）。

与 alert.py（Telegram）互补：本模块承载「价格预警」这类由面板配置、
监控进程执行的通知。所有实现只依赖 requests，失败仅记日志、绝不抛给调用方。

⚠️ 成败判定（2026-09-11 修正）：钉钉/企业微信即使**拒收**也返回 HTTP 200，
真实结果在响应体 errcode 里（关键词不匹配、签名错误、IP 不在白名单、
触发限流等均为 errcode!=0）。旧 _post_json 只看状态码，会把拒收记成
「推送成功」——现改为解析响应体，失败原因直接进日志。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from pathlib import Path

import requests

import config
from logger import get_logger

logger = get_logger("notifier")

TIMEOUT = 10


def _post_json(url: str, payload: dict, *, label: str = "通知") -> bool:
    """POST JSON 并按**响应体**判定成败（不能只看 HTTP 状态码）。

    钉钉/企业微信：{"errcode":0,"errmsg":"ok"} 才算成功；
    飞书：{"code":0,...}；无约定字段的渠道按 HTTP 2xx 视为成功。

    ⚠️ 日志一律脱敏（`config.scrub_urls`）：requests 的异常文本会原样带上完整 URL，
    而钉钉/企微/飞书的机器人密钥就在 URL query 里，不过一遍等于把凭据写进 monitor.log。

    ⚠️ 瞬时网络错误（连不上/超时/5xx）**必须退避重试**：2026-09-15 实测有一条钉钉
    预警就是 `Max retries exceeded (oapi.dingtalk.com)` 抖了一下，旧代码一次即判失败、
    那条预警永久丢失；而同类的 Telegram 抖动已经会重试。两通道的兜底能力要对等，
    否则"漏推"永远只发生在被选中的那一个通道上。4xx 与 errcode 拒收是确定性错误，
    重试没有意义（只会拖住告警线程），仍是一次即返回。
    """
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            # P1-D（2026-09-17 审计修复）：此处原本**不传 proxies**，requests 的
            # trust_env 会让它偷偷走系统环境变量里的代理，与数据源
            # （data_feed._proxies）行为不一致 → 「数据源直连成功、通知发不出去」
            # 或反之。统一走 config.http_proxies()（全项目唯一 requests 代理入口）。
            resp = requests.post(url, json=payload, timeout=TIMEOUT,
                                 proxies=config.http_proxies())
            resp.raise_for_status()
            break
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError) as exc:
            if attempt < max_attempts:
                wait = 1.0 * attempt
                logger.warning("%s发送网络异常，%.1fs 后重试（第 %d/%d 次）: %s",
                               label, wait, attempt, max_attempts,
                               config.scrub_urls(exc))
                time.sleep(wait)
                continue
            logger.error("%s发送失败: %s（webhook=%s）", label,
                         config.scrub_urls(exc), config.mask_url(url))
            return False
        except Exception as exc:  # noqa: BLE001  含 HTTPError(4xx)：不重试
            logger.error("%s发送失败: %s（webhook=%s）", label,
                         config.scrub_urls(exc), config.mask_url(url))
            return False
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return True          # 无 JSON 体的渠道：HTTP 2xx 即成功
    if not isinstance(body, dict):
        return True
    code = body.get("errcode", body.get("code", 0))
    if code in (0, None):
        return True
    logger.error("%s被拒收: errcode=%s errmsg=%s", label, code,
                 body.get("errmsg") or body.get("msg"))
    return False


def _dingtalk_signed_url(url: str, secret: str) -> str:
    """钉钉「加签」安全设置：把 timestamp + HMAC-SHA256 签名拼到 webhook URL。

    secret 留空则原样返回——用户选「IP 白名单」或「自定义关键词」时无需签名，
    此时本函数零副作用（不改变 URL、不产生任何请求）。
    """
    if not secret:
        return url
    ts = str(round(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"),
                      string_to_sign.encode("utf-8"),
                      digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={sign}"


def ensure_keyword(body: str, keyword: str) -> str:
    """钉钉「自定义关键词」安全设置：正文必须包含管理员设定的关键词。

    缺失时补到**首行**（通知栏预览即可见），已存在则原样返回、不重复插入。
    keyword 留空 → 零改动（IP 白名单 / 加签场景）。
    """
    kw = (keyword or "").strip()
    body = (body or "").strip()
    if not kw or kw in body:
        return body
    return f"{kw}\n{body}"


def send_dingtalk_alert(webhook_url: str, text: str,
                        secret: str = "",
                        keyword: str = "") -> bool:
    """钉钉预警推送（2026-09-11：替代企业微信 MCP 的**并行独立通道**）。

    用 msgtype=text 而非 markdown：预警正文是多行纯文本（已由 strip_html
    去掉 Telegram 的 HTML 标签），text 能逐行原样呈现，与 Telegram 通道
    内容格式完全一致；markdown 会折叠单换行，反而失真。
    """
    if not webhook_url:
        return False
    url = _dingtalk_signed_url(webhook_url, secret)
    body = ensure_keyword(text, keyword)
    ok = _post_json(url, {"msgtype": "text", "text": {"content": body}},
                    label="钉钉预警")
    if ok:
        logger.info("钉钉预警推送成功")
    return ok


def send_webhook(
    webhook_url: str,
    text: str,
    webhook_type: str = "generic",
    title: str = "缠论背驰预警",
) -> bool:
    """按类型发送通知。text 为正文，title 为标题（部分渠道支持）。

    webhook_type:
      - generic : 通用 JSON `{"text": ...}`（如 Server 酱、自建 webhook）
      - wecom   : 企业微信群机器人 markdown
      - dingtalk: 钉钉群机器人 markdown（预警另有 send_dingtalk_alert 走 text）
      - feishu  : 飞书群机器人 text
    """
    if not webhook_url:
        return False

    t = (webhook_type or "generic").lower()
    try:
        if t == "wecom":
            return _post_json(webhook_url, {
                "msgtype": "markdown",
                "markdown": {"content": f"**{title}**\n{text}"},
            })
        if t == "dingtalk":
            return _post_json(webhook_url, {
                "msgtype": "markdown",
                "markdown": {"title": title, "text": f"### {title}\n{text}"},
            })
        if t == "feishu":
            return _post_json(webhook_url, {
                "msg_type": "text",
                "content": {"text": f"{title}\n{text}"},
            })
        # generic
        return _post_json(webhook_url, {"text": text, "title": title})
    except Exception as exc:  # noqa: BLE001
        logger.error("通知发送异常: %s", config.scrub_urls(exc))
        return False


def render_content(tpl: str, **ctx) -> str:
    """用占位符填充预警内容模板。

    支持占位符：{symbol} {interval} {price} {time} {type} {message}
    模板为空时给出默认格式。
    """
    if not tpl:
        # 改进一（2026-09-11）：消息**必须**以【XX预警】开头标注触发源，
        # 禁止无法区分触发类型的通用告警。{type} 传规范标签
        # （一买/一卖/三买/三卖/顶背驰段/底背驰段/价格上破/价格下破）。
        tpl = (
            "【{type}预警】{symbol} 触发{type}，当前价格 {price}\n"
            "周期 {interval} | 时间 {time}\n"
            "{message}"
        )
    try:
        return tpl.format(**ctx)
    except (KeyError, IndexError, ValueError):
        # 模板含未知占位符时回退，避免因一个字段名写错导致整个通知失败
        return tpl


# ---------------------------------------------------------------- 图表深链
def chart_open_url_from_text(text: str) -> str:
    """从通知正文里提取「品种 + 周期」，生成手机图表页深链。

    通知点击跳转（2026-11-13 用户要求）：点「SOXLUSDT 15m 补全买点」通知
    → 直接打开 `http://127.0.0.1:8765/m/#/chart/SOXLUSDT/15m`。
    解析失败回退配置里的默认手机页（保证旧行为不退化）。
    """
    default = (getattr(config, "TERMUX_NOTIFY_OPEN_URL", "")
               or "http://127.0.0.1:8765/m/").strip() or "http://127.0.0.1:8765/m/"
    plain = re.sub(r"<[^>]+>", " ", text or "")
    symbol = ""
    for pat in (r"交易对\s*[:：]\s*([A-Za-z0-9]{3,24})",
                r"\b([A-Za-z]{2,15}USDT)\b"):
        m = re.search(pat, plain)
        if m:
            symbol = m.group(1).upper()
            break
    if not symbol:
        return default
    interval = ""
    for pat in (r"周期\s*[:：]\s*([0-9]+[mhdwM])",
                r"\b([0-9]+(?:m|h|d|w))\b"):
        m = re.search(pat, plain)
        if m:
            interval = m.group(1)
            break
    interval = interval or "15m"
    base = default.rstrip("/")
    if not base.endswith("/m"):
        base += "/m"
    return "%s/#/chart/%s/%s" % (
        base, urllib.parse.quote(symbol), urllib.parse.quote(interval))


# ---------------------------------------------------------------- 手机本地通知（2026-11-07）
def _prune_queue(d: Path, max_queue: int) -> None:
    """队列超过 max_queue 时删掉最旧的（文件名即纳秒时间戳，字典序=时间序）。"""
    try:
        files = sorted(p for p in d.glob("*.json") if p.is_file())
        extra = len(files) - max_queue + 1
        for p in files[:max(0, extra)]:
            with contextlib.suppress(OSError):
                p.unlink()
    except OSError:
        pass


def send_termux_notification(
    title: str,
    text: str,
    *,
    queue_dir: str = "",
    priority: str = "high",
    sound: bool = True,
    open_url: str = "",
    max_queue: int = 200,
) -> bool:
    """手机本地系统通知（Android / Termux 桥接，2026-11-07 用户要求）。

    用户口径：手机上跑本项目时**不要钉钉/Telegram**，只要像闹钟/微信那样
    在系统通知栏弹窗。链路分两段：

      ① 本函数：把通知写成队列目录里的一条 JSON（跨 rootfs 的**唯一**交接方式）；
      ② Termux 侧 `notify_bridge.sh`：轮询该目录 → `termux-notification` 弹窗 → 删除。

    为什么不用 subprocess 直接调 `termux-notification`：
      主程序跑在 proot-distro 的 Ubuntu 里，与 Termux 宿主是两套 rootfs；
      直接调依赖 bind mount 与 `$PREFIX` 环境，挂载方式一变就静默失效，
      且失败无现场可查。文件队列零依赖、可离线排障（看目录积压即知桥接死活）。

    返回值语义：**True = 已写入队列**（不等于已弹窗）。与其它通道一致：
    任何异常只记日志、返回 False，绝不抛给调用方。

    ⚠️ 原子写：先写 `*.tmp` 再 `os.replace()` 改名。桥接脚本按 `*.json` 扫描，
    直接写目标名会让它读到半截 JSON（解析失败 → 这条通知永久丢失）。
    """
    body = (text or "").strip()
    if not body:
        return False

    raw_dir = (queue_dir or getattr(config, "TERMUX_NOTIFY_DIR", "") or "").strip()
    if not raw_dir:
        logger.warning("本地通知未配置队列目录，跳过")
        return False

    try:
        d = Path(raw_dir)
        d.mkdir(parents=True, exist_ok=True)
        # 积压保护：桥接脚本没跑（Termux 被杀 / 未登录）时不能无限写盘。
        # 丢弃**最旧**的，保留最新的（信号越新越有用）。
        _prune_queue(d, max(1, int(max_queue)))
        ts = time.time_ns()
        payload = {
            "title": (title or "缠论信号")[:80],
            "body": body,
            "priority": "normal" if str(priority).lower() == "normal" else "high",
            "sound": bool(sound),
            "open_url": (open_url or "").strip(),
            "ts": ts,
        }
        tmp = d / f".{ts}.json.tmp"
        dst = d / f"{ts}.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, dst)
        logger.info("本地通知已投递 %s | %s", dst.name, payload["title"])
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error("本地通知写队列失败: %s", exc)
        return False
