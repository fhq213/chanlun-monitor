#!/usr/bin/env python3
"""DSH Go 环境下的「系统通知栏」桥接。

项目原本的设计：proot 里的 Python 只把通知写成 JSON 文件（notifier.py 的
TERMUX_NOTIFY_DIR），由 Termux 侧的 notify_bridge.sh 用 termux-notification 弹出。
本机没有 Termux，但有 DSH Go 手机 App：App 的「手机操控」桥接（MCP over unix socket）
提供了 notify 工具。这个脚本把两者接起来：

    通知队列目录/*.json  →  读取  →  调 DSH Go 桥的 notify  →  系统通知栏

- 队列目录默认 /opt/chanlun-bridge/notify（与 .env 的 TERMUX_NOTIFY_DIR 一致）
- 桥接配置 /var/lib/dsh-app/phone/bridge.json 每次引擎启动都会重写，所以每轮重新读
- 发成功才删文件；桥不可达就留着，下一轮重试（不会丢通知）
- 纯 Python 标准库，无第三方依赖
"""
import contextlib
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

QUEUE_DIR = Path(os.environ.get("CHANLUN_BRIDGE_DIR", "/opt/chanlun-bridge/notify"))
SENT_DIR = QUEUE_DIR.parent / "sent"
BRIDGE_CFG = Path("/var/lib/dsh-app/phone/bridge.json")
ENV_FILE = Path(os.environ.get("CHANLUN_ENV_FILE", "/opt/chanlun/.env"))
MONITOR_DB = Path(os.environ.get("CHANLUN_MONITOR_DB", "/opt/chanlun/data/monitor.db"))
POLL_SECONDS = float(os.environ.get("CHANLUN_NOTIFY_POLL", "2"))
MAX_TEXT = 900

_OUTLET_KEYS = (
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_PROXY",
    "TELEGRAM_ENABLED",
    "WECOM_WEBHOOK_URL", "DINGTALK_WEBHOOK_URL",
    "CHANLUN_NOTIFY_TG_TOKEN", "CHANLUN_NOTIFY_TG_CHAT",
    "CHANLUN_NOTIFY_WEBHOOK", "CHANLUN_NOTIFY_WEBHOOK_TYPE",
)
_ENV_CACHE: dict[str, object] = {"mtime": None, "values": {}}

# 高优先级通知送达确认：App 接收器 POST/GET /ack?id=...；桥在 3s 内收到才认为送达，
# 否则回退 DSH 手机桥。解决「am broadcast 对不存在的接收器也返回成功」导致的丢通知。
ACK_HOST = "127.0.0.1"
ACK_PORT = int(os.environ.get("CHANLUN_ACK_PORT", "8898"))
ACK_TIMEOUT = float(os.environ.get("CHANLUN_ACK_TIMEOUT", "3.0"))
_ACK_WAITERS: dict[str, threading.Event] = {}
_ACK_LOCK = threading.Lock()
_ACK_READY = False

# 生命周期类通知节流：同一标题 N 秒内只投递一次（信号通知不受影响）。
LIFECYCLE_THROTTLE = float(os.environ.get("CHANLUN_LIFECYCLE_THROTTLE_SECONDS", "300"))
_LIFECYCLE_PREFIXES = (
    "监控已启动", "监控已结束", "监控列表已自动更新", "监控连接已恢复",
    "监控异常退出", "已自动切换", "缠论行情掉线", "缠论行情已恢复",
    "行情不可达", "行情恢复",
)
_LIFECYCLE_LAST: dict[str, float] = {}


def _lifecycle_throttled(title: str) -> bool:
    if LIFECYCLE_THROTTLE <= 0:
        return False
    if not any(str(title).startswith(p) for p in _LIFECYCLE_PREFIXES):
        return False
    now = time.time()
    last = _LIFECYCLE_LAST.get(title, 0.0)
    if now - last < LIFECYCLE_THROTTLE:
        return True
    _LIFECYCLE_LAST[title] = now
    return False


class _AckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            msg_id = (q.get("id") or [""])[0]
            with _ACK_LOCK:
                ev = _ACK_WAITERS.get(msg_id)
            if ev is not None:
                ev.set()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            else:
                self.send_response(404)
                self.end_headers()
        except Exception:
            try:
                self.send_response(500)
                self.end_headers()
            except Exception:
                pass

    def log_message(self, *args):
        pass


