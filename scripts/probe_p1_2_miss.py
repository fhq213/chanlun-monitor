"""P1-2（结构性永久漏报）· 逐根回放复现探针。

## 要证实的机制（来自 docs/00-规范与口径/AI接手报告_2026-10-01.md 缺陷 2）

  假段吞并 / engine 全量重建，使**已确认段消失或被重画**；而段级买卖点的 L1
  去重记账 `ctx.last_alerted_bi[ptype] = anchor`（main.py:2097，**无论是否推送都
  记账、只写不删**）。当重画后的**新段起点 start_dt 恰好复用旧 anchor** 时，L1
  判定 `alerted_bi(ptype) == anchor` 命中 ⇒ 新信号被当「已报过」永久挡下。

## 如何区分「合理去重」与「永久漏报」

  去重键只用 start_dt 无法区分两个不同的段。本探针给每个 anchor 额外记录**段指纹**
  ＝(end_dt, 成员笔数)：
    · 信号首次出现即被 L1 挡，且「当前段指纹 ≠ 当初记账时的段指纹」
      ⇒ start_dt 相同但段已被重画 ⇒ **真实永久漏报**；
    · 段指纹相同 ⇒ 同一段重复出现 ⇒ 挡下合理。

## 纪律

  · 临时 DB（不碰生产库）；离线数据＝data/backtest_cache（不联网，用已缓存 n）；
  · 只 monkeypatch「外部闸门」（通道/白名单/统一闸门/冷却），L1、孪生、暂定
    生命周期等**真实去重逻辑一律保留**。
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
config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="p12_probe_"), "t.db")

import storage  # noqa: E402

storage._init_done = False
storage._init_path = None
storage.init_db()

from backtest_signals import CACHE_DIR, convert_to_raw_bars, load_history  # noqa: E402

import main  # noqa: E402
import price_alert  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402


def _cached_n(symbol: str, interval: str, want: int) -> int:
    """选一个确实已缓存的根数（未缓存的 n 会让 load_history 静默联网）。"""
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


def _setup_switches() -> None:
    """段体系全开、冷却归零；外部闸门在 run_one 里 monkeypatch 放行。"""
    config.SYS_SEGMENT_ENABLED = True
    config.SYS_CHANLUN_ENABLED = True
    config.SEG_BP_ENABLED = True
    config.SEG_TENTATIVE_ENABLED = True
    config.SEG_TENTATIVE_PUSH_ENABLED = True
    config.SEG_POINT_PUSH_ENABLED = True
    config.SEG_BP_ALERT_COOLDOWN_SECONDS = 0


class _FakeBot:
    """记录推送调用，不真正发送。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_segment_point_alert(self, symbol, interval, payload, price,
                                      silent=False):
        self.sent.append({"symbol": symbol, "interval": interval,
                          "div_type": payload.get("div_type"),
                          "anchor": payload.get("anchor")})
        return True

    async def send_segment_point_retract(self, symbol, interval, ptype, price,
                                        cur_price, reason="structure", **kw):
        self.sent.append({"symbol": symbol, "interval": interval,
                          "div_type": ptype, "retract": reason})
        return True


class _FakeLoop:
    def __init__(self) -> None:
        self.submitted = 0

    def submit(self, coro):
        self.submitted += 1
        # 不 await 关闭协程，避免未等待告警；探针只关心记账，不关心推送结果
        coro.close()
        return None


def _seg_by_anchor(engine, anchor):
    for s in getattr(engine, "seg_list", []):
        if getattr(s, "start_dt", None) == anchor:
            return s
    return None


def _fp(seg):
    """段指纹＝(end_dt, 成员笔数)；段被重画则必变。"""
    if seg is None:
        return None
    bi = getattr(seg, "bi_indices", None)
    return (str(getattr(seg, "end_dt", None)),
            len(bi) if bi is not None else -1)


