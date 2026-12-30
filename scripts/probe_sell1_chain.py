"""审计「连续多个段一卖」：逐个打印 离开段 / 进入段 / 中枢 与力度比。

背景（用户 2026-09-27 报障）：面板上连续出现三个「段一卖」，高点一个比一个低。
用户质疑："没有新的高点为什么重新报一卖"。

一类卖点 = **离开段顶背驰**（`segment_divergence.compute`），形态三条件：
  ① `breakout`  离开段突破中枢（`leave.high > zs.zg`）
  ② `new_extreme` 离开段极值**超越进入段**（`leave.high > enter.high`）
  ③（默认关）DIF 回抽 0 轴
力度：`area_out / area_in < SEG_DIV_AREA_RATIO`（默认 1.0）
其中**进入段** = 「中枢之前紧邻的同向**已确认且非退化**段」（`chanlun_engine.py:1528`）。

⇒ 若进入段选到了更早、更低的那一条，`leave.high > enter.high` 就容易被满足，
   于是高点一个比一个低也能连着报。本脚本就是把每次的 `enter` 打出来看。

用法：
    .venv/Scripts/python.exe scripts/probe_sell1_chain.py BTCUSDT 15m
"""
from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402


def _n(v, spec: str = ".2f", dash: str = "—") -> str:
    """None 安全的数值格式化（f-string 对 None 会抛，实测踩过）。"""
    if v is None:
        return dash
    try:
        return format(float(v), spec)
    except (TypeError, ValueError):
        return dash


def run(sym: str, iv: str) -> int:
    config.SEG_BP_TRIGGER = "segment_formed"
    bars = service.get_bars(sym, iv)
    W = _SEG_REPLAY_WARMUP
    eng = ChanlunEngine(sym, iv, list(bars[:W]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    seen: set = set()
    rows: list[dict] = []
    for i in range(W, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                          # noqa: BLE001
            continue
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                      # noqa: BLE001
                continue
            if not (r is not None and getattr(r, "has_signal", False)):
                continue
            k = (str(r.point_type), str(r.seg_start_dt))
            if k in seen:
                continue
            seen.add(k)
            if str(r.point_type) != "seg_sell1":
                continue
            segs = list(eng.seg_list)
            try:
                d = eng.check_segment_divergence()
            except Exception:                                      # noqa: BLE001
                d = None
            ei = int(getattr(d, "enter_seg_idx", -1)) if d else -1
            li = int(getattr(d, "leave_seg_idx", -1)) if d else -1
            lv = segs[li] if 0 <= li < len(segs) else None
            en = segs[ei] if 0 <= ei < len(segs) else None
            zss = list(getattr(eng, "seg_zs_list", []) or [])
            zs = zss[-1] if zss else None
            _ar = None
            if d is not None:
                try:
                    _ain = float(getattr(d, "area_in", 0) or 0)
                    if _ain > 0:
                        _ar = round(float(getattr(d, "area_out", 0) or 0) / _ain, 3)
                except (TypeError, ValueError):
                    _ar = None
            rows.append(dict(
                t=i, dt=bars[i].dt,
                lv_i=li, lv_hi=(float(lv.high) if lv is not None else None),
                lv_s=lv.start_dt if lv is not None else None,
                lv_conf=(bool(getattr(lv, "confirmed", False)) if lv is not None else None),
                lv_kind=(getattr(lv, "kind", "") if lv is not None else ""),
                en_i=ei, en_hi=(float(en.high) if en is not None else None),
                en_s=en.start_dt if en is not None else None,
                en_gap=(li - ei) if (li >= 0 and ei >= 0) else None,
                zg=(float(zs.zg) if zs is not None else None),
                zd=(float(zs.zd) if zs is not None else None),
                zs_seg=(tuple(zs.seg_indices) if zs is not None else None),
                area_ratio=_ar,
                msg=str(getattr(r, "message", ""))[:100],
            ))

    print(f"===== {sym} {iv}　段一卖 {len(rows)} 个 =====")
    print(f"{'#':>5} {'报出时刻':12} {'离开idx':>7} {'离开高':>10} {'进入idx':>7} "
          f"{'进入高':>10} {'间隔':>4} {'中枢ZG':>10} {'力度比':>6}")
    for x in rows:
        print(f"{x['t']:>5} {x['dt']:%m-%d %H:%M} {x['lv_i']:>7} {_n(x['lv_hi']):>10} "
              f"{x['en_i']:>7} {_n(x['en_hi']):>10} {str(x['en_gap']):>4} "
              f"{_n(x['zg']):>10} {str(x['area_ratio']):>6}")

    print("\n--- 明细：判据逐条 + 进入段是否「紧邻」 ---")
    for x in rows:
        print(f"\n#{x['t']} {x['dt']:%m-%d %H:%M}")
        print(f"   离开段 idx={x['lv_i']} 起点 {x['lv_s']} 高 {_n(x['lv_hi'])} "
              f"conf={x['lv_conf']} kind={x['lv_kind']}")
        print(f"   进入段 idx={x['en_i']} 起点 {x['en_s']} 高 {_n(x['en_hi'])}"
              f"　（与离开段相隔 {x['en_gap']} 条段）")
        print(f"   中枢 seg_indices={x['zs_seg']}　ZG={_n(x['zg'])} ZD={_n(x['zd'])}")
        _hi_ok = (x['lv_hi'] is not None and x['en_hi'] is not None
                  and x['lv_hi'] > x['en_hi'])
        _zg_ok = (x['lv_hi'] is not None and x['zg'] is not None and x['lv_hi'] > x['zg'])
        _ar_ok = x['area_ratio'] is not None and x['area_ratio'] < 1.0
        print(f"   判据① 离开高 > ZG ? {'PASS' if _zg_ok else 'FAIL'}"
              f"　② 离开高 > 进入高 ? {'PASS' if _hi_ok else 'FAIL'}"
              f"　③ 力度比 < 1.0 ? {'PASS' if _ar_ok else 'FAIL'}")
        print(f"   引擎原文：{x['msg']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    a = ap.parse_args()
    return run(a.symbol.upper(), a.interval)


if __name__ == "__main__":
    raise SystemExit(main())
