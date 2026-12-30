#!/usr/bin/env python3
"""A 股行情监控（独立进程）—— 东财数据 → 缠论引擎 → 手机通知。

只做「监控 + 通知」，不交易、不接券商。与币安监控完全隔离：
  · 数据源：东方财富免费 K 线接口（国内直连，不需要代理/VPN）；
  · 结构：复用项目现有 ChanlunEngine（笔/段/中枢/MACD/买卖点）；
  · 通知：写手机通知队列，由 notify_bridge.py → DSH Go 桥 → 通知栏；
  · 时段：只在 A 股交易时段轮询（09:25–11:35、12:55–15:05，周一至周五），
    节假日无新 K 线自然空转；不处理夜盘/集合竞价特殊规则。

配置：/opt/chanlun/ashare_config.json
状态：/opt/chanlun/runtime/ashare_state.json
运行：bash mobile/ashare_ctl.sh start
"""
from __future__ import annotations

import fcntl
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path("/opt/chanlun")
sys.path.insert(0, str(BASE))

import data_feed  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from notifier import send_termux_notification  # noqa: E402

CST = timezone(timedelta(hours=8))
CONFIG = BASE / "ashare_config.json"
STATE = BASE / "runtime" / "ashare_state.json"
LOCK = BASE / "runtime" / "ashare_monitor.lock"
LOG = BASE / "logs" / "ashare_monitor.log"

TENCENT_DAY = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TENCENT_MIN = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
EASTMONEY = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UT = "fa5fd1943c7b386f172d6893dbfba10b"
KLT = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "1d": 101}
IV_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "1d": 86400}
MIN_KLT = {"1m": "m1", "5m": "m5", "15m": "m15", "30m": "m30", "1h": "m60"}


def log(msg: str) -> None:
    line = f"{datetime.now(CST):%Y-%m-%d %H:%M:%S} [ashare] {msg}\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def now_cst() -> datetime:
    return datetime.now(CST).replace(tzinfo=None)


def load_config() -> dict:
    defaults = {
        "enabled": True,
        "poll_seconds": 30,
        "symbols": [
            {"code": "600519.SH", "name": "贵州茅台"},
            {"code": "000001.SZ", "name": "平安银行"},
            {"code": "300750.SZ", "name": "宁德时代"},
            {"code": "601318.SH", "name": "中国平安"},
        ],
        "intervals": ["15m", "1d"],
        "push": {
            "bi": True, "segment": True, "segment_div": True,
        },
    }
    try:
        raw = json.loads(CONFIG.read_text(encoding="utf-8"))
        def merge(a, b):
            out = dict(a)
            for k, v in b.items():
                if isinstance(v, dict) and isinstance(out.get(k), dict):
                    out[k] = merge(out[k], v)
                else:
                    out[k] = v
            return out
        return merge(defaults, raw)
    except Exception:
        return defaults


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"seen": {}, "last_bar": {}}


def save_state(st: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_name(".ashare_state.tmp")
        # 只保留 7 天内/最近 5000 条去重键
        cutoff = time.time() - 7 * 86400
        seen = {k: v for k, v in (st.get("seen") or {}).items() if float(v) >= cutoff}
        if len(seen) > 5000:
            seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-5000:])
        st["seen"] = seen
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATE)
    except Exception as exc:  # noqa: BLE001
        log(f"状态保存失败: {exc}")


def secid(code: str) -> str:
    """600519.SH → 1.600519；000001.SZ → 0.000001。"""
    bare = code.split(".")[0]
    market = "1" if bare[0] in "69" else "0"
    return f"{market}.{bare}"


def _local_bar_dt(text: str) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%d%H%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析东财K线时间: {text}")


def _tencent_prefix(code: str) -> str:
    bare = code.split(".")[0]
    return ("sh" if bare[0] in "69" else "sz") + bare


def _fetch_tencent(code: str, interval: str, limit: int) -> list[dict]:
    sym = _tencent_prefix(code)
    headers = {"User-Agent": "Mozilla/5.0 (Linux; Android) chanlun-ashare/1.0",
               "Referer": "https://gu.qq.com/"}
    if interval == "1d":
        url = (TENCENT_DAY + "?param=" + urllib.parse.quote(f"{sym},day,,,{limit},qfq"))
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=12) as r:
            payload = json.loads(r.read().decode("utf-8"))
        obj = (payload.get("data") or {}).get(sym) or {}
        rows = obj.get("qfqday") or obj.get("day") or []
        out = []
        for p in rows:
            if len(p) < 6:
                continue
            out.append({"time": str(p[0]), "open": float(p[1]), "close": float(p[2]),
                        "high": float(p[3]), "low": float(p[4]), "vol": float(p[5]),
                        "amount": 0.0})
        return out
    mkey = MIN_KLT.get(interval)
    if not mkey:
        raise ValueError(f"A股不支持周期: {interval}")
    url = (TENCENT_MIN + "?param=" + urllib.parse.quote(f"{sym},{mkey},,{limit}"))
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=12) as r:
        payload = json.loads(r.read().decode("utf-8"))
    obj = (payload.get("data") or {}).get(sym) or {}
    rows = obj.get(mkey) or []
    out = []
    for p in rows:
        if len(p) < 6:
            continue
        # [YYYYMMDDHHMM, open, close, high, low, volume, {}, ...]
        out.append({"time": str(p[0]), "open": float(p[1]), "close": float(p[2]),
                    "high": float(p[3]), "low": float(p[4]), "vol": float(p[5]),
                    "amount": 0.0})
    return out


