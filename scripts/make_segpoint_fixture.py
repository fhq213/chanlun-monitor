"""生成段点回放测试夹具：从当前K线快照截取尾部 N 根，落成 binance 格式 JSON。

为什么需要它：`_replay_seg_point_history` 有 **500 根预热**（`_SEG_REPLAY_WARMUP`），
而仓库现有夹具最长只有 499 根（`klines_1h_fold.json`）→ 回放会直接早退返回空，
无法验证"面板结果 == chartapi 结果"。故固化一份 ≥1600 根的夹具，让
`tests/test_chartapi_segpoints.py` 完全离线可跑。

用法（**需要网络**，只跑一次生成夹具；测试本身不再联网）：
    .venv/Scripts/python.exe scripts/make_segpoint_fixture.py [symbol] [interval] [n]
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, ".")

_TARGET = os.path.join("tests", "fixtures", "klines_15m_1600.json")


def main() -> int:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1600

    from chartapi import serialize, service
    bars = service.get_bars(symbol, interval)
    sel = bars[-n:]
    # ⚠️ 必须是**币安原始 12 字段**格式：`convert_to_raw_bars` 会读 k[7]（成交额），
    # 只有 6 字段会整批 IndexError 被跳过（实测踩过：夹具 1600 根全被判为畸形行）。
    rows = []
    for i, b in enumerate(sel):
        t_ms = serialize.ts(b.dt) * 1000
        step_ms = (serialize.ts(sel[i + 1].dt) - serialize.ts(b.dt)) * 1000 \
            if i + 1 < len(sel) else 0
        rows.append([
            t_ms,
            f"{float(b.open):.8f}", f"{float(b.high):.8f}",
            f"{float(b.low):.8f}", f"{float(b.close):.8f}",
            f"{float(b.vol):.8f}",
            t_ms + max(step_ms, 1) - 1,                       # k[6] 收盘时间
            f"{float(getattr(b, 'amount', 0.0) or 0.0):.8f}",  # k[7] 成交额
            "0", "0", "0", "0",                               # k[8..11] 本回放用不到
        ])
    with open(_TARGET, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)
    print(f"写入 {_TARGET}：{len(rows)} 根 "
          f"（{sel[0].dt} → {sel[-1].dt}，{symbol} {interval}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
