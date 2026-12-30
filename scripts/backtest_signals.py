"""预警信号回测（事件研究法，2026-09-16）。

设计原则：**回测与线上同源**——同一套引擎、同一套信号判定、同一套去重/冷却口径，
避免"回测里另写一套逻辑"导致的结论不可用于线上。

数据
  · 币安现货 K 线（与实时监控同一数据源 `data_feed.fetch_klines`），分页拉取；
  · 本地缓存到 `data/backtest_cache/`（json.gz），重复运行不再打网络。

信号生成（逐根回放）
  · 引擎：`chanlun_engine.ChanlunEngine`，前 1/3 根初始化后逐根 `update`；
  · 背驰段/买卖点/片区：与 `main.on_kline_close` 同顺序调用同一批方法；
  · 去重与冷却：按笔去重（`last_bi_sdt` / `bi_sdt`）、同方向时间冷却
    （默认 3600s，对齐 `ALERT_COOLDOWN_SECONDS`）、同族互斥（一买↔底背驰、一卖↔顶背驰）；

评估（事件研究）
  · 以信号 K 线**收盘价**为入场（信号在收盘后可见，故收盘价可实现）；
  · 前视 H 小时（多档 horizon），以最后一个 dt ≤ 目标的收盘价为出场；
  · 方向收益 = 原始收益 × dir（看涨 +1 / 看跌 −1），净收益再扣**双边成本**；
  · 成功率三口径：
      ① 毛方向命中：方向收益 > 0
      ② 净方向命中：方向收益 − 成本 > 0
      ③ 三重障碍：窗口内先触及有利阈值 +T% 记成功、先触及不利 −T% 记失败
        （同一根同时触及按**保守**记失败），均未触及则按终点净方向判定；
  · MFE / MAE：窗口内方向视角的最大有利 / 最大不利偏移（用 high/low）；
  · 基准：同 (品种, 周期) 全样本"任意时点入场、同方向持有 H 小时"的平均方向收益
    ——衡量信号是否优于无信息基线。

用法
  python scripts/backtest_signals.py --quick          # 试跑（1 品种 1h 2000 根）
  python scripts/backtest_signals.py                  # 全量（读默认规模）
  python scripts/backtest_signals.py --symbols BTCUSDT,ETHUSDT --intervals 1h
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import fetch_klines  # noqa: E402
from intervals import ordered  # noqa: E402
from main import convert_to_raw_bars  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, "data", "backtest_cache")
OUT_DIR = os.path.join(BASE_DIR, "data", "backtest")

# ⚠️ main.py 在**模块级**就调用了 setup_logging（写 logs/monitor.log、级别 INFO），
# 而回测要逐根回放数万根 K 线——引擎每根都会打 INFO（★ 进入背驰段 等），实测把
# 回放速度拖慢约 5~10 倍，并且会污染监控进程自己的 monitor.log。
# 这里立刻把日志重定向到回测自己的目录并抬到 WARNING（SIGNAL=25 亦被抑制）。
from logger import setup_logging as _setup_logging  # noqa: E402

os.makedirs(OUT_DIR, exist_ok=True)
_setup_logging(os.path.join(OUT_DIR, "logs"), "WARNING",
               filename="backtest.log", force=True)

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "SOXLBUSDT",
                   "KORUBUSDT", "XAUTUSDT", "BABABUSDT"]
# 规模按"回放耗时 ∝ 根数²"（片区判定每根全量重算）反推，控制在可接受时长内
DEFAULT_BARS = {"1h": 2500, "15m": 2500, "1m": 1500}
# 评估窗口按周期适配：短周期没有足够后续数据支撑 24h/48h 口径
HORIZONS_BY_IV = {
    "1m": (1, 4, 12),
    "3m": (2, 8, 24),
    "5m": (4, 12, 24),
    "15m": (4, 12, 24, 48),
    "30m": (6, 24, 48),
    "1h": (4, 12, 24, 48, 72),
    "4h": (24, 72, 168),
}
DEFAULT_HORIZONS = [4, 12, 24, 48, 72]
COOLDOWN_SECONDS = int(getattr(config, "ALERT_COOLDOWN_SECONDS", 3600))

# 信号 → 预期方向（+1 看涨 / −1 看跌）
DIR_OF = {
    "div_bot": +1, "div_top": -1,
    "buy1": +1, "buy2": +1, "buy3": +1,
    "sell1": -1, "sell2": -1, "sell3": -1,
    "zone_bot": +1, "zone_top": -1,
    "zone_cnl_bot": -1, "zone_cnl_top": +1,   # 取消＝原背离失效（方向取反）
}
FAMILY_OF = {  # 同族互斥（与 main._FAMILY_TWINS 同义）
    "buy1": "bot", "div_bot": "bot",
    "sell1": "top", "div_top": "top",
}


# ---------------------------------------------------------------- 数据
def load_history(symbol: str, interval: str, n: int) -> list[list]:
    """拉取（或读缓存）历史 K 线。缓存 key 含根数，便于复现。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{symbol}_{interval}_{n}.json.gz")
    if os.path.exists(path):
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    ks = fetch_klines(symbol, interval, n)
    if ks:
        with gzip.open(path, "wt", encoding="utf-8") as f:
            json.dump(ks, f)
    return ks