def _fetch_eastmoney(code: str, interval: str, limit: int) -> list[dict]:
    klt = KLT.get(interval)
    if not klt:
        raise ValueError(f"A股不支持周期: {interval}")
    params = {
        "secid": secid(code), "ut": UT,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": str(klt), "fqt": "1", "beg": "0", "end": "20500101",
        "lmt": str(limit),
    }
    url = EASTMONEY + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
    with urllib.request.urlopen(req, timeout=12) as r:
        payload = json.loads(r.read().decode("utf-8"))
    rows = ((payload.get("data") or {}) .get("klines") or [])
    out = []
    for row in rows:
        p = row.split(",")
        if len(p) < 8:
            continue
        out.append({"time": p[0], "open": float(p[1]), "close": float(p[2]),
                    "high": float(p[3]), "low": float(p[4]), "vol": float(p[5]),
                    "amount": float(p[6])})
    return out


def fetch_klines(code: str, interval: str, limit: int = 320) -> list[dict]:
    """A 股日线/分钟线：腾讯优先（国内稳定），东财失败时自动回退。"""
    lasterr = None
    for fn in (_fetch_tencent, _fetch_eastmoney):
        try:
            rows = fn(code, interval, limit)
            if rows:
                log(f"拉取 {code} {interval}: {len(rows)} 根（{fn.__name__}）")
                return rows
        except Exception as exc:  # noqa: BLE001
            lasterr = exc
            log(f"{code} {interval} 数据源 {fn.__name__} 失败: {exc}")
    raise RuntimeError(f"A股K线获取失败 {code} {interval}: {lasterr}")


def closed_bars(rows: list[dict], interval: str) -> list[dict]:
    """剔除当前未收盘的最后 K 线（东财 15m/60m 会带当前形成中的一根）。"""
    iv = IV_SECONDS[interval]
    now = now_cst()
    out = []
    for r in rows:
        try:
            start = _local_bar_dt(r["time"])
        except Exception:
            continue
        if interval == "1d":
            # 日线在当天 15:00 收盘；盘中/盘前当天那根不算
            if start.date() < now.date() or (start.date() == now.date()
                                             and now.hour * 60 + now.minute >= 15 * 60):
                out.append(r)
        elif start + timedelta(seconds=iv) <= now:
            out.append(r)
    return out


def to_raw_bars(rows: list[dict], code: str, interval: str) -> list:
    """东财行 → 合成币安格式 → RawBar（复用项目唯一转换函数）。"""
    synth = []
    for r in rows:
        dt = _local_bar_dt(r["time"])
        # 本地中国时间 → UTC naive（中国无夏令时）
        open_ms = int((dt - timedelta(hours=8)).timestamp() * 1000)
        close_ms = open_ms + IV_SECONDS[interval] * 1000 - 1000
        synth.append([open_ms, r["open"], r["high"], r["low"], r["close"],
                      r["vol"], close_ms, r["amount"]])
    return data_feed.convert_to_raw_bars(synth, code, interval)


def in_session() -> bool:
    now = now_cst()
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 25 <= hm <= 11 * 60 + 35) or (12 * 60 + 55 <= hm <= 15 * 60 + 5)


def notify(title: str, body: str) -> bool:
    # 写手机队列；notify_bridge 会转给 DSH 手机桥。
    return bool(send_termux_notification(
        title[:80], body, priority="high", sound=True,
        open_url="http://127.0.0.1:8765/m/"))


def _result_key(symbol: str, interval: str, kind: str, anchor) -> str:
    a = ""
    if anchor is not None:
        a = anchor if isinstance(anchor, str) else str(anchor)
    return f"{symbol}|{interval}|{kind}|{a}"


