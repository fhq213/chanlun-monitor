#!/usr/bin/env bash
# 探测币安合约接口是否可用（直接或经代理）
PROXY="${1:-}"
python3 - "$PROXY" <<'PY'
import json, sys, urllib.request
proxy = sys.argv[1].strip() if len(sys.argv) > 1 else ""
h = [urllib.request.ProxyHandler({'http': proxy, 'https': proxy})] if proxy else []
op = urllib.request.build_opener(*h)
def get(u):
    return op.open(urllib.request.Request(u, headers={'User-Agent':'chanlun'}), timeout=20).read()
try:
    print('ping:', get('https://fapi.binance.com/fapi/v1/ping')[:20])
    info=json.loads(get('https://fapi.binance.com/fapi/v1/exchangeInfo'))
    syms={s['symbol'] for s in info.get('symbols',[])}
    print('标的数:', len(syms))
    for s in ('SOXLUSDT','KORUUSDT','BTCUSDT'):
        print(s, '✓' if s in syms else '✗')
except Exception as e:
    print('失败:', type(e).__name__, str(e)[:160])
PY