# ---------------------------------------------------------------- 事件
@dataclass
class Event:
    symbol: str
    interval: str
    kind: str
    dir: int
    dt: datetime
    price: float
    idx: int
    detail: str = ""


def _dt_to_ts(dt: datetime) -> float:
    return dt.timestamp()


def replay(symbol: str, interval: str, bars) -> list[Event]:
    """逐根回放产生信号事件。"""
    init_n = max(100, len(bars) // 3)
    eng = ChanlunEngine(symbol, interval, bars[:init_n])
    events: list[Event] = []

    last_bi: dict[str, object] = {}          # div_type -> 已报笔（按笔去重）
    last_dt: dict[str, float] = {}           # div_type -> 上次推送时间（冷却）
    side_bi: dict[str, object] = {}          # stype -> 已报笔
    emitted: set = set()                     # 同族互斥：(family, bi_key)

    for i in range(init_n, len(bars)):
        bar = bars[i]
        if not eng.update(bar):
            continue
        div = eng.check_divergence()
        buy = eng.check_buy_point()
        sell = eng.check_sell_point()

        # ---- 买卖点（先于背驰，与 main 同序）----
        for is_buy, res in ((True, buy), (False, sell)):
            if not getattr(res, "has_signal", False):
                continue
            stype = getattr(res, "buy_type" if is_buy else "sell_type", None)
            bi = getattr(res, "bi_sdt", None)
            if not stype or sid_seen(side_bi, stype, bi):
                continue
            side_bi[stype] = bi
            events.append(Event(symbol, interval, stype, DIR_OF.get(stype, 0),
                                bar.dt, getattr(res, "signal_price", None)
                                or bar.close, i,
                                detail=str(getattr(res, "message", "") or "")))
            fam = FAMILY_OF.get(stype)
            if fam and bi is not None:
                emitted.add((fam, bi))

        # ---- 背驰段（同族互斥 + 按笔去重 + 时间冷却）----
        if getattr(div, "has_divergence", False):
            d_type = getattr(div, "div_type", None)
            bi = getattr(div, "last_bi_sdt", None)
            fam = FAMILY_OF.get(f"div_{d_type}")
            cooled = (_dt_to_ts(bar.dt) - last_dt.get(d_type, -1e18)) >= COOLDOWN_SECONDS
            if (d_type and last_bi.get(d_type) != bi
                    and (fam, bi) not in emitted and cooled):
                last_bi[d_type] = bi
                last_dt[d_type] = _dt_to_ts(bar.dt)
                events.append(Event(symbol, interval, f"div_{d_type}",
                                    DIR_OF.get(f"div_{d_type}", 0),
                                    bar.dt, bar.close, i,
                                    detail=str(getattr(div, "message", "") or "")))
    return events


def sid_seen(store: dict, key, value) -> bool:
    """买卖点按笔去重：同一类型同一笔只记一次。"""
    return value is not None and store.get(key) == value


# ---------------------------------------------------------------- 评估
def forward_metrics(bars, i: int, dir_: int, horizon_h: float,
                    cost: float, barrier: float) -> dict | None:
    """信号后 horizon_h 小时的收益 / 三重障碍 / MFE / MAE。"""
    entry = bars[i].close
    if not entry:
        return None
    target = bars[i].dt + timedelta(hours=horizon_h)
    j = i
    while j + 1 < len(bars) and bars[j + 1].dt <= target:
        j += 1
    if j == i:
        return None                       # 数据末端，无足够未来数据

    win = bars[i + 1:j + 1]
    exit_px = bars[j].close
    raw = exit_px / entry - 1.0
    dir_ret = raw * dir_
    net = dir_ret - cost

    hi = max(b.high for b in win) if win else entry
    lo = min(b.low for b in win) if win else entry
    if dir_ > 0:
        mfe, mae = hi / entry - 1.0, 1.0 - lo / entry
    else:
        mfe, mae = 1.0 - lo / entry, hi / entry - 1.0

    # 三重障碍（保守：同一根同时触及两侧记失败）
    fav = entry * (1 + dir_ * barrier)
    adv = entry * (1 - dir_ * barrier)
    barrier_res = None
    for b in win:
        hit_fav = (b.high >= fav) if dir_ > 0 else (b.low <= fav)
        hit_adv = (b.low <= adv) if dir_ > 0 else (b.high >= adv)
        if hit_fav and hit_adv:
            barrier_res = 0
            break
        if hit_adv:
            barrier_res = 0
            break
        if hit_fav:
            barrier_res = 1
            break
    if barrier_res is None:
        barrier_res = 1 if net > 0 else 0

    return {
        "raw_ret": raw, "dir_ret": dir_ret, "net_ret": net,
        "hit_gross": 1 if dir_ret > 0 else 0,
        "hit_net": 1 if net > 0 else 0,
        "hit_barrier": barrier_res,
        "mfe": mfe, "mae": mae, "bars_ahead": len(win),
        "exit_dt": bars[j].dt,
    }


def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """二项比例的 Wilson 置信区间（小样本比正态近似可靠）。"""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - r) / d, (c + r) / d)