def _collect_signals(engine: ChanlunEngine, symbol: str, interval: str,
                     bar_time: str, push: dict) -> list[dict]:
    out = []

    def add(kind: str, label: str, res, price_attr="signal_price", anchor_attr=""):
        if res is None or not getattr(res, "has_signal", False):
            return
        anchor = getattr(res, anchor_attr, None) if anchor_attr else None
        if anchor is None:
            anchor = getattr(res, "seg_start_dt", None) or getattr(res, "bi_sdt", None) or bar_time
        out.append({
            "kind": kind, "label": label,
            "key": _result_key(symbol, interval, kind, anchor),
            "price": getattr(res, price_attr, None),
            "message": str(getattr(res, "message", "") or "")[:220],
            "provisional": bool(getattr(res, "provisional", False)),
        })

    if push.get("segment_div", True):
        try:
            d = engine.check_segment_divergence()
            if d is not None and getattr(d, "has_divergence", False):
                label = "段底背驰" if "bot" in str(d.div_type) else "段顶背驰"
                out.append({
                    "kind": "seg_div", "label": label,
                    "key": _result_key(symbol, interval, "seg_div_" + str(d.div_type),
                                       getattr(d, "leave_seg_idx", bar_time)),
                    "price": getattr(d, "area_out", None),
                    "message": str(getattr(d, "message", ""))[:220],
                    "provisional": bool(getattr(d, "provisional", False)),
                })
        except Exception as exc:  # noqa: BLE001
            log(f"{symbol} {interval} 段背驰检测异常: {exc}")

    if push.get("segment", True):
        try:
            add("seg_bp", "段买卖点", engine.check_segment_buy_point())
            add("seg_bp", "段买卖点", engine.check_segment_sell_point())
        except Exception as exc:  # noqa: BLE001
            log(f"{symbol} {interval} 段点检测异常: {exc}")

    if push.get("bi", True):
        try:
            add("bi_bp", "笔买卖点", engine.check_buy_point())
            add("bi_bp", "笔买卖点", engine.check_sell_point())
        except Exception as exc:  # noqa: BLE001
            log(f"{symbol} {interval} 笔点检测异常: {exc}")

    # 同一次检测内按去重键合并
    uniq = {}
    for s in out:
        s["time"] = bar_time
        uniq.setdefault(s["key"], s)
    return list(uniq.values())


class SymbolEngine:
    def __init__(self, meta: dict, interval: str):
        self.code = str(meta["code"]).upper()
        self.name = str(meta.get("name") or self.code)
        self.interval = interval
        self.engine: ChanlunEngine | None = None
        self.last_bar = ""

    def init(self, rows: list[dict], baseline: bool, st: dict, push: dict) -> None:
        bars = to_raw_bars(rows, self.code, self.interval)
        if len(bars) < 60:
            raise RuntimeError(f"{self.code} {self.interval} 只有 {len(bars)} 根K线，不足")
        self.engine = ChanlunEngine(self.code, self.interval, bars)
        self.last_bar = rows[-1]["time"] if rows else ""
        # 启动基线：当前已存在的信号只登记、不推送，避免重启刷旧信号
        for s in _collect_signals(self.engine, self.code, self.interval,
                                  self.last_bar, push):
            st.setdefault("seen", {})[s["key"]] = time.time()
        log(f"初始化 {self.code} {self.name} {self.interval} | {len(bars)}根 | 最后 {self.last_bar}")

    def step(self, rows: list[dict], st: dict, push: dict) -> list[dict]:
        if self.engine is None:
            self.init(rows, True, st, push)
            st.setdefault("last_bar", {})[f"{self.code}|{self.interval}"] = self.last_bar
            return []
        # 用本地时间串判断新增
        new_rows = []
        if self.last_bar:
            for r in rows:
                if r["time"] > self.last_bar:
                    new_rows.append(r)
        else:
            new_rows = rows[-1:]
        if not new_rows:
            return []
        # 新行对应的 RawBar
        new_bars = to_raw_bars(new_rows, self.code, self.interval)
        emitted = []
        for b, r in zip(new_bars, new_rows, strict=False):
            if not self.engine.update(b):
                continue
            self.last_bar = r["time"]
            for s in _collect_signals(self.engine, self.code, self.interval,
                                      r["time"], push):
                if s["key"] in st.setdefault("seen", {}):
                    continue
                emitted.append(s)
                st["seen"][s["key"]] = time.time()
        if emitted:
            st.setdefault("last_bar", {})[f"{self.code}|{self.interval}"] = self.last_bar
        return emitted


def format_notification(sig: dict, meta: dict) -> tuple[str, str]:
    name = meta.get("name") or meta.get("code")
    code = meta.get("code")
    interval = sig.get("interval") or ""
    kind = sig.get("label") or sig.get("kind")
    prov = "·暂定" if sig.get("provisional") else ""
    title = f"A股·{kind}{prov} | {code} {name}"
    body = (f"周期: {interval}\n"
            f"K线时间: {sig.get('time')}（北京时间）\n"
            f"现价: {sig.get('current_price')}\n"
            f"信号价: {sig.get('price')}\n"
            f"{sig.get('message') or ''}")
    return title[:80], body[:900]


