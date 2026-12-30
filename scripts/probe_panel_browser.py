"""用 CDP 驱动**真实 Chrome** 实测 Streamlit 面板与内嵌的轻量图表。

## 为什么需要它（为什么不能继续用 `--dump-dom`）
1. **面板页抓不到内容**：Streamlit 是 SPA，页面内容靠一条 WebSocket 会话渲染；
   `--dump-dom` / `--screenshot` 常在会话建立前就快照了 → 只能拿到空壳
   （历史记录：`OUT/p4_panel.png` 就是空壳）。所以 P4「面板内嵌」此前一直标"待人工确认"。
2. **图表在跨端口 iframe 里**：面板是 `127.0.0.1:8501`、图表是 `127.0.0.1:8765`
   —— 端口不同即**跨源**，页面里的 JS 读不到 iframe 的 DOM。
   CDP 的 `Page.createIsolatedWorld(frameId)` 可以**直接进入子框架的执行上下文**，绕过同源限制。

## ⚠️ 两个必须自适应的等待（第一次实测就栽在这）
1. **iframe 很晚才出现**：面板首屏要先把 5000 根K线拉完（本机慢网络实测 **~55s**）才渲染 iframe；
2. **iframe 里的图表还要再加载**：iframe 出现后 `#status` 仍是 `加载 …`，需再等 ~20-30s。

所以本脚本**不用固定 sleep**，而是轮询到"iframe 出现 **且** `#status` 不再是 `…`"。

## 实测项
| # | 检查项 | 判据 |
|---|---|---|
| 1 | 面板启动 | 标题/文案正常，无 Traceback 类异常文本 |
| 2 | 图表已内嵌 | 主文档有 iframe，src 指向 CHARTAPI_URL，尺寸合理 |
| 3 | 图表真的跑起来 | iframe 内 `#status` 被填上且含品种/周期/根数 |
| 4 | 段级买卖点 | iframe 内 `#status` 含 `段点 N`（N>0） |
| 5 | 实时通道 | iframe 内 `#status` 含 `实时已连` |
| 6 | 图层开关（交互） | 取消勾选「段买卖点」+ 重载 → `#dump.signals.held` 下降；勾回恢复 |
| 7 | 主题切换（交互） | 点「深色」→ 图表区域亮度均值显著下降 |
| 8 | 无 JS 错误 | 全程无 `Runtime.exceptionThrown` / error 级日志 |
| 9 | 视觉证据 | 输出面板整页截图 + 图表页日/夜截图 |

用法：`.venv/Scripts/python.exe scripts/probe_panel_browser.py [panel_url] [chartapi_url]`
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import websocket  # websocket-client
from PIL import Image

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "OUT")

_CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]
_PORT = 9333

# 自适应等待上限（秒）
_WAIT_IFRAME = 150.0     # 面板渲染 iframe（首屏要拉 5000 根K线）
_WAIT_CHART = 150.0      # iframe 内图表完成加载（再拉一次数 + 建引擎）
_WAIT_RELOAD = 120.0     # 点「加载」后的重载


# ---------------------------------------------------------------- CDP 客户端
class CDP:
    """极简 CDP 客户端（同步 websocket）：够用即可，不引入额外依赖。"""

    def __init__(self, ws_url: str) -> None:
        self.ws = websocket.create_connection(ws_url, timeout=60,
                                              suppress_origin=True)
        self._id = 0
        self.events: list[dict] = []

    def send(self, method: str, params: dict | None = None,
             session: str | None = None) -> dict:
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.ws.send(json.dumps(msg))
        while True:
            data = json.loads(self.ws.recv())
            if data.get("id") == self._id:
                if "error" in data:
                    raise RuntimeError(f"{method} → {data['error']}")
                return data.get("result", {})
            if data.get("method"):
                self.events.append(data)

    def drain(self, seconds: float = 0.0) -> None:
        """非阻塞收集事件（CDP 的响应与事件共用一条流，必须读干净）。"""
        end = time.time() + seconds
        self.ws.settimeout(0.4)
        try:
            while True:
                try:
                    data = json.loads(self.ws.recv())
                except Exception:                      # noqa: BLE001  超时=读空
                    if time.time() >= end:
                        break
                    continue
                if data.get("method"):
                    self.events.append(data)
        finally:
            self.ws.settimeout(60)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.ws.close()


def _http_json(path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{_PORT}{path}", timeout=10) as r:
        return json.loads(r.read().decode())


# ---------------------------------------------------------------- 启动/驱动
def launch_chrome() -> subprocess.Popen:
    exe = next((p for p in _CHROME_CANDIDATES if os.path.exists(p)), None)
    if exe is None:
        raise SystemExit("找不到 Chrome/Edge")
    prof = tempfile.mkdtemp(prefix="cdp-probe-")      # 放在系统临时目录（沙箱豁免区）
    proc = subprocess.Popen([                              # noqa: S603
        exe, "--headless=new", f"--remote-debugging-port={_PORT}",
        f"--user-data-dir={prof}", "--no-sandbox", "--use-gl=swiftshader",
        "--disable-dev-shm-usage", "--hide-scrollbars",
        "--window-size=1500,1700", "--no-first-run", "--disable-extensions",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            _http_json("/json/version")
            return proc
        except Exception:                                  # noqa: BLE001
            time.sleep(0.5)
    proc.kill()
    raise SystemExit("Chrome 调试端口未就绪")


def open_target(cdp: CDP, url: str) -> str:
    t = cdp.send("Target.createTarget", {"url": url})
    sid = cdp.send("Target.attachToTarget", {"targetId": t["targetId"],
                                             "flatten": True})["sessionId"]
    for m in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
        cdp.send(m, session=sid)
    return sid


def evaluate(cdp: CDP, sid: str, expr: str, ctx: int | None = None):
    p = {"expression": expr, "returnByValue": True, "awaitPromise": True}
    if ctx:
        p["contextId"] = ctx
    r = cdp.send("Runtime.evaluate", p, session=sid)
    if "exceptionDetails" in r:
        raise RuntimeError(f"JS 异常：{r['exceptionDetails'].get('text')}")
    return r.get("result", {}).get("value")


def find_frame(cdp: CDP, sid: str, url_substr: str) -> str | None:
    tree = cdp.send("Page.getFrameTree", session=sid)["frameTree"]

    def walk(node):
        f = node["frame"]
        if url_substr in (f.get("url") or ""):
            return f["id"]
        for ch in node.get("childFrames") or []:
            r = walk(ch)
            if r:
                return r
        return None

    return walk(tree)


def frame_context(cdp: CDP, sid: str, url_substr: str, wait_s: float = 90.0) -> int:
    """进入 URL 含 `url_substr` 的子框架，返回 executionContextId。

    这是本脚本的关键：面板(8512) 与图表(8765) **跨源**，页面 JS 读不到 iframe 的 DOM；
    CDP 用 createIsolatedWorld 直接在子框架里开一个执行上下文，绕过同源限制。

    ⚠️ 必须**轮询等待**（2026-09-27 实测踩过）：面板里的 `<iframe>` 元素**先**出现，
    它的内部导航（→ 8765）**滞后**若干秒；在导航完成前 `Page.getFrameTree` 里
    该子框架的 url 仍是 `about:blank` ⇒ 一次性查找会直接
    `RuntimeError: 未找到 URL 含 '8765' 的子框架`（iframe 明明已经在页面上）。
    与 `wait_for` 同款纪律：**轮询到条件成立，禁止固定 sleep 后断言**。
    """
    deadline = time.time() + wait_s
    fid = None
    while time.time() < deadline:
        fid = find_frame(cdp, sid, url_substr)
        if fid:
            break
        cdp.drain(0.2)
        time.sleep(0.5)
    if not fid:
        raise RuntimeError(
            f"等待 {wait_s:.0f}s 仍未找到 URL 含 {url_substr!r} 的子框架"
            "（iframe 已出现但内部导航未完成，或 src 与预期不符）")
    return cdp.send("Page.createIsolatedWorld",
                    {"frameId": fid, "worldName": "probe",
                     "grantUniveralAccess": False}, session=sid)["executionContextId"]


def wait_for(cdp: CDP, sid: str, expr: str, limit: float,
             ctx: int | None = None, poll: float = 3.0, label: str = "") -> bool:
    """轮询直到表达式为真（或超时）；返回是否成功。"""
    t0 = time.time()
    while time.time() - t0 < limit:
        cdp.drain(0.2)
        try:
            if evaluate(cdp, sid, expr, ctx):
                print(f"    ({label} 就绪，用时 {time.time() - t0:.0f}s)")
                return True
        except Exception:                                   # noqa: BLE001
            pass
        time.sleep(poll)
    print(f"    ({label} 超时 {limit:.0f}s)")
    return False


def shot(cdp: CDP, sid: str, path: str) -> None:
    r = cdp.send("Page.captureScreenshot",
                 {"format": "png", "captureBeyondViewport": True}, session=sid)
    with open(path, "wb") as f:
        f.write(base64.b64decode(r["data"]))


def mean_luma(path: str, box: tuple[int, int, int, int] | None = None) -> float:
    im = Image.open(path).convert("L")
    if box:
        im = im.crop(box)
    px = list(im.getdata())
    return sum(px) / len(px)


def js_errors(cdp: CDP, since: int = 0) -> list[str]:
    out = []
    for e in cdp.events[since:]:
        m = e.get("method")
        if m == "Runtime.exceptionThrown":
            d = e["params"]["exceptionDetails"]
            out.append(f"exception: {d.get('text')} "
                       f"{str(d.get('exception', {}).get('description', ''))[:160]}")
        elif m == "Log.entryAdded":
            en = e["params"]["entry"]
            url = str(en.get("url") or "")
            if en.get("level") == "error" and "favicon" not in url:
                out.append(f"log.error: {en.get('text')} @ {url[:110]}"[:240])
        elif m == "Runtime.consoleAPICalled" and e["params"].get("type") == "error":
            out.append("console.error: " + str(e["params"].get("args"))[:200])
    return out


# ---------------------------------------------------------------- 主流程
def main() -> int:
    panel_url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8501/"
    chart_url = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8765/"
    os.makedirs(OUT_DIR, exist_ok=True)
    fails: list[str] = []

    def ok(m): print(f"  [OK]   {m}")
    def bad(m):
        fails.append(m)
        print(f"  [FAIL] {m}")

    chrome = launch_chrome()
    cdp = CDP(_http_json("/json/version")["webSocketDebuggerUrl"])
    print(f"chrome pid={chrome.pid}  CDP=127.0.0.1:{_PORT}\n")
    try:
        # ============================ 1. 面板页 ============================
        print("=== 1. Streamlit 面板 ===")
        sid = open_target(cdp, panel_url)
        print("  等待面板首屏渲染（含 K线拉取，实测 ~55s）…")
        time.sleep(20)
        ev = lambda e, c=None: evaluate(cdp, sid, e, c)          # noqa: E731

        title = ev("document.title")
        print(f"  title={title!r}")
        ok("面板已渲染") if title else bad("面板标题为空")
        text = ev("document.body.innerText") or ""
        for kw in ("Traceback", "ModuleNotFoundError", "ImportError",
                   "StreamlitAPIException", "AxiosError"):
            if kw in text:
                bad(f"面板出现异常文案「{kw}」")

        found = wait_for(cdp, sid, "document.querySelectorAll('iframe').length > 0",
                         _WAIT_IFRAME, label="iframe 出现")
        if not found:
            bad("面板始终没有图表 iframe（图表区可能未渲染）")
            raise SystemExit(1)

        info = (ev("""[...document.querySelectorAll('iframe')].map(f=>{
            const r=f.getBoundingClientRect();
            return {src:f.src, w:f.clientWidth, h:f.clientHeight,
                    rect:[Math.round(r.x),Math.round(r.y),Math.round(r.width),Math.round(r.height)]};
          })""") or [])[0]
        print(f"  iframe: {json.dumps(info, ensure_ascii=False)}")
        if "8765" in info["src"] and info["w"] > 600 and info["h"] > 300:
            ok(f"图表 iframe 已内嵌（{info['w']}x{info['h']}，src={info['src'][:56]}）")
        else:
            bad(f"iframe 尺寸/src 异常：{info}")

        # 进入 iframe（跨源 → isolated world）
        ctx = frame_context(cdp, sid, "8765")
        ok("已进入 iframe 执行上下文（跨源绕过）")
        print("  等待 iframe 内图表完成加载（#status 不再是 '…'）…")
        got = wait_for(cdp, sid,
                       "(() => { const s=document.getElementById('status');"
                       " return !!s && !s.textContent.includes('…')"
                       " && !s.textContent.startsWith('加载'); })()",
                       _WAIT_CHART, ctx=ctx, label="图表加载完成")
        istatus = ev("document.getElementById('status').textContent", ctx)
        print(f"  iframe #status = {istatus!r}")
        if not got:
            bad("iframe 内图表迟迟未加载完成")
        else:
            ok("图表模块在面板内已运行（#status 已填）")
        for kw in ("段点", "实时已连"):
            (ok if (istatus and kw in istatus) else bad)(f"#status 含「{kw}」")

        seg_n = 0
        if istatus and "段点" in istatus:
            with contextlib.suppress(Exception):
                seg_n = int(istatus.split("段点")[1].strip().split("(")[0].split(" ")[0])
        (ok if seg_n > 0 else bad)(f"段级买卖点已画出：{seg_n} 个")

        chk = ev("""(() => { const o = {}; document.querySelectorAll('input[type=checkbox]')
              .forEach(c => { const l = c.closest('label');
                o[(l ? l.textContent.trim() : c.id)] = c.checked; }); return o; })()""", ctx) or {}
        print(f"  图层勾选：{json.dumps(chk, ensure_ascii=False)}")
        cnv = ev("document.querySelectorAll('canvas').length", ctx)
        (ok if cnv >= 2 else bad)(f"iframe 内 canvas 数 = {cnv}（K线+MACD+图元）")

        shot(cdp, sid, os.path.join(OUT_DIR, "P7_PANEL_full.png"))
        ok("面板整页截图 OUT/P7_PANEL_full.png")

        errs = js_errors(cdp)
        for e in errs[:5]:
            bad(f"面板 JS 错误：{e}")
        if not errs:
            ok("面板 + iframe 全程 0 JS 错误")

        # ============================ 2. 图表页：dump 自证 + 图层开关 ============================
        print("\n=== 2. 图表页 dump 自证 + 图层开关（交互）===")
        sid2 = open_target(cdp, chart_url + "?symbol=BTCUSDT&interval=15m&dump=1")
        ev2 = lambda e: evaluate(cdp, sid2, e)                   # noqa: E731

        def dump() -> dict | None:
            raw = ev2("document.getElementById('dump')?.textContent || ''")
            return json.loads(raw) if raw else None

        got = wait_for(cdp, sid2, "!!document.getElementById('dump')", _WAIT_CHART,
                       label="首帧 dump")
        d0 = dump()
        if not d0:
            bad("未拿到 #dump（?dump=1 未生效或图表未加载完成）")
        else:
            print("  #status =", repr(ev2(
                "document.getElementById('status').textContent")))
            print(f"  layers = {json.dumps(d0['layers'], ensure_ascii=False)}")
            print(f"  signalsSource = {json.dumps(d0['signalsSource'], ensure_ascii=False)}")
            need = ["fx", "bi", "zs", "seg", "segZs", "hlZs", "segDiv",
                    "zones", "windows", "signals"]
            miss = [k for k in need if k not in d0["layers"]]
            (ok if not miss else bad)(f"图层键齐备（{len(need)} 层）"
                                      + (f"，缺 {miss}" if miss else ""))
            sg = d0["layers"]["signals"]
            (ok if sg["held"] == sg["drawn"] and sg["drawn"] > 0
             else bad)(f"信号层投影完整 held={sg['held']} drawn={sg['drawn']}")
            src = d0["signalsSource"]
            (ok if src.get("segpt", 0) > 0
             else bad)(f"段点来源 segpt={src.get('segpt')}（stage={src.get('segptStage')}）"
                       f" / DB 历史 hist={src.get('hist')} / 引擎当下 live={src.get('live')}")

            # ---- 交互：取消勾选「段买卖点」→ 计数应下降 ----
            # ⚠️ **不要点「加载」**：`load()` 会重新应用图层默认值（`setChk("ly-sigseg", vis.signalsSeg)`），
            # 把刚取消的勾选**覆盖回去** → 会误判成"开关不生效"。而 `?dump=1` 自证现在由
            # `applyLayers()` 在每次重绘后刷新（见 frontend/main.js::emitDump），开关点击即可见。
            base = sg["held"]
            ev2("document.getElementById('ly-sigseg').click()")
            time.sleep(2.5)
            d1 = dump()
            if d1:
                after = d1["layers"]["signals"]["held"]
                print(f"  段买卖点：勾选时 signals={base} → 取消后 signals={after}")
                (ok if after < base else bad)(
                    f"「段买卖点」开关生效（{base} → {after}）"
                    if after < base else
                    f"取消勾选后信号数未下降（{base} → {after}）→ 开关可能没生效")
                ev2("document.getElementById('ly-sigseg').click()")
                time.sleep(2.5)
                d2 = dump()
                if d2:
                    back = d2["layers"]["signals"]["held"]
                    (ok if back == base else bad)(
                        f"勾回后恢复：{after} → {back}（基线 {base}）")
            else:
                bad("取消勾选后拿不到 dump")

        # ============================ 3. 主题切换（交互）============================
        print("\n=== 3. 交互：日/夜主题 ===")
        ev2("document.getElementById('theme').click()")
        time.sleep(3)
        shot(cdp, sid2, os.path.join(OUT_DIR, "P7_CHART_dark.png"))
        ev2("document.getElementById('theme').click()")
        time.sleep(3)
        shot(cdp, sid2, os.path.join(OUT_DIR, "P7_CHART_light.png"))
        box = (60, 80, 1400, 780)
        l_light = mean_luma(os.path.join(OUT_DIR, "P7_CHART_light.png"), box)
        l_dark = mean_luma(os.path.join(OUT_DIR, "P7_CHART_dark.png"), box)
        print(f"  图表区亮度均值：浅色 {l_light:.1f} / 深色 {l_dark:.1f}")
        (ok if l_dark < l_light - 40 else bad)(
            f"主题切换生效（{l_light:.1f} → {l_dark:.1f}）"
            if l_dark < l_light - 40 else
            f"主题切换无效（{l_light:.1f} → {l_dark:.1f}）")

        errs2 = js_errors(cdp, since=0)
        for e in errs2[:5]:
            bad(f"图表页 JS 错误：{e}")
        if not errs2:
            ok("图表页全程 0 JS 错误")
    finally:
        cdp.close()
        chrome.kill()

    print("\n" + "=" * 60)
    if fails:
        print(f"结果：{len(fails)} 项未通过")
        for f in fails:
            print("  ✗", f)
        return 1
    print("结果：全部通过 ✔")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:                                  # noqa: BLE001
        print(f"探针异常：{type(exc).__name__}: {exc}")
        raise SystemExit(2) from exc
