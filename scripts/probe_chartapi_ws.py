"""chartapi WebSocket 自检（P3）。

用法（服务已在 127.0.0.1:8765 运行）：
    .venv/Scripts/python.exe scripts/probe_chartapi_ws.py [SYMBOL] [INTERVAL] [WAIT_S]

它会：连 /ws → subscribe → 打印收到的每条消息（subscribed/status/kline/structure），
直到**同时**收到 `kline`(收盘) 与紧随其后的 `structure`（或 kline 后 15s 内无 structure 则只算 kline 通过）。
退出码 0 = 通过，2 = 超时未见收盘K线。

注意：`kline` 只在**K线收盘**时推送，故 15m 周期最长可能要等 15 分钟；
自检建议用 `1m`（最长约 60s）。
"""
from __future__ import annotations

import json
import os
import sys
import time

try:
    from websocket import create_connection  # websocket-client（项目核心依赖）
except ImportError:  # pragma: no cover
    print("需要 websocket-client（项目核心依赖，应先 pip install -r requirements-core.lock）")
    raise SystemExit(3) from None

HOST = os.getenv("CHARTAPI_HOST", "127.0.0.1")
PORT = os.getenv("CHARTAPI_PORT", "8765")
SYMBOL = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
INTERVAL = sys.argv[2] if len(sys.argv) > 2 else "1m"
WAIT_S = float(sys.argv[3]) if len(sys.argv) > 3 else 90.0
# 收到 kline 后再等多久收 structure（后者紧随前者发出）
WAIT_STRUCT_S = 15.0


def main() -> int:
    url = f"ws://{HOST}:{PORT}/ws"
    print(f"[probe] {url}  subscribe {SYMBOL}@{INTERVAL}  (≤{WAIT_S:.0f}s)")
    ws = create_connection(url, timeout=10)
    ws.send(json.dumps({"action": "subscribe", "symbol": SYMBOL, "interval": INTERVAL}))
    t0 = time.time()
    seen_kline = False
    struct_deadline = None
    try:
        while True:
            now = time.time()
            if not seen_kline and now - t0 >= WAIT_S:
                print(f"[probe] 超时（{WAIT_S:.0f}s 内未见收盘K线）")
                return 2
            if seen_kline and now >= struct_deadline:
                print("[probe] OK：收到收盘K线（未在 15s 内见到 structure——"
                      "通常因该 (symbol,interval) 无缓存引擎）")
                return 0

            try:
                ws.settimeout(1.0)
                raw = ws.recv()
            except Exception:
                continue  # 1s 超时轮询，便于检查 deadline
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                print("[probe] 非 JSON:", raw[:120])
                continue
            t = msg.get("type")
            if t == "kline":
                b = msg["bar"]
                print(f"[probe] kline closed={msg.get('closed')} t={b['t']} c={b['c']}")
                if not seen_kline:
                    seen_kline = True
                    struct_deadline = time.time() + WAIT_STRUCT_S
            elif t == "structure":
                print(f"[probe] structure rev={msg.get('rev')}")
                print("[probe] OK：收盘K线 + 结构变更（rev）均已推送")
                return 0
            elif t == "status":
                print(f"[probe] status feed={msg.get('feed')} detail={msg.get('detail')}")
            elif t == "subscribed":
                print(f"[probe] subscribed {msg.get('symbol')}@{msg.get('interval')}")
            else:
                print(f"[probe] {t}: {raw[:120]}")
    finally:
        ws.close()


if __name__ == "__main__":
    raise SystemExit(main())