def run_one(sym: str, iv: str, warmup: int, bars_limit: int = 800) -> dict:
    n = _cached_n(sym, iv, 10 ** 9)
    if not n:
        return {"sym": sym, "iv": iv, "error": "缺离线缓存"}
    bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
    if len(bars) <= warmup + 50:
        return {"sym": sym, "iv": iv,
                "error": f"缓存仅 {len(bars)} 根，不足 warmup {warmup}+50"}
    run_start = max(warmup, len(bars) - bars_limit)

    eng = ChanlunEngine(sym, iv, bars[:run_start])
    ctx = main.MonitorContext(sym, iv, engine=eng)

    # ---- 注入 fake 推送 + 放行外部闸门（保留 L1/孪生/暂定真实逻辑）----
    fake_bot, fake_loop = _FakeBot(), _FakeLoop()
    main._alert_bot = fake_bot
    main._alert_loop = fake_loop
    main._channel_enabled = lambda stype: True
    main._interval_push_ok = lambda interval: True
    main._segtype_push_ok = lambda div_type: True
    price_alert.alert_gate = lambda symbol, kind="divergence": ("", "")

    # ---- 包装 note_alerted_bi：记录「记账时点」的段指纹 ----
    note_log: list[dict] = []
    _orig_note = ctx.note_alerted_bi

    def _note(ptype, anchor):
        seg = _seg_by_anchor(eng, anchor)
        note_log.append({"ptype": ptype, "anchor": anchor,
                         "fp": _fp(seg), "bar_dt": str(eng.last_dt)})
        return _orig_note(ptype, anchor)

    ctx.note_alerted_bi = _note

    # ---- 逐根回放 ----
    first_seen: dict[tuple, dict] = {}     # (ptype,anchor) -> 首次出现记录
    confirm_events = 0
    for i in range(run_start, len(bars)):
        bar = bars[i]
        if not eng.update(bar):
            continue
        # handler 运行**前**先取结果与 L1 判定（反映此前记账）
        buy, sell = main._seg_point_results(ctx, eng)
        for res in (buy, sell):
            if res is None or not getattr(res, "has_signal", False):
                continue
            if getattr(res, "provisional", False):
                continue  # 暂定信号走另一路径，不占 L1
            confirm_events += 1
            ptype = getattr(res, "point_type", None)
            anchor = getattr(res, "seg_start_dt", None)
            seg = _seg_by_anchor(eng, anchor)
            fp_now = _fp(seg)
            prev = ctx.alerted_bi(ptype)
            l1_block = (prev == anchor)
            key = (ptype, str(anchor))
            if key not in first_seen:
                first_seen[key] = {
                    "bar_dt": str(bar.dt), "ptype": ptype,
                    "anchor": str(anchor), "fp_now": fp_now,
                    "l1_block": l1_block,
                }
        # 真实 handler（内部会更新记账）
        main._handle_segment_points(ctx, sym, iv, bar, eng)

    # ---- 归因：首次出现即被 L1 挡 ⇒ 对比记账时指纹 ----
    print("DEBUG first_seen=", len(first_seen), " l1_block=", sum(1 for v in first_seen.values() if v["l1_block"]),
          " confirm_events=", confirm_events, " note_log=", len(note_log), " n_bars=", len(bars), " run_start=", run_start)
    real_miss, same_fp = [], []
    for key, info in first_seen.items():
        if not info["l1_block"]:
            continue
        ptype, anchor = key
        # 该 anchor 最早一次记账的指纹
        fp_at_note = next((e["fp"] for e in note_log
                           if e["ptype"] == ptype and str(e["anchor"]) == anchor),
                          None)
        info["fp_at_note"] = fp_at_note
        if fp_at_note != info["fp_now"]:
            real_miss.append(info)
        else:
            same_fp.append(info)

    return {
        "sym": sym, "iv": iv, "n_bars": len(bars), "warmup": warmup,
        "n_run": len(bars) - run_start,
        "confirm_events": confirm_events,
        "uniq_signals": len(first_seen),
        "pushed": len(fake_bot.sent),
        "real_miss": real_miss,
        "same_fp_block": same_fp,
        "n_real_miss": len(real_miss),
        "n_same_fp": len(same_fp),
        "t_from": str(bars[run_start].dt), "t_to": str(bars[-1].dt),
    }


def main_fn() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT")
    ap.add_argument("--interval", default="1h")
    ap.add_argument("--warmup", type=int, default=300)
    ap.add_argument("--bars", type=int, default=800, help="回放最近多少根")
    ap.add_argument("--show", type=int, default=15, help="列出多少条真实漏报明细")
    args = ap.parse_args()
    _setup_switches()

    print("# P1-2 结构性永久漏报 · 复现探针\n")
    for sym in [s.strip().upper() for s in args.symbols.split(",") if s.strip()]:
        r = run_one(sym, args.interval, args.warmup, args.bars)
        if r.get("error"):
            print(f"- **{sym} {args.interval}**：⚠️ {r['error']}\n")
            continue
        print(f"## {sym} {args.interval}")
        print(f"- 回放区间：{r['t_from'][:10]} → {r['t_to'][:10]}"
              f"（{r['n_run']} 根，另有预热 {r['warmup']}）")
        print(f"- 确认信号事件 {r['confirm_events']} 次；唯一 (类型,锚点) "
              f"**{r['uniq_signals']}** 个；实际推送 {r['pushed']} 个")
        print(f"- **真实永久漏报 {r['n_real_miss']} 个**"
              f"（同 anchor、段指纹不同，被 L1 永久挡下）")
        print(f"- 同段指纹挡下（合理去重）{r['n_same_fp']} 个")
        if r["real_miss"]:
            print("\n| 类型 | 首次被挡根 | 锚点 start_dt | 记账时指纹(end,笔数) | 当前指纹(end,笔数) |")
            print("|---|---|---|---|---|")
            for info in r["real_miss"][:args.show]:
                print(f"| {info['ptype']} | {info['bar_dt'][:16]} | "
                      f"{info['anchor'][:16]} | {info['fp_at_note']} | "
                      f"{info['fp_now']} |")
        print()
    print("---\n\n## 复现\n")
    print("```bash")
    print(f"python scripts/probe_p1_2_miss.py --symbols {args.symbols} "
          f"--interval {args.interval} --bars {args.bars}")
    print("```")
    return 0


if __name__ == "__main__":
    raise SystemExit(main_fn())
