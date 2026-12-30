"""S3 验收：**增量 == 全量** + 单根耗时（改造计划 S3-1 ①②）。

判据（两条都要绿）：
    ① **逐条相等**：随机抽 100 个时点，把"逐根喂到第 k 根"的结果与"直接全量重建前 k 根"对比 ——
       NewBar 序列 / 有效分型 / 笔（方向+高低+起止时间）**逐条相等**。
    ② **单根耗时 < 50ms**：逐根 update 的 p50 / p95 / max。

另外还抽 3 个时点做**引擎级**对比（`BI_ENGINE=refined` 的 `bi_list` vs 全量 `build_from_bars`）。

用法：
    .venv/Scripts/python.exe scripts/verify_bi_incremental.py [symbol] [interval] [样本数]
退出码 0 = 全通过。
"""
from __future__ import annotations

import os
import random
import sys
import time

# 见 probe_zs_cmp.py 同款说明：防 Windows GBK 控制台把"通过"变成退出码 1（审查 T-14）。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_here))

from bi_build import build_from_bars  # noqa: E402
from bi_pipeline import BiPipeline  # noqa: E402

_SYM = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
_IV = sys.argv[2] if len(sys.argv) > 2 else "15m"
_NSAMPLE = int(sys.argv[3]) if len(sys.argv) > 3 else 100


# ---------------------------------------------------------------- 指纹
def nb_fp(nb) -> list:
    return [(str(x.dt), round(float(x.high), 8), round(float(x.low), 8), x.n,
             len(x.elements)) for x in nb]


def fx_fp(fxs) -> list:
    return [(f.i, str(f.dt), round(float(f.price), 8), f.kind) for f in fxs]


def bi_fp(bis) -> list:
    return [(str(b.direction), round(float(b.low), 8), round(float(b.high), 8),
             b.sdt, b.edt, b.provisional) for b in bis]


def first_diff(a: list, b: list) -> str:
    if len(a) != len(b):
        n = min(len(a), len(b))
        for i in range(n):
            if a[i] != b[i]:
                return f"长度 {len(a)} vs {len(b)}；首个不同 @{i}：\n      inc {a[i]}\n      full {b[i]}"
        return f"长度 {len(a)} vs {len(b)}（前 {n} 项相同）"
    for i in range(len(a)):
        if a[i] != b[i]:
            return f"首个不同 @{i}：\n      inc {a[i]}\n      full {b[i]}"
    return ""


def main() -> int:
    from chartapi import service
    bars = service.get_bars(_SYM, _IV)
    print(f"=== S3 增量验收 === {_SYM} {_IV}  K线 {len(bars)} 根  抽样 {_NSAMPLE} 个时点")

    rng = random.Random(20260926)          # 固定种子，可复现
    points = sorted(rng.sample(range(60, len(bars) + 1), min(_NSAMPLE, len(bars) - 60)))
    points_set = set(points)

    # ---------------- 逐根喂 + 在抽样点做全量对拍 + 计时 ----------------
    pipe = BiPipeline()
    costs: list[float] = []
    bad: list[str] = []
    for k in range(1, len(bars) + 1):
        prefix = bars[:k]
        t0 = time.perf_counter()
        pipe.feed(prefix)
        dt = time.perf_counter() - t0
        if k > 60:                          # 前 60 根是冷启动，不计时
            costs.append(dt)
        if k not in points_set:
            continue
        fb, fnb, ffx = build_from_bars(prefix)
        for name, a, b in (("NewBar", nb_fp(pipe.nb), nb_fp(fnb)),
                           ("分型", fx_fp(pipe.fxs), fx_fp(ffx)),
                           ("笔", bi_fp(pipe.bis), bi_fp(fb))):
            d = first_diff(a, b)
            if d:
                bad.append(f"@{k} {name} 不一致：{d}")
                break

    print(f"\n[① 逐条相等] 抽样 {len(points)} 点，不一致 {len(bad)} 处")
    for line in bad[:5]:
        print("  ✗", line)

    # ---------------- 性能 ----------------
    costs.sort()
    def p(q):
        return costs[min(len(costs) - 1, int(len(costs) * q))] * 1000
    print(f"\n[② 单根耗时]（逐根 feed，{len(costs)} 次采样）")
    print(f"  p50 {p(0.50):7.2f}ms   p95 {p(0.95):7.2f}ms   p99 {p(0.99):7.2f}ms   max {costs[-1]*1000:7.2f}ms")
    print(f"  管线自证：{pipe.stats}")
    over = [c for c in costs if c * 1000 >= 50]
    print(f"  超 50ms 的次数：{len(over)} / {len(costs)}")

    # ---------------- 引擎级对比 ----------------
    print("\n[③ 引擎级一致性]（BI_ENGINE=refined 的 bi_list vs 全量）")
    from engine_factory import build_engine_from_bars
    eng = build_engine_from_bars(_SYM, _IV, bars)
    eng.set_bi_engine("refined")
    got = bi_fp(list(eng.bi_list))
    want = bi_fp(build_from_bars(bars)[0])
    ok_eng = not first_diff(got, want)
    print(f"  笔 {len(got)} vs 全量 {len(want)} —— {'✅ 逐条一致' if ok_eng else '❌ ' + first_diff(got, want)}")

    ok = (not bad) and (costs[-1] * 1000 < 50) and ok_eng
    print("\n" + ("✅ S3 验收通过：增量 == 全量，且单根 < 50ms" if ok
                  else "❌ S3 验收未通过（见上）"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