def start_ack_server() -> bool:
    global _ACK_READY
    try:
        srv = ThreadingHTTPServer((ACK_HOST, ACK_PORT), _AckHandler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, name="notify-ack", daemon=True).start()
        _ACK_READY = True
        log("高优先级送达确认服务已启动 %s:%d" % (ACK_HOST, ACK_PORT))
        return True
    except Exception as exc:  # noqa: BLE001
        _ACK_READY = False
        log("送达确认服务启动失败（高优先级将全部回退 DSH）：%s" % exc)
        return False

# 生命周期类通知节流：同一标题 N 秒内只投递一次（信号通知不受影响）。
LIFECYCLE_THROTTLE = float(os.environ.get("CHANLUN_LIFECYCLE_THROTTLE_SECONDS", "300"))
_LIFECYCLE_PREFIXES = (
    "监控已启动", "监控已结束", "监控列表已自动更新", "监控连接已恢复",
    "监控异常退出", "已自动切换", "缠论行情掉线", "缠论行情已恢复",
    "行情不可达", "行情恢复",
)
_LIFECYCLE_LAST: dict[str, float] = {}


def _lifecycle_throttled(title: str) -> bool:
    if LIFECYCLE_THROTTLE <= 0:
        return False
    if not any(str(title).startswith(p) for p in _LIFECYCLE_PREFIXES):
        return False
    now = time.time()
    last = _LIFECYCLE_LAST.get(title, 0.0)
    if now - last < LIFECYCLE_THROTTLE:
        return True
    _LIFECYCLE_LAST[title] = now
    return False

# ---------------------------- 行情掉线提醒（2026-11-08 用户需求）
HEALTH_URL = os.environ.get("CHANLUN_HEALTH_URL", "http://127.0.0.1:8765/api/m/overview")
MARKET_ALERT_ENABLED = os.environ.get("CHANLUN_MARKET_ALERT", "1") != "0"
MARKET_ALERT_AFTER = float(os.environ.get("CHANLUN_MARKET_ALERT_SECONDS", "120"))
MARKET_ALERT_REPEAT = float(os.environ.get("CHANLUN_MARKET_REPEAT_SECONDS", "900"))
MARKET_CHECK_SECONDS = float(os.environ.get("CHANLUN_MARKET_CHECK_SECONDS", "20"))
MARKET_ALERT_FAKE = os.environ.get("CHANLUN_MARKET_ALERT_FAKE", "").strip()


def log(msg):
    sys.stdout.write("%s [notify-bridge] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def connect():
    cfg = json.loads(BRIDGE_CFG.read_text(encoding="utf-8"))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(20)
    sock.connect("\0" + cfg["abstract"])
    sock.sendall((json.dumps({"dshPhone": 1, "token": cfg.get("token", "")}) + "\n").encode())
    return sock


class Bridge:
    def __init__(self, sock):
        self.f = sock.makefile("rwb", buffering=0)
        self.next_id = 0
        self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "chanlun-notify-bridge", "version": "1.0"},
        })
        self._notify("notifications/initialized", {}, expect_result=False)

    def _notify(self, method, params, expect_result=True):
        self.next_id += 1
        self.f.write((json.dumps({"jsonrpc": "2.0", "method": method, "params": params},
                                 ensure_ascii=False) + "\n").encode())
        if not expect_result:
            return None
        line = self.f.readline()
        if not line:
            raise ConnectionError("phone bridge closed")
        return json.loads(line)

    def _request(self, method, params):
        self.next_id += 1
        rid = self.next_id
        self.f.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                                  "params": params}, ensure_ascii=False) + "\n").encode())
        while True:
            line = self.f.readline()
            if not line:
                raise ConnectionError("phone bridge closed")
            msg = json.loads(line)
            if msg.get("id") == rid:
                return msg

    def notify(self, title, text):
        msg = self._request("tools/call", {
            "name": "notify",
            "arguments": {"title": title[:60], "text": text[:MAX_TEXT]},
        })
        if "error" in msg:
            raise RuntimeError(str(msg["error"])[:200])
        res = msg.get("result") or {}
        if res.get("isError"):
            raise RuntimeError(str(res)[:200])
        return True

    def close(self):
        with contextlib.suppress(Exception):
            self.f.close()


