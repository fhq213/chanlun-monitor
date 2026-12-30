#!/usr/bin/env bash
# =============================================================================
#  切换「现货 spot」→「币安 USDⓈ-M 合约 futures」，用于监控 SOXLUSDT / KORUUSDT
#  这类 TradFi 永续（它们只在合约市场，不在现货）。
#
#  用法：
#      bash futures_mode.sh                 # 已开全局 VPN（tun 模式），直连 fapi
#      bash futures_mode.sh http://127.0.0.1:7890   # 有本地 HTTP 代理时
#
#  它会：① 检测 fapi/exchangeInfo 是否能取到 SOXLUSDT、KORUUSDT
#        ② 写 .env（MARKET_TYPE=futures / SYMBOL_UNIVERSE=usdt_perp / 可选代理）
#        ③ 重启四进程 ④ 把 SOXLUSDT、KORUUSDT 加入监控（15m）
# =============================================================================
set -uo pipefail

BASE="${CHANLUN_DIR:-/opt/chanlun}"
PROXY="${1:-}"
cd "$BASE" || { echo "找不到 $BASE"; exit 1; }

echo "== 1/4 检测合约端点与品种 =="
python3 - "$PROXY" <<'PY' || exit 2
import json, sys, urllib.request, urllib.error
proxy = sys.argv[1].strip() if len(sys.argv) > 1 else ""
handlers = []
if proxy:
    handlers.append(urllib.request.ProxyHandler({'http': proxy, 'https': proxy}))
opener = urllib.request.build_opener(*handlers)
def get(url, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': 'chanlun-mobile/1.0'})
    return opener.open(req, timeout=timeout).read()
try:
    print('  fapi ping:', get('https://fapi.binance.com/fapi/v1/ping')[:20])
    info = json.loads(get('https://fapi.binance.com/fapi/v1/exchangeInfo'))
    syms = {s['symbol'] for s in info.get('symbols', [])}
    print('  合约标的数:', len(syms))
    for s in ('SOXLUSDT', 'KORUUSDT'):
        print('  ', s, '存在' if s in syms else '★ 不存在')
        if s not in syms:
            sys.exit(3)
except Exception as e:
    print('  连接 fapi.binance.com 失败：', type(e).__name__, str(e)[:160])
    print('  → 国内需先开启全局 VPN / 代理；或把代理地址作为参数传入。')
    sys.exit(2)
PY
rc=$?
[ "$rc" = "0" ] || exit "$rc"

echo "== 2/4 写 .env =="
set_env() {  # key value
    local k="$1" v="$2"
    if grep -qE "^\s*${k}=" "$BASE/.env"; then
        sed -i "s|^\s*${k}=.*|${k}=${v}|" "$BASE/.env"
    else
        printf '\n%s=%s\n' "$k" "$v" >> "$BASE/.env"
    fi
    echo "  $k=$v"
}
set_env MARKET_TYPE futures
set_env SYMBOL_UNIVERSE usdt_perp
set_env BINANCE_FUTURES_REST_URL https://fapi.binance.com
set_env BINANCE_FUTURES_WS_URL wss://fstream.binance.com/ws
if [ -n "$PROXY" ]; then
    set_env HTTP_PROXY "$PROXY"
    set_env HTTPS_PROXY "$PROXY"
else
    set_env HTTP_PROXY ""
    set_env HTTPS_PROXY ""
fi

echo "== 3/4 重启监控/图表/面板 =="
bash "$BASE/mobile/dshgo/ctl.sh" restart || exit 4

echo "== 4/4 加入 SOXLUSDT / KORUUSDT 15m =="
python3 - <<'PY'
import json, time, urllib.request, urllib.error
base = 'http://127.0.0.1:8765'
def post(path, obj):
    req = urllib.request.Request(base + path, data=json.dumps(obj).encode(),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    return json.load(urllib.request.urlopen(req, timeout=30))
for s in ('SOXLUSDT', 'KORUUSDT'):
    try:
        post('/api/m/symbols', {'action': 'add', 'symbol': s, 'interval': '15m'})
        print('  已加入', s, '15m')
    except urllib.error.HTTPError as e:
        print('  加入', s, '失败 HTTP', e.code, e.read().decode()[:120])
    except Exception as e:
        print('  加入', s, '失败', type(e).__name__, str(e)[:100])
time.sleep(6)
try:
    ov = json.load(urllib.request.urlopen(base + '/api/m/overview', timeout=20))
    print('  当前监控:', [(t['symbol'], t['interval']) for t in ov.get('targets', [])])
except Exception as e:
    print('  overview 读取失败', e)
PY

echo
echo "完成。打开手机页/图表确认 SOXLUSDT、KORUUSDT 有 K 线；"
echo "如果 K 线一直为空，多半是代理掉线或该品种当前无成交。"
