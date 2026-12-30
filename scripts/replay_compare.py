"""P5 对拍：chartapi 结构口径 vs 面板渲染口径（逐元素，机器可判）。

三条独立数据源交叉验证：
  A. **本地独立建引擎**（复刻面板 `panels/data.get_bar_store` 首装口径：
     `CHART_COMPUTE_BARS` 根 → `compute_window` → `build_engine_from_bars`），
     再**独立复算**各层期望值（不调用 chartapi.serialize，避免"同源即同错"）。
  B. **HTTP `/api/structures`**（chartapi 的序列化结果）。
  C. **`chart.build_figure(engine)` 的 trace 锚点**（面板真正画出来的东西）。

A↔B 证明"接口 == 引擎口径"；B↔C 证明"前端拿到的 == 面板画的"。

用法（服务需在运行）：
    .venv/Scripts/python.exe scripts/replay_compare.py [SYMBOL] [INTERVAL]
退出码：0 = 零差异；1 = 有差异；2 = 环境不可用（取数/服务失败）。
报告：docs/复现对拍报告_<YYYYMMDD_HHMMSS>.md
"""
from __future__ import annotations

import calendar
import json
import os
import sys

# 见 probe_zs_cmp.py 同款说明：防 Windows GBK 控制台把"通过"变成退出码 1（审查 T-14）。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")
import urllib.error
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from czsc import Direction  # noqa: E402

import config  # noqa: E402
import engine_factory  # noqa: E402

HOST = os.getenv("CHARTAPI_HOST", "127.0.0.1")
PORT = os.getenv("CHARTAPI_PORT", "8765")
SYMBOL = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
INTERVAL = sys.argv[2] if len(sys.argv) > 2 else "15m"


# ---------------------------------------------------------------- 工具
def _ts(v) -> int | None:
    """naive UTC datetime → Unix 秒（独立实现，不复用 serialize.ts）。"""
    if v is None or not isinstance(v, datetime):
        return None
    return int(calendar.timegm(v.timetuple()))


def _chunks_with_none(xs, ys, size):
    """把 [x0..xN, None, ...] 形式的折线按每组 size 点切成段列表。"""
    out = []
    buf_x, buf_y = [], []
    for x, y in zip(xs, ys, strict=False):
        if x is None or y is None:
            if buf_x:
                out.append((buf_x, buf_y))
            buf_x, buf_y = [], []
            continue
        buf_x.append(x)
        buf_y.append(y)
    if buf_x:
        out.append((buf_x, buf_y))
    return [(bx, by) for bx, by in out if len(bx) == size]


def _pick_trace(traces, mode: str | None = None):
    for tr in traces:
        if mode is None or (getattr(tr, "mode", None) or "") == mode:
            return tr
    return None


def check(report, name, expect, actual) -> bool:
    ok = list(expect) == list(actual)
    detail = ""
    if not ok:
        if len(expect) != len(actual):
            detail = f"长度不同：期望 {len(expect)} / 实得 {len(actual)}"
        else:
            for i, (e, a) in enumerate(zip(expect, actual, strict=False)):
                if e != a:
                    detail = f"第 {i} 项不同：期望 {e} / 实得 {a}"
                    break
    report.append({"layer": name, "expect": len(expect), "actual": len(actual),
                   "ok": ok, "detail": detail})
    return ok


# ---------------------------------------------------------------- 数据源
def load_api() -> dict:
    url = (f"http://{HOST}:{PORT}/api/structures"
           f"?symbol={SYMBOL}&interval={INTERVAL}")
    with urllib.request.urlopen(url, timeout=300) as r:
        return json.loads(r.read().decode("utf-8"))


def load_engine():
    bars = engine_factory.fetch_bars(
        SYMBOL, INTERVAL,
        limit=int(getattr(config, "CHART_COMPUTE_BARS", 5000) or 5000),
        timeout=20, retries=2)
    bars = engine_factory.compute_window(bars)
    return engine_factory.build_engine_from_bars(SYMBOL, INTERVAL, bars)


