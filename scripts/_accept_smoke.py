"""验收冒烟：用本地缓存K线端到端跑一遍主链路（只读，不联网、不写生产库）。

覆盖：数据源入口 → 引擎 update → 笔/段/中枢 → 背驰/买卖点/片区/共振
      → 载荷构造 → 图表 build_figure。任一步异常即判定链路断裂。

用法：./.venv/Scripts/python.exe scripts/_accept_smoke.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import config  # noqa: E402

# 用临时库，避免污染生产 monitor.db
_TMP = tempfile.mkdtemp(prefix="accept_smoke_")
config.DB_PATH = os.path.join(_TMP, "smoke.db")

import storage  # noqa: E402
from data_feed import convert_to_raw_bars  # noqa: E402
from engine_factory import build_engine_from_bars  # noqa: E402

OK, FAIL = [], []


def step(name, fn):
    try:
        v = fn()
        OK.append((name, v))
        print(f"  [OK]   {name}: {v}")
        return v
    except Exception as exc:  # noqa: BLE001
        FAIL.append((name, f"{type(exc).__name__}: {exc}"))
        print(f"  [FAIL] {name}: {type(exc).__name__}: {exc}")
        return None


def main() -> int:
    src = os.path.join(_ROOT, "OUT", "btc15m_latest.json")
    with open(src, encoding="utf-8") as f:
        klines = json.load(f)

    print("=== 1. 数据入口 ===")
    bars = step("convert_to_raw_bars",
                lambda: f"{len(convert_to_raw_bars(klines, 'BTCUSDT', '15m'))} 根")
    if bars is None:
        return 1

    print("=== 2. 引擎构建与结构 ===")
    eng = build_engine_from_bars("BTCUSDT", "15m",
                                 convert_to_raw_bars(klines, "BTCUSDT", "15m"))
    step("笔 bi_list", lambda: f"{len(eng.bi_list)} 笔")
    step("中枢 zs_list", lambda: f"{len(eng.zs_list)}（有效 {len(eng.valid_zs_list)}）")
    step("线段 seg_list", lambda: f"{len(eng.seg_list)} 段")
    step("段中枢 seg_zs_list", lambda: f"{len(eng.seg_zs_list)} 个")
    step("MACD macd_series", lambda: f"{len(eng.macd_series()[0])} 点")
    step("DIF dif_series", lambda: f"{len(eng.dif_series()[0])} 点")
    step("走势 market_state", lambda: str(eng.market_state()["base"]["type"]))

    print("=== 3. 信号检测 ===")
    step("笔级背驰 check_divergence", lambda: str(eng.check_divergence().get("div_type")))
    step("笔级买点 check_buy_point", lambda: str(eng.check_buy_point().get("buy_type")))
    step("笔级卖点 check_sell_point", lambda: str(eng.check_sell_point().get("sell_type")))
    step("段背驰 check_segment_divergence",
         lambda: f"has={eng.check_segment_divergence().has_divergence}")
    step("段买点 check_segment_buy_point",
         lambda: str(eng.check_segment_buy_point().point_type))
    step("段卖点 check_segment_sell_point",
         lambda: str(eng.check_segment_sell_point().point_type))

    print("=== 4. 载荷构造（推送/入库口径）===")
    from main import seg_div_event_payload  # noqa: PLC0415
    _sdiv = eng.check_segment_divergence()
    step("seg_div_event_payload",
         lambda: (seg_div_event_payload(_sdiv) or {}).get("message", "（无信号→None）")[:60])

    print("=== 5. 落库 ===")
    storage.init_db()
    step("storage.save_signal", lambda: storage.save_signal(
        "BTCUSDT", "15m", {"div_type": "seg_top", "div_level": "trend",
                           "message": "冒烟"}, 100.0, bars_dt(), pushed=False,
        source="realtime"))
    step("storage.query_signals 读回",
         lambda: f"{len(storage.query_signals(symbol='BTCUSDT', limit=10))} 行")
    step("storage.backup_db", lambda: storage.backup_db(
        os.path.join(_TMP, "bk.db"), retries=2))

    print("=== 6. 图表渲染 ===")
    import chart  # noqa: PLC0415
    show = {"fx": False, "bi": True, "bi_num": False, "zs": True, "signals": True,
            "zone": True, "seg": True, "seg_zs": True, "seg_bp": True,
            "seg_win": True, "seg_trend_div": True, "seg_cons_div": True,
            "bi_div": False}
    step("chart.build_figure", lambda: f"{len(chart.build_figure(eng, show=show).data)} traces")

    print("\n" + "=" * 60)
    print(f"通过 {len(OK)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        for n, e in FAIL:
            print(f"  ✗ {n}: {e}")
        return 1
    print("全部通过")
    return 0


def bars_dt():
    from datetime import datetime
    return datetime(2026, 9, 24, 2, 30)


if __name__ == "__main__":
    sys.exit(main())