def main() -> None:
    BASE.joinpath("runtime").mkdir(parents=True, exist_ok=True)
    BASE.joinpath("logs").mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")  # noqa: SIM115 - 进程生命周期内持有锁文件
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("已有 A 股监控进程在运行，退出")
        return

    cfg = load_config()
    if not cfg.get("enabled", True):
        log("ashare_config.enabled=false，退出")
        return
    symbols = cfg.get("symbols") or []
    intervals = [x for x in (cfg.get("intervals") or []) if x in KLT]
    if not symbols or not intervals:
        log("配置为空：需要 symbols / intervals")
        return
    push = cfg.get("push") or {}
    poll = int(cfg.get("poll_seconds", 30))
    st = load_state()
    engines: dict[tuple[str, str], SymbolEngine] = {
        (str(s["code"]).upper(), iv): SymbolEngine(s, iv)
        for s in symbols for iv in intervals
    }
    log(f"启动：{len(symbols)} 只 × {len(intervals)} 周期 = {len(engines)} 组合")
    notify("A股监控已启动",
           f"{len(symbols)} 只 × {len(intervals)} 周期（{','.join(intervals)}）\n"
           "只做监控和手机通知，不动账户。")

    # 启动时先建立基线（收盘后也建，开盘后直接增量）
    for (code, iv), se in engines.items():
        try:
            rows = closed_bars(fetch_klines(code, iv), iv)
            if not rows:
                log(f"{code} {iv} 无已收盘K线")
                continue
            if se.engine is None:
                se.init(rows, True, st, push)
                st.setdefault("last_bar", {})[f"{code}|{iv}"] = se.last_bar
        except Exception as exc:  # noqa: BLE001
            log(f"初始化失败 {code} {iv}: {exc}")
    save_state(st)

    try:
        while True:
            if not cfg.get("enabled", True):
                time.sleep(60)
                continue
            if not in_session():
                time.sleep(120)
                # 收盘后允许一次基线/状态保存，不做网络请求
                save_state(st)
                continue
            for (code, iv), se in engines.items():
                try:
                    rows = closed_bars(fetch_klines(code, iv), iv)
                    if not rows:
                        continue
                    if se.engine is None:
                        se.init(rows, True, st, push)
                    else:
                        sigs = se.step(rows, st, push)
                        for s in sigs:
                            s["interval"] = iv
                            # 当前价 = 最后一根已收盘 K 线收盘价
                            try:
                                s["current_price"] = float(rows[-1]["close"])
                            except Exception:
                                s["current_price"] = "—"
                            title, body = format_notification(s, {"code": code,
                                                               "name": next((x.get("name") for x in symbols
                                                                             if str(x.get("code")).upper() == code), code)})
                            ok = notify(title, body)
                            log(f"通知 {code} {iv} {s.get('label')} -> {'ok' if ok else 'FAIL'}")
                    st.setdefault("last_bar", {})[f"{code}|{iv}"] = se.last_bar
                except Exception as exc:  # noqa: BLE001
                    log(f"轮询失败 {code} {iv}: {exc}")
            save_state(st)
            time.sleep(poll)
    except KeyboardInterrupt:
        pass
    finally:
        save_state(st)


def run_check() -> None:
    """命令行自检：拉数据 → 建引擎 → 打印最新结构和当前信号（不发通知）。"""
    cfg = load_config()
    intervals = [x for x in (cfg.get("intervals") or []) if x in KLT]
    for meta in (cfg.get("symbols") or []):
        code = str(meta["code"]).upper()
        for iv in intervals:
            try:
                rows = closed_bars(fetch_klines(code, iv), iv)
                bars = to_raw_bars(rows, code, iv)
                eng = ChanlunEngine(code, iv, bars)
                sigs = _collect_signals(eng, code, iv, rows[-1]["time"], cfg.get("push") or {})
                print(f"{code} {iv}: bars={len(bars)} bi={len(eng.bi_list)} "
                      f"seg={len(eng.seg_list)} segZs={len(eng.seg_zs_list)} "
                      f"last={rows[-1]['time']}")
                for x in sigs:
                    print(f"   [信号] {x['kind']} {x['label']} price={x['price']} "
                          f"prov={x['provisional']} msg={x['message'][:80]}")
            except Exception as exc:  # noqa: BLE001
                print(f"{code} {iv}: ERROR {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    if "--check" in sys.argv:
        run_check()
    else:
        main()