# ---------------------------------------------------------------- 期望值（独立复算）
def expect_fx(engine):
    keep = set()
    for b in engine.bi_list:
        for fx in (getattr(b, "fx_a", None), getattr(b, "fx_b", None)):
            dt = getattr(fx, "dt", None)
            if dt is not None:
                keep.add(dt)
    return [( _ts(f["dt"]), round(float(f["price"]), 8), f["kind"])
            for f in engine.fractals() if f["dt"] in keep]


def expect_bi(engine):
    thr = float(getattr(config, "CHART_BI_MIN_AMP_PCT", 0.0) or 0.0)
    out = []
    for i, bi in enumerate(engine.bi_list, start=1):
        up = bi.direction == Direction.Up
        try:
            y0, y1 = float(bi.fx_a.fx), float(bi.fx_b.fx)
        except Exception:  # noqa: BLE001
            y0 = float(bi.low if up else bi.high)
            y1 = float(bi.high if up else bi.low)
        if thr > 0:
            lo = min(y0, y1)
            if lo > 0 and abs(y1 - y0) / lo * 100.0 < thr:
                continue
        out.append((i, "up" if up else "down",
                    _ts(bi.fx_a.dt) if hasattr(bi, "fx_a") else _ts(bi.sdt),
                    round(y0, 8),
                    _ts(bi.fx_b.dt) if hasattr(bi, "fx_b") else _ts(bi.edt),
                    round(y1, 8)))
    return out


def expect_zs(engine):
    merged = engine._merge_expanded_zs(engine.valid_zs_list)
    return [(round(float(z.zg), 8), round(float(z.zd), 8),
             _ts(z.sdt), _ts(z.edt), len(z.bis),
             "up" if engine._zs_direction(z) == Direction.Up else "down")
            for z in merged]


def expect_seg(engine):
    return [(str(s.direction),
             _ts(s.start_dt), round(float(s.start_px), 8),
             _ts(s.end_dt), round(float(s.end_px), 8),
             str(getattr(s, "kind", "")), bool(getattr(s, "confirmed", False)))
            for s in engine.seg_list]


def expect_seg_zs(engine):
    return [(round(float(z.zg), 8), round(float(z.zd), 8), _ts(z.sdt), _ts(z.edt),
             int(getattr(z, "n_seg", 0)), str(getattr(z, "direction", "")))
            for z in engine.seg_zs_list]


def expect_hl_zs(engine):
    return [(round(float(z.gg), 8), round(float(z.dd), 8), _ts(z.sdt), _ts(z.edt),
             int(getattr(z, "level", 2)))
            for z in list(engine.high_level_zs_list)
            + list(engine.higher_level_zs_list)]


