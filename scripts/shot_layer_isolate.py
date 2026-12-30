"""图层隔离截图：每次只开一个图层，输出 `OUT/layer_<名>.png`。

用途（回答"图上这条线到底是哪一层的"）：
用户看到某条线时，肉眼无法区分它属于笔 / 段 / 段中枢…… 本脚本用 CDP 把除目标层以外的
复选框**全部取消**，再截图 —— 目标层独有的元素（含它的线宽/颜色/端点圆）就是那一层的产物。

复用 `scripts/probe_panel_browser.py` 里的极小 CDP 客户端（不重复造轮子）。

用法：`.venv/Scripts/python.exe scripts/shot_layer_isolate.py [url] [图层名...]`
      默认 url = http://127.0.0.1:8765/?symbol=BTCUSDT&interval=15m
      图层名可省略（默认全部 11 个）；例：`... bi seg`
"""
from __future__ import annotations

import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from probe_panel_browser import (  # noqa: E402
    CDP,
    OUT_DIR,
    _http_json,
    evaluate,
    launch_chrome,
    open_target,
    shot,
    wait_for,
)

# 复选框 id（与 frontend/index.html 一一对应）
LAYERS: dict[str, str] = {
    "fx": "ly-fx", "bi": "ly-bi", "fbi": "ly-fbi", "zs": "ly-zs", "seg": "ly-seg",
    "segzs": "ly-szs", "hlzs": "ly-hl", "segdiv": "ly-sdiv", "zone": "ly-zone",
    "win": "ly-win", "sigbi": "ly-sigbi", "sigseg": "ly-sigseg",
}


def isolate(cdp: CDP, sid: str, keep: str) -> None:
    """只勾 `keep`，其余全不勾（用 DOM 属性直接改，不触发 change 逐个事件风暴）。"""
    ids = list(LAYERS.values())
    keep_id = f'"{LAYERS[keep]}"'
    ids_arr = "[" + ",".join(f'"{i}"' for i in ids) + "]"
    js = f"""
      (() => {{
        const keep = {keep_id};
        const ids = {ids_arr};
        for (const id of ids) {{
          const el = document.getElementById(id);
          if (el) el.checked = (id === keep);
        }}
        return ids.filter(id => document.getElementById(id)?.checked);
      }})()
    """
    evaluate(cdp, sid, js)
    # 复选框状态是 JS 设定的，需要手动触发一次重绘（改任一个框并派发 change 即可）
    evaluate(cdp, sid, """
      (() => { const el = document.querySelector('input[type=checkbox]');
        el.dispatchEvent(new Event('change', {bubbles: true})); return 'redraw'; })()
    """)


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else \
        "http://127.0.0.1:8765/?symbol=BTCUSDT&interval=15m"
    names = sys.argv[2:] or list(LAYERS)
    unknown = [n for n in names if n not in LAYERS]
    if unknown:
        raise SystemExit(f"未知图层 {unknown}，可选：{list(LAYERS)}")

    os.makedirs(OUT_DIR, exist_ok=True)
    chrome = launch_chrome()
    cdp = CDP(_http_json("/json/version")["webSocketDebuggerUrl"])
    print(f"chrome pid={chrome.pid}\nurl = {url}")
    try:
        sid = open_target(cdp, url)
        ok = wait_for(cdp, sid,
                      "(() => { const s=document.getElementById('status');"
                      " return !!s && !s.textContent.includes('…')"
                      " && !s.textContent.startsWith('加载'); })()",
                      180, label="图表加载完成")
        if not ok:
            print("图表未加载完成，仍然尝试截图")
        print("  #status =", repr(evaluate(
            cdp, sid, "document.getElementById('status').textContent")))
        for n in names:
            isolate(cdp, sid, n)
            time.sleep(1.5)
            out = os.path.join(OUT_DIR, f"layer_{n}.png")
            shot(cdp, sid, out)
            print(f"  saved {out}")
            # 自证：URL 带 ?dump=1 时读前端 emitDump 的计数，回答"这一层到底画上去了没有"
            # （截图只能看出"有没有线"，dump 给出 input/held/drawn/culled 的确切数字）
            if "dump=1" in url:
                try:
                    txt = evaluate(cdp, sid, "(document.getElementById('dump')||{}).textContent || ''")
                    if txt:
                        d = json.loads(txt)
                        k = {"fbi": "fbi", "segzs": "segZs", "hlzs": "hlZs",
                             "segdiv": "segDiv"}.get(n, n)
                        print(f"    dump[{k}] = {d.get('layers', {}).get(k)}")
                except Exception as e:  # noqa: BLE001
                    print(f"    dump 读取失败: {e}")
        # 收尾：恢复默认勾选（重新加载一次页面即可）
        evaluate(cdp, sid, "location.reload(); 'reload'")
    finally:
        cdp.close()
        chrome.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