def binom_p(k: int, n: int, p0: float = 0.5) -> float:
    """双尾二项检验 p 值（vs 无信息基线 p0）。n ≤ 200 用精确计算，否则正态近似。"""
    if n == 0:
        return 1.0
    if n <= 200:
        tot = 0.0
        for x in range(n + 1):
            pr = math.comb(n, x) * (p0 ** x) * ((1 - p0) ** (n - x))
            if abs(x / n - p0) >= abs(k / n - p0) - 1e-12:
                tot += pr
        return min(1.0, tot)
    se = math.sqrt(p0 * (1 - p0) / n)
    z = (k / n - p0) / se if se else 0.0
    return 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))


def baseline_dir_ret(bars, dir_: int, horizon_h: float, init_n: int) -> float | None:
    """无条件基线：任意时点以同方向入场、持有 H 小时的平均方向收益。"""
    vals = []
    step = max(1, len(bars) // 400)        # 抽样以控制成本
    for i in range(init_n, len(bars), step):
        m = forward_metrics(bars, i, dir_, horizon_h, 0.0, 1.0)
        if m:
            vals.append(m["dir_ret"])
    return sum(vals) / len(vals) if vals else None


# ---------------------------------------------------------------- 主流程
def run(args) -> dict:
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    ivs = [s.strip() for s in args.intervals.split(",") if s.strip()]
    bars_cfg = dict(DEFAULT_BARS)
    if args.bars:
        for part in args.bars.split(","):
            k, _, v = part.partition("=")
            bars_cfg[k.strip()] = int(v)
    horizons_override = [float(x) for x in args.horizons.split(",") if x.strip()]
    cost = args.cost_bps / 10000.0
    barrier = args.barrier_pct / 100.0
    used_horizons: set[float] = set()

    os.makedirs(OUT_DIR, exist_ok=True)
    all_rows: list[dict] = []
    timeline_info: list[dict] = []

    for sym in symbols:
        bars_by_iv, evs_by_iv = {}, {}
        for iv in ivs:
            n = bars_cfg.get(iv, 3000)
            try:
                ks = load_history(sym, iv, n)
            except Exception as exc:  # noqa: BLE001
                print(f"  [跳过] {sym} {iv} 拉取失败: {exc}")
                continue
            if len(ks) < 300:
                print(f"  [跳过] {sym} {iv} 数据不足（{len(ks)} 根）")
                continue
            bars = convert_to_raw_bars(ks, sym, iv)
            t0 = time.time()
            evs = replay(sym, iv, bars)
            bars_by_iv[iv] = bars
            evs_by_iv[iv] = evs
            timeline_info.append({
                "symbol": sym, "interval": iv, "bars": len(bars),
                "start": bars[0].dt, "end": bars[-1].dt,
                "signals": len(evs), "replay_s": round(time.time() - t0, 1),
            })
            print(f"  {sym:10} {iv:4} {len(bars):5}根 "
                  f"{bars[0].dt:%Y-%m-%d}→{bars[-1].dt:%Y-%m-%d} "
                  f"信号 {len(evs):4} 用时 {time.time()-t0:.1f}s")

        all_events = {iv: list(evs_by_iv.get(iv, [])) for iv in bars_by_iv}

        # 计算未来收益
        base_cache: dict = {}
        for iv, evs in all_events.items():
            bars = bars_by_iv[iv]
            init_n = max(100, len(bars) // 3)
            h_list = horizons_override or list(
                HORIZONS_BY_IV.get(iv, DEFAULT_HORIZONS))
            used_horizons.update(h_list)
            for e in evs:
                if e.kind not in DIR_OF or e.dir == 0:
                    continue
                for h in h_list:
                    m = forward_metrics(bars, e.idx, e.dir, h, cost, barrier)
                    if not m:
                        continue
                    key = (iv, e.dir, h)
                    if key not in base_cache:
                        base_cache[key] = baseline_dir_ret(bars, e.dir, h, init_n)
                    all_rows.append({
                        "symbol": sym, "interval": iv, "kind": e.kind, "dir": e.dir,
                        "dt": e.dt, "price": e.price, "horizon_h": h,
                        # ⚠️ **必须带上笔引擎口径**：A/B 对照时靠它判归属。
                        #    踩过：靠文件 mtime 判"哪份是 czsc"，结果张冠李戴、结论整个反过来。
                        "bi_engine": config.BI_ENGINE,
                        "raw_ret": m["raw_ret"], "dir_ret": m["dir_ret"],
                        "net_ret": m["net_ret"], "hit_gross": m["hit_gross"],
                        "hit_net": m["hit_net"], "hit_barrier": m["hit_barrier"],
                        "mfe": m["mfe"], "mae": m["mae"],
                        "baseline_dir_ret": base_cache[key], "detail": e.detail,
                    })

    return {"rows": all_rows, "timeline": timeline_info,
            "cost": cost, "barrier": barrier, "horizons": sorted(used_horizons)}


def write_outputs(res: dict, args) -> tuple[str, str]:
    import csv

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    # 文件名里带上笔口径 —— A/B 对照脚本据此判归属，不再靠 mtime 猜（见 rows 里的同名注释）
    detail = os.path.join(OUT_DIR, f"events_{config.BI_ENGINE}_{stamp}.csv")
    rows = res["rows"]
    if rows:
        with open(detail, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            for r in rows:
                w.writerow({**r, "dt": r["dt"].strftime("%Y-%m-%d %H:%M:%S")})
    return detail, stamp


# ---------------------------------------------------------------- 摘要打印
def print_summary(rows: list[dict], horizon: float, cost: float,
                  barrier: float) -> None:
    subset = [r for r in rows if r["horizon_h"] == horizon]
    if not subset:
        print(f"\n（无 H={horizon}h 的样本）")
        return
    print(f"\n{'='*104}")
    print(f"主口径汇总：H={horizon:g}h  成本={cost*100:.2f}%（双边）  "
          f"三重障碍=±{barrier*100:.1f}%")
    print(f"{'='*104}")
    hdr = (f"{'信号':16}{'n':>5}{'毛胜率':>8}{'净胜率':>8}{'95%CI(净)':>16}"
           f"{'净均收益':>10}{'基线':>9}{'超额':>9}{'盈亏比':>8}{'EV/笔':>9}{'p值':>8}")
    print(hdr)
    print("-" * 104)
    for kind in _kind_order(subset):
        g = [r for r in subset if r["kind"] == kind]
        n = len(g)
        kg = sum(r["hit_gross"] for r in g)
        kn = sum(r["hit_net"] for r in g)
        lo, hi = wilson_ci(kn, n)
        avg_net = sum(r["net_ret"] for r in g) / n
        base = sum(r["baseline_dir_ret"] for r in g if r["baseline_dir_ret"] is not None) \
            / max(1, sum(1 for r in g if r["baseline_dir_ret"] is not None))
        wins = [r["net_ret"] for r in g if r["net_ret"] > 0]
        losses = [-r["net_ret"] for r in g if r["net_ret"] <= 0]
        pl = (sum(wins) / len(wins)) / (sum(losses) / len(losses)) if wins and losses else float("nan")
        print(f"{kind:16}{n:>5}{kg/n*100:>7.1f}%{kn/n*100:>7.1f}%"
              f"{f'[{lo*100:.1f}%, {hi*100:.1f}%]':>16}"
              f"{avg_net*100:>9.2f}%{base*100:>8.2f}%{(avg_net-base)*100:>8.2f}%"
              f"{pl:>8.2f}{avg_net*100:>8.2f}%{binom_p(kn, n):>8.3f}")
    print("-" * 104)
    print("毛胜率=方向收益>0 占比；净胜率=扣成本后>0 占比；基线=同方向随机入场平均收益；"
          "EV/笔=平均净收益；p值=二项检验(vs 50%)")
    print("\n按周期拆分（净胜率 / 净均收益 / n）：")
    for iv in ordered({r["interval"] for r in subset}):
        parts = []
        for kind in _kind_order([r for r in subset if r["interval"] == iv]):
            g = [r for r in subset if r["interval"] == iv and r["kind"] == kind]
            pp = sum(r["net_ret"] for r in g) / len(g)
            parts.append(f"{kind}={sum(r['hit_net'] for r in g)/len(g)*100:.0f}%"
                         f"({pp*100:+.2f}%,n={len(g)})")
        print(f"  {iv:4} " + "  ".join(parts))
    print("\n按品种拆分（净胜率，仅 n≥5 的格子）：")
    for sym in sorted({r["symbol"] for r in subset}):
        parts = []
        for kind in _kind_order([r for r in subset if r["symbol"] == sym]):
            g = [r for r in subset if r["symbol"] == sym and r["kind"] == kind]
            if len(g) >= 5:
                parts.append(f"{kind}={sum(r['hit_net'] for r in g)/len(g)*100:.0f}%"
                             f"({sum(r['net_ret'] for r in g)/len(g)*100:+.2f}%,n={len(g)})")
        print(f"  {sym:11} " + ("  ".join(parts) if parts else "（样本不足）"))


def _kind_order(rows: list[dict]) -> list[str]:
    """按样本量降序排列信号类型。"""
    cnt: dict[str, int] = {}
    for r in rows:
        cnt[r["kind"]] = cnt.get(r["kind"], 0) + 1
    return sorted(cnt, key=lambda k: -cnt[k])


def main() -> int:
    ap = argparse.ArgumentParser(description="信号回测（事件研究法）")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--intervals", default="1h,15m,1m")
    ap.add_argument("--bars", default="", help="如 1h=6000,15m=5000,1m=5000")
    ap.add_argument("--horizons", default="",
                    help="留空 = 按周期自适应（见 HORIZONS_BY_IV）")
    ap.add_argument("--cost-bps", type=float, default=26.0,
                    help="双边总成本（基点）：现货 taker 10bps×2 + 滑点 3bps×2 = 26")
    ap.add_argument("--barrier-pct", type=float, default=2.0,
                    help="三重障碍阈值（%%）")
    ap.add_argument("--main-horizon", type=float, default=24)
    ap.add_argument("--bi-engine", choices=("czsc", "refined"), default=None,
                    help="强制笔引擎口径（默认跟随 config/.env）。"
                         "⚠️ 必须用本参数而不是环境变量 `BI_ENGINE=…`：`.env` 以 "
                         "override=True 加载，**会压过命令行环境变量**（2026-09-26 踩过："
                         "A/B 两次都跑成了同一口径）。")
    ap.add_argument("--quick", action="store_true", help="试跑：1 品种 1h 2000 根")
    args = ap.parse_args()

    if args.bi_engine:
        # 在 run() 之前**在进程内**改 —— 这是唯一能真正覆盖 .env 的方式
        config.BI_ENGINE = args.bi_engine

    if args.quick:
        args.symbols = "BTCUSDT"
        args.intervals = "1h"
        args.bars = "1h=2000"

    print(f"回测开始 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print(f"  笔引擎 BI_ENGINE = {config.BI_ENGINE}")
    print(f"  品种 {args.symbols}")
    print(f"  周期 {args.intervals} | 规模 {args.bars or DEFAULT_BARS}")
    print(f"  成本 {args.cost_bps} bps（双边）| 三重障碍 ±{args.barrier_pct}% "
          f"| horizon {args.horizons or '按周期自适应'}")
    t0 = time.time()
    res = run(args)
    print(f"\n回测完成，用时 {time.time()-t0:.0f}s；事件样本 {len(res['rows'])} 行")

    if not res["rows"]:
        print("无样本，退出")
        return 1
    detail, stamp = write_outputs(res, args)
    print(f"明细 CSV: {detail}")
    print("\n数据区间：")
    for t in res["timeline"]:
        print(f"  {t['symbol']:11} {t['interval']:4} {t['bars']:5}根 "
              f"{t['start']:%Y-%m-%d %H:%M} → {t['end']:%Y-%m-%d %H:%M} UTC"
              f" | 信号 {t['signals']}")
    for h in res["horizons"]:
        print_summary(res["rows"], h, res["cost"], res["barrier"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