def enqueue_notification(title, body, *, priority="high", sound=True,
                         open_url="http://127.0.0.1:8765/m/"):
    """把一条通知写进队列（和项目自己的 notifier 走同一个出口）。

    open_url：点击通知要打开的地址（信号通知由 notifier 生成
    `.../m/#/chart/SYMBOL/INTERVAL` 深链；生命周期通知默认首页）。
    """
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.time_ns()
    payload = {
        "title": str(title)[:80],
        "body": str(body)[:MAX_TEXT],
        "priority": priority,
        "sound": bool(sound),
        "open_url": str(open_url or "http://127.0.0.1:8765/m/").strip(),
        "ts": ts // 1_000_000,
    }
    tmp = QUEUE_DIR / (".%d.json.tmp" % ts)
    dst = QUEUE_DIR / ("%d.json" % ts)
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dst)
    log("已写入队列通知：%s" % title)


def _overview():
    req = urllib.request.Request(HEALTH_URL, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=6) as r:
        return json.loads(r.read().decode("utf-8"))


_AUTOBACKUP_PATH = Path("/opt/chanlun/mobile/dshgo/autobackup.sh")
_AUTOBACKUP_EVERY = float(os.environ.get("CHANLUN_AUTOBACKUP_CHECK_SECONDS", "21600"))
_last_autobackup_check = 0.0


def _maybe_autobackup() -> None:
    """每 6h 尝试一次每日自动备份（脚本自己按 24h 时间戳节流）。

    为什么放在通知桥：它随服务常驻，且与监控/图表进程解耦；
    服务长期不重启时也能保证每天有备份（验收 P1-7 的剩余项）。
    """
    global _last_autobackup_check
    now = time.time()
    if now - _last_autobackup_check < _AUTOBACKUP_EVERY:
        return
    _last_autobackup_check = now
    if not _AUTOBACKUP_PATH.exists():
        return
    try:
        subprocess.run(["bash", str(_AUTOBACKUP_PATH)], capture_output=True,
                       timeout=180)
    except Exception as exc:  # noqa: BLE001
        log("自动备份触发失败（忽略）：%s: %s" % (type(exc).__name__, exc))


