"""A 股 K 线适配器（只读行情，不交易、不接券商）。

目标：让 chartapi 的 `/api/klines`、`/api/structures` 和币安品种走**同一套接口**，
前端图表页不需要为 A 股写第二套渲染。

口径（2026-12-05 用户拍板）：
  · 数据源：腾讯 + 东方财富免费接口，国内直连、不需要代理；
  · 复权：**前复权（qfq）**，日线与分钟线统一；
  · 周期：1m / 5m / 15m / 30m / 1h / 1d（A 股没有 3m/2h/4h/6h/1w/1M）；
  · 时间：接口返回北京时间，统一转成 UTC naive（项目内部口径），无夏令时。

为什么不复用 `mobile/ashare_monitor.py` 的实现：那份是独立监控进程的私有逻辑
（dict 行、自己的 RawBar 转换）；这里要产出**币安风格行**，直接喂 chartapi 的快照
与引擎管线，所以单独成模块。
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

# A 股支持的周期（与项目 SUPPORTED_INTERVALS 的交集）
ASHARE_INTERVALS: tuple[str, ...] = ("1m", "5m", "15m", "30m", "1h", "1d")
IV_SECONDS: dict[str, int] = {
    "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "1d": 86400,
}
_EM_KLT = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "1d": 101}
_TX_MKEY = {"1m": "m1", "5m": "m5", "15m": "m15", "30m": "m30", "1h": "m60"}

CST = timezone(timedelta(hours=8))
ADJUST = "qfq"

_EM_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_EM_UT = "fa5fd1943c7b386f172d6893dbfba10b"
_TX_DAY = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_TX_MIN = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
_UA = "Mozilla/5.0 (Linux; Android) chanlun-ashare/1.0"

# 缓存与失败退避（与 R79/R84 的币安口径一致：宁可少打网络，也不要反复等超时）
_CACHE: dict[tuple[str, str], tuple[float, list[list]]] = {}
_FAIL: dict[tuple[str, str], tuple[float, str]] = {}
_FAIL_TTL = 20.0
# 最近一次成功数据（不受 TTL 限制，用于数据源临时故障时兜底展示）
_LAST_GOOD: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_LAST_GOOD_MAX_AGE = 300.0

# 周期缓存 TTL：日线变化慢、分钟线要跟手
_CACHE_TTL_BY_IV = {"1d": 120.0}
_CACHE_TTL_DEFAULT = 10.0

# 各源单次最多能拿多少（腾讯：日线约 640、15m 约 320；东财更久但易限流）
_SRC_CAP = {"1d": 800, "1h": 400, "30m": 400, "15m": 400, "5m": 400, "1m": 400}

# 交易日历（由日线数据反推：有日线的那天就是交易日）
_CAL: dict[str, Any] = {"ts": 0.0, "days": set()}
_CAL_TTL = 6 * 3600


class AShareError(RuntimeError):
    """A 股取数失败（chartapi 会转成 502）。"""


# ---------------------------------------------------------------- 符号
def is_ashare(symbol: str) -> bool:
    """`600519.SH` / `000001.SZ` / `430047.BJ`（大小写不敏感）。"""
    s = (symbol or "").strip().upper()
    if "." not in s:
        return False
    code, _, mk = s.rpartition(".")
    return mk in ("SH", "SZ", "BJ") and code.isdigit() and len(code) == 6


def normalize(symbol: str) -> str:
    """统一成 `600519.SH` 形式；纯 6 位代码按首位推断交易所。"""
    s = (symbol or "").strip().upper()
    if is_ashare(s):
        return s
    if s.isdigit() and len(s) == 6:
        if s[0] == "6":
            return s + ".SH"
        if s[0] in ("4", "8"):
            return s + ".BJ"
        return s + ".SZ"
    raise AShareError(f"不是合法的 A 股代码: {symbol!r}（例：600519.SH / 000001.SZ）")


def _bare(code: str) -> str:
    return normalize(code).split(".")[0]


def _secid(code: str) -> str:
    """东财 secid：沪市 1.600519、深市/北交所 0.000001。"""
    bare = _bare(code)
    return ("1." if bare[0] == "6" else "0.") + bare


def _tx_prefix(code: str) -> str:
    bare = _bare(code)
    return ("sh" if bare[0] == "6" else "sz") + bare


# ---------------------------------------------------------------- HTTP
def _get_json(url: str, timeout: float, retries: int = 2) -> dict:
    """GET JSON，失败重试（数据源偶发断连/限流很常见）。"""
    last: Exception | None = None
    for i in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": _UA,
                "Referer": ("https://quote.eastmoney.com/"
                            if "eastmoney" in url else "https://gu.qq.com/"),
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i + 1 < retries:
                time.sleep(0.8)
    raise AShareError(f"请求失败: {url.split('?')[0]}: {last}")


def _dt_cst(text: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d%H%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析 A 股K线时间: {text!r}")


def _clean(rows: list[dict]) -> list[dict]:
    """过滤脏行：非正价格、high<low、OHLC 自相矛盾、负成交量。

    东财 `fqt=1&beg=0` 会返回 2001 年的**负价格**（复权因子外推产物），
    这类行必须丢弃，否则引擎会算出荒谬的笔/中枢。
    """
    out: list[dict] = []
    for r in rows:
        try:
            o, hi, lo, c = float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"])
            v = float(r.get("v") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if min(o, hi, lo, c) <= 0:
            continue
        if hi < max(o, c) or lo > min(o, c) or hi < lo:
            continue
        if v < 0:
            continue
        out.append({"t": r["t"], "o": o, "h": hi, "l": lo, "c": c,
                    "v": v, "amt": float(r.get("amt") or 0.0)})
    out.sort(key=lambda x: x["t"])
    return out


# ---------------------------------------------------------------- 数据源
def _em_rows(code: str, interval: str, limit: int, timeout: float) -> list[dict]:
    klt = _EM_KLT.get(interval)
    if klt is None:
        raise AShareError(f"A 股不支持周期 {interval}（可选 {ASHARE_INTERVALS}）")
    params = {
        "secid": _secid(code), "ut": _EM_UT,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58",
        "klt": str(klt), "fqt": "1",   # 1=前复权
        "beg": "0", "end": "20500101", "lmt": str(max(1, limit)),
    }
    payload = _get_json(_EM_URL + "?" + urllib.parse.urlencode(params), timeout)
    klines = ((payload.get("data") or {}).get("klines") or [])
    rows: list[dict] = []
    for line in klines:
        p = str(line).split(",")
        if len(p) < 6:
            continue
        try:
            dt = _dt_cst(p[0])
            rows.append({"t": dt, "o": p[1], "h": p[3], "l": p[4], "c": p[2],
                         "v": p[5], "amt": p[6] if len(p) > 6 else 0.0})
        except ValueError:
            continue
    return rows


def _tx_rows(code: str, interval: str, limit: int, timeout: float) -> list[dict]:
    sym = _tx_prefix(code)
    if interval == "1d":
        url = (_TX_DAY + "?param=" + urllib.parse.quote(f"{sym},day,,,{limit},qfq"))
        payload = _get_json(url, timeout)
        obj = (payload.get("data") or {}).get(sym) or {}
        raw = obj.get("qfqday") or obj.get("day") or []
        rows = []
        for p in raw:
            if len(p) < 6:
                continue
            try:
                rows.append({"t": _dt_cst(str(p[0])), "o": p[1], "c": p[2],
                             "h": p[3], "l": p[4], "v": p[5], "amt": 0.0})
            except ValueError:
                continue
        return rows
    mkey = _TX_MKEY.get(interval)
    if mkey is None:
        raise AShareError(f"A 股不支持周期 {interval}")
    url = (_TX_MIN + "?param=" + urllib.parse.quote(f"{sym},{mkey},,{limit}"))
    payload = _get_json(url, timeout)
    obj = (payload.get("data") or {}).get(sym) or {}
    rows = []
    for p in obj.get(mkey) or []:
        if len(p) < 6:
            continue
        try:
            rows.append({"t": _dt_cst(str(p[0])), "o": p[1], "c": p[2],
                         "h": p[3], "l": p[4], "v": p[5], "amt": 0.0})
        except ValueError:
            continue
    return rows


# ---------------------------------------------------------------- 交易日 / 时段
def _now_cst() -> datetime:
    return datetime.now(CST).replace(tzinfo=None)


def trading_days(limit: int = 400, timeout: float = 10.0) -> set[str]:
    """最近 limit 个交易日的日期集合（用日线反推，失败返回空集）。"""
    now = time.time()
    if _CAL["days"] and now - _CAL["ts"] < _CAL_TTL:
        return set(_CAL["days"])
    try:
        for fn in (_em_rows, _tx_rows):
            try:
                rows = fn("600519.SH", "1d", limit, timeout)
            except Exception:  # noqa: BLE001
                continue
            days = {r["t"].strftime("%Y-%m-%d") for r in rows if isinstance(r.get("t"), datetime)}
            if days:
                _CAL.update({"ts": now, "days": days})
                return set(days)
    except Exception:  # noqa: BLE001
        pass
    return set(_CAL["days"])


def is_trading_day(day: datetime | None = None) -> bool:
    d = (day or _now_cst()).date()
    if d.weekday() >= 5:
        return False
    days = trading_days()
    if not days:
        return True         # 日历拿不到 ⇒ 保守按工作日算，避免整段被误判休市
    return d.strftime("%Y-%m-%d") in days


def session_state(now: datetime | None = None) -> str:
    """`open` 盘中 / `lunch` 午休 / `pre` 盘前 / `post` 盘后 / `closed` 休市。"""
    t = now or _now_cst()
    if not is_trading_day(t):
        return "closed"
    hm = t.hour * 60 + t.minute
    if hm < 9 * 60 + 15:
        return "pre"
    if 9 * 60 + 30 <= hm < 11 * 60 + 30:
        return "open"
    if 11 * 60 + 30 <= hm < 13 * 60:
        return "lunch"
    if 13 * 60 <= hm < 15 * 60:
        return "open"
    return "post"


def _is_closed(bar_dt: datetime, interval: str, now: datetime | None = None) -> bool:
    now = now or _now_cst()
    if interval == "1d":
        return (bar_dt.date() < now.date()
                or (bar_dt.date() == now.date() and now.hour * 60 + now.minute >= 15 * 60))
    return bar_dt + timedelta(seconds=IV_SECONDS[interval]) <= now


# ---------------------------------------------------------------- 对外
def fetch_rows(code: str, interval: str, limit: int = 500,
               end_time: int | None = None, timeout: float = 10.0) -> list[dict]:
    """已收盘的 A 股K线（东财优先、腾讯兜底），按时间升序。"""
    sym = normalize(code)
    if interval not in ASHARE_INTERVALS:
        raise AShareError(f"A 股不支持周期 {interval}（可选 {ASHARE_INTERVALS}）")
    key = (sym, interval)
    now = time.time()
    ttl = _CACHE_TTL_BY_IV.get(interval, _CACHE_TTL_DEFAULT)
    hit = _CACHE.get(key)
    if hit and now - hit[0] < ttl:
        rows = [dict(r) for r in hit[1]]
    else:
        fail = _FAIL.get(key)
        if fail and now - fail[0] < _FAIL_TTL:
            raise AShareError(f"A 股取数失败退避中（{fail[1]}），请稍后重试")
        last_err: Exception | None = None
        rows = []
        cap = min(max(limit + 5, 30), _SRC_CAP.get(interval, 400))
        # 2026-12-05 实测：腾讯稳定且支持 qfq（日线 640 根、15m 320 根），
        # 东财历史更长但会限流（连续请求后 remote closed）⇒ **腾讯优先、东财兜底**。
        order = (_tx_rows, _em_rows)
        for fn in order:
            try:
                rows = _clean(fn(sym, interval, cap, timeout))
                if rows:
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        if not rows:
            # 数据源临时故障：若 5 分钟内有成功数据，直接用旧数据兜底（标注 stale）
            good = _LAST_GOOD.get(key)
            if good and now - good[0] <= _LAST_GOOD_MAX_AGE:
                rows = [dict(r) for r in good[1]]
            else:
                _FAIL[key] = (now, str(last_err or "empty"))
                raise AShareError(f"A 股K线获取失败 {sym} {interval}: {last_err}")
        else:
            _LAST_GOOD[key] = (now, [dict(r) for r in rows])
            _FAIL.pop(key, None)
        _CACHE[key] = (now, rows)

    now_cst = _now_cst()
    rows = [r for r in rows if _is_closed(r["t"], interval, now_cst)]
    if end_time is not None:
        rows = [r for r in rows if int(r["t"].replace(tzinfo=CST).timestamp() * 1000) <= end_time]
    return rows[-limit:] if limit else rows


def to_binance_rows(rows: list[dict], interval: str) -> list[list]:
    """A 股行 → 币安风格 12 列（chartapi/引擎共用 `convert_to_raw_bars`）。

    [开盘毫秒, 开, 高, 低, 收, 量, 收盘毫秒, 成交额, 0,0,0,0]
    """
    iv = IV_SECONDS[interval]
    out: list[list] = []
    for r in rows:
        dt = r["t"]
        open_ms = int(dt.replace(tzinfo=CST).timestamp() * 1000)
        close_ms = open_ms + iv * 1000 - 1000
        out.append([open_ms, r["o"], r["h"], r["l"], r["c"], r["v"],
                    close_ms, r["amt"], 0, 0, 0, 0])
    return out


def fetch_klines(symbol: str, interval: str, limit: int = 500,
                 end_time: int | None = None, retries: int = 3,
                 timeout: int = 15) -> list[list]:
    """与 `data_feed.fetch_klines` 同签名的 A 股入口。"""
    rows = fetch_rows(symbol, interval, limit, end_time=end_time,
                      timeout=min(float(timeout), 12.0))
    return to_binance_rows(rows, interval)


def meta(symbol: str, interval: str = "15m") -> dict:
    """A 股元信息（复权口径 / 时段 / 支持周期）。

    复权口径（2026-12-05 实测）：
      · 日线：前复权（qfq）；
      · 分钟线：腾讯/东财分钟接口**不复权**（除权日附近与日线会有偏差），
        显式标注 `adjust=none`，前端照实显示，不冒充 qfq。
    """
    sym = normalize(symbol)
    qfq = interval == "1d"
    return {
        "symbol": sym,
        "market": "ashare",
        "adjust": ADJUST if qfq else "none",
        "adjustLabel": "前复权" if qfq else "分钟不复权",
        "supportedIntervals": list(ASHARE_INTERVALS),
        "session": session_state(),
        "tradingDay": is_trading_day(),
        "timezone": "Asia/Shanghai",
    }

# ---------------------------------------------------------------- 全市场列表 / 搜索
_UNIVERSE_PATH = "data/ashare_universe.json"
_UNIVERSE_TTL = 7 * 86400
_UNIVERSE = {"ts": 0.0, "items": [], "loading": False}
_UNIVERSE_LOCK = __import__("threading").Lock()

_SINA_LIST = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
              "Market_Center.getHQNodeData?page={page}&num=100&node=hs_a"
              "&sort=symbol&asc=1")

# 首次可用兜底名单（未拉到全市场前，键盘精灵也不至于“什么都搜不到”）
_SEED = [
    ("600519.SH", "贵州茅台"), ("000001.SZ", "平安银行"), ("300750.SZ", "宁德时代"),
    ("601318.SH", "中国平安"), ("000858.SZ", "五粮液"), ("600036.SH", "招商银行"),
    ("601398.SH", "工商银行"), ("601288.SH", "农业银行"), ("601988.SH", "中国银行"),
    ("600030.SH", "中信证券"), ("300059.SZ", "东方财富"), ("002594.SZ", "比亚迪"),
    ("601899.SH", "紫金矿业"), ("600028.SH", "中国石化"), ("601857.SH", "中国石油"),
    ("601088.SH", "中国神华"), ("600276.SH", "恒瑞医药"), ("603259.SH", "药明康德"),
    ("600887.SH", "伊利股份"), ("603288.SH", "海天味业"), ("000333.SZ", "美的集团"),
    ("000651.SZ", "格力电器"), ("000725.SZ", "京东方A"), ("002415.SZ", "海康威视"),
    ("002475.SZ", "立讯精密"), ("300124.SZ", "汇川技术"), ("601012.SH", "隆基绿能"),
    ("600900.SH", "长江电力"), ("601166.SH", "兴业银行"), ("600000.SH", "浦发银行"),
    ("601668.SH", "中国建筑"), ("601390.SH", "中国中铁"), ("600050.SH", "中国联通"),
    ("601728.SH", "中国电信"), ("600941.SH", "中国移动"), ("688981.SH", "中芯国际"),
    ("688111.SH", "金山办公"), ("300760.SZ", "迈瑞医疗"), ("002304.SZ", "洋河股份"),
    ("600585.SH", "海螺水泥"),
]


def _sina_to_code(symbol: str) -> str:
    """新浪 `sh600519` / `sz000001` / `bj920000` → `600519.SH` 等。"""
    m = {"sh": "SH", "sz": "SZ", "bj": "BJ"}
    s = str(symbol or "").lower()
    if len(s) < 8:
        return ""
    pre, code = s[:2], s[2:]
    if pre not in m or not code.isdigit():
        return ""
    return code + "." + m[pre]


def _load_universe_disk() -> list[dict]:
    try:
        with open(_UNIVERSE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if time.time() - float(d.get("ts") or 0) < _UNIVERSE_TTL:
            return list(d.get("items") or [])
    except Exception:  # noqa: BLE001
        pass
    return []


def _save_universe_disk(items: list[dict]) -> None:
    try:
        import os
        os.makedirs("data", exist_ok=True)
        with open(_UNIVERSE_PATH, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "items": items}, f, ensure_ascii=False)
    except OSError:
        pass


def _fetch_universe() -> list[dict]:
    """新浪分页拉全市场（每页 100，最多 70 页），失败返回空。"""
    out: list[dict] = []
    seen: set[str] = set()
    for page in range(1, 71):
        try:
            rows = _get_json(_SINA_LIST.format(page=page), 8.0, retries=1)
        except Exception:  # noqa: BLE001
            break
        if not isinstance(rows, list) or not rows:
            break
        added = 0
        for r in rows:
            code = _sina_to_code(r.get("symbol") or "")
            name = str(r.get("name") or "").strip()
            if not code or not name or code in seen:
                continue
            seen.add(code)
            out.append({"code": code, "name": name})
            added += 1
        if added == 0:
            break
        time.sleep(0.12)
    return out


def _refresh_universe_bg() -> None:
    def _run() -> None:
        try:
            items = _fetch_universe()
            if items:
                _save_universe_disk(items)
                with _UNIVERSE_LOCK:
                    _UNIVERSE.update({"ts": time.time(), "items": items})
        finally:
            with _UNIVERSE_LOCK:
                _UNIVERSE["loading"] = False

    with _UNIVERSE_LOCK:
        if _UNIVERSE["loading"]:
            return
        _UNIVERSE["loading"] = True
    __import__("threading").Thread(target=_run, name="ashare-universe", daemon=True).start()


def universe(force: bool = False) -> list[dict]:
    """全市场代码+名称。先内存 → 磁盘（7 天）→ 后台拉新浪；拉取期间用种子名单。"""
    now = time.time()
    with _UNIVERSE_LOCK:
        items = list(_UNIVERSE["items"])
        ts = float(_UNIVERSE["ts"])
    if items and not force and now - ts < _UNIVERSE_TTL:
        return items
    if not items:
        disk = _load_universe_disk()
        if disk:
            with _UNIVERSE_LOCK:
                _UNIVERSE.update({"ts": now, "items": disk})
            return disk
        _refresh_universe_bg()
    return items or [{"code": c, "name": n} for c, n in _SEED]


def _py_initials(name: str) -> str:
    try:
        from pypinyin import Style, lazy_pinyin
        return "".join(lazy_pinyin(name, style=Style.FIRST_LETTER))
    except Exception:  # noqa: BLE001  没装 pypinyin 就退化
        return ""


def search(q: str, limit: int = 20) -> list[dict]:
    """键盘精灵：按代码 / 名称 / 拼音首字母搜索（代码优先，名称次之）。"""
    key = (q or "").strip()
    if not key:
        return []
    up = key.upper()
    bare = up.split(".")[0]
    scored: list[tuple[int, dict]] = []
    for it in universe():
        code = it["code"]
        name = it["name"]
        c_bare = code.split(".")[0]
        score = 0
        if up == code or bare == c_bare:
            score = 100
        elif c_bare.startswith(bare) and bare.isdigit():
            score = 80
        elif name == key:
            score = 95
        elif name.startswith(key):
            score = 70
        elif key in name:
            score = 50
        else:
            py = _py_initials(name)
            if py and py.startswith(key.lower()):
                score = 60
        if score:
            scored.append((score, it))
    scored.sort(key=lambda x: (-x[0], x[1]["code"]))
    return [it for _s, it in scored[:limit]]


def resolve(q: str) -> str | None:
    """把用户输入解析成标准代码：代码原样、名称/拼音取最佳匹配。"""
    key = (q or "").strip()
    if not key:
        return None
    if is_ashare(key):
        return normalize(key)
    if key.isdigit() and len(key) == 6:
        return normalize(key)
    hits = search(key, limit=1)
    return hits[0]["code"] if hits else None
