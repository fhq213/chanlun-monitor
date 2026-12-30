"""自检：`GET /api/segpoints` 双档契约（尾部秒回 → 后台全量 → 轮询到 full）。

用法：
    .venv/Scripts/python.exe scripts/probe_segpoints_api.py [symbol] [interval] [base_url]

验证点：
  1) 首次请求（冷）在**尾部档成本内**返回：`cost.tail ≤ 5s`，且有 `points`（不是 0）；
  2) 响应带 `tailBars/computeBars/fullPending/cost` 字段；`points` 条数 == `count`；
  3) 轮询（每 3s，最多 90s）直到 `stage == "full"`；**每次轮询的 `count` 都不为 0**
     —— 回归锁：初版 `mode=full` 不重算尾部，新K线使指纹变化后会返回 count=0，
     图上段点会"先消失再出现"；现改为一律保底尾部；
  4) 全量点数 ≥ 尾部点数（全量是尾部超集）；
  5) 再取一次 → `stage == "full"` 且 `dt ≲ 8s`（缓存生效，零回放）；
  6) 打印 kind 分布，确认全部落在 `theme.SIGNAL_LABEL` 的段级六点内。
"""
from __future__ import annotations

import contextlib
import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[3] if len(sys.argv) > 3 else "http://127.0.0.1:8765"


def get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=180) as r:   # noqa: S310
        return json.loads(r.read().decode("utf-8"))


def warm_snapshot(q: str) -> None:
    """热身 K线快照（TTL 15s）：避免把「5 次分页取数」的耗时算进 wall time。"""
    with contextlib.suppress(urllib.error.URLError):
        get(f"{BASE}/api/klines?{q}&limit=5")


def main() -> int:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"
    q = f"symbol={symbol}&interval={interval}"

    print(f"=== 1) 首次请求 ===  {symbol}@{interval}")
    warm_snapshot(q)
    t0 = time.perf_counter()
    d = get(f"{BASE}/api/segpoints?{q}")
    dt = time.perf_counter() - t0
    print(f"  耗时 {dt:.2f}s  stage={d['stage']} count={d['count']} "
          f"broken={d['broken']} fullPending={d['fullPending']}")
    print(f"  tailBars={d['tailBars']} computeBars={d['computeBars']} cost={d['cost']}")
    assert len(d["points"]) == d["count"], "points 与 count 不一致"
    assert d["stage"] in ("tail", "full"), d["stage"]
    assert d["count"] > 0, "尾部档返回 0 点（回放预热根数可能 > 尾部根数）"
    if d["stage"] == "tail" and d["cost"]["tail"] is not None:
        assert d["cost"]["tail"] <= 5.0, f"尾部回放太慢：{d['cost']['tail']}s"
    tail_n = d["count"]

    if d["stage"] != "full":
        print("=== 2) 轮询（每 3s，最多 90s；count 不得掉 0）===")
        full = None
        for i in range(30):
            time.sleep(3)
            f = get(f"{BASE}/api/segpoints?{q}")
            print(f"  [{i + 1:02d}] stage={f['stage']:7s} count={f['count']:3d} "
                  f"running={f['running']} cost.full={f['cost']['full']}")
            assert f["count"] > 0, "轮询期间点数掉到 0（尾部保底失效）"
            if f["stage"] == "full":
                full = f
                break
        assert full is not None, "90s 内未拿到全量（后台回放可能失败）"
        assert full["count"] >= tail_n, "全量点数少于尾部，不合理"
        d = full

    print("=== 3) 缓存复核（再取一次应直接 full）===")
    warm_snapshot(q)
    t0 = time.perf_counter()
    d2 = get(f"{BASE}/api/segpoints?{q}")
    dt2 = time.perf_counter() - t0
    print(f"  耗时 {dt2:.2f}s  stage={d2['stage']} count={d2['count']}")
    assert d2["stage"] == "full", "缓存未生效"
    assert dt2 <= 8.0, f"缓存命中仍慢：{dt2:.2f}s（快照已热身，不该再重算/重取）"

    kinds: dict[str, int] = {}
    for p in d2["points"]:
        kinds[p["kind"]] = kinds.get(p["kind"], 0) + 1
    print(f"=== 4) kind 分布 ===  {dict(sorted(kinds.items()))}")
    print(f"  broken={d2['broken']} / {d2['count']}  段点 {d2['stage']} 档")

    sys.path.insert(0, ".")
    from theme import SIGNAL_LABEL
    bad = [k for k in kinds if not k.startswith("seg_") or k not in SIGNAL_LABEL]
    assert not bad, f"出现非段级 kind：{bad}"

    print("\n全部通过 ✔")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except urllib.error.URLError as exc:
        print(f"无法连接 chartapi（{BASE}）：{exc}")
        raise SystemExit(2) from exc
