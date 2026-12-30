"""S5 复核工具：**在指定K线上对比两种笔口径的买卖点/背驰判定**。

用途：S5-4 回测 A/B 里出现"某口径才有某信号"时，用它把那一根K线逐字段摊开，
判断新信号是**机制合理**还是**状态机被卡/误触发**。

它会（同一根K线、同一份K线数据）：
    1. 按 `scripts/backtest_signals.py` 相同的调用顺序逐根回放到目标时间；
    2. 打印该根K线在两个口径下的 `check_divergence` / `check_buy_point` / `check_sell_point` 全部字段；
    3. 打印判定的**输入**：末尾若干笔的方向/区间/MACD 面积、有效中枢数、同向链长度。

用法：
    .venv/Scripts/python.exe scripts/probe_side_point_bi.py BNBUSDT 15m "2026-09-10 14:45" [--around 6]
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
sys.path.insert(0, _BASE)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402

_CACHE = os.path.join(_BASE, "data", "backtest_cache")


def load_bars(symbol: str, interval: str) -> list:
    """从回测缓存取K线（找不到就报错，**不联网**，保证可比）。"""
    path = os.path.join(_CACHE, f"{symbol}_{interval}_2500.json.gz")
    if not os.path.exists(path):
        cands = [f for f in os.listdir(_CACHE) if f.startswith(f"{symbol}_{interval}_")]
        if not cands:
            raise SystemExit(f"❌ {_CACHE} 里没有 {symbol} {interval} 的缓存")
        path = os.path.join(_CACHE, sorted(cands, key=lambda f: -int(f.rsplit("_", 1)[1].split(".")[0]))[0])
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return convert_to_raw_bars(json.load(f), symbol, interval)


def replay_to(symbol: str, interval: str, bars: list, target: datetime) -> ChanlunEngine:
    """与 `backtest_signals.replay` **同样的初始化与调用顺序**（否则判定不可比）。"""
    init_n = max(100, len(bars) // 3)
    eng = ChanlunEngine(symbol, interval, bars[:init_n])
    for i in range(init_n, len(bars)):
        if bars[i].dt > target:
            break
        eng.update(bars[i])
        # 顺序与回测一致：背驰 → 买点 → 卖点 → 片区
        eng.check_divergence()
        eng.check_buy_point()
        eng.check_sell_point()
    return eng


def _show(tag: str, symbol: str, interval: str, bars: list, target: datetime, around: int) -> None:
    eng = replay_to(symbol, interval, bars, target)
    print(f"\n{'=' * 96}\n【{tag}】BI_ENGINE={config.BI_ENGINE}  回放到 {target:%Y-%m-%d %H:%M}"
          f"（引擎最后一根 {eng.last_dt:%Y-%m-%d %H:%M}）")

    bis = list(eng.bi_list)
    print(f"  笔 {len(bis)}   有效笔中枢 {len(eng.valid_zs_list)}   段 {len(eng.seg_list)}")
    print(f"  末尾 {around} 根笔（方向 / NewBar长度 / 高低 / 与段方向同向的 MACD 面积）:")
    for b in bis[-around:]:
        area, n = eng.bi_macd_area(b)
        print(f"    {b.direction!s:>5} {b.sdt:%m-%d %H:%M}→{b.edt:%m-%d %H:%M}  len={b.length:4}"
              f"  {float(b.low):.2f}~{float(b.high):.2f}  面积={area:10.1f}({n}根)")

    d = eng.check_divergence()
    print(f"  check_divergence  : has={d.has_divergence} type={d.div_type} level={d.div_level} "
          f"ratio={None if d.ratio is None else round(d.ratio, 4)} "
          f"area_out/in={d.area_out:.1f}/{d.area_in:.1f} "
          f"同向链={d.same_dir_zs_count}({d.zs_move}) 中枢方向={d.zs_direction}")
    for label, r in (("check_buy_point ", eng.check_buy_point()),
                     ("check_sell_point", eng.check_sell_point())):
        has = getattr(r, "has_signal", None)
        t = getattr(r, "buy_type", None) or getattr(r, "sell_type", None)
        print(f"  {label}  : has={has} type={t} ratio={getattr(r, 'ratio', None)} "
              f"置信={getattr(r, 'confidence', None)} 走势={getattr(r, 'trend_type', None)} "
              f"链={getattr(r, 'same_dir_zs_count', None)}  msg={getattr(r, 'message', '')[:70]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("dt", help='目标K线时间，如 "2026-09-10 14:45"')
    ap.add_argument("--around", type=int, default=6, help="打印末尾多少根笔")
    ap.add_argument("--modes", default="czsc,refined")
    args = ap.parse_args()

    target = datetime.strptime(args.dt, "%Y-%m-%d %H:%M")
    bars = load_bars(args.symbol, args.interval)
    print(f"K线 {args.symbol} {args.interval} 共 {len(bars)} 根（本地缓存）")
    for mode in args.modes.split(","):
        config.BI_ENGINE = mode.strip()
        _show(mode.strip(), args.symbol, args.interval, bars, target, args.around)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