def health_loop():
    """每 20 秒查一次监控的 WS 状态：断开 ≥2 分钟就弹通知，恢复后再弹一条。

    为什么放在通知桥而不是改 main.py：桥本来就常驻、且是「手机通知」的单一出口；
    这样不动项目的判定代码，也不会影响信号本身的去重/推送。
    """
    if not MARKET_ALERT_ENABLED:
        log("行情掉线提醒已关闭（CHANLUN_MARKET_ALERT=0）")
        return
    down_since = None
    last_alert = 0.0
    alerted = False
    while True:
        try:
            d = _overview()
            mon = ((d.get("process") or {}).get("monitor") or {})
            if MARKET_ALERT_FAKE:
                alive = True
                ws = MARKET_ALERT_FAKE
            else:
                alive = bool(mon.get("alive"))
                ws = str(mon.get("ws") or "")
            now = time.time()
            if not alive:
                if down_since is not None:
                    log("监控进程未运行，重置行情告警状态")
                down_since = None
                last_alert = 0.0
                alerted = False
            elif ws != "connected":
                if down_since is None:
                    down_since = now
                    log("行情断开（ws=%s），%ds 后若未恢复则通知" % (ws, int(MARKET_ALERT_AFTER)))
                elapsed = now - down_since
                if elapsed >= MARKET_ALERT_AFTER and (
                        not alerted or now - last_alert >= MARKET_ALERT_REPEAT):
                    combos = "、".join(
                        "%s %s" % (t.get("symbol"), t.get("interval"))
                        for t in (d.get("targets") or [])[:8])
                    mins = max(1, int(elapsed // 60))
                    enqueue_notification(
                        "⚠ 缠论行情掉线",
                        "监控进程还在，但行情未连接（%s，已持续 %d 分钟）。\n"
                        "当前组合：%s\n"
                        "合约品种需要 VPN：请检查网络/节点（美国节点会被币安 451 拒绝，"
                        "建议新加坡/日本/台湾/韩国）。" % (ws, mins, combos or "-"))
                    alerted = True
                    last_alert = now
                    log("已发出行情掉线通知（断开 %.0f 秒）" % elapsed)
            else:
                if down_since is not None and alerted:
                    enqueue_notification(
                        "✅ 缠论行情已恢复",
                        "行情连接已恢复，监控继续运行。")
                    log("行情恢复，已发出恢复通知")
                down_since = None
                last_alert = 0.0
                alerted = False
        except Exception as exc:  # noqa: BLE001
            log("行情健康检查失败（跳过本轮）：%s: %s" % (type(exc).__name__, exc))
        _maybe_autobackup()
        time.sleep(MARKET_CHECK_SECONDS)


def pending():
    try:
        files = [p for p in QUEUE_DIR.iterdir() if p.suffix == ".json" and not p.name.startswith(".")]
    except FileNotFoundError:
        return []
    return sorted(files, key=lambda p: p.name)


def _safe_open_url(url: str) -> str:
    """只允许打开本机手机页（防队列里任意字符串变成任意 URL）。"""
    u = str(url or "").strip()
    if u.startswith("http://127.0.0.1:8765/") or u.startswith("http://localhost:8765/"):
        return u
    return ""


def _send_via_app_http(title: str, body: str, when_ms: int = 0,
                        open_url: str = "") -> bool:
    """优先走 com.chanlun.web 的 localhost HTTP 通知口（不依赖 proot 里不可用的 binder）。

    App v2.6+ 的 StatusService 在 127.0.0.1:8899 监听；成功返回 True。
    旧 App / 服务未启动时连接失败，返回 False，让调用方继续走 am/DSH 回退。
    """
    try:
        payload = json.dumps({
            "title": str(title)[:80],
            "text": str(body)[:900],
            "url": _safe_open_url(open_url),
            "ts": int(when_ms or time.time() * 1000),
        }, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", 8899, timeout=2.0)
        try:
            conn.request("POST", "/notify", body=payload,
                         headers={"Content-Type": "application/json; charset=utf-8",
                                  "Content-Length": str(len(payload))})
            resp = conn.getresponse()
            ok = resp.status == 200
            with contextlib.suppress(Exception):
                resp.read()
            if ok:
                log("高优先级 HTTP 已发 | %s" % str(title)[:50])
            return ok
        finally:
            conn.close()
    except Exception:
        return False


def send_high_priority(title: str, body: str, when_ms: int = 0,
                       open_url: str = "") -> bool:
    """通过「缠论监测」App 的 IMPORTANCE_HIGH 通道发通知（声音+震动+横幅）。

    用 Android 的 am broadcast 触发 App 内 SignalReceiver；失败返回 False，
    调用方回退到 DSH 手机桥（保证旧 APK / 系统限制时不会丢通知）。
    """
    # App v2.6+：localhost HTTP 通知口，不依赖 binder；proot 里 am 必然失败。
    if _send_via_app_http(title, body, when_ms, open_url):
        return True
    am = "/system/bin/am"
    # 只有确认手机已装含 SignalReceiver 的新 APK（v1.7+）后，才启用高优先级广播；
    # 否则 Android 对「不存在的接收器」也返回 Broadcast completed，会误判成功丢通知。
    ready = Path(os.environ.get("CHANLUN_HIGH_PRIORITY_MARKER",
                                "/opt/chanlun/runtime/app_high_priority_ready"))
    if not ready.exists():
        return False
    if not os.path.exists(am):
        return False
    if not _ACK_READY:
        return False
    msg_id = uuid.uuid4().hex
    ev = threading.Event()
    with _ACK_LOCK:
        _ACK_WAITERS[msg_id] = ev
    try:
        env = dict(os.environ)
        env["PATH"] = "/system/bin:/system/xbin:" + env.get("PATH", "")
        url = _safe_open_url(open_url)
        base = [am, "broadcast", "--user", "0", "--include-stopped-packages",
                "--es", "title", str(title)[:80],
                "--es", "text", str(body)[:900],
                "--es", "id", msg_id,
                "--es", "url", url,
                "--es", "ts", str(int(when_ms or time.time() * 1000))]
        # 1) 前台服务里的动态接收器（后台首选）；2) manifest receiver 兜底
        commands = [
            # 2026-11-10：vivo 开启关联启动/后台弹出后，manifest receiver 在后台
            # 已可靠返回 ack；优先走它，避免每次先等动态入口 3 秒超时。
            base + ["-n", "com.chanlun.web/.SignalReceiver",
                    "-a", "com.chanlun.web.SIGNAL"],
            base + ["-a", "com.chanlun.web.SIGNAL_DYNAMIC"],
        ]
        for cmd in commands:
            r = subprocess.run(cmd, env=env, capture_output=True,
                               timeout=10)
            out = (r.stdout or b"").decode("utf-8", "replace")
            err = (r.stderr or b"").decode("utf-8", "replace")
            ok = (("Broadcast completed" in out) and ("SecurityException" not in err)
                  and ("does not exist" not in err) and ("Error:" not in err))
            if not ok:
                log("高优先级广播失败：%s %s" % (out.strip()[:100], err.strip()[:160]))
                continue
            if ev.wait(ACK_TIMEOUT):
                return True
            log("该入口无送达确认，尝试下一个接收器")
        log("高优先级无送达确认（App 未运行/接收器异常），回退 DSH 通道：%s" % title[:40])
        return False
    except Exception as exc:  # noqa: BLE001
        log("高优先级广播异常：%s: %s" % (type(exc).__name__, exc))
        return False
    finally:
        with _ACK_LOCK:
            _ACK_WAITERS.pop(msg_id, None)


def _signal_dt_from_body(body: str):
    """从通知正文提取信号触发/K线时间（北京时间），找不到返回 None。"""
    import re
    # 优先「触发时间」：信号K线是结构锚定K线（可能是几小时前的 4h bar），
    # 不是本次实际产出/推送时刻；用户要的“信号触发时间”是触发时间。
    pats = (
        r"触发时间[：:]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})",
        r"信号K线[：:]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})",
        r"K线时间[：:]\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})",
    )
    for pat in pats:
        m = re.search(pat, body or "")
        if not m:
            continue
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return None


def _time_header(path: Path, body: str = "") -> str:
    """通知正文第一行：信号通知用**信号触发时间**，其他通知用队列时间。

    用户 2026-11-10 明确：正文第一行要保留信号触发时间，而不是补发/通知时间。
    信号正文里已有「信号K线 / K线时间」；优先取它，找不到才退回队列落盘时间。
    相对时间用信号时间与当前时间计算，延迟送达时能看出信号已经多久了。
    """
    sig = _signal_dt_from_body(body)
    if sig is not None:
        ts = sig.timestamp()
        source = "触发时间"
    else:
        try:
            ts = path.stat().st_mtime
        except OSError:
            ts = time.time()
        source = "通知时间"
    age = max(0.0, time.time() - ts)
    lt = time.localtime(ts)
    today = time.localtime()
    clock = time.strftime("%H:%M", lt)
    if lt.tm_yday != today.tm_yday or lt.tm_year != today.tm_year:
        clock = time.strftime("%m-%d %H:%M", lt)
    if age < 60:
        rel = "刚刚"
    elif age < 3600:
        rel = "%d分钟前" % int(age // 60)
    elif age < 86400:
        rel = "%d小时前" % int(age // 3600)
    else:
        rel = "%d天前" % int(age // 86400)
    return "🕐 %s（%s · %s）" % (clock, source, rel)


def _notify_env() -> dict:
    """读取通知备用出口配置：进程环境变量优先，其次 /opt/chanlun/.env。

    只读取出口相关键，避免把其它敏感配置带进通知进程；不打印任何值。
    文件按 (路径, mtime, size) 缓存，改 .env 后无需重启即可生效。
    """
    global _ENV_CACHE
    path = ENV_FILE
    try:
        st = path.stat()
        stamp = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = (str(path), None, None)
        values = {}
    else:
        if _ENV_CACHE.get("stamp") == stamp:
            values = _ENV_CACHE.get("values") or {}
        else:
            values = {}
            try:
                for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    if line.startswith("export "):
                        line = line[7:].strip()
                    key, val = line.split("=", 1)
                    key = key.strip()
                    if key not in _OUTLET_KEYS:
                        continue
                    val = val.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                        val = val[1:-1]
                    values[key] = val
            except OSError:
                values = {}
            _ENV_CACHE = {"stamp": stamp, "values": values}
    cfg = dict(values)
    for key in _OUTLET_KEYS:
        if key in os.environ:
            cfg[key] = os.environ[key]
    return cfg


def _outlet_post(url: str, data: bytes, headers: dict, timeout: float = 5.0,
                 proxy: str = "") -> tuple:
    """发一个 HTTP POST；返回 (ok, 说明)。说明不含 URL/凭据。"""
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        if proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
            resp = opener.open(req, timeout=timeout)
        else:
            resp = urllib.request.urlopen(req, timeout=timeout)
        with resp:
            raw = resp.read(4096)
            status = getattr(resp, "status", 200) or 200
            return 200 <= status < 300, raw
    except urllib.error.HTTPError as exc:
        return False, "HTTP %s" % exc.code
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def _outlet_json(url: str, payload: dict, timeout: float = 5.0,
                 proxy: str = "") -> tuple:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return _outlet_post(
        url, data,
        {"Content-Type": "application/json", "User-Agent": "chanlun-notify/1"},
        timeout=timeout, proxy=proxy)


def _json_ok(raw) -> tuple:
    """检查微信/钉钉类网关的 errcode（缺失时按成功）。"""
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return True, ""
    if isinstance(obj, dict) and "errcode" in obj:
        try:
            if int(obj.get("errcode")) != 0:
                return False, "errcode"
        except (TypeError, ValueError):
            return False, "errcode"
    return True, ""


def _monitor_alert_channels() -> dict:
    """只读读取 monitor.db 的预警通道设置（UI/面板配置的 webhook/TG）。

    notify_bridge 不 import monitor 的 storage，避免把监控的依赖/连接状态
    带进通知单元；DB 不可读时返回空字典，继续使用 .env 备用出口。
    """
    if not MONITOR_DB.exists():
        return {}
    try:
        uri = ("file:" + urllib.parse.quote(str(MONITOR_DB.resolve()), safe="/")
               + "?mode=ro")
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT webhook_url, webhook_type, tg_token, tg_chat_id"
                " FROM alert_settings WHERE key='main'").fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 设置库不可读时不影响备用出口
        return {}
    return dict(row) if row else {}


def _webhook_payload(title: str, text: str, webhook_type: str) -> dict:
    """按 monitor.notifier.send_webhook 的既有格式构造 webhook 消息体。"""
    t = (webhook_type or "generic").lower()
    if t == "wecom":
        return {"msgtype": "text", "text": {"content": text[:1800]}}
    if t == "dingtalk":
        return {"msgtype": "text", "text": {"content": text[:1800]}}
    if t == "feishu":
        return {"msg_type": "text", "content": {"text": text[:1800]}}
    return {"title": title, "text": text[:3500]}


def _webhook_ok(raw) -> tuple:
    """webhook 返回 2xx 后再看 errcode（存在则必须为 0）。"""
    if not isinstance(raw, bytes):
        return False, "响应异常"
    return _json_ok(raw)


def try_fallback_outlets(title: str, body: str) -> bool:
    """DSH 手机桥失败时的备用出口：
    Telegram → 报警设置 webhook → 环境 Webhook → 企业微信 → 钉钉。

    渠道配置优先级：CHANLUN_NOTIFY_* 环境变量 → monitor.db 预警设置 →
    /opt/chanlun/.env 的 TELEGRAM/WECOM/DINGTALK 变量。任一成功即返回
    True（失败转移，不同时轰炸多个渠道）；全部失败返回 False，队列文件保留，
    由主循环按退避重试。网络调用 5 秒超时，日志只记录出口名与错误类型。
    """
    cfg = _notify_env()
    db_cfg = _monitor_alert_channels()
    text = ("%s\n%s" % (title, body)).strip()

    token = cfg.get("CHANLUN_NOTIFY_TG_TOKEN") or ""
    chat = cfg.get("CHANLUN_NOTIFY_TG_CHAT") or ""
    if not (token and chat):
        token = str(db_cfg.get("tg_token") or "").strip()
        chat = str(db_cfg.get("tg_chat_id") or "").strip()
    if not (token and chat):
        # .env 的 Telegram 通知默认关闭（用户 2026-10-01 口径：仅用钉钉）；
        # 只有显式开启或通过 DB/CHANLUN_NOTIFY_* 配置时才作为兜底。
        tg_enabled = str(cfg.get("TELEGRAM_ENABLED", "")).strip().lower()
        if tg_enabled in ("1", "true", "yes", "on"):
            token = cfg.get("TELEGRAM_BOT_TOKEN") or ""
            chat = cfg.get("TELEGRAM_CHAT_ID") or ""
    if token and chat:
        data = urllib.parse.urlencode({
            "chat_id": chat,
            "text": text[:3500],
            "disable_web_page_preview": "true",
        }).encode("utf-8")
        ok, raw = _outlet_post(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data,
            {"Content-Type": "application/x-www-form-urlencoded",
             "User-Agent": "chanlun-notify/1"},
            proxy=cfg.get("TELEGRAM_PROXY", ""))
        if ok:
            try:
                parsed = json.loads(raw.decode("utf-8", "replace"))
                ok = bool(isinstance(parsed, dict) and parsed.get("ok") is True)
            except Exception:
                ok = False
        if ok:
            log("备用出口已送达：Telegram | %s" % title[:40])
            return True
        log("备用出口失败：Telegram（%s）| %s" % (
            "响应异常" if isinstance(raw, bytes) else raw, title[:40]))

    webhooks = []
    db_url = str(db_cfg.get("webhook_url") or "").strip()
    if db_url:
        webhooks.append(("Webhook", db_url,
                         str(db_cfg.get("webhook_type") or "generic")))
    if cfg.get("CHANLUN_NOTIFY_WEBHOOK"):
        webhooks.append(("Webhook", cfg["CHANLUN_NOTIFY_WEBHOOK"], "generic"))
    if cfg.get("WECOM_WEBHOOK_URL"):
        webhooks.append(("企业微信", cfg["WECOM_WEBHOOK_URL"], "wecom"))
    if cfg.get("DINGTALK_WEBHOOK_URL"):
        webhooks.append(("钉钉", cfg["DINGTALK_WEBHOOK_URL"], "dingtalk"))

    seen = set()
    for label, url, wtype in webhooks:
        key = (url, wtype)
        if key in seen:
            continue
        seen.add(key)
        ok, raw = _outlet_json(url, _webhook_payload(title, text, wtype))
        detail = ""
        if ok:
            ok, detail = _webhook_ok(raw)
        if ok:
            log("备用出口已送达：%s（%s）| %s" % (label, wtype, title[:40]))
            return True
        log("备用出口失败：%s（%s）| %s" % (
            label, detail or raw, title[:40]))
    return False




def deliver(files, bridge):
    SENT_DIR.mkdir(parents=True, exist_ok=True)
    for p in files:
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            log("跳过坏文件 %s" % p.name)
            p.unlink(missing_ok=True)
            continue
        title = str(payload.get("title") or "缠论信号")
        body = str(payload.get("body") or "")
        if _lifecycle_throttled(title):
            log("生命周期通知节流跳过 %s | %s" % (p.name, title))
            try:
                os.replace(p, SENT_DIR / p.name)
            except Exception:
                p.unlink(missing_ok=True)
            continue
        body = _time_header(p, body) + "\n" + body
        sig_dt = _signal_dt_from_body(body)
        if sig_dt is not None:
            # 横幅右上角也使用信号触发时间；正文第一行同样来自它。
            when_ms = int(sig_dt.timestamp() * 1000)
        else:
            try:
                when_ms = int(p.stat().st_mtime * 1000)
            except OSError:
                when_ms = int(time.time() * 1000)
        open_url = str(payload.get("open_url") or "").strip()
        high = send_high_priority(title, body, when_ms, open_url=open_url)
        if high:
            log("高优先级已发 %s | %s" % (p.name, title))
        else:
            # 高优先级未确认 → 回退 DSH 手机桥；桥对象懒连接（重启后/首次发送时）
            try:
                if bridge is None:
                    bridge = Bridge(connect())
                bridge.notify(title, body)
            except Exception as exc:
                # DSH 手机桥不可用时，按已配置的出口失败转移（Telegram →
                # 报警设置 Webhook → 环境 Webhook → 企业微信 → 钉钉）。
                # 备用出口也失败则重新抛出，主循环保留队列文件并按退避重试。
                log("DSH 手机桥不可用（%s），尝试备用出口 | %s"
                    % (type(exc).__name__, title[:40]))
                if bridge is not None:
                    try:
                        bridge.close()
                    except Exception:
                        pass
                bridge = None
                if not try_fallback_outlets(title, body):
                    raise
        dst = SENT_DIR / p.name
        try:
            os.replace(p, dst)
        except Exception:
            p.unlink(missing_ok=True)
        log("已推送 %s | %s" % (dst.name, title))
    # 已发目录只留最近 200 条，避免无限增长。
    # 2026-12-19 修复：必须按 mtime 排序，不能按文件名。量化通知文件名是
    # `cqt-...`，监控通知是纯数字 `179...`；按名字排序时 cqt 永远排在后面，
    # 200 个 cqt 文件会把所有监控段级通知立即挤出 sent，量化 watcher 读不到。
    _prune_sent(SENT_DIR, keep=200)
    return bridge


def _prune_sent(sent_dir: Path = SENT_DIR, keep: int = 200) -> None:
    """保留 sent 目录最近 keep 条（按修改时间，不按文件名）。"""
    if not sent_dir.exists():
        return
    files = []
    for p in sent_dir.iterdir():
        try:
            files.append((p.stat().st_mtime, p.name, p))
        except OSError:
            continue
    files.sort(key=lambda x: (x[0], x[1]))
    for _, _, old in files[:-keep]:
        with contextlib.suppress(Exception):
            old.unlink()


# 2026-11-23 R84（日志审计）：投递失败**指数退避**。
# 实测手机熄屏/无障碍断开时，DSH 手机桥返回「手机操控被系统中断」⇒ 推送必然失败；
# 旧实现固定 sleep(5) 无限重试同一份队列，单日刷 6240 次失败 + 12659 行 linker 警告
# （notify_bridge.log 一天涨到 25k 行），既费电又淹没日志。
_FAIL_STREAK = 0
_LAST_FAIL_LOG = 0.0
_FAIL_LOG_INTERVAL = 60.0
_MAX_BACKOFF = 300.0


def _failure_backoff_seconds() -> float:
    """连续失败 n 次 → min(300, 2 * 2^(n-1))：2,4,8,16,32,64,128,256,300…"""
    n = max(1, min(_FAIL_STREAK, 8))
    return min(_MAX_BACKOFF, POLL_SECONDS * (2 ** n))


def main():
    global _FAIL_STREAK, _LAST_FAIL_LOG
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    log("启动，队列=%s" % QUEUE_DIR)
    start_ack_server()
    threading.Thread(target=health_loop, name="market-health", daemon=True).start()
    bridge = None
    while True:
        try:
            files = pending()
            if files:
                bridge = deliver(files, bridge)
                _FAIL_STREAK = 0
            else:
                _FAIL_STREAK = 0
                time.sleep(POLL_SECONDS)
        except Exception as e:
            _FAIL_STREAK += 1
            now = time.time()
            delay = _failure_backoff_seconds()
            # 前两次照实记；之后每分钟最多一条（不再每次打印完整堆栈）
            if _FAIL_STREAK <= 2 or (now - _LAST_FAIL_LOG) >= _FAIL_LOG_INTERVAL:
                _LAST_FAIL_LOG = now
                log("推送失败（保留队列，%.0fs 后重试，连续失败 %d 次）：%s: %s"
                    % (delay, _FAIL_STREAK, type(e).__name__, str(e)[:160]))
                if _FAIL_STREAK <= 2:
                    traceback.print_exc(file=sys.stdout)
            try:
                if bridge:
                    bridge.close()
            except Exception:  # noqa: BLE001  关闭失败无关紧要
                pass
            bridge = None
            time.sleep(delay)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        main()
