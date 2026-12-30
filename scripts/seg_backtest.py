"""段系统信号回测 harness（成功率 + 固定策略多/空 P&L）。

方法论（2026-09-23 与用户敲定）：
  · 逐根回放：与生产 `main._replay_bars` 同口径 —— 前 init_n=max(100, len//3) 根初始化，
    其后逐根 `engine.update(bar)`，每根调 `check_segment_buy_point/sell_point`；
  · 只计**已确认**买卖点（provisional 预判信号不计，与实时链路"暂定不落库"一致）；
  · 去重键 = (point_type, seg_start_dt)，一个结构点只算一次；
  · 成交价 = **触发K线收盘价**（无前视）；
  · 取消 = `segment_points.point_broken`（买点：后续某根 low 跌破锚定价；卖点镜像），
    零容差；触发后到数据末尾从未被打穿 = "未被取消"（成功率分子）；
  · 固定策略（每个买点独立成仓，可重叠）：
      买点 → 开多，出场取 {该买点被取消(止损), 其后第一个卖点出现(止盈)} 中更早者；
      卖点 → 开空（镜像），出场取 {该卖点被取消(止损), 其后第一个买点出现(止盈)} 中更早者；
      两者都没发生 → 数据末尾按最后收盘价平仓（记为"到期未触发止盈/止损"）；
  · 成本 = 单边 fee_bps（默认 10bps），往返扣 2×fee。

输出：控制台 markdown 摘要 + docs/ 报告 + 逐笔 trade CSV。
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass, field

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# 生产口径：段体系 + 当下模式 + 买卖点 + 共振全开
os.environ.setdefault("SYS_SEGMENT_ENABLED", "1")
os.environ.setdefault("SEG_TENTATIVE_ENABLED", "1")
os.environ.setdefault("SEG_BP_ENABLED", "1")
os.environ.setdefault("SEG_RESONANCE_ENABLED", "1")

import config  # noqa: E402   # 段口径切换（--seg-mode / --seg-strict）
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402

# 复用面板的**权威作废语义**（用户 2026-09-27 口径 #1：
# 「锚定段此后创新极值时，已 locked 的段级点作废重报」—— **无 locked 豁免**）
from segment_points import point_broken  # noqa: E402

# ⚠️ 2026-10-02：改从**纯模块** `segpoint_replay` 取（原先在 `panels.data`，
#    而它模块级 import streamlit ⇒ 一条回测脚本也要拖起整个 UI 栈才跑得起来）。
from segpoint_replay import (  # noqa: E402
    _SEG_REPLAY_WARMUP,
    _anchor_still_live,
)

BUY_PREFIX = "seg_buy"
SELL_PREFIX = "seg_sell"


@dataclass
class Point:
    side: str            # "buy" / "sell"
    ptype: str           # seg_buy1 ... seg_sell3
    trigger_idx: int     # 相对回放序列（bars[warmup:]）的下标（首次检出）
    trigger_dt: object
    entry: float         # 触发K线收盘价
    anchor: float        # 结构锚定价（signal_price，随端点重锚更新）
    resonance: bool
    trend_move: str | None
    dataset: str = ""    # 归属数据集（CSV 用）
    anchor_key: str = ""     # 锚定段 start_dt（判坐实用）
    zone_overlap: bool = False   # 事件点是否与同方向片区背离窗口共现（合并规则验证）
    # 结算字段
    locked: bool = False     # 产出即坐实 或 后续坐实 → 永不作废（成功）
    cancel_idx: int | None = None
    cancel_price: float | None = None
    cancel_reason: str = ""
    exit_idx: int | None = None
    exit_price: float | None = None
    exit_reason: str = ""   # 止盈 / 止损 / 到期
    net_ret: float = 0.0
    hold_bars: int = 0
    mfe: float = 0.0
    mae: float = 0.0
    fwd: dict = field(default_factory=dict)  # 前向收益 @ horizon


def _is_buy(ptype: str) -> bool:
    return ptype.startswith(BUY_PREFIX)


def replay_dataset(path: str, fee_bps: float, tol_pct: float, horizons,
                   zone_lag: float = 20.0):
    name = os.path.basename(path)[:-8]          # 去 .json.gz
    sym, iv = name.split("_")[0], name.split("_")[1]
    with gzip.open(path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    bars = convert_to_raw_bars(raw, sym, iv)
    if len(bars) <= _SEG_REPLAY_WARMUP:
        return name, sym, iv, [], bars
    init_n = _SEG_REPLAY_WARMUP
    engine = ChanlunEngine(sym, iv, list(bars[:init_n]))
    replay = bars[init_n:]
    fee = fee_bps / 10000.0

    pts: list[Point] = []
    seen: dict[tuple, Point] = {}
    prev_fp = None

    for idx, bar in enumerate(replay):
        try:
            if not engine.update(bar):
                continue
        except Exception:  # noqa: BLE001
            continue
        # ---- 作废判定（与面板同口径，先于结构指纹跳过：破价与笔结构无关）----
        for p in pts:
            if p.cancel_idx is not None:
                continue
            live = _anchor_still_live(engine, p.anchor_key)
            # ★ 2026-09-27 用户口径 #1（与 `panels/data.py` 同步）：**去掉 locked 豁免** ——
            #   「锚定段此后创新极值时，已 locked 的段级点作废重报」。原 2026-09-22
            #   「段已坐实 ⇒ 锁定、此后不再判作废」被取代；`_break_segment_outside_zs`
            #   随之不再参与判定（函数保留，供历史用例与其它调用）。
            if point_broken(p.ptype, p.anchor, float(bar.high), float(bar.low),
                            tol_pct):
                p.cancel_idx = idx
                p.cancel_price = float(bar.close)
                p.cancel_reason = "price_break" if live else "struct_cancel"
        # ---- 结构指纹降频：笔未变则不重算买卖点 ----
        # ⚠️ 指纹源必须与判定源同源（判定用 `bi_list`，它跟随 `BI_ENGINE`）；
        # 取 `analyzer.bi_list` 永远是 czsc 的笔，切 refined 后会误跳过 ⇒ 少报信号。
        bl = engine.bi_list
        lb = bl[-1] if bl else None
        _d = getattr(lb, "direction", None)
        fp = (len(bl), getattr(_d, "name", None) or str(_d),
              float(lb.high), float(lb.low)) if lb is not None else None
        if fp == prev_fp:
            continue
        prev_fp = fp
        for res, side in ((engine.check_segment_buy_point(), "buy"),
                          (engine.check_segment_sell_point(), "sell")):
            if not (res is not None and getattr(res, "has_signal", False)):
                continue
            ptype = getattr(res, "point_type", None)
            if not ptype:
                continue
            anchor_px = getattr(res, "signal_price", None)
            akey = str(getattr(res, "seg_start_dt", ""))
            key = (ptype, akey)
            if key in seen:
                p = seen[key]
                if p.anchor_key == akey:
                    p.anchor = float(anchor_px) if anchor_px is not None else p.anchor
                    p.locked = p.locked or (not bool(getattr(res, "provisional", False)))
                continue
            p = Point(
                side=side, ptype=ptype, trigger_idx=idx, trigger_dt=bar.dt,
                entry=float(bar.close),
                anchor=float(anchor_px) if anchor_px is not None else float(bar.close),
                resonance=bool(getattr(res, "resonance", False)),
                trend_move=getattr(res, "trend_move", None), dataset=name,
                anchor_key=akey)
            p.locked = not bool(getattr(res, "provisional", False))
            pts.append(p)
            seen[key] = p

    # ---- 固定策略出场 + 前向收益 + MFE/MAE ----
    import bisect
    buy_trig = sorted(p.trigger_idx for p in pts if p.side == "buy")
    sell_trig = sorted(p.trigger_idx for p in pts if p.side == "sell")
    nbar = len(replay)
    last_close = float(replay[-1].close) if replay else 0.0
    for p in pts:
        opp = sell_trig if p.side == "buy" else buy_trig
        pos = bisect.bisect_right(opp, p.trigger_idx)
        tp_idx = opp[pos] if pos < len(opp) else None
        stop_idx = p.cancel_idx
        if tp_idx is not None and (stop_idx is None or tp_idx <= stop_idx):
            p.exit_idx, p.exit_price, p.exit_reason = tp_idx, float(replay[tp_idx].close), "止盈"
        elif stop_idx is not None:
            p.exit_idx, p.exit_price, p.exit_reason = stop_idx, p.cancel_price, "止损"
        else:
            p.exit_idx, p.exit_price, p.exit_reason = nbar - 1, last_close, "到期"
        p.hold_bars = max(0, p.exit_idx - p.trigger_idx)
        gross = ((p.exit_price - p.entry) / p.entry if p.side == "buy"
                 else (p.entry - p.exit_price) / p.entry)
        p.net_ret = gross - 2 * fee
        fav = adv = 0.0
        for j in range(p.trigger_idx + 1, min(p.exit_idx, nbar - 1) + 1):
            b = replay[j]
            hi, lo = float(b.high), float(b.low)
            if p.side == "buy":
                fav = max(fav, (hi - p.entry) / p.entry)
                adv = min(adv, (lo - p.entry) / p.entry)
            else:
                fav = max(fav, (p.entry - lo) / p.entry)
                adv = min(adv, (p.entry - hi) / p.entry)
        p.mfe, p.mae = fav, adv
        for h in horizons:
            j = min(p.trigger_idx + h, nbar - 1)
            c = float(replay[j].close)
            r = (c - p.entry) / p.entry if p.side == "buy" else (p.entry - c) / p.entry
            p.fwd[h] = r - 2 * fee
    return name, sym, iv, pts, replay


def _pct(x):
    return f"{x * 100:.1f}%"


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else 0.0


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return 0.0
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def _agg(pts):
    """一组点 → 汇总指标 dict。"""
    n = len(pts)
    if n == 0:
        return {"n": 0, "not_cancel_rate": 0.0, "win_rate": 0.0,
                "avg_net": 0.0, "med_net": 0.0, "profit_factor": 0.0,
                "expectancy": 0.0, "cum": 0.0, "mdd": 0.0, "avg_hold": 0.0,
                "avg_mfe": 0.0, "avg_mae": 0.0}
    not_cancel = [p for p in pts if p.cancel_idx is None]
    wins = [p for p in pts if p.net_ret > 0]
    losses = [p for p in pts if p.net_ret <= 0]
    gross_win = sum(p.net_ret for p in wins)
    gross_loss = -sum(p.net_ret for p in losses)
    pf = (gross_win / gross_loss) if gross_loss > 1e-12 else float("inf") if gross_win > 0 else 0.0
    # 等权组合权益曲线（按出场顺序）最大回撤
    eq = 1.0
    peak = 1.0
    mdd = 0.0
    for p in sorted(pts, key=lambda z: z.exit_idx):
        eq *= (1 + p.net_ret)
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    return {
        "n": n,
        "not_cancel_rate": len(not_cancel) / n,
        "win_rate": len(wins) / n,
        "avg_net": _mean(p.net_ret for p in pts),
        "med_net": _median([p.net_ret for p in pts]),
        "profit_factor": pf,
        "expectancy": _mean(p.net_ret for p in pts),
        "cum": eq - 1.0,
        "mdd": mdd,
        "avg_hold": _mean(p.hold_bars for p in pts),
        "avg_mfe": _mean(p.mfe for p in pts),
        "avg_mae": _mean(p.mae for p in pts),
    }


def main():
    ap = argparse.ArgumentParser(description="段系统信号回测")
    ap.add_argument("--seg-mode", default="race", choices=("race", "feature_seq"),
                    help="段口径：race=生产，feature_seq=67课（对比用）")
    ap.add_argument("--seg-strict", type=int, default=0,
                    help="1=严格67课档（配合 --seg-mode feature_seq），关非原文判据")
    ap.add_argument("--fee-bps", type=float, default=10.0, help="单边成本 bps")
    ap.add_argument("--tol-pct", type=float, default=0.0, help="取消容差 %%")
    ap.add_argument("--glob", default="data/backtest_cache/*.json.gz")
    ap.add_argument("--out", default="docs/legacy/superseded/段系统信号回测报告_2026-09-23.md")
    ap.add_argument("--csv", default="docs/legacy/snapshots/段系统回测逐笔_2026-09-23.csv")
    ap.add_argument("--horizons", default="1,5,10,20", help="前向收益根数")
    ap.add_argument("--zone-lag-bars", type=float, default=20.0,
                    help="共窗时间邻近：片区背离在事件点前 N 根内兑现才算")
    args = ap.parse_args()
    config.SEG_MODE = args.seg_mode
    config.SEG_FEATURE_SEQ_STRICT = bool(args.seg_strict)
    # A/B 必须显式关闭分层（SEG_LAYERED=1 时会覆盖 seg_mode，回测口径失真）
    config.SEG_LAYERED = False
    horizons = [int(x) for x in args.horizons.split(",") if x.strip()]

    os.chdir(ROOT)
    paths = sorted(glob.glob(args.glob))
    all_pts: list[Point] = []
    by_type: dict = defaultdict(list)
    by_iv: dict = defaultdict(list)
    by_sym: dict = defaultdict(list)
    by_side: dict = defaultdict(list)
    by_res: dict = defaultdict(list)
    by_zone: dict = defaultdict(list)
    per_ds = []
    cancel_lat = []

    for i, path in enumerate(paths, 1):
        name, sym, iv, pts, replay = replay_dataset(
            path, args.fee_bps, args.tol_pct, horizons,
            zone_lag=args.zone_lag_bars)
        all_pts.extend(pts)
        for p in pts:
            by_type[p.ptype].append(p)
            by_iv[iv].append(p)
            by_sym[sym].append(p)
            by_side[p.side].append(p)
            by_res["共振" if p.resonance else "非共振"].append(p)
            by_zone["片区共窗" if p.zone_overlap else "非共窗"].append(p)
            if p.cancel_idx is not None:
                cancel_lat.append(p.cancel_idx - p.trigger_idx)
        a = _agg(pts)
        nb = sum(1 for p in pts if p.side == "buy")
        ns = sum(1 for p in pts if p.side == "sell")
        per_ds.append((name, len(replay), nb, ns, a))
        print(f"[{i}/{len(paths)}] {name}: 买{nb} 卖{ns} "
              f"未取消率{_pct(a.get('not_cancel_rate', 0))} "
              f"净收益均值{_pct(a.get('avg_net', 0))}", flush=True)

    # ---------------- 报告 ----------------
    L = []
    L.append("# 段系统信号回测评估报告\n")
    L.append("- 日期：2026-09-23  基线：main @ e1a34c3")
    L.append(f"- 数据集：{len(paths)} 个（{len(by_sym)} 品种 × {len(by_iv)} 周期）")
    L.append(f"- 口径：触发K线收盘价成交 · 每买点独立成仓 · 单边成本 {args.fee_bps:g}bps · "
             f"取消零容差 · 首次检出入点，作废沿用面板「同一段内被打穿才算作废、段坐实后不再作废」权威口径")
    ov = _agg(all_pts)
    L.append(f"- 总信号：{ov['n']}（买 {len(by_side['buy'])} / 卖 {len(by_side['sell'])}）\n")

    L.append("## 一、总览\n")
    L.append("| 指标 | 值 | 说明 |")
    L.append("|---|---|---|")
    L.append(f"| 未取消率（成功率） | {_pct(ov['not_cancel_rate'])} | 触发后到数据末尾未被打穿的比例 |")
    L.append(f"| 策略胜率 | {_pct(ov['win_rate'])} | 净收益 > 0 的笔数占比 |")
    L.append(f"| 平均净收益/笔 | {_pct(ov['avg_net'])} | 扣往返成本后 |")
    L.append(f"| 中位净收益/笔 | {_pct(ov['med_net'])} | 抗极值 |")
    L.append(f"| 盈亏比 profit factor | {ov['profit_factor']:.2f} | 总盈利/总亏损 |")
    L.append(f"| 期望值/笔 | {_pct(ov['expectancy'])} | = 平均净收益 |")
    L.append(f"| 等权累计收益 | {_pct(ov['cum'])} | 全部信号等权串联 |")
    L.append(f"| 最大回撤 | {_pct(ov['mdd'])} | 等权权益曲线 |")
    L.append(f"| 平均持仓 | {ov['avg_hold']:.1f} 根 | |")
    L.append(f"| 平均 MFE / MAE | {_pct(ov['avg_mfe'])} / {_pct(ov['avg_mae'])} | 有利/不利偏移 |")
    if cancel_lat:
        L.append(f"| 取消延迟（中位/均值） | {_median(cancel_lat):.0f} / {_mean(cancel_lat):.1f} 根 | 触发到被打穿 |")

    def _table(title, groups, order=None):
        rows = [f"\n## {title}\n",
                "| 分组 | 信号数 | 未取消率 | 胜率 | 平均净收益 | 盈亏比 | 平均持仓 |",
                "|---|---|---|---|---|---|---|"]
        keys = order or sorted(groups)
        for k in keys:
            a = _agg(groups[k])
            if a.get("n", 0) == 0:
                continue
            pf = a["profit_factor"]
            rows.append(f"| {k} | {a['n']} | {_pct(a['not_cancel_rate'])} | "
                        f"{_pct(a['win_rate'])} | {_pct(a['avg_net'])} | "
                        f"{(f'{pf:.2f}' if pf != float('inf') else '∞')} | {a['avg_hold']:.1f} |")
        return rows

    L += _table("二、分信号类型", by_type,
                order=["seg_buy1", "seg_buy2", "seg_buy3",
                       "seg_sell1", "seg_sell2", "seg_sell3"])
    L += _table("三、分周期", by_iv, order=["1m", "5m", "15m", "30m", "1h"])
    L += _table("四、分品种", by_sym)
    L += _table("五、方向", by_side, order=["buy", "sell"])
    L += _table("六、多级别共振对比", by_res, order=["共振", "非共振"])
    L += _table("六·B、片区背离共窗对比（合并规则验证）", by_zone,
                order=["片区共窗", "非共窗"])

    # 前向收益（方向已按 side 定号：买=未来涨为正、卖=未来跌为正）
    if all_pts:
        L.append("\n## 七、前向收益（信号预测力，独立于出场规则）\n")
        L.append("| 持有根数 | 平均方向收益 | 命中率(>0) |")
        L.append("|---|---|---|")
        for h in horizons:
            vals = [p.fwd.get(h) for p in all_pts if h in p.fwd]
            if not vals:
                continue
            hit = sum(1 for v in vals if v > 0) / len(vals)
            L.append(f"| +{h} 根 | {_pct(_mean(vals))} | {_pct(hit)} |")

    # 出场结构分解（解释期望的成因）
    L.append("\n## 八、出场结构分解\n")
    L.append("| 出场原因 | 笔数 | 占比 | 平均净收益 | 胜率 | 持仓中位数 |")
    L.append("|---|---|---|---|---|---|")
    byr: dict = defaultdict(list)
    for p in all_pts:
        byr[p.exit_reason].append(p)
    for k in ("止盈", "止损", "到期"):
        g = byr.get(k, [])
        if not g:
            continue
        wins = sum(1 for p in g if p.net_ret > 0) / len(g)
        L.append(f"| {k} | {len(g)} | {len(g)/len(all_pts)*100:.1f}% | "
                 f"{_pct(_mean(p.net_ret for p in g))} | {_pct(wins)} | "
                 f"{_median([p.hold_bars for p in g]):.0f} 根 |")

    # 逐笔 CSV
    with open(args.csv, "w", encoding="utf-8-sig", newline="") as f:
        f.write("dataset,type,side,trigger_dt,entry,anchor,exit_reason,"
                "hold_bars,net_ret_pct,mfe_pct,mae_pct,cancelled,resonance,"
                "zone_overlap,trend_move\n")
        for p in all_pts:
            f.write(",".join(str(x) for x in [
                p.dataset, p.ptype, p.side, p.trigger_dt, f"{p.entry:.6g}",
                f"{p.anchor:.6g}", p.exit_reason, p.hold_bars,
                f"{p.net_ret * 100:.3f}", f"{p.mfe * 100:.3f}",
                f"{p.mae * 100:.3f}", p.cancel_idx is not None,
                p.resonance, p.zone_overlap, p.trend_move or "",
            ]) + "\n")

    report = "\n".join(L) + "\n"
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(report)
    print("\n" + report)
    print(f"报告已写入 {args.out}；逐笔 CSV 已写入 {args.csv}")


if __name__ == "__main__":
    main()