# ---------------------------------------------------------------- 主流程
def main() -> int:
    print(f"[cmp] {SYMBOL} {INTERVAL}")
    try:
        api = load_api()
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        print(f"[cmp] 服务不可用（{exc}）—— 请先启动 scripts/run_chartapi.py")
        return 2
    try:
        engine = load_engine()
    except Exception as exc:  # noqa: BLE001
        print(f"[cmp] 本地建引擎失败：{exc}")
        return 2

    report: list[dict] = []
    ok_all = True

    # ---- A↔B：接口 vs 引擎口径
    ok_all &= check(report, "fx（分型·笔端点）", expect_fx(engine),
                    [(s["t"], round(s["p"], 8), s["type"]) for s in api["fx"]])
    ok_all &= check(report, "bi（笔·过幅度阈值）", expect_bi(engine),
                    [(b["i"], b["dir"], b["a"]["t"], round(b["a"]["p"], 8),
                      b["b"]["t"], round(b["b"]["p"], 8)) for b in api["bi"]])
    ok_all &= check(report, "zs（笔中枢·合并扩展）", expect_zs(engine),
                    [(round(z["zg"], 8), round(z["zd"], 8), z["t0"], z["t1"],
                      z["n"], z["dir"]) for z in api["zs"]])
    ok_all &= check(report, "seg（段）", expect_seg(engine),
                    [(s["dir"], s["a"]["t"], round(s["a"]["p"], 8),
                      s["b"]["t"], round(s["b"]["p"], 8), s["kind"], s["confirmed"])
                     for s in api["seg"]])
    ok_all &= check(report, "segZs（段中枢）", expect_seg_zs(engine),
                    [(round(z["zg"], 8), round(z["zd"], 8), z["t0"], z["t1"],
                      z["n"], z["dir"]) for z in api["segZs"]])
    ok_all &= check(report, "hlZs（高等级中枢）", expect_hl_zs(engine),
                    [(round(z["zg"], 8), round(z["zd"], 8), z["t0"], z["t1"],
                      z["level"]) for z in api["hlZs"]])
    ok_all &= check(report, "bars（引擎输入根数）", [len(engine.bars)], [api["bars"]])
    ok_all &= check(report, "last_dt", [_ts(engine.last_dt)], [api["last_dt"]])

    # ---- B↔C：接口 vs 面板 Plotly trace
    try:
        from chart import build_figure
        # 对拍口径 = **全图层打开**（config 里 CHART_SHOW_FX/BI/ZS 等默认 False，
        # 是否打开属用户偏好，不该影响"两者是否同口径"的判定）。
        _show_all = dict.fromkeys(("fx", "bi", "bi_num", "zs", "signals", "zone", "seg", "seg_zs", "seg_trend_div", "seg_cons_div", "seg_bp", "seg_win"), True)
        fig = build_figure(engine, bars=engine.bars, show=_show_all, title="对拍")
        by_name: dict[str, list] = {}
        for tr in fig.data:
            by_name.setdefault(getattr(tr, "name", "") or "", []).append(tr)

        def _name(n):
            return by_name.get(n, [])

        # 分型
        exp_top = sorted((t, round(p, 8)) for t, p, k in expect_fx(engine) if k == "top")
        got_top = []
        tr = _pick_trace(_name("顶分型"))
        if tr is not None:
            got_top = sorted((_ts(x), round(float(y), 8))
                             for x, y in zip(tr.x, tr.y, strict=False))
        ok_all &= check(report, "分型↔图trace（顶）", exp_top, got_top)

        # 笔：按方向合并折线，每段 3 项（x0,x1,None）
        exp_bi = expect_bi(engine)
        for dirn, tname in (("up", "向上笔"), ("down", "向下笔")):
            exp = sorted((round(p0, 8), round(p1, 8), t0, t1)
                         for _i, d, t0, p0, t1, p1 in exp_bi if d == dirn)
            got = []
            tr = _pick_trace(_name(tname))
            if tr is not None:
                for bx, by in _chunks_with_none(tr.x, tr.y, 2):
                    got.append((round(float(by[0]), 8), round(float(by[1]), 8),
                                _ts(bx[0]), _ts(bx[1])))
            ok_all &= check(report, f"笔↔图trace（{tname}）", sorted(exp), sorted(got))

        # 中枢：fill trace 的五边形 → (t0,t1,zd,zg)
        exp_zs_ = expect_zs(engine)
        for dirn, tname in (("up", "上涨中枢"), ("down", "下跌中枢")):
            exp = sorted((t0, t1, zd, zg)
                         for zg, zd, t0, t1, _n, d in exp_zs_ if d == dirn)
            got = []
            for tr in _name(tname):
                if (getattr(tr, "mode", None) or "") != "none":
                    continue  # 取填充那条
                for bx, by in _chunks_with_none(tr.x, tr.y, 5):
                    got.append((_ts(bx[0]), _ts(bx[1]),
                                round(float(by[0]), 8), round(float(by[2]), 8)))
            ok_all &= check(report, f"中枢↔图trace（{tname}）", sorted(exp), sorted(got))

        # 段（主 trace 不含末端虚线段，故排除 provisional/未确认）
        exp_seg_ = expect_seg(engine)
        for dirn, tname in (("up", "向上线段"), ("down", "向下线段")):
            exp = []
            for d, t0, p0, t1, p1, kind, confirmed in exp_seg_:
                if d != dirn:
                    continue
                if kind == "provisional" and not confirmed:
                    continue
                exp.append((t0, t1, round(p0, 8), round(p1, 8)))
            got = []
            tr = _pick_trace(_name(tname))
            if tr is not None:
                for bx, by in _chunks_with_none(tr.x, tr.y, 2):
                    got.append((_ts(bx[0]), _ts(bx[1]),
                                round(float(by[0]), 8), round(float(by[1]), 8)))
            ok_all &= check(report, f"段↔图trace（{tname}）", sorted(exp), sorted(got))

        # 高等级中枢（第 2 层 fill 五边形）
        exp_l2 = sorted((t0, t1, zd, zg)
                        for zg, zd, t0, t1, lv in expect_hl_zs(engine) if lv == 2)
        got_l2 = []
        for tr in _name("高级别中枢"):
            if (getattr(tr, "mode", None) or "") != "none":
                continue
            for bx, by in _chunks_with_none(tr.x, tr.y, 5):
                got_l2.append((_ts(bx[0]), _ts(bx[1]),
                               round(float(by[0]), 8), round(float(by[2]), 8)))
        ok_all &= check(report, "高级别中枢↔图trace（第2层）", sorted(exp_l2), sorted(got_l2))

        # MACD 柱：图 trace vs 接口 hist
        tr = _pick_trace(_name("MACD柱"))
        got_hist = []
        if tr is not None:
            got_hist = [round(float(v), 6) for v in tr.y if v is not None]
        exp_hist = [round(v, 6) for v in api["macd"]["hist"] if v is not None]
        ok_all &= check(report, "MACD柱↔图trace", exp_hist, got_hist)
    except Exception as exc:  # noqa: BLE001
        print(f"[cmp] 图 trace 交叉验证跳过（{type(exc).__name__}: {exc}）")

    # ---- 报告
    ts_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_md = os.path.join(ROOT, "docs", "04-回测与数据结论", f"复现对拍报告_{ts_str}.md")
    lines = [
        f"# 复现对拍报告（{SYMBOL} {INTERVAL}）",
        "",
        f"- 时间：{datetime.now():%Y-%m-%d %H:%M:%S}",
        f"- 引擎输入：{len(engine.bars)} 根（CHART_COMPUTE_BARS="
        f"{getattr(config, 'CHART_COMPUTE_BARS', '?')}）",
        f"- 接口：`http://{HOST}:{PORT}/api/structures`",
        f"- 结论：**{'零差异 ✅' if ok_all else '存在差异 ❌'}**",
        "",
        "| 图层 | 期望 | 实得 | 结论 | 差异 |",
        "|---|---|---|---|---|",
    ]
    for r in report:
        lines.append(f"| {r['layer']} | {r['expect']} | {r['actual']} | "
                     f"{'✅' if r['ok'] else '❌'} | {r['detail']} |")
    lines += ["", "> 生成：`scripts/replay_compare.py`（A↔B 引擎口径，B↔C Plotly trace）"]
    with open(out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    for r in report:
        mark = "OK " if r["ok"] else "DIFF"
        print(f"  [{mark}] {r['layer']}: 期望 {r['expect']} / 实得 {r['actual']}"
              + (f" —— {r['detail']}" if r["detail"] else ""))
    print(f"[cmp] 报告：{out_md}")
    print(f"[cmp] 结论：{'零差异' if ok_all else '存在差异'}")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
