#!/usr/bin/env bash
# =============================================================================
#  构建「缠论监测」独立窗口 APK（WebView 壳 + 常驻状态通知前台服务）
#  不需要 Android Studio / Gradle。
#
#  依赖（apt）：openjdk-17-jdk-headless aapt apksigner zipalign \
#               android-sdk-platform-23 dalvik-exchange
#
#  用法： bash build.sh
#  产出： chanlun-webview.apk（debug 签名，覆盖安装用同一签名）
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$HERE"
OUT="${1:-$HERE/chanlun-webview.apk}"

AJAR="$(find /usr/lib/android-sdk -name android.jar 2>/dev/null | head -1)"
[ -n "$AJAR" ] || { echo "[x] 找不到 android.jar（装 android-sdk-platform-23）" >&2; exit 1; }
for t in javac keytool aapt zipalign apksigner; do
    command -v "$t" >/dev/null 2>&1 || { echo "[x] 缺工具：$t" >&2; exit 1; }
done
DX="$(command -v dx || command -v dalvik-exchange)"
[ -n "$DX" ] || { echo "[x] 缺 dx / dalvik-exchange" >&2; exit 1; }

echo "[1/7] 清理"
rm -rf build "$OUT"
mkdir -p build/classes build/gen

echo "[2/7] aapt 链接资源并生成 R.java"
aapt package -f -M AndroidManifest.xml -S res -I "$AJAR" \
    -J build/gen -F build/unsigned.apk

echo "[3/7] javac（android.jar=$AJAR）"
javac --release 8 -encoding UTF-8 -classpath "$AJAR" -d build/classes \
    $(find src build/gen -name '*.java')

echo "[4/7] dx → classes.dex"
"$DX" --dex --output=build/classes.dex build/classes
[ -f build/classes.dex ] || { echo "[x] classes.dex 生成失败" >&2; exit 1; }

echo "[5/7] 把 classes.dex 打进资源 APK"
( cd build && aapt add unsigned.apk classes.dex >/dev/null )

echo "[6/7] zipalign"
zipalign -f -p 4 build/unsigned.apk build/aligned.apk

echo "[7/7] 签名（debug keystore）"
if [ ! -f debug.keystore ]; then
    keytool -genkeypair -keystore debug.keystore -storepass android -keypass android \
        -alias androiddebugkey -dname "CN=Android Debug,O=Android,C=US" \
        -keyalg RSA -keysize 2048 -validity 10000 >/dev/null 2>&1
fi
apksigner sign --ks debug.keystore --ks-pass pass:android --key-pass pass:android \
    --out "$OUT" build/aligned.apk
apksigner verify --print-certs "$OUT" >/dev/null

echo "✔ 完成：$OUT"
apksigner verify --print-certs "$OUT" | head -3
