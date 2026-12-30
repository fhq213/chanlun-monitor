"""B 项（按需嵌套监测）· 离线回放验证 —— 回答「激活频率」这个最大未知数。

## 为什么必须离线跑

B 项的触发条件是「段背驰**连续 `NEST_TRIGGER_BARS` 根**」。在 **4h** 上这意味着
**12 小时**才有一次机会 —— 线上跑一整天最多 2 次触发窗口，要凑出分布得等数周。

而这段代码（P0/P1/P2）**从未被真实数据驱动过**（上线 2.5 小时，`nest=0`）。
⇒ 用历史数据逐根回放，几分钟就能给出**触发频率**与**端到端联通性**。

## 测什么

| 指标 | 含义 |
|---|---|
| 背驰根占比 | 段背驰是"窗口"，它开了多久 |
| **触发窗口数** | `streak` 恰好达标 `NEST_TRIGGER_BARS` 的次数 = **会动作几次** |
| 实际激活数 | 真正写入 `auto_nest` 的次数（受"已在监控中"幂等约束） |
| 切片分析数 / 成功数 | P1 是否真的跑起来、产出段中枢 |
| **P2 落库数** | 嵌套暂定点写入 `signals(source='nest')` 的条数 |

## 两种口径

- `--no-write`：`NEST_WRITE_ENABLED=0` ⇒ 只判定不写入。
  **测纯触发频率**（不受"首次激活后即幂等跳过"影响）。
- 默认（写入）：反映**真实上线行为** —— 同一 `(symbol, sub_iv)` 激活一次后，后续触发会被跳过。

## 纪律

- **不碰生产库**：`config.DB_PATH` 指向临时目录，`storage.init_db()` 重建。
- **不限流**：回放几秒内走完数月，若保留 `NEST_ACTIVATE_PER_MIN=2` 会得到**假频率**
  ⇒ 显式设 0（0 = 不限）。
- 数据源＝`data/backtest_cache/`（离线，不联网）。
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import config  # noqa: E402

# ---------------------------------------------------------------- 临时库（先于 storage 导入）
config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="nest_probe_"), "t.db")

import storage  # noqa: E402

storage._init_done = False
storage._init_path = None
storage.init_db()

from backtest_signals import CACHE_DIR, convert_to_raw_bars, load_history  # noqa: E402

import nest_trigger as nt  # noqa: E402
import sublevel_slice as ss  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402


def _cached_n(symbol: str, interval: str, want: int) -> int:
    """选一个**确实已缓存**的根数（没有则返回 0）。

    🔴 `load_history` 的缓存 key **含根数**（`{sym}_{iv}_{n}.json.gz`）：
    传一个未缓存的 n 会**静默联网拉取** —— 实测把一次 60 根的回放
    从数秒拖成 **130 秒**，并在缓存目录里留下意外文件。

    策略：优先 `≤ want` 的最大者；没有就退而取 `≥ want` 的最小者（多读不亏）。
    """
    prefix, suffix = f"{symbol}_{interval}_", ".json.gz"
    le, ge = 0, 0
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return 0
    for fn in names:
        if not (fn.startswith(prefix) and fn.endswith(suffix)):
            continue
        try:
            n = int(fn[len(prefix):-len(suffix)])
        except ValueError:
            continue
        if n <= 0:
            continue
        if n <= want:
            le = max(le, n)
        elif ge == 0 or n < ge:
            ge = n
    return le or ge


def _setup_switches(write: bool, trigger_bars: int) -> None:
    """回放口径下的开关（与线上同源，只改回放必需项）。"""
    config.SYS_SEGMENT_ENABLED = True          # 段体系开（否则 has_divergence 恒 False）
    config.SYS_CHANLUN_ENABLED = True
    config.NEST_ENABLED = True
    config.NEST_POINT_ENABLED = True
    config.NEST_TRIGGER_BARS = trigger_bars
    config.NEST_WRITE_ENABLED = write
    config.NEST_ACTIVATE_PER_MIN = 0           # 0 = 不限流（回放必须）
    config.NEST_MAX_ACTIVE = 0                 # 0 = 不限上限


def _install_probes(stats: dict) -> None:
    """给"外部依赖"挂计数器 —— 不靠日志解析。"""
    upsert = storage.upsert_auto_nest_interval

    def _upsert(symbol, interval):
        stats["upsert"] += 1
        ok = upsert(symbol, interval)
        if ok:
            stats["upsert_ok"] += 1
        return ok

    storage.upsert_auto_nest_interval = _upsert

    analyze = ss.analyze

    def _analyze(*a, **kw):
        stats["slice"] += 1
        res = analyze(*a, **kw)
        if getattr(res, "ok", False):
            stats["slice_ok"] += 1
            stats["zs_sum"] += int(getattr(res, "seg_zs_n", 0) or 0)
        return res

    ss.analyze = _analyze


def run_one(sym: str, base_iv: str, n_base_want: int, warmup: int, write: bool,
            trigger_bars: int, run_limit: int) -> dict:
    sub_iv = nt.sub_interval_of(base_iv)
    if sub_iv is None:
        return {"sym": sym, "base_iv": base_iv, "error": f"{base_iv} 无法下钻"}

    n_base = _cached_n(sym, base_iv, n_base_want)
    n_sub = _cached_n(sym, sub_iv, 40000)
    if not n_base or not n_sub:
        return {"sym": sym, "base_iv": base_iv,
                "error": f"缺离线缓存（{base_iv}={n_base or '无'} / {sub_iv}={n_sub or '无'}）"}

    bars_base = convert_to_raw_bars(load_history(sym, base_iv, n_base), sym, base_iv)
    bars_sub = convert_to_raw_bars(load_history(sym, sub_iv, n_sub), sym, sub_iv)
    if not bars_base or not bars_sub:
        return {"sym": sym, "base_iv": base_iv, "error": "K 线为空"}

    # 回放区间：只在**次级别数据覆盖得到**的地方，且取**最近** `run_limit` 根
    lo = next((i for i, b in enumerate(bars_base) if b.dt >= bars_sub[0].dt), 0)
    end = len(bars_base)
    n_target = (end - lo) if run_limit <= 0 else min(run_limit, end - lo)
    start = end - n_target
    init = max(0, start - warmup)

    def bars_of(iv: str):
        if iv == sub_iv:
            return bars_sub
        return bars_base if iv == base_iv else None

    stats = {"eval": 0, "div_bars": 0, "trigger": 0, "upsert": 0, "upsert_ok": 0,
             "slice": 0, "slice_ok": 0, "zs_sum": 0}
    _install_probes(stats)
    nt.reset_state()
    ss.reset_cache()

    eng = ChanlunEngine(sym, base_iv, bars_base[init:start])
    n_run = 0
    for i in range(start, end):
        eng.update(bars_base[i])
        nt.on_bar_close(sym, base_iv, eng, bars_of)
        n_run += 1
        stats["eval"] += 1
        try:
            if bool(getattr(eng.check_segment_divergence(), "has_divergence", False)):
                stats["div_bars"] += 1
        except Exception:  # noqa: BLE001
            pass
        if nt.streak_of(sym, base_iv) == trigger_bars:   # 恰好达标那一根 = 触发窗口
            stats["trigger"] += 1

    try:
        nest_rows = storage.query_signals(sym, base_iv, limit=100000)
        nest_rows = [r for r in nest_rows if r.get("source") == "nest"]
    except Exception:  # noqa: BLE001
        nest_rows = []
    try:
        auto_ivs = [(r.get("symbol"), r.get("interval"))
                    for r in storage.list_auto_nest_intervals()]
    except Exception:  # noqa: BLE001
        auto_ivs = []

    return {
        "sym": sym, "base_iv": base_iv, "sub_iv": sub_iv,
        "n_run": n_run, "warmup": start,
        "t_from": str(bars_base[start].dt), "t_to": str(bars_base[max(start, end - 1)].dt),
        "div_bars": stats["div_bars"], "trigger": stats["trigger"],
        "upsert": stats["upsert"], "upsert_ok": stats["upsert_ok"],
        "slice": stats["slice"], "slice_ok": stats["slice_ok"],
        "zs_sum": stats["zs_sum"],
        "nest_rows": len(nest_rows), "auto_ivs": auto_ivs,
        "streak_end": nt.streak_of(sym, base_iv),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT")
    ap.add_argument("--base", default="4h")
    ap.add_argument("--bars", type=int, default=300, help="回放多少根基准周期 K 线")
    ap.add_argument("--warmup", type=int, default=300, help="预热根数（供引擎建结构）")
    ap.add_argument("--trigger-bars", type=int, default=3)
    ap.add_argument("--no-write", action="store_true",
                    help="只判定不写入（测纯触发频率）")
    args = ap.parse_args()

    write = not args.no_write
    _setup_switches(write, args.trigger_bars)

    print("# B 项离线回放验证\n")
    print(f"- 口径：基准 **{args.base}** → 次级别 **{nt.sub_interval_of(args.base)}**"
          f"（限流关、上限关、{'写入' if write else '**只判定不写入**'}）")
    print(f"- 触发阈值：连续 **{args.trigger_bars}** 根段背驰")
    print(f"- 回放根数上限：{args.bars}（另有预热 {args.warmup} 根）")
    print()

    rows = []
    # `--bars 0` ＝回放全部 ⇒ 取**最大**缓存；否则按"预热 + 回放 + 余量"要一个下限
    n_base_want = 10 ** 9 if args.bars <= 0 else args.warmup + args.bars + 300
    for sym in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
        r = run_one(sym, args.base, n_base_want, args.warmup, write,
                    args.trigger_bars, args.bars)
        rows.append(r)

    print("| 标的 | 回放根数 | 区间 | 背驰根(占比) | **触发窗口** | 激活写入 | 切片(成功) | P2 落库 |")
    print("|---|---|---|---|---|---|---|---|")
    for r in rows:
        if r.get("error"):
            print(f"| {r['sym']} | — | — | — | — | — | — | ⚠️ {r['error']} |")
            continue
        pct = (r["div_bars"] / r["n_run"] * 100) if r["n_run"] else 0
        print(f"| {r['sym']} | {r['n_run']} | {r['t_from'][:10]} → {r['t_to'][:10]} "
              f"| {r['div_bars']} ({pct:.1f}%) | **{r['trigger']}** "
              f"| {r['upsert_ok']}/{r['upsert']} | {r['slice_ok']}/{r['slice']} "
              f"| {r['nest_rows']} |")
    print()

    print("## 推算\n")
    for r in rows:
        if r.get("error"):
            continue
        span_days = r["n_run"] * {"4h": 4, "2h": 2, "1h": 1, "1d": 24,
                                  "30m": 0.5, "15m": 0.25}.get(args.base, 4) / 24
        if span_days > 0:
            per_month = r["trigger"] / span_days * 30
            print(f"- **{r['sym']}**：{span_days:.0f} 天内触发 **{r['trigger']}** 次"
                  f" ⇒ 约 **{per_month:.1f} 次/月**"
                  f"（≈ 每 {30 / per_month:.1f} 天一次）" if per_month > 0
                  else f"- **{r['sym']}**：{span_days:.0f} 天内**零触发**")
        if r.get("zs_sum") and r.get("slice_ok"):
            print(f"  - 切片平均段中枢数 **{r['zs_sum'] / r['slice_ok']:.1f}**"
                  f"（成功 {r['slice_ok']} 次）")
        if r.get("auto_ivs"):
            print(f"  - 实际激活周期：{r['auto_ivs']}")
    print()
    print("---")
    print()
    print("## 复现")
    print()
    print("```bash")
    print(f"python scripts/probe_nest_offline.py --symbols {args.symbols} "
          f"--base {args.base} --bars {args.bars}")
    print("python scripts/probe_nest_offline.py --no-write   # 只判定不写入（纯触发频率）")
    print("```")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
