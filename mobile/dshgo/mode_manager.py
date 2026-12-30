#!/usr/bin/env python3
"""双模式自动切换守护（2026-11-08 用户需求）。

完全模式（futures）：币安 USDⓈ-M 合约，含 SOXLUSDT / KORUUSDT 等 TradFi 永续；
    只有 VPN/代理可用（fapi/fstream 可达）时才能工作。
现货模式（spot）：币安现货，BTC/ETH/BABA 等；国内直连即可，不需要代理。

本守护每 60 秒探测一次：
  · 合约端点可达 → 希望「完全模式」
  · 合约不可达、现货端点可达 → 希望「现货模式」
  · 两者都不可达（比如 VPN 用了美国节点被 451）→ 不切换，只提醒
并用 2 次连续确认 + 3 分钟冷却避免抖动。切换时写 .env、启停监控组合、
再重启四进程（调用 ctl.sh restart，且不杀本守护）。

单实例：runtime/mode_manager.lock 的 flock；日志写 logs/mode_manager.log。
"""
from __future__ import annotations

import fcntl
import json
import os
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(os.environ.get("CHANLUN_DIR", "/opt/chanlun"))
# 以脚本方式运行时 sys.path[0] 是脚本目录，把项目根加进来才能 import storage
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
RUNTIME = BASE / "runtime"
LOGS = BASE / "logs"
ENV = BASE / ".env"
STATE = RUNTIME / "mode.json"
LOCK = RUNTIME / "mode_manager.lock"
LOG = LOGS / "mode_manager.log"
QUEUE = Path(os.environ.get("CHANLUN_BRIDGE_DIR", "/opt/chanlun-bridge")) / "notify"
CTL = BASE / "mobile/dshgo/ctl.sh"

CHECK_SECONDS = float(os.environ.get("CHANLUN_MODE_CHECK_SECONDS", "30"))
COOLDOWN = float(os.environ.get("CHANLUN_MODE_COOLDOWN_SECONDS", "300"))
CONFIRM = int(os.environ.get("CHANLUN_MODE_CONFIRM", "2"))
DOWN_CONFIRM = int(os.environ.get("CHANLUN_MODE_DOWN_CONFIRM", "2"))
STARTUP_CONFIRM = int(os.environ.get("CHANLUN_MODE_STARTUP_CONFIRM", "2"))

FUTURES_URL = "https://fapi.binance.com/fapi/v1/ping"
OKX_TIME_URL = "https://www.okx.com/api/v5/public/time"
SPOT_URL = "https://data-api.binance.vision/api/v3/ping"

# 现货模式监控组合。后 3 个是币安期货专属标的（SOXL/KORU/ZHONGJI），
# 2026-11-12 起由跨交易所数据源（OKX USDT 永续，config.CROSS_EXCHANGE_SYMBOLS）供 K 线，
# 与币安现货标的并存监控（不再依赖 fapi）。
SPOT_COMBOS = [("BTCUSDT", "15m"), ("BTCUSDT", "4h"), ("ETHUSDT", "15m"),
               ("BABABUSDT", "15m"), ("SOXLUSDT", "15m"), ("KORUUSDT", "15m"),
               ("ZHONGJIUSDT", "30m")]
FUTURES_COMBOS = [("BTCUSDT", "15m"), ("BTCUSDT", "4h"), ("ETHUSDT", "15m"),
                  ("SOXLUSDT", "15m"), ("KORUUSDT", "15m"), ("ZHONGJIUSDT", "30m")]


def log(msg: str) -> None:
    line = "%s [mode] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    sys.stdout.write(line)
    sys.stdout.flush()


