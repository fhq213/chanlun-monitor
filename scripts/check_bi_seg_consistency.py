"""笔 / 段结构一致性体检（只读，不改任何东西）。

回答两类问题：
  1. **笔本身有没有画错**：方向是否严格交替、端点是否首尾相接、方向与价格方向是否自洽。
  2. **笔→段是否合规**：`segment.py` 的判定红线是「每段 ≥3 笔、笔数奇数」，
     但允许 `provisional`（活段，笔数可暂为偶数）。本脚本按段逐一核对，
     把"不足 3 笔"的段按 **provisional / 已定型** 分开统计 ——
     前者是设计允许的，后者才是需要看的问题。

用法：
    .venv/Scripts/python.exe scripts/check_bi_seg_consistency.py [symbol] [interval]
    （默认走 chartapi 的 /api/structures，需服务在跑）
"""
from __future__ import annotations

import json
import os
import statistics  # noqa: F401  （保留给未来统计用）
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

BASE = "http://127.0.0.1:8765"


def main() -> int:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"
    url = f"{BASE}/api/structures?symbol={symbol}&interval={interval}"
    d = json.loads(urllib.request.urlopen(url, timeout=180).read())   # noqa: S310
    bi, seg = d["bi"], d["seg"]
    print(f"=== {symbol} {interval} ===  笔={len(bi)}  段={len(seg)}  "
          f"段中枢={len(d['segZs'])}  高级别中枢={len(d['hlZs'])}")

    # ---------- 1. 笔自检 ----------
    print("\n--- 1) 笔自检 ---")
    problems: list[str] = []
    for k in range(1, len(bi)):
        if bi[k]["dir"] == bi[k - 1]["dir"]:
            problems.append(f"#{bi[k]['i']} 与前一笔同向")
        if (bi[k]["a"]["t"], bi[k]["a"]["p"]) != (bi[k - 1]["b"]["t"],
                                                  bi[k - 1]["b"]["p"]):
            problems.append(f"#{bi[k]['i']} 起点 != 前一笔终点")
    for x in bi:
        up = x["dir"] == "up"
        if up != (x["b"]["p"] > x["a"]["p"]):
            problems.append(f"#{x['i']} 方向与价格方向不自洽")
    print("  交替/接续/自洽:", "全部通过 ✔" if not problems else problems[:8])

    # ---------- 2. 笔 → 段 ----------
    # ⚠️ **必须用引擎自己的 `Segment.bi_indices`（闭区间）**，不要用 API 的
    # 「(时间,价格) → 笔序号」反查：① 相邻笔共享端点（前一笔记终点 == 后一笔起点），
    # 单张字典会被后写覆盖；② 价格可能重复。实测这两种坑会把「段笔数」整体算错，
    # 曾把 84 个**全部合规**的段误报成「14 段只有 1 笔 + 70 段笔数为偶」。
    print("\n--- 2) 段由笔构成（引擎权威字段 bi_indices）---")
    from collections import Counter

    from chartapi import service
    eng = service.get_engine(symbol, interval)
    segs = list(eng.seg_list)
    bis = list(eng.bi_list)
    dist: Counter = Counter()
    rows = []
    for j, s in enumerate(segs, start=1):
        i0, i1 = s.bi_indices
        n = i1 - i0 + 1
        dist[n] += 1
        rows.append({"no": j, "nbi": n, "kind": s.kind,
                     "dir": s.direction, "prov": s.kind == "provisional",
                     "inc": (i1 - i0) % 2 == 0,      # 笔数奇数 ⇔ 下标差为偶
                     "i0": i0, "i1": i1,
                     "a": float(s.start_px), "b": float(s.end_px)})
    print(f"  引擎段数 = {len(rows)}（API 段数 = {len(seg)}，应一致）")
    print("  段笔数分布:", dict(sorted(dist.items())))
    off = [r for r in rows if r["i1"] >= len(bis) or r["i0"] < 0]
    print("  成员笔下标越界:", "无" if not off else [r["no"] for r in off])

    print("\n--- 3) 合规性（红线：每段 ≥3 笔且为奇数；provisional 允许偶数）---")
    short_prov = [r for r in rows if r["nbi"] < 3 and r["prov"]]
    short_formal = [r for r in rows if r["nbi"] < 3 and not r["prov"]]
    even_formal = [r for r in rows if r["nbi"] >= 3 and not r["prov"] and not r["inc"]]
    print(f"  <3 笔但 provisional（设计允许）: {len(short_prov)}")
    print(f"  <3 笔且**已定型**（违规）: {len(short_formal)}")
    for r in short_formal[:10]:
        print(f"     第{r['no']}/{len(rows)}段 {r['nbi']}笔 kind={r['kind']} "
              f"{r['dir']} {r['a']:.0f}->{r['b']:.0f}")
    print(f"  ≥3 笔但为偶数且已定型（违规）: {len(even_formal)}")
    for r in even_formal[:10]:
        print(f"     第{r['no']}/{len(rows)}段 {r['nbi']}笔 kind={r['kind']}")

    bad = len(short_formal) + len(even_formal) + len(off)
    print("\n结论:", "段划分符合红线 ✔" if bad == 0 else f"有 {bad} 个已定型段不符合红线，需排查")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
