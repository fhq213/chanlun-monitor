"""笔引擎双轨「回退演练 + A/B 对照」（改造计划 S1 + S5 + D-5）。

做三件事：
    1. **回退演练**：czsc → refined → czsc，验证切回后结果**逐笔一致**（回退能力可复跑验证）
    2. **A/B 对照**：两种口径下的笔数 / 段数 / 段中枢 / 趋势链差异（回答决策 D-5）
    3. 打印切换耗时（refined 为全量重算，S3 之前是临时方案）

用法：
    .venv/Scripts/python.exe scripts/verify_bi_switch.py [symbol] [interval]
退出码 0 = 回退能力正常。
"""
from __future__ import annotations

import os
import sys
import time

# 见 probe_zs_cmp.py 同款说明：防 Windows GBK 控制台把"通过"变成退出码 1（审查 T-14）。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from engine_factory import build_engine_from_bars  # noqa: E402

_SYM = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
_IV = sys.argv[2] if len(sys.argv) > 2 else "15m"


def fp(bis) -> list:
    return [(str(b.direction), float(b.low), float(b.high), b.sdt, b.edt) for b in bis]


def main() -> int:
    from chartapi import service
    bars = service.get_bars(_SYM, _IV)
    print(f"=== 笔引擎双轨演练 === {_SYM} {_IV}，K线 {len(bars)} 根")
    print(f"部署默认 BI_ENGINE = {config.BI_ENGINE!r}"
          f"（本脚本的**基线固定为 czsc**，与 .env 无关，保证可复现）\n")

    eng = build_engine_from_bars(_SYM, _IV, bars)
    # ⚠️ 基线**显式**设为 czsc：`.env` 是可切换的部署开关（2026-09-26 起为 refined），
    #    若拿"部署默认"当基线，一次改 .env 就会让"回退演练"无故失败 —— 那不是回退能力坏了。
    eng.set_bi_engine("czsc")

    # ---------- 1. czsc 基线 ----------
    t0 = time.perf_counter()
    base_bi = fp(list(eng.bi_list))
    t_czsc = time.perf_counter() - t0
    base_seg = list(eng.seg_list)          # 走引擎真实段路径（含 SEG_MODE=race）
    base_zs = len(eng.seg_zs_list)
    base_bi_zs = len(eng.valid_zs_list)
    print(f"[czsc]    笔 {len(base_bi):>4}  段 {len(base_seg):>3}  "
          f"段中枢 {len(eng.seg_zs_list):>3}  取用耗时 {t_czsc * 1000:.0f}ms")

    # ---------- 2. 切到 refined ----------
    eng.set_bi_engine("refined")           # 切引擎 + 失效依赖笔的缓存
    t0 = time.perf_counter()
    ref_bi = list(eng.bi_list)             # ← 首次调用 = 冷启动全量建管线
    t_ref = time.perf_counter() - t0
    ref_seg = list(eng.seg_list)
    ref_zs = len(eng.seg_zs_list)
    ref_bi_zs = len(eng.valid_zs_list)
    print(f"[refined] 笔 {len(ref_bi):>4}  段 {len(ref_seg):>3}  "
          f"段中枢 {ref_zs:>3}  冷启动全量 {t_ref * 1000:.0f}ms")

    # ---------- 3. 切回 czsc（回退演练） ----------
    eng.set_bi_engine("czsc")              # 切回（回退演练）
    back_bi = fp(list(eng.bi_list))
    back_seg = list(eng.seg_list)
    ok = (back_bi == base_bi) and (len(back_seg) == len(base_seg))
    print(f"[切回czsc] 笔 {len(back_bi):>4}  段 {len(back_seg):>3}   "
          f"与基线逐笔一致：{'✅ 是' if ok else '❌ 否'}")

    # ---------- 4. A/B 差异（决策 D-5 数据） ----------
    print("\n--- A/B 差异（决策 D-5：段系统对笔口径的敏感度）---")
    print(f"  笔数      {len(base_bi):>4} → {len(ref_bi):>4}   "
          f"({(len(ref_bi) / max(1, len(base_bi)) - 1) * 100:+.1f}%)")
    print(f"  段数      {len(base_seg):>4} → {len(ref_seg):>4}   "
          f"({(len(ref_seg) / max(1, len(base_seg)) - 1) * 100:+.1f}%)")
    print(f"  段中枢    {base_zs:>4} → {ref_zs:>4}")
    print(f"  笔中枢    {base_bi_zs:>4} → {ref_bi_zs:>4}  ← S2 自研笔中枢后此项才可控")

    if not ok:
        print("\n❌ 回退演练失败：切回 czsc 后结果与基线不一致")
        return 1

    # ---------- 5. S3 增量实测 ----------
    # ⚠️ **必须放在回退演练之后**：喂新K线会改变K线集合，先喂就会让"与基线逐笔一致"失去意义。
    from datetime import timedelta

    from czsc import RawBar
    eng.set_bi_engine("refined")
    _last = eng.bars[-1]
    t_upd: list[float] = []
    t_get: list[float] = []
    for _k in range(1, 6):
        _bar = RawBar(symbol=_last.symbol, id=_last.id + _k, dt=_last.dt + timedelta(minutes=15 * _k),
                      freq=_last.freq, open=float(_last.close), close=float(_last.close) * (1 + 0.0004 * _k),
                      high=float(_last.close) * (1 + 0.0004 * _k + 0.001),
                      low=float(_last.close) * (1 - 0.001), vol=1.0, amount=1.0)
        _t0 = time.perf_counter()
        eng.update(_bar)                   # 含 czsc analyzer + MACD + **自研笔增量 append**
        t_upd.append(time.perf_counter() - _t0)
        _t0 = time.perf_counter()
        list(eng.bi_list)                  # 已算好，直接取
        t_get.append(time.perf_counter() - _t0)
    _pipe = getattr(eng, "_bi_pipe", None)
    def _med(a):
        return sorted(a)[len(a) // 2] * 1000
    print("\n--- S3 增量（refined）---")
    print(f"  冷启动全量建管线 {t_ref * 1000:6.0f}ms（一次性）")
    print(f"  eng.update()  中位 {_med(t_upd):6.2f}ms  最慢 {max(t_upd) * 1000:6.2f}ms"
          f"   ← 含 czsc analyzer + MACD + 自研笔增量")
    print(f"  取 bi_list    中位 {_med(t_get):6.2f}ms（已算好，纯取用）")
    if _pipe is not None:
        print(f"  管线自证：{_pipe.stats}")
        print(f"  管线已消费 {_pipe.consumed} 根 / 引擎 bars {len(eng.bars)} 根"
              f"（管线自持全历史，与 czsc analyzer 同口径）")

    print("\n✅ 回退演练通过：随时可切回 czsc，且切回后与基线逐笔一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