def write_state(data: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def http_ok(url: str, timeout: float = 8.0) -> tuple[bool, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "chanlun-mode/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return (200 <= r.status < 300), "HTTP %s" % r.status
    except urllib.error.HTTPError as e:
        return False, "HTTP %s" % e.code
    except Exception as e:  # noqa: BLE001
        return False, "%s: %s" % (type(e).__name__, str(e)[:80])


def ws_tcp_ok() -> bool:
    try:
        s = socket.create_connection(("fstream.binance.com", 443), timeout=6)
        s.close()
        return True
    except Exception:
        return False


def okx_market_mode() -> bool:
    """OKX_FUTURES_MARKET=1：把 OKX 当作期货全市场数据源（fapi 被 451 也能跑期货模式）。"""
    return env_get("OKX_FUTURES_MARKET", "0").strip().lower() in ("1", "true", "yes", "on")


def detect() -> tuple[bool, bool, str, str]:
    """返回 (futures可用, spot可用, futures原因, spot原因)。

    合约失败时先 3 秒后复测一次，过滤 VPN/网络瞬时抖动，避免一次超时就切模式。
    OKX 期货全市场模式下，期货可用性改由 OKX 端点探测（不依赖 fapi/fstream）。
    """
    if okx_market_mode():
        ok, reason = http_ok(OKX_TIME_URL)
        s, sr = http_ok(SPOT_URL)
        return (ok, s,
                ("OKX 期货全市场可达（%s）" % reason) if ok else ("OKX 不可达（%s）" % reason),
                sr)
    f, fr = http_ok(FUTURES_URL)
    if not f and "451" not in fr:
        time.sleep(3)
        f2, fr2 = http_ok(FUTURES_URL)
        if f2:
            f, fr = True, fr2
        else:
            fr = fr + "（复测仍失败）"
    if f and not ws_tcp_ok():
        f, fr = False, "REST 可通但 WS 端口不可达"
    s, sr = http_ok(SPOT_URL)
    if (not f) and (not s):
        # 两端同一采样都失败，可能只是一次 CDN/DNS 抖动；5 秒后再复测一遍
        time.sleep(5)
        f2, fr2 = http_ok(FUTURES_URL)
        s2, sr2 = http_ok(SPOT_URL)
        if f2 or s2:
            f, fr, s, sr = f2, fr2, s2, sr2
        else:
            fr = fr + "（双端复测仍失败）"
            sr = sr + "（双端复测仍失败）"
    return f, s, fr, sr


def env_get(key: str, default: str = "") -> str:
    try:
        for line in ENV.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default


def env_set(pairs: dict) -> None:
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    out, seen = [], set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(line)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in pairs:
            out.append("%s=%s" % (key, pairs[key]))
            seen.add(key)
        else:
            out.append(line)
    for k, v in pairs.items():
        if k not in seen:
            out.append("%s=%s" % (k, v))
    tmp = ENV.with_name(".env.mode.tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, ENV)
    log("已更新 .env: %s" % ", ".join("%s=%s" % (k, v) for k, v in pairs.items()))


def notify(title: str, body: str) -> None:
    try:
        QUEUE.mkdir(parents=True, exist_ok=True)
        ts = time.time_ns()
        payload = {"title": title[:80], "body": body[:900], "priority": "high",
                   "sound": True, "open_url": "http://127.0.0.1:8765/m/",
                   "ts": ts // 1_000_000}
        tmp = QUEUE / (".%d.json.tmp" % ts)
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, QUEUE / ("%d.json" % ts))
        log("已通知: %s" % title)
    except Exception as exc:  # noqa: BLE001
        log("通知写入失败: %s" % exc)


def sync_combos(mode: str) -> None:
    """按模式启停监控组合（保留行，只切 enabled）。"""
    import storage  # 延迟导入，避免无数据库时启动失败

    desired = FUTURES_COMBOS if mode == "futures" else SPOT_COMBOS
    want = set(desired)
    exist = {(r.get("symbol"), r.get("interval"))
             for r in storage.list_monitor_intervals()}
    for sym, iv in desired:
        if (sym, iv) not in exist:
            storage.upsert_monitor_interval(sym, iv, True)
            log("新增组合 %s %s" % (sym, iv))
        elif not next((r for r in storage.list_monitor_intervals()
                       if r.get("symbol") == sym and r.get("interval") == iv), {}).get("enabled", True):
            storage.set_monitor_interval_enabled(sym, iv, True)
            log("启用组合 %s %s" % (sym, iv))
    for sym, iv in exist:
        if (sym, iv) not in want:
            try:
                storage.set_monitor_interval_enabled(sym, iv, False)
                log("停用组合 %s %s" % (sym, iv))
            except Exception as exc:  # noqa: BLE001
                log("停用 %s %s 失败: %s" % (sym, iv, exc))


def restart_services() -> bool:
    env = os.environ.copy()
    env["CHANLUN_KEEP_MODE_MANAGER"] = "1"
    log("重启四进程（保留模式守护）…")
    try:
        p = subprocess.run(["bash", str(CTL), "restart"], env=env,
                           cwd=str(BASE), timeout=600)
        log("ctl restart 退出码 %s" % p.returncode)
        return p.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log("ctl restart 异常: %s" % exc)
        return False


def purge_stale_queue() -> None:
    """清掉「启动失败/行情不可达」类陈旧通知，避免恢复后一次性刷屏。"""
    try:
        for p in QUEUE.glob("*.json"):
            try:
                title = str(json.loads(p.read_text(encoding="utf-8")).get("title") or "")
            except Exception:
                continue
            if ("启动失败" in title) or ("行情不可达" in title) or ("已暂停监控" in title):
                p.unlink(missing_ok=True)
    except Exception:
        pass


def pause_services(reason: str) -> None:
    """两种模式都不可达时暂停四进程，避免 monitor 反复「启动失败」刷通知。"""
    purge_stale_queue()
    # 先发通知（桥还在运行），给桥几秒投递时间，再停服务
    notify("⏸ 行情不可达，已暂停监控",
           "两种模式都连不上行情（合约/现货）。已停止监控避免反复启动失败；\n"
           "网络或 VPN 恢复后会自动重启，无需手动操作。\n原因：%s" % reason)
    time.sleep(6)
    env = os.environ.copy()
    env["CHANLUN_KEEP_MODE_MANAGER"] = "1"
    log("暂停监控服务：%s" % reason)
    try:
        subprocess.run(["bash", str(CTL), "stop"], env=env, cwd=str(BASE), timeout=300)
    except Exception as exc:  # noqa: BLE001
        log("暂停时 ctl stop 异常: %s" % exc)


def _ctl(action: str) -> bool:
    env = os.environ.copy()
    env["CHANLUN_KEEP_MODE_MANAGER"] = "1"
    try:
        p = subprocess.run(["bash", str(CTL), action], env=env,
                           cwd=str(BASE), timeout=600)
        return p.returncode == 0
    except Exception as exc:  # noqa: BLE001
        log("ctl %s 异常: %s" % (action, exc))
        return False


def switch_to(target: str, reason: str) -> bool:
    """切换模式：先停服务 → 改 .env + 组合 → 再启动。

    顺序很重要：旧实现先改 .env/组合再 restart，运行中的 monitor 会热加载到
    「新组合 + 旧市场」的组合（例如 SOXLUSDT 去 spot 端点查）并报 400/锁冲突。
    """
    label = "完全模式（合约）" if target == "futures" else "现货模式"
    log("切换开始 → %s，先停服务" % label)
    _ctl("stop")
    if target == "futures":
        env_set({"MARKET_TYPE": "futures", "SYMBOL_UNIVERSE": "usdt_perp"})
    else:
        env_set({"MARKET_TYPE": "spot", "SYMBOL_UNIVERSE": "auto"})
    try:
        sync_combos(target)
    except Exception as exc:  # noqa: BLE001
        log("同步监控组合失败: %s" % exc)
        traceback.print_exc(file=sys.stdout)
    ok = _ctl("start")
    st = read_state()
    st.update({"mode": target, "changed_at": int(time.time()), "reason": reason,
               "paused": False})
    write_state(st)
    if ok:
        notify("🔁 已自动切换 · " + label, reason)
        log("切换完成: %s（%s）" % (target, reason))
    else:
        notify("⚠ 模式切换后启动失败", "已切到 %s，但服务启动失败；请查看 logs/mode_manager.log 与 ctl status。" % label)
        log("切换后启动失败: %s（%s）" % (target, reason))
    return ok


def main() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK, "w")  # noqa: SIM115 - 进程生命周期内持有锁文件
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("已有模式守护在运行，退出")
        return

    purge_stale_queue()
    current = "futures" if env_get("MARKET_TYPE", "spot").lower() == "futures" else "spot"
    st = read_state()
    st.update({"mode": current, "started_at": int(time.time())})
    write_state(st)
    log("启动：当前=%s，检测间隔=%ss，确认=%s，冷却=%ss"
        % (current, int(CHECK_SECONDS), CONFIRM, int(COOLDOWN)))

    # 人工锁定模式（chanlun-quant 集成用）：MODE_LOCK=spot|futures 时不做自动切换。
    # 量化系统只做 Binance 现货，必须防止本守护把扩池的现货组合停掉。
    lock_mode = env_get("MODE_LOCK", "").strip().lower()
    if lock_mode in ("spot", "futures"):
        st.update({"mode": lock_mode, "locked": True,
                   "reason": "MODE_LOCK=%s（人工锁定，跳过自动切换）" % lock_mode})
        write_state(st)
        log("MODE_LOCK=%s：跳过自动模式切换，进程退出。"
            "恢复自动切换：删除 .env 的 MODE_LOCK 并重启本守护。" % lock_mode)
        return

    first = True
    up_streak = down_streak = 0
    both_fail_streak = 0
    paused = False
    last_switch = float(st.get("changed_at") or 0)
    warn_at = 0.0
    while True:
        try:
            f, s, fr, sr = detect()
            st = read_state()
            st.update({"futures_ok": f, "spot_ok": s, "futures_reason": fr,
                       "spot_reason": sr, "checked_at": int(time.time())})
            write_state(st)
            now = time.time()
            if f:
                up_streak += 1
                down_streak = 0
                both_fail_streak = 0
            elif s:
                down_streak += 1
                up_streak = 0
                both_fail_streak = 0
            else:
                up_streak = down_streak = 0
                both_fail_streak += 1

            # ---- 两种模式都不可达：暂停服务，避免反复启动失败/刷通知 ----
            if paused:
                if f or s:
                    target = "futures" if f else "spot"
                    log("网络恢复（futures=%s spot=%s），解除暂停并启动" % (f, s))
                    st = read_state()
                    st["paused"] = False
                    write_state(st)
                    switch_to(target, "暂停后网络恢复，自动重启监控")
                    current = target
                    last_switch = time.time()
                    paused = False
                    both_fail_streak = 0
                    up_streak = down_streak = 0
                    first = False
                elif now - warn_at >= 600:
                    warn_at = now
                    log("仍不可达：futures=%s spot=%s" % (fr, sr))
                time.sleep(CHECK_SECONDS)
                continue
            if both_fail_streak >= 2 and not paused:
                paused = True
                st = read_state()
                st["paused"] = True
                write_state(st)
                pause_services("futures: %s；spot: %s" % (fr, sr))
                first = False
                time.sleep(CHECK_SECONDS)
                continue

            target = None
            reason = ""
            if f and current == "spot":
                need = STARTUP_CONFIRM if first else CONFIRM
                if up_streak >= need:
                    target, reason = "futures", "合约端点可达（%s），切回完全模式" % fr
            elif (not f) and s and current == "futures":
                # 451 = 地区被拒，确定不可用 → 1 次就切；
                # 超时/DNS 可能只是抖动 → 2 次确认 + 失败复测。
                need = 1 if "451" in fr else max(DOWN_CONFIRM, STARTUP_CONFIRM)
                if down_streak >= need:
                    target, reason = "spot", "合约端点不可达（%s），现货可用，切回现货模式" % fr
            if target and now - last_switch >= COOLDOWN:
                log("准备切换 %s → %s：%s" % (current, target, reason))
                switch_to(target, reason)
                current = target
                last_switch = time.time()
                up_streak = down_streak = 0
                first = False
            elif first:
                # 启动时如果两端都能用/或本来就一致，不需要切换
                log("启动检测：futures=%s(%s) spot=%s(%s) 当前=%s"
                    % (f, fr, s, sr, current))
                first = False
            # 单次失败不打扰用户；连续 2 次（约 1 分钟）仍不可达会走暂停通知
            if not f and not s and now - warn_at >= 60:
                warn_at = now
                log("两端暂时不可达（继续观察，不单独通知）：futures=%s spot=%s"
                    % (fr, sr))
        except Exception as exc:  # noqa: BLE001
            log("本轮检测异常: %s" % exc)
            traceback.print_exc(file=sys.stdout)
        time.sleep(CHECK_SECONDS)


if __name__ == "__main__":
    main()
