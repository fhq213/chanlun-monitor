#!/usr/bin/env python3
"""背驰前置修复 · 回放统计（版本无关：修复前/后用同一脚本产出可比 JSON）。

用途（task-14 验证要求）
------------------------
在 BTCUSDT 15m 5000 根 / 4h 2000 根真实已收盘K线上逐根回放，统计：

- 段背驰：出现根数 / 独立事件数 / 趋势/盘整分布 / 被各门拦截的**原因分布**；
- 段一买/一卖：独立事件数（按 point_type + 锚定段 start_dt 去重）；
- 笔级背驰（趋势前提修复的观测面）：出现根数 / 独立事件数 / 其余原因分布；
- 趋势前提拦截：被「末尾同向中枢链 < N」否掉的根数（脚本按 message 前缀归类，
  修复前后代码都适用）；
- 面积重复断言：`_seg_macd_area` / `_seg_volume` 与「段内唯一 dt 复算」的偏差，
  统计有偏差的段数、重复K线总数、膨胀中位/最大；
- 中枢结构：笔中枢成员数分布、>=9 笔的中枢数、段中枢数；
- 近 4.5 天窗口（15m=432 根 / 4h=27 根）里的事件数。

设计约束
--------
- **不联网**：只读本地缓存 JSON（`/root/workspace/acceptance/data/`，由 fetch 脚本生成）；
- **不依赖运行中服务**：独立建引擎，进程内回放；
- 版本无关：修复前（旧代码）直接可跑；修复后新增的 config 键全部 getattr 兜底；
- `--loose` 用于量化「宽松档」效果：仅在本进程内覆盖 config 属性，**不写 files/.env**；
- `--legacy-area` 用于量化「面积去重」单独的影响：把旧版（重复计入）实现
  monkeypatch 回引擎，仅影响面积口径，不改其它判定代码。

用法
----
    python scripts/prereq_replay.py --interval 15m --bars 5000 --out out.json
    python scripts/prereq_replay.py --interval 4h  --bars 2000 --out out.json
    python scripts/prereq_replay.py --interval 15m --loose --out loose.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from czsc import Freq, RawBar  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402

FREQ = {"5m": Freq.F5, "15m": Freq.F15, "30m": Freq.F30, "1h": Freq.F60,
        "4h": Freq.F240}
DATA_DIR = Path("/root/workspace/acceptance/data")

# 原因归类（修复前后 message 前缀一致，脚本不依赖代码内部诊断结构）
REASON_RULES = (
    ("trend_gate", ("非趋势行情",)),
    ("no_zs", ("暂无已成型中枢", "暂无段中枢", "暂无已确认线段", "无线段", "暂无")),
    ("breakout", ("未突破", "未跌破", "未离开")),
    ("new_extreme", ("未创新高", "未创新低")),
    ("enter", ("找不到进入段",)),
    ("area", ("MACD面积数据不足", "面积比", "力度未", "离开段力度")),
    ("retrace", ("DIF 未回抽", "回抽")),
)


def reason_category(reason: str) -> str:
    text = str(reason or "")
    for cat, prefixes in REASON_RULES:
        for pref in prefixes:
            if pref in text:
                return cat
    return "other"


def load_bars(symbol: str, interval: str, bars: int) -> list[RawBar]:
    path = DATA_DIR / f"{symbol}_{interval}_{bars + 200}.json"
    if not path.exists():
        # 兼容其它命名
        cands = sorted(DATA_DIR.glob(f"{symbol}_{interval}_*.json"))
        if not cands:
            raise SystemExit(f"[prereq_replay] 缺少数据缓存: {path}")
        path = cands[-1]
    data = json.loads(path.read_text())
    out: list[RawBar] = []
    for row in data["bars"]:
        out.append(RawBar(
            symbol=symbol, dt=datetime.fromisoformat(row["dt"]),
            freq=FREQ[interval], open=float(row["o"]), close=float(row["c"]),
            high=float(row["h"]), low=float(row["l"]), vol=float(row["v"]),
            amount=float(row["v"]) * float(row["c"]),
        ))
    return out[:bars] if bars > 0 else out


# ---------------------------------------------------------------- 面积复算
def _area_unique(eng: ChanlunEngine, seg) -> tuple[float, int]:
    """按段内**唯一 dt** 复算同向 MACD 面积（与修复后口径一致）。"""
    eng._ensure_macd()
    macd_map = eng._macd_map or {}
    is_up = str(seg.direction) == "up"
    seen: set = set()
    total = 0.0
    count = 0
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            if bar.dt in seen:
                continue
            seen.add(bar.dt)
            h = macd_map.get(bar.dt)
            if h is None:
                continue
            if (h > 0) if is_up else (h < 0):
                total += abs(h)
                count += 1
    return total, count


def _volume_unique(eng: ChanlunEngine, seg) -> float:
    seen: set = set()
    total = 0.0
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            if bar.dt in seen:
                continue
            seen.add(bar.dt)
            total += float(getattr(bar, "vol", 0.0) or 0.0)
    return total


def _raw_bar_stats(eng: ChanlunEngine, seg) -> tuple[int, int]:
    """(raw_bars 行数, 唯一 dt 数)。"""
    total = 0
    seen: set = set()
    for bi in eng.bi_list[seg.bi_indices[0]:seg.bi_indices[1] + 1]:
        for bar in bi.raw_bars:
            total += 1
            seen.add(bar.dt)
    return total, len(seen)


def area_assertions(eng: ChanlunEngine) -> dict:
    """对全部段做「代码面积 vs 唯一 dt 面积」偏差统计。"""
    checked = 0
    mismatch = 0
    dup_segs = 0
    dup_bars_total = 0
    inflation = []
    vol_mismatch = 0
    for seg in eng.seg_list:
        raw_n, uniq_n = _raw_bar_stats(eng, seg)
        if raw_n != uniq_n:
            dup_segs += 1
            dup_bars_total += raw_n - uniq_n
        code_area, _ = eng._seg_macd_area(seg)
        uniq_area, uniq_cnt = _area_unique(eng, seg)
        checked += 1
        if uniq_cnt and abs(code_area - uniq_area) > max(1e-9, 1e-9 * abs(uniq_area)):
            mismatch += 1
            if uniq_area > 0:
                inflation.append(code_area / uniq_area)
        if abs(eng._seg_volume(seg) - _volume_unique(eng, seg)) > 1e-6:
            vol_mismatch += 1
    inflation.sort()
    return {
        "segs_checked": checked,
        "area_mismatch_segs": mismatch,
        "dup_segs": dup_segs,
        "dup_bars_total": dup_bars_total,
        "volume_mismatch_segs": vol_mismatch,
        "inflation_median": round(statistics.median(inflation), 4) if inflation else 1.0,
        "inflation_max": round(inflation[-1], 4) if inflation else 1.0,
    }


# ---------------------------------------------------------------- legacy 面积
def _install_legacy_area(eng_cls) -> None:
    """把 task-14 修复前的重复累加实现 patch 回引擎（只用于 A/B 量化）。"""
    def _legacy_seg_macd_area(self, seg) -> tuple[float, int]:
        self._ensure_macd_locked()
        assert self._macd_map is not None
        bis = self.bi_list
        i0, i1 = seg.bi_indices
        is_up = str(seg.direction) == "up"
        total = 0.0
        count = 0
        for bi in bis[i0:i1 + 1]:
            for bar in bi.raw_bars:
                h = self._macd_map.get(bar.dt)
                if h is None:
                    continue
                if (h > 0) if is_up else (h < 0):
                    total += abs(h)
                    count += 1
        return total, count

    def _legacy_seg_volume(self, seg) -> float:
        bis = self.bi_list
        i0, i1 = seg.bi_indices
        total = 0.0
        for bi in bis[i0:i1 + 1]:
            for bar in bi.raw_bars:
                total += float(getattr(bar, "vol", 0.0) or 0.0)
        return total

    eng_cls._seg_macd_area = _legacy_seg_macd_area
    eng_cls._seg_volume = _legacy_seg_volume


# ---------------------------------------------------------------- 回放主体
def replay(symbol: str, interval: str, bars_limit: int, warm: int,
           loose: bool, legacy_area: bool, out: Path) -> dict:
    if loose:
        config.TREND_CRITERION = "box"
        config.SEG_SEG_BREAK_USE_GGDD = False
        config.SEG_SEG_REF_ALL_DIRS = False
        for attr in ("TREND_GATE_ENABLED",):
            if hasattr(config, attr):
                setattr(config, attr, False)
        if hasattr(config, "PREREQ_LOOSE_DIV"):
            config.PREREQ_LOOSE_DIV = True
    if legacy_area:
        _install_legacy_area(ChanlunEngine)

    bars = load_bars(symbol, interval, bars_limit)
    if len(bars) <= warm:
        raise SystemExit(f"[prereq_replay] 数据不足: {len(bars)} <= warm {warm}")
    t0 = time.time()
    eng = ChanlunEngine(symbol, interval, bars[:warm])

    per_bar = 432 if interval == "15m" else 27          # 近 4.5 天
    stats = {
        "symbol": symbol, "interval": interval,
        "bars_used": len(bars), "warm": warm,
        "config": {
            "SEG_MODE": getattr(config, "SEG_MODE", "?"),
            "TREND_CRITERION": getattr(config, "TREND_CRITERION", "?"),
            "SEG_SEG_BREAK_USE_GGDD": getattr(config, "SEG_SEG_BREAK_USE_GGDD", "?"),
            "SEG_SEG_REF_ALL_DIRS": getattr(config, "SEG_SEG_REF_ALL_DIRS", "?"),
            "BI_ZS_UPGRADE_AT": getattr(config, "BI_ZS_UPGRADE_AT", None),
            "PREREQ_LOOSE_DIV": getattr(config, "PREREQ_LOOSE_DIV", None),
            "loose": loose, "legacy_area": legacy_area,
            "BI_ENGINE": getattr(config, "BI_ENGINE", "?"),
        },
    }
    counters = {
        "bi_div_bars": 0, "bi_div_events": 0,
        "seg_div_bars": 0, "seg_div_events": 0,
        "seg_div_trend_bars": 0, "seg_div_cons_bars": 0,
        "seg_buy1": 0, "seg_sell1": 0, "seg_buy2": 0, "seg_sell2": 0,
        "seg_buy3": 0, "seg_sell3": 0,
        "bi_buy1": 0, "bi_sell1": 0, "bi_buy2": 0, "bi_sell2": 0,
        "bi_buy3": 0, "bi_sell3": 0,
        "trend_chain_bars": 0, "trend_chain_ge2_bars": 0,
        "bi_div_reasons": {}, "seg_div_reasons": {},
        "area_ratio_flips": 0,
    }
    seg_events: set = set()
    bi_events: set = set()
    prev_bi_active = False
    prev_seg_active = False
    window = {"bars": 0, "bi_div_bars": 0, "seg_div_bars": 0,
              "seg_div_events": 0, "seg_point_events": 0, "bi_point_events": 0,
              "seg_point_types": [], "bi_point_types": []}
    window_seg_keys: set = set()
    window_bi_keys: set = set()

    for k in range(warm, len(bars)):
        if not eng.update(bars[k]):
            continue
        is_window = k >= len(bars) - per_bar
        # 趋势链
        try:
            zss_j = eng._zs_for_judgement()
            _tt, n_same, _mv = eng._detect_level(zss_j)
        except Exception:  # noqa: BLE001
            n_same = 0
        counters["trend_chain_bars"] += 1
        if n_same >= 2:
            counters["trend_chain_ge2_bars"] += 1
        # 笔级背驰
        div = eng.check_divergence()
        if div.has_divergence:
            counters["bi_div_bars"] += 1
            if not prev_bi_active:
                counters["bi_div_events"] += 1
            if is_window:
                window["bi_div_bars"] += 1
            prev_bi_active = True
        else:
            prev_bi_active = False
            cat = reason_category(getattr(div, "message", ""))
            counters["bi_div_reasons"][cat] = counters["bi_div_reasons"].get(cat, 0) + 1
        # 段背驰
        sd = eng.check_segment_divergence()
        prev_seg_was_active = prev_seg_active
        if getattr(sd, "has_divergence", False):
            counters["seg_div_bars"] += 1
            if not prev_seg_active:
                counters["seg_div_events"] += 1
            prev_seg_active = True
            if getattr(sd, "div_level", "") == "trend":
                counters["seg_div_trend_bars"] += 1
            else:
                counters["seg_div_cons_bars"] += 1
            if is_window:
                window["seg_div_bars"] += 1
                if not prev_seg_was_active:
                    window["seg_div_events"] += 1
        else:
            prev_seg_active = False
            cat = reason_category(getattr(sd, "message", ""))
            counters["seg_div_reasons"][cat] = counters["seg_div_reasons"].get(cat, 0) + 1
        # 段级买卖点
        for is_buy in (True, False):
            r = (eng.check_segment_buy_point() if is_buy
                 else eng.check_segment_sell_point())
            if not getattr(r, "has_signal", False):
                continue
            key = (r.point_type, str(getattr(r, "seg_start_dt", "")))
            if key not in seg_events:
                seg_events.add(key)
                counters[r.point_type] = counters.get(r.point_type, 0) + 1
            if is_window and key not in window_seg_keys:
                window_seg_keys.add(key)
                window["seg_point_events"] += 1
                window["seg_point_types"].append(r.point_type)
        # 笔级买卖点（仅观测）
        for is_buy in (True, False):
            r = eng.check_buy_point() if is_buy else eng.check_sell_point()
            if not getattr(r, "has_signal", False):
                continue
            ptype = getattr(r, "buy_type" if is_buy else "sell_type", None)
            key = (ptype, str(getattr(r, "bi_sdt", "")))
            if key not in bi_events:
                bi_events.add(key)
                bkey = f"bi_{ptype}"
                counters[bkey] = counters.get(bkey, 0) + 1
            if is_window and key not in window_bi_keys:
                window_bi_keys.add(key)
                window["bi_point_events"] += 1
                window["bi_point_types"].append(ptype)
        if is_window:
            window["bars"] += 1

    # ---- 终态结构统计 ----
    segs = eng.seg_list
    zss = eng.zs_list
    seg_zss = eng.seg_zs_list
    member_counts = {}
    for z in zss:
        n = len(z.bis)
        member_counts[str(n)] = member_counts.get(str(n), 0) + 1
    # 段点类型分布（用终态重新调用一次，供快照核对）
    stats.update({
        "final": {
            "bi": len(eng.bi_list),
            "zs_raw": len(zss),
            "zs_valid": len(eng.valid_zs_list),
            "seg": len(segs),
            "seg_zs": len(seg_zss),
            "bi_zs_max_members": max((len(z.bis) for z in zss), default=0),
            "bi_zs_ge9": sum(1 for z in zss if len(z.bis) >= 9),
            "bi_zs_member_hist": member_counts,
        },
        "counters": counters,
        "window_4_5d": {
            "bars": window["bars"],
            "bi_div_bars": window["bi_div_bars"],
            "seg_div_bars": window["seg_div_bars"],
            "seg_div_events": window["seg_div_events"],
            "seg_point_events": window["seg_point_events"],
            "bi_point_events": window["bi_point_events"],
            "seg_point_types": window["seg_point_types"],
            "bi_point_types": window["bi_point_types"],
        },
        "area": area_assertions(eng),
        "cost_s": round(time.time() - t0, 1),
    })
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(stats, ensure_ascii=False, indent=1))
    print(json.dumps({k: stats[k] for k in (
        "symbol", "interval", "bars_used", "config", "final",
        "window_4_5d", "area")}, ensure_ascii=False, indent=1))
    print("counters:", json.dumps(
        {k: v for k, v in counters.items() if not k.endswith("_reasons")},
        ensure_ascii=False))
    print("bi_div_reasons:", counters["bi_div_reasons"])
    print("seg_div_reasons:", counters["seg_div_reasons"])
    print(f"[prereq_replay] 写出 {out}（{stats['cost_s']}s）")
    return stats


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="背驰前置修复回放统计")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--interval", default="15m", choices=sorted(FREQ))
    p.add_argument("--bars", type=int, default=0, help="0=全部缓存")
    p.add_argument("--warm", type=int, default=600)
    p.add_argument("--loose", action="store_true", help="应用宽松档组合（仅本进程）")
    p.add_argument("--legacy-area", action="store_true",
                   help="monkeypatch 回修复前的面积实现（A/B 用）")
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    out = Path(args.out) if args.out else (
        ROOT / ".." / "acceptance" / f"prereq-{args.interval}.json")
    replay(args.symbol, args.interval, args.bars, args.warm,
           args.loose, args.legacy_area, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
