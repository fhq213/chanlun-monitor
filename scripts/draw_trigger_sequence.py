"""**四联过程图**：一个段点从「虚线段诞生 → 新档报点 → 旧档报点 → 段走完」的全过程。

为什么重写（第一版用户反馈"看不懂"）：
  · 第一版把四幅画成四张"快照"，但没有任何东西说明**它们之间发生了什么变化**——
    图上只有 K 线在不同长度上截断，读者得自己比对。本版加了：
      ① 顶部**时间轴条**：四个时刻一次摆开，并高亮"旧档白等 N 根"的区间；
      ② 每幅一个**"此刻"竖线 + 右侧灰底**，明确"右边还没发生"；
      ③ 幅①只画**结构**（成员笔 + 段线），幅②才画**判据**（中枢/进入段/引擎原文），
         解决 t1≡t2（同根）时两幅看起来一模一样的问题 —— 差别在"看什么"，不是"看多少"；
      ④ 幅③把**触发要素（反向笔）**单独标出，并把"干等区间"涂成橙色带。
  工程上的改动：
      · 快照改为**字段级不可变拷贝**（`_S/_B/_R`）—— 引擎的 Segment/Bi 是原地改的，
        浅拷贝到回放结束会变成"最终状态"，那样画的就不是过程而是结果；
      · 自带渲染器（不再借用 `draw_seg_point_case` 的 W/H 全局），画布 1000×约1260。

四幅（自上而下）：
  ① **虚线段诞生**：锚定段首次出现在 `seg_list`（= n 笔重叠成段）　`confirmed=False`
  ② **新档报点**（`segment_formed`）：段一成型 + 判据成立 ⇒ 当刻报点
     实测 ② 与 ① **同一根**（多品种采样 t2−t1=0）—— 这正是"段成型即报"的定义
  ③ **旧档报点**（`reversed_bi`）：触发要素 = **反向笔走完**（末笔方向与锚定段相反）
  ④ **该段走完后**：全景 + 买卖点标记位置

用法：
    .venv/Scripts/python.exe scripts/draw_trigger_sequence.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/draw_trigger_sequence.py ETHUSDT 1h --at "09-19 01:00"
    .venv/Scripts/python.exe scripts/draw_trigger_sequence.py --batch BTCUSDT:15m ETHUSDT:1h SOLUSDT:4h
输出 `OUT/seq4_<SYM>_<IV>.svg|png`
"""
from __future__ import annotations

import argparse
import contextlib
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from probe_seg_point import _CN, _detail  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402
from segment import _bi_dir_up  # noqa: E402

# ---------------------------------------------------------------- 画布
W = 1000
PL, PR = 78, 950                  # 绘图区左右
PANEL_H = 300                     # 每幅总高
HEAD = 94                         # 幅内标题带（标题 + 最多 3 行说明）
PAD_B = 26                        # 幅内底部（时间刻度）留白
TOPBAND = 50                      # 页头（若同段有多类型产出，会多占一行）
TL_H = 100                        # 时间轴条（4 行标注：①② / ② / ③ / 白等）

PAL = {"up": "#A32D2D", "down": "#0F6E56", "ink": "#2C2C2A", "mut": "#5F5E5A",
       "line": "#B4B2A9", "bi": "#BDB8EE", "bi_hi": "#5A4FC4", "seg_oth": "#CFCDC4",
       "seg": "#2C2C2A", "zs": "#1F6FB2", "new": "#0F6E56", "old": "#C1631B",
       "enter": "#B08A1E", "wait": "#F7E9DA", "fut": "#F5F4F0"}

DEBUG = False                     # --debug：打印四幅所依据的原始字段，便于核对图有没有画错

# 每幅一个"落到视野外的判据要素"堆叠计数：这些注释统一排在绘图区左上，
# 逐条下移 13px —— 否则它们会和贴着下沿的中枢沿标签叠在一起（实测：ZD 压在 ZG 上）。
_OFF_STACK: list[int] = []


# ================================================================ 不可变快照
class _B:
    __slots__ = ("sdt", "edt", "high", "low", "up")


class _S:
    __slots__ = ("direction", "start_dt", "end_dt", "start_px", "end_px",
                 "confirmed", "kind", "low", "high", "bi_indices", "end_fx_dt")


class _Z:
    __slots__ = ("zd", "zg", "seg_indices", "n_seg")


class _R:
    __slots__ = ("has_signal", "is_buy", "point_type", "signal_price", "message",
                 "ratio", "seg_idx", "seg_start_dt", "level", "confidence",
                 "provisional")


def _copy_bi(b) -> _B:
    o = _B()
    o.sdt, o.edt = b.sdt, b.edt
    o.high, o.low = float(b.high), float(b.low)
    o.up = _bi_dir_up(b)
    return o


def _copy_seg(s) -> _S:
    o = _S()
    o.direction = s.direction
    o.start_dt, o.end_dt = s.start_dt, s.end_dt
    o.start_px, o.end_px = float(s.start_px), float(s.end_px)
    o.confirmed = bool(getattr(s, "confirmed", False))
    o.kind = str(getattr(s, "kind", ""))
    o.low, o.high = float(s.low), float(s.high)
    o.bi_indices = tuple(s.bi_indices)
    # 段的**结束时刻**（末笔终点分型，= 报出那根）。旧对象没有该字段时回退 `end_dt`。
    o.end_fx_dt = getattr(s, "end_fx_dt", None) or s.end_dt
    return o


def _copy_zs(z) -> _Z:
    o = _Z()
    o.zd, o.zg = float(z.zd), float(z.zg)
    o.seg_indices = tuple(z.seg_indices)
    o.n_seg = int(getattr(z, "n_seg", 0) or 0)
    return o


def _copy_res(r, is_buy: bool) -> _R | None:
    if r is None:
        return None
    o = _R()
    o.has_signal = bool(getattr(r, "has_signal", False))
    o.is_buy = is_buy
    o.point_type = str(getattr(r, "point_type", "") or "")
    o.signal_price = float(getattr(r, "signal_price", 0) or 0)
    o.message = str(getattr(r, "message", "") or "")
    o.ratio = getattr(r, "ratio", None)
    o.seg_idx = int(getattr(r, "seg_idx", -1))
    o.seg_start_dt = getattr(r, "seg_start_dt", None)
    o.level = str(getattr(r, "level", "") or "")
    o.confidence = getattr(r, "confidence", None)
    o.provisional = bool(getattr(r, "provisional", False))
    return o


def _snap(eng, side: str) -> dict:
    chk = eng.check_segment_buy_point if side == "buy" else eng.check_segment_sell_point
    try:
        r = chk()
    except Exception:                                                 # noqa: BLE001
        r = None
    return dict(segs=[_copy_seg(s) for s in eng.seg_list],
                bis=[_copy_bi(b) for b in eng.bi_list],
                zss=[_copy_zs(z) for z in eng.seg_zs_list],
                res=_copy_res(r, side == "buy"))


# ================================================================ 取数
def _events(sym, iv, bars, trigger):
    """一次回放：`(首次报点 {key: i}, 段诞生 {seg_start: i}, 段确认 {seg_start: i}, {key: seg_start_dt})`。

    第 4 项返回**原始 datetime** —— `key` 里那份是 `str()`，只能当字典键；
    拿它去和 `Segment.start_dt`（datetime）比会永远不相等（踩过：幅④因此错画成"最后一段"）。
    """
    config.SEG_BP_TRIGGER = trigger
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    first, born, conf, sdts = {}, {}, {}, {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        for s in eng.seg_list:
            sd = str(s.start_dt)
            born.setdefault(sd, i)
            if getattr(s, "confirmed", False):
                conf.setdefault(sd, i)
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if r is not None and getattr(r, "has_signal", False):
                sdt = getattr(r, "seg_start_dt", None)
                k = (str(getattr(r, "point_type", "")), str(sdt))
                first.setdefault(k, i)
                sdts.setdefault(k, sdt)
    return first, born, conf, sdts


def _snaps_at(sym, iv, bars, want: set[int]) -> dict[int, dict]:
    """按**已知的** 4 个时刻再回放一次，只在这些根上取快照（省内存）。"""
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    out: dict[int, dict] = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        with contextlib.suppress(Exception):
            eng.update(bars[i])
        if i in want:
            out[i] = dict(s_buy=_snap(eng, "buy"), s_sell=_snap(eng, "sell"))
    return out


def collect(sym: str, iv: str, at: str = "") -> dict | None:
    bars = service.get_bars(sym, iv)
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    f_new, born, conf, sdts = _events(sym, iv, bars, "segment_formed")
    f_old, _b2, _c2, _d2 = _events(sym, iv, bars, "reversed_bi")
    both = sorted(set(f_new) & set(f_old), key=lambda k: f_new[k])
    if at:
        hit = [k for k in both if str(k[1])[5:16] == at]
        both = hit or both
    if not both:
        return None
    # ⚠️ 同一根锚定段上引擎可能产出**多个类型**（一 → 三 → 二 优先级，
    #    `scan_points` 每根只 return 第一个命中的）。若本类型不是该段上**第一个**
    #    报出的，"距① N 根"记的是**排队时间**，不是提醒延迟 —— 画成图会误导。
    #    实测：BNBUSDT 15m 段二卖"距①35 根"，其实三卖在①当根就报了（屏蔽一/三类后
    #    二卖也在①当根报出）。所以优先挑"本类型即该段首次提醒"的样本。
    anchor_first: dict[str, int] = {}
    for k, i in f_new.items():
        anchor_first[k[1]] = min(anchor_first.get(k[1], i), i)
    prim = [k for k in both if f_new[k] == anchor_first.get(k[1], f_new[k])]
    key = max(prim or both, key=lambda k: f_old[k] - f_new[k])   # 提前量最大的样本
    n_types = sum(1 for k in f_new if k[1] == key[1])
    sd = key[1]
    t2 = f_new[key]
    t1 = born.get(sd, t2)
    t3 = f_old[key]
    t4 = conf.get(sd, min(t3, len(bars) - 1))
    side = "buy" if "buy" in str(key[0]) else "sell"
    snaps = _snaps_at(sym, iv, bars, {t1, t2, t3, t4})
    config.SEG_BP_TRIGGER = "reversed_bi"
    return dict(sym=sym, iv=iv, bars=bars, idx_of=idx_of, key=key, side=side,
                seg_start_dt=sdts.get(key), t1=t1, t2=t2, t3=t3, t4=t4,
                n_types=n_types, snaps=snaps)


# ================================================================ 图元
class Canvas:
    """把图元攒成列表；两种渲染器共用（避免"两套画法画歪"）。"""

    def __init__(self):
        self.P: list[tuple] = []

    def text(self, x, y, s, col=PAL["ink"], size=11, anc="start"):
        if s:
            self.P.append(("text", x, y, str(s), col, size, anc))

    def line(self, x1, y1, x2, y2, col=PAL["line"], w=1.0, dash=None):
        self.P.append(("line", x1, y1, x2, y2, col, w, dash))

    def rect(self, x1, y1, x2, y2, fill=None, outline=None, w=1.0):
        self.P.append(("rect", x1, y1, x2, y2, fill, outline, w))

    def candle(self, x, yh, yl, yt, yb, bw, up):
        self.P.append(("candle", x, yh, yl, yt, yb, bw, up))

    def tri(self, x, y, col=PAL["ink"], s=6):
        self.P.append(("tri", x, y, col, s))

    def dot(self, x, y, col=PAL["ink"], r=3.0):
        self.P.append(("dot", x, y, col, r))


def _tw(s: str, size: float) -> float:
    """粗略字宽（CJK≈1.0em，ASCII≈0.56em）—— 仅用于换行与背景框，不要求精确。"""
    return sum(size if ord(c) > 0x2E80 else size * 0.56 for c in str(s))


def _wrap(s: str, size: float, max_w: float, max_lines: int = 4) -> list[str]:
    """按宽度折行，**但不把数字切开**（引擎说明里满是 `78828.1500` 这类价格，
    逐字符折会把数字劈成两截，用户看到 `7974` + `9.7000` 会以为数据错了）。"""
    import re

    toks: list[str] = []
    for tk in re.findall(r"[0-9][0-9.,:]*|[A-Za-z_]+|\s+|.", str(s)):
        if tk.strip():
            toks.append(tk)
    out, cur = [], ""
    for tk in toks:
        if cur and _tw(cur + tk, size) > max_w:
            out.append(cur)
            cur = tk
            if len(out) >= max_lines:
                return out
        else:
            cur += tk
    if cur and len(out) < max_lines:
        out.append(cur)
    return out


def _px_for_mode(mode: str, zs, enter, cand_pt, is_buy: bool) -> list:
    """幅② 要把「本类型的判据要素」纳入视野（否则图上只有 K 线、"凭什么成立"看不见）。"""
    out: list = []
    if mode in ("1", "3"):
        out += [getattr(zs, "zg", None), getattr(zs, "zd", None)]
    if mode == "2" and cand_pt is not None:
        out.append(float(cand_pt.low) if is_buy else float(cand_pt.high))
    if mode != "3" and enter is not None:
        out.append(float(enter.low) if is_buy else float(enter.high))
    return out


def _pick_anchor(snap, start_dt):
    """按 **start_dt**（datetime，不是 str）找同一条段在各时刻的快照形态。

    为什么按 start_dt 认段：`end_dt` 会随虚线段端点滚动而变，`start_dt` 不变。
    """
    if start_dt is not None:
        for s in snap["segs"]:
            if s.start_dt == start_dt:
                return s
    return snap["segs"][-1] if snap["segs"] else None


# ================================================================ 段点标记（统一口径）
def seg_mark(C: Canvas, xs, ys, idx_of, anchor, price, *, col=None, label=None,
             rng=None, guide=True, size=6.0):
    """画段买卖点标记（2026-09-26 用户拍板的新口径）。

      · **x = 段的「结束时刻」**（`anchor.end_fx_dt` = 末笔终点分型）——
        它 == 该段诞生那根 == 首次报出那根，所以**标记与"报出"同根**；
      · **y = 判据给出的极值价**（不变，仍是段的极值）；
      · 价位**实际出现的位置**（`anchor.end_dt`，极值笔终点）画一个**空心点**，
        再用**点线**连过去 —— 否则标记会悬在半空（就是 2026-09-22 修掉的「虚空标记」）。

    ⚠️ 这里的 `end_dt` 与 `end_fx_dt` 是**两个概念**：
       `end_dt/end_px` 锚在区间内**极值笔**上（保"段线斜率 ≡ 段方向"），
       `end_fx_dt` 才是"这一段什么时候结束的"。实测 27/37 个样本二者不同。

    ⚠️ `rng=(lo_p, hi_p)` 时先判可见性：价格落在视野外时 `ys()` 会返回**画布外**坐标，
       不判就会把标记画进上面那幅的说明行里（实测踩过，看起来像排版事故）。
    """
    if rng is not None and not (rng[0] <= float(price) <= rng[1]):
        return
    col = col or PAL["ink"]
    i_end = idx_of.get(getattr(anchor, "end_fx_dt", None) or anchor.end_dt)
    i_px = idx_of.get(anchor.end_dt)
    if i_end is not None:
        C.tri(xs(i_end), ys(price), col, size)
    if guide and i_px is not None and i_end is not None and i_px != i_end:
        C.line(xs(i_px), ys(price), xs(i_end), ys(price), col, 1.0, (2, 3))
        C.dot(xs(i_px), ys(price), col, 2.6)
        C.text(xs(i_px), ys(price) + 13, "价位出现处", col, 9.5, "middle")
    if label and i_end is not None:
        C.text(xs(i_end) + 9, ys(price) + 18, label, col, 10.5)


# ================================================================ 单幅
def _panel(C: Canvas, D, y0, title, notes, moment, snap, win, extra=None,
           include_px=(), shade_from=None):
    bars, idx_of = D["bars"], D["idx_of"]
    lo, hi = win
    n = hi - lo + 1
    PT, PB = y0 + HEAD, y0 + PANEL_H - PAD_B
    XW = PR - PL
    xs = lambda i: PL + (i - lo) * XW / max(1, n - 1)                       # noqa: E731
    mi = max(lo, min(moment, hi))          # 实际画出来的"此刻"所在列（幅④可能超右界）

    vis = list(bars[lo:mi + 1])
    pmin = min(float(b.low) for b in vis)
    pmax = max(float(b.high) for b in vis)
    span0 = max(pmax - pmin, 1e-9)
    for v in include_px:
        if v is None:
            continue
        v = float(v)
        if pmin <= v <= pmax:
            continue
        # 纳入后总跨度 ≤ 2.6 倍就允许（幅②必须让 ZG/ZD 之类"判据要素"可见，
        # 否则图上只有 K 线、"凭什么成立"看不见）。再远则由调用方在边缘留指示器。
        cand = max(pmax, v) - min(pmin, v)
        if cand <= span0 * 2.6:
            pmin, pmax = min(pmin, v), max(pmax, v)
    sp = max(pmax - pmin, 1e-9)
    lo_p, hi_p = pmin - sp * 0.07, pmax + sp * 0.07
    ys = lambda p: PB - (float(p) - lo_p) / (hi_p - lo_p) * (PB - PT)       # noqa: E731

    # ---- 标题带
    C.text(PL - 34, y0 + 25, title, PAL["ink"], 13.5)
    for k, s in enumerate([x for x in notes if x][:3]):
        C.text(PL - 34, y0 + 46 + k * 16, s, PAL["mut"], 10.5)

    # ---- "此刻"右侧＝还没发生
    if mi < hi:
        C.rect(xs(mi), PT, PR, PB, fill=PAL["fut"])
    if shade_from is not None and shade_from < mi:
        C.rect(xs(max(shade_from, lo)), PT, xs(mi), PB, fill=PAL["wait"])

    # ---- 网格 + 价格刻度
    for frac in (0.0, 0.5, 1.0):
        p = lo_p + frac * (hi_p - lo_p)
        C.line(PL, ys(p), PR, ys(p), PAL["line"], 0.6, (2, 4))
        C.text(PL - 8, ys(p) + 4, f"{p:.0f}", PAL["mut"], 10, "end")

    # ---- K线（只画到"此刻"）
    step = XW / max(1, n)
    bw = max(1.1, step * 0.62)
    for b in vis:
        C.candle(xs(idx_of[b.dt]), ys(b.high), ys(b.low),
                 ys(max(float(b.open), float(b.close))),
                 ys(min(float(b.open), float(b.close))), bw,
                 float(b.close) >= float(b.open))

    # ---- 结构：段（其余段淡色，锚定段粗黑）＋ 笔
    if snap:
        anchor = extra.get("anchor") if extra else None
        for s in snap["segs"]:
            i0, i1 = idx_of.get(s.start_dt), idx_of.get(s.end_dt)
            if i0 is None or i0 > mi or (i1 is not None and i1 < lo):
                continue
            x2 = xs(i1) if (i1 is not None and i1 <= mi) else xs(mi)
            # 段线在时间上是直线 ⇒ 左端被截断时按比例插值取价，不能直接把 start_px
            # 画在 PL 上（否则会看到一条"凭空平着横过来的"假段线）。
            y1v = float(s.start_px)
            if i0 < lo:
                k = (lo - i0) / max(1, (i1 - i0))
                y1v = float(s.start_px) + (float(s.end_px) - float(s.start_px)) * min(1.0, k)
            x1 = xs(max(i0, lo))
            is_anchor = (anchor is not None and s.start_dt == anchor.start_dt)
            C.line(x1, ys(y1v), x2, ys(s.end_px),
                   PAL["seg"] if is_anchor else PAL["seg_oth"],
                   2.0 if is_anchor else 1.0, (6, 3) if is_anchor else None)
        hot = extra.get("hi_bis") if extra else None
        hot_col = (extra.get("hot_col") if extra else None) or PAL["bi_hi"]
        for k, bi in enumerate(snap["bis"]):
            i0, i1 = idx_of.get(bi.sdt), idx_of.get(bi.edt)
            if i0 is None or i1 is None or i1 > mi or i1 < lo:
                continue
            p0 = float(bi.low) if bi.up else float(bi.high)
            p1 = float(bi.high) if bi.up else float(bi.low)
            on = hot is not None and hot[0] <= k <= hot[1]
            C.line(xs(i0), ys(p0), xs(i1), ys(p1),
                   hot_col if on else PAL["bi"], 2.2 if on else 1.1, None)

    # ---- 时间刻度
    for k in range(6):
        i = int(round(lo + (n - 1) * k / 5))
        if 0 <= i < len(bars):
            C.text(xs(i), PB + 16, f"{bars[i].dt:%m-%d %H:%M}", PAL["mut"], 9.5, "middle")

    # ---- 时刻竖线（标签贴右边界时改左锚，否则会被画布裁掉）
    C.line(xs(mi), PT - 6, xs(mi), PB, PAL["ink"], 1.1, (3, 3))
    _mlab = f"此刻 {bars[moment].dt:%m-%d %H:%M}"
    if xs(mi) + 5 + _tw(_mlab, 10) > PR:
        C.text(xs(mi) - 5, PT + 11, _mlab, PAL["ink"], 10, "end")
    else:
        C.text(xs(mi) + 5, PT + 11, _mlab, PAL["ink"], 10, "start")

    if extra and extra.get("fn"):
        _OFF_STACK.clear()
        extra["fn"](C, xs, ys, mi, snap, PT, PB, lo_p, hi_p)


def _off_note(C, s, PT):
    """视野外的判据要素：统一堆在绘图区左上角，逐条下移。"""
    C.text(PL + 4, PT + 12 + 13 * len(_OFF_STACK), s, PAL["mut"], 9.5, "start")
    _OFF_STACK.append(1)


# ================================================================ 组装四幅
def build(D):
    bars, idx_of = D["bars"], D["idx_of"]
    t1, t2, t3, t4 = D["t1"], D["t2"], D["t3"], D["t4"]
    key = D["key"]
    kind_cn = _CN.get(str(key[0]), str(key[0]))
    is_buy = D["side"] == "buy"
    sk = "s_buy" if is_buy else "s_sell"
    S1, S2, S3, S4 = (D["snaps"][t][sk] for t in (t1, t2, t3, t4))
    res = S2["res"] or S1["res"]
    price = float(getattr(res, "signal_price", 0) or 0)
    sdt = D.get("seg_start_dt")
    a1 = _pick_anchor(S1, sdt)             # t1 时的锚定段（还是虚线段）
    a4 = _pick_anchor(S4, sdt) or a1       # 走完时的同一条段（端点可能已滚动）

    d = _detail(dict(kind=key[0], res=res, segs=S1["segs"], zss=S1["zss"],
                     si=int(getattr(res, "seg_idx", -1)), bis=S1["bis"],
                     ratio=getattr(res, "ratio", None)))
    zs, enter = d["zs"], d["enter"]
    n_bi = a1.bi_indices[1] - a1.bi_indices[0] + 1

    last_bi = S3["bis"][-1] if S3["bis"] else None    # ③ 的触发要素：反向笔
    rev_span = None
    if last_bi is not None and idx_of.get(last_bi.sdt) is not None:
        rev_span = (idx_of[last_bi.sdt], idx_of[last_bi.edt])

    win_proc = (max(0, t1 - 24), min(len(bars) - 1, t3 + 24))
    i_end = idx_of.get(a4.end_dt, t3)
    win_full = (max(0, idx_of.get(a4.start_dt, t1) - 6),
                min(len(bars) - 1, max(i_end, t4) + 6))

    if DEBUG:
        def _sd(s):
            return (f"{s.direction} {s.start_dt:%m-%d %H:%M}→{s.end_dt:%m-%d %H:%M} "
                    f"px {s.start_px:.2f}→{s.end_px:.2f} bi{s.bi_indices} "
                    f"kind={s.kind} conf={s.confirmed}") if s else "None"
        print(f"  [dbg] key={key}  seg_start_dt={sdt}")
        print(f"  [dbg] t1={t1} t2={t2} t3={t3} t4={t4}  side={D['side']}")
        print(f"  [dbg] res: idx={getattr(res, 'seg_idx', None)} price={price} "
              f"prov={getattr(res, 'provisional', None)} level={getattr(res, 'level', '')} "
              f"ratio={getattr(res, 'ratio', None)}")
        print(f"  [dbg] segs@t1={len(S1['segs'])} segs@t4={len(S4['segs'])} "
              f"bis@t1={len(S1['bis'])} bis@t3={len(S3['bis'])}")
        print(f"  [dbg] a1 (t1) = {_sd(a1)}")
        print(f"  [dbg] a3 (t3) = {_sd(_pick_anchor(S3, sdt))}")
        print(f"  [dbg] a4 (t4) = {_sd(a4)}")
        print(f"  [dbg] zs={None if zs is None else (round(float(zs.zd), 2), round(float(zs.zg), 2), zs.seg_indices)}  "
              f"enter={None if enter is None else (round(float(enter.low), 2), round(float(enter.high), 2), enter.start_dt, enter.end_dt)}")
        print(f"  [dbg] S3 末笔={None if last_bi is None else (last_bi.sdt, last_bi.edt, last_bi.up)}"
              f"  锚定段方向={a1.direction}  进入段方向={None if enter is None else enter.direction}")
        print(f"  [dbg] win_proc={win_proc} win_full={win_full}")

    C = Canvas()
    y = 0
    # ---------------------------------------------------------- 页头
    C.text(PL - 34, y + 24, f"{config.BI_ENGINE} · {D['sym']} {D['iv']} · {kind_cn}"
                            "　全过程四联图", PAL["ink"], 15)
    C.text(PL - 34, y + 44, f"锚定段 {a1.direction}　起点 {a1.start_dt:%m-%d %H:%M}"
                            f"　段点价 {price:.2f}　"
                            "（①②③ 共用同一时间轴＝逐幅把行情往右走；④ 放宽到全景）",
           PAL["mut"], 10.5)
    if D.get("n_types", 1) > 1:
        y += 16
        C.text(PL - 34, y + 44,
               f"※ 这条锚定段上引擎先后产出过 {D['n_types']} 个类型（优先级 一 → 三 → 二）；"
               f"本图画的是其中最早报出的那个，即用户当刻真正收到的那条",
               PAL["new"], 10)
    y += TOPBAND

    # ---------------------------------------------------------- 时间轴条
    C.rect(PL - 34, y + 2, PR, y + TL_H - 6, fill="#FAFAF6",
           outline=PAL["line"], w=0.8)
    a, b = min(t1, t2, t3, t4), max(t1, t2, t3, t4)
    tb = lambda i: PL + 26 + (i - a) * (PR - PL - 60) / max(1, b - a)        # noqa: E731
    ax = y + 40
    rowA, rowB, rowC, rowD = ax - 11, ax + 16, ax + 31, ax + 46
    C.line(tb(a), ax, tb(b), ax, PAL["line"], 1.6)
    if t3 > t2:
        C.line(tb(t2), ax, tb(t3), ax, PAL["old"], 6, None)
    dots = [(t1, PAL["new"]), (t3, PAL["old"]), (t4, PAL["ink"])]
    if t2 != t1:
        dots.insert(1, (t2, PAL["new"]))
    for i, col in dots:
        C.dot(tb(i), ax, col, 4.5)

    def _lab(x, yy, s, col):
        """把标签塞在画布内（贴边时改锚点），避免文字跑出页外或被裁掉。"""
        w = _tw(s, 10)
        if x - w / 2 < PL - 26:
            C.text(PL - 26, yy, s, col, 10, "start")
        elif x + w / 2 > PR:
            C.text(PR, yy, s, col, 10, "end")
        else:
            C.text(x, yy, s, col, 10, "middle")

    lab_new = (f"① 虚线段诞生 ＝ ② 新档报点　{bars[t1].dt:%m-%d %H:%M}" if t2 == t1
               else f"① 虚线段诞生　{bars[t1].dt:%m-%d %H:%M}")
    lab_old = f"③ 旧档报点　{bars[t3].dt:%m-%d %H:%M}"
    lab_done = f"④ 该段走完　{bars[t4].dt:%m-%d %H:%M}"
    # 四行固定分工，避免"白等"和"③"挤在同一行（实测 BNBUSDT 15m 就压在一起了）：
    #   rowA = ①②（左）+ ④（右）　rowB = ②（仅当 t2≠t1）　rowC = ③　rowD = 白等
    _lab(tb(t1), rowA, lab_new, PAL["new"])
    if t2 != t1:
        _lab(tb(t2), rowB, f"② 新档报点　{bars[t2].dt:%m-%d %H:%M}", PAL["new"])
    _lab(tb(t3), rowC, lab_old, PAL["old"])
    _lab(tb(t4), rowA, lab_done, PAL["ink"])
    if t3 > t2:
        _lab((tb(t2) + tb(t3)) / 2, rowD, f"旧档白等 {t3 - t2} 根", PAL["old"])
    y += TL_H + 4

    # ---------------------------------------------------------- ① 虚线段诞生
    def f1(C, xs, ys, mi_, snap, PT, PB, lo_p, hi_p):
        """把构成该段的每根成员笔的**端点**点出来 —— 用户要的"虚线段诞生"，
        本质就是"第 3 笔进了已确认笔列表、引擎于是登记出一条段"。"""
        k0, k1 = a1.bi_indices
        for k in range(k0, k1 + 1):
            if not (0 <= k < len(S1["bis"])):
                continue
            bi = S1["bis"][k]
            i = idx_of.get(bi.edt)
            if i is None:
                continue
            p = float(bi.high) if bi.up else float(bi.low)
            C.dot(xs(i), ys(p), PAL["bi_hi"], 3.2)

    _panel(C, D, y, f"① 虚线段诞生　{bars[t1].dt:%m-%d %H:%M}",
           [f"锚定段第一次出现在段序列里：连续 {n_bi} 笔重叠成段"
            f"（深紫粗线＝构成它的 {n_bi} 根成员笔，深紫圆点＝这些笔的端点）",
            "此刻它还是虚线段（confirmed=False）—— 端点会随行情继续滚动，这一幅只看结构"],
           t1, S1, win_proc,
           extra={"anchor": a1, "hi_bis": a1.bi_indices, "fn": f1})
    y += PANEL_H

    # ---------------------------------------------------------- ② 新档报点
    # ⚠️ "判据要素"因点类型而异，**不能一律画「中枢 ZG/ZD + 进入段」**：
    #   · 一买/一卖：突破中枢沿 + 相对进入段创新极值 + 力度比 ⇒ ZG/ZD、进入段极点
    #   · 二买/二卖：回调/反抽**不破一买（一卖）候选极值** + 候选与进入段的力度比
    #                ⇒ 一买候选极值、进入段极点（**与 ZG/ZD 无关**！证：BNBUSDT 15m
    #                09-02 段二买，ZG=701.42 比现价高 10 点，画上去纯是噪声，
    #                还把 K 线压扁成一半）
    #   · 三买/三卖：破 ZG/ZD 后回试不破 ⇒ ZG/ZD + 回试极值标尺
    _pt = str(key[0])
    _mode = _pt[-1] if _pt[-1:] in "123" else "1"
    from segment_points import _usable as _usable_seg
    _us = [s for s in S1["segs"] if _usable_seg(s, True)]
    cand_pt = _us[-3] if len(_us) >= 3 else None      # 一买/一卖候选（`second_point` 的 [-3]）

    def f2(C, xs, ys, mi_, snap, PT, PB, lo_p, hi_p):
        def hline(v, lab, col, dy=-6, anc_at_right=True):
            if v is None:
                return
            if not (lo_p <= float(v) <= hi_p):
                below = float(v) < lo_p
                _off_note(C, f"（视野外·{'下' if below else '上'}方）{lab} {float(v):.2f}", PT)
                return
            C.line(PL, ys(v), PR, ys(v), col, 1.2, (5, 3))
            if anc_at_right:
                C.text(PR - 4, ys(v) + dy, f"{lab} {float(v):.2f}", col, 10, "end")
            else:
                C.text(PL + 4, ys(v) + dy, f"{lab} {float(v):.2f}", col, 10, "start")

        if _mode in ("1", "3"):
            hline(getattr(zs, "zg", None), "参照中枢上沿 ZG", PAL["zs"])
            hline(getattr(zs, "zd", None), "参照中枢下沿 ZD", PAL["zs"], 12)
        if _mode == "2" and cand_pt is not None:
            ref = float(cand_pt.low) if is_buy else float(cand_pt.high)
            hline(ref, f"一{'买' if is_buy else '卖'}候选{'低' if is_buy else '高'}点",
                  PAL["old"], -6)
        if _mode != "3" and enter is not None:
            v = float(enter.low) if is_buy else float(enter.high)
            hline(v, f"进入段{'低' if is_buy else '高'}点（力度基准）", PAL["enter"], -6, False)
        # 段点标记（2026-09-26 新口径）：x 用「段的结束时刻」= 报出那根，
        # y 用极值价；价位实际出现处用空心点 + 点线指出。
        # ⚠️ 三类点不重复标价 —— 右边的「回试低点 x > ZG y」标尺里已有同一个数，
        #    标记右移后两条文字会挤到一行（实测踩过）。
        seg_mark(C, xs, ys, idx_of, a1, price,
                 label=(None if _mode == "3" else f"段点 {price:.2f}"))
        ie = idx_of.get(getattr(a1, "end_fx_dt", None) or a1.end_dt)
        if ie is not None:
            mx, my = xs(ie), ys(price)
            # 三类：把「回试极值与中枢沿的落差」画出来 —— 这就是判据本身
            if _mode == "3" and zs is not None:
                bench = float(zs.zg) if is_buy else float(zs.zd)
                if lo_p <= bench <= hi_p:
                    bx = mx + 34
                    C.line(bx, ys(bench), bx, my, PAL["zs"], 1.6, None)
                    for yy in (ys(bench), my):
                        C.line(bx - 5, yy, bx + 5, yy, PAL["zs"], 1.6, None)
                    C.text(bx + 8, (ys(bench) + my) / 2,
                           f"回试{'低' if is_buy else '高'}点 {price:.2f} "
                           f"{'高于' if is_buy else '低于'} Z{'G' if is_buy else 'D'} "
                           f"{bench:.2f} → 未破 → {'三买' if is_buy else '三卖'}成立",
                           PAL["zs"], 10, "start")
        C.line(xs(mi_), PT - 4, xs(mi_), PB, PAL["new"], 1.8, (4, 3))
        C.text(xs(mi_) + 5, PT + 11, "判据在此根成立", PAL["new"], 10, "start")

    # 引擎说明直接进"说明行"（幅内标题带最多 3 行），不再用浮框压在图面上：
    # 浮框在实测里会盖住"参照中枢 ZG"这类贴边标签，而它恰恰是判据要素。
    _msgs = _wrap(str(getattr(res, "message", "") or "（引擎未返回说明）"), 10.5, 900, 2)
    _n1 = ("与①是同一根K线，换的是「看什么」：这一幅只画判据要素（蓝/橙虚线）" if t2 == t1
           else f"比①晚 {t2 - t1} 根：段早成型了，但判据要等到这一根才凑齐（这才是②≠①的原因）")
    _panel(C, D, y, f"② 新档报点（segment_formed）　{bars[t2].dt:%m-%d %H:%M}"
                    + ("　＝①同一根" if t2 == t1 else f"　比①晚 {t2 - t1} 根"),
           [_n1, f"引擎判据原文：{_msgs[0] if _msgs else ''}",
            (_msgs[1] if len(_msgs) > 1 else
             "段一成型时判据同刻成立 → 新档立即报点，不再等反向笔")],
           t2, S2, win_proc,
           extra={"anchor": a1, "hi_bis": None, "fn": f2},
           include_px=_px_for_mode(_mode, zs, enter, cand_pt, is_buy))
    y += PANEL_H

    # ---------------------------------------------------------- ③ 旧档报点
    def f3(C, xs, ys, mi_, snap, PT, PB, lo_p, hi_p):
        if lo_p <= price <= hi_p:
            C.line(PL, ys(price), PR, ys(price), PAL["old"], 1.0, (3, 4))
            C.text(PL + 4, ys(price) - 6, f"段点价 {price:.2f}（②报出后一直没变）",
                   PAL["old"], 10, "start")
        seg_mark(C, xs, ys, idx_of, a1, price, guide=False)
        if rev_span is not None:
            i0, i1 = rev_span
            C.line(xs(i0), PT + 18, xs(i1), PT + 18, PAL["old"], 1.8)
            for v in (i0, i1):
                C.line(xs(v), PT + 13, xs(v), PT + 23, PAL["old"], 1.8)
            # ⚠️ 只写短标签 —— 反向笔通常只有十几根，长标签必然压到旁边那行文字；
            #    贴在**左端外侧**（anchored end）而不是居中，否则会压在橙色笔身上
            C.text(xs(i0) - 7, PT + 22, "反向笔走完 → 放行", PAL["old"], 10, "end")
        C.line(xs(mi_), PT - 4, xs(mi_), PB, PAL["old"], 1.8, (4, 3))

    n_bis3 = len(S3["bis"])
    _panel(C, D, y, f"③ 旧档报点（reversed_bi）　{bars[t3].dt:%m-%d %H:%M}"
                    + (f"　比②晚 {t3 - t2} 根" if t3 > t2 else ""),
           ["旧档多等的就是这一步：锚定段之后要走完一根反向笔（末笔方向与段相反）才放行",
            (f"触发要素 = 那根橙色反向笔（{bars[rev_span[0]].dt:%m-%d %H:%M} → "
             f"{bars[rev_span[1]].dt:%m-%d %H:%M}）；橙色带 = 干等区间（②→③ 共 {t3 - t2} 根）"
             if rev_span else "")],
           t3, S3, win_proc,
           extra={"anchor": _pick_anchor(S3, sdt) or a1,
                  "hi_bis": (n_bis3 - 1, n_bis3 - 1), "hot_col": PAL["old"], "fn": f3},
           shade_from=t2, include_px=[price])
    y += PANEL_H

    # ---------------------------------------------------------- ④ 全景
    def f4(C, xs, ys, mi_, snap, PT, PB, lo_p, hi_p):
        # 报出当时的位置（虚线段端点会滚动，标记不会跟着走）
        if lo_p <= price <= hi_p:
            seg_mark(C, xs, ys, idx_of, a1, price)
            ie1 = idx_of.get(getattr(a1, "end_fx_dt", None) or a1.end_dt)
            if ie1 is not None:
                C.text(xs(ie1) + 9, ys(price) - 12,
                       f"买卖点标记 {price:.2f}"
                       # ⚠️ 措辞必须区分「分型中心根」与「报出根」：`end_fx_dt` 是分型中心
                       #    （K线时间戳落在分型中间那根），**报出要等第 3 根收线**，
                       #    二者恒差 1 根 —— 实测 12:45/13:00、20:45/21:00。写错会让读者
                       #    以为报出时刻算错了（第一版真的写成「报出时 12:45」）。
                       f"（段结束分型 {(getattr(a1, 'end_fx_dt', None) or a1.end_dt):%m-%d %H:%M}"
                       f" → 报出 {bars[t2].dt:%m-%d %H:%M}）",
                       PAL["ink"], 10.5)
        for i, p, tag in ((idx_of.get(a4.start_dt), a4.start_px, "段起点"),
                          (idx_of.get(a4.end_dt), a4.end_px, "该段最终结束点")):
            if i is None:
                continue
            C.dot(xs(i), ys(p), PAL["seg"], 3.4)
            C.text(xs(i), PT + 13, tag, PAL["seg"], 10, "middle")

    roll = (a1.end_dt != a4.end_dt)
    _panel(C, D, y, f"④ 该段完整走完后　{bars[t4].dt:%m-%d %H:%M}"
                    f"{'（段已确认 confirmed=True）' if a4.confirmed else ''}",
           [f"视野放宽到该段全程 {a4.start_dt:%m-%d %H:%M} → {a4.end_dt:%m-%d %H:%M}"
            f"（{a4.bi_indices[1] - a4.bi_indices[0] + 1} 笔）；粗黑虚线＝锚定段",
            (f"注意：该段是虚线段，端点后来从 {a1.end_dt:%m-%d %H:%M} 滚到了 "
             f"{a4.end_dt:%m-%d %H:%M}；黑三角仍钉在报出当时的位置"
             if roll else "黑三角＝买卖点标记，位置留在报出当时，之后段端点重锚也不会挪动它")],
           t4, S4, win_full,
           extra={"anchor": a4, "hi_bis": a4.bi_indices, "fn": f4})
    y += PANEL_H + 8

    # ---------------------------------------------------------- 图例
    C.text(PL - 34, y,
           "紫线＝笔（深紫＝构成锚定段的成员笔，深紫圆点＝其端点）　黑虚线＝段（粗＝锚定段）　"
           "蓝虚线＝参照中枢 ZG/ZD　橙黄虚线＝进入段极点　橙虚线＝一/二类点的比较基准　"
           "黑三角＝段买卖点标记",
           PAL["mut"], 10.5)
    C.text(PL - 34, y + 16,
           f"锚定段 kind={a1.kind}（t1 时 confirmed=False）　段点级别={getattr(res, 'level', '')}"
           f"　confidence={getattr(res, 'confidence', '')}　ratio={getattr(res, 'ratio', None)}"
           f"（背驰阈值 {config.DIV_AREA_RATIO}）", PAL["mut"], 10.5)
    H = y + 28

    meta = dict(kind=kind_cn, sym=D["sym"], iv=D["iv"], t1=t1, t2=t2, t3=t3, t4=t4,
                s1=f"{bars[t1].dt:%m-%d %H:%M}", s2=f"{bars[t2].dt:%m-%d %H:%M}",
                s3=f"{bars[t3].dt:%m-%d %H:%M}", s4=f"{bars[t4].dt:%m-%d %H:%M}",
                side=D["side"], price=price, n_bi=n_bi)
    return C.P, H, meta


# ================================================================ 渲染
def to_svg(P, H, title) -> str:
    o = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
         f'xmlns="http://www.w3.org/2000/svg">',
         f'<title>{title}</title>',
         f'<rect x="0" y="0" width="{W}" height="{H}" fill="#FFFFFF"/>',
         '<g font-family="Microsoft YaHei, PingFang SC, sans-serif">']
    up_d, dn_d = [], []
    for p in P:
        t = p[0]
        if t == "text":
            _, x, y, s, col, size, anc = p
            # 白描边：图内很多标注**必然**压在 K 线/段线/水平虚线上（"段点价"、"判据在此根成立"），
            # 没有描边就糊成一团。描边写在 paint-order 之前，先描后填。
            o.append(f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{col}" '
                     f'stroke="#FFFFFF" stroke-width="{max(1.5, size * 0.22):.1f}" '
                     f'paint-order="stroke" stroke-linejoin="round" '
                     f'text-anchor="{anc}">{s}</text>')
        elif t == "line":
            _, x1, y1, x2, y2, col, w, dash = p
            da = f' stroke-dasharray="{dash[0]} {dash[1]}"' if dash else ""
            o.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="{col}" stroke-width="{w}"{da}/>')
        elif t == "rect":
            _, x1, y1, x2, y2, fill, outline, w = p
            f_ = f' fill="{fill}"' if fill else ' fill="none"'
            s_ = f' stroke="{outline}" stroke-width="{w}"' if outline else ""
            o.append(f'<rect x="{x1:.1f}" y="{y1:.1f}" width="{x2 - x1:.1f}" '
                     f'height="{y2 - y1:.1f}"{f_}{s_}/>')
        elif t == "candle":
            _, x, yh, yl, y1, y2, bw, up = p
            d = up_d if up else dn_d
            d.append(f"M{x:.1f} {yh:.1f}V{yl:.1f}")
            d.append(f"M{x - bw / 2:.1f} {y1:.1f}h{bw:.2f}v{max(1.0, y2 - y1):.2f}h-{bw:.2f}Z")
        elif t == "tri":
            _, x, y, col, s = p
            o.append(f'<polygon points="{x - s:.1f},{y - 2 * s:.1f} {x + s:.1f},{y - 2 * s:.1f} '
                     f'{x:.1f},{y - 1:.1f}" fill="{col}"/>')
        elif t == "dot":
            _, x, y, col, r = p
            o.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{col}"/>')
    o.append(f'<path d="{"".join(up_d)}" stroke="{PAL["up"]}" fill="{PAL["up"]}" stroke-width="1"/>')
    o.append(f'<path d="{"".join(dn_d)}" stroke="{PAL["down"]}" fill="{PAL["down"]}" stroke-width="1"/>')
    o.append('</g></svg>')
    return "\n".join(o)


def _dashed(dr, x1, y1, x2, y2, col, w, on):
    import math

    total = math.hypot(x2 - x1, y2 - y1)
    if total <= 0:
        return
    ux, uy = (x2 - x1) / total, (y2 - y1) / total
    t = 0.0
    while t < total:
        e = min(t + on, total)
        dr.line((x1 + ux * t, y1 + uy * t, x1 + ux * e, y1 + uy * e),
                fill=col, width=max(1, int(round(w))))
        t = e + on


def to_png(P, H, path, scale=2):
    from PIL import Image, ImageDraw, ImageFont

    fp = next((p for p in (r"C:\Windows\Fonts\msyh.ttc",
                           r"C:\Windows\Fonts\simhei.ttf",
                           r"C:\Windows\Fonts\simsun.ttc")
               if os.path.exists(p)), None)
    cache: dict[int, object] = {}
    S = scale

    def F(sz):
        if sz not in cache:
            cache[sz] = (ImageFont.truetype(fp, int(round(sz * S))) if fp
                         else ImageFont.load_default())
        return cache[sz]

    img = Image.new("RGB", (W * S, int(round(H * S))), "#FFFFFF")
    dr = ImageDraw.Draw(img)
    for p in P:
        t = p[0]
        if t == "text":
            _, x, y, s, col, size, anc = p
            f = F(size)
            w = dr.textlength(s, font=f)
            dx = x * S - (w / 2 if anc == "middle" else (w if anc == "end" else 0))
            dr.text((dx, y * S - size * S * 0.80), s, fill=col, font=f,
                    stroke_width=max(1, int(round(size * S * 0.16))),
                    stroke_fill="#FFFFFF")
        elif t == "line":
            _, x1, y1, x2, y2, col, w, dash = p
            if dash:
                _dashed(dr, x1 * S, y1 * S, x2 * S, y2 * S, col, w * S, dash[0] * S)
            else:
                dr.line((x1 * S, y1 * S, x2 * S, y2 * S), fill=col,
                        width=max(1, int(round(w * S))))
        elif t == "rect":
            _, x1, y1, x2, y2, fill, outline, w = p
            dr.rectangle((x1 * S, y1 * S, x2 * S, y2 * S), fill=fill,
                         outline=outline, width=max(1, int(round(w * S))) if outline else 0)
        elif t == "candle":
            _, x, yh, yl, y1, y2, bw, up = p
            col = PAL["up"] if up else PAL["down"]
            dr.line((x * S, yh * S, x * S, yl * S), fill=col,
                    width=max(1, int(round(bw * S * 0.30))))
            dr.rectangle((x * S - bw * S / 2, y1 * S, x * S + bw * S / 2,
                          max(y1 * S + 1, y2 * S)), fill=col)
        elif t == "tri":
            _, x, y, col, s = p
            dr.polygon([(x * S - s * S, (y - 2 * s) * S), (x * S + s * S, (y - 2 * s) * S),
                        (x * S, (y - 1) * S)], fill=col)
        elif t == "dot":
            _, x, y, col, r = p
            dr.ellipse((x * S - r * S, y * S - r * S, x * S + r * S, y * S + r * S), fill=col)
    img.save(path)


# ================================================================ 入口
def make(sym: str, iv: str, at: str = "") -> dict | None:
    D = collect(sym.upper(), iv, at)
    if D is None:
        return None
    P, H, meta = build(D)
    out = os.path.join(_BASE, "OUT")
    os.makedirs(out, exist_ok=True)
    stem = f"seq4_{sym.upper()}_{iv}"
    svg, png = os.path.join(out, stem + ".svg"), os.path.join(out, stem + ".png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(P, H, f"{meta['kind']} 全过程四联图 {sym.upper()} {iv}"))
    to_png(P, H, png)
    meta.update(svg=svg, png=png, H=H)
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", nargs="?")
    ap.add_argument("interval", nargs="?")
    ap.add_argument("--at", default="", help='锚定段起点 "MM-DD HH:MM"；留空取提前量最大的那个')
    ap.add_argument("--batch", nargs="*", default=None,
                    help="一次出多份：SYM:IV [SYM:IV ...]")
    ap.add_argument("--debug", action="store_true", help="打印四幅所依据的原始字段")
    a = ap.parse_args()

    global DEBUG
    DEBUG = bool(a.debug)

    jobs: list[tuple[str, str]] = []
    if a.batch:
        for it in a.batch:
            s, _, i = it.partition(":")
            jobs.append((s.upper(), i))
    elif a.symbol and a.interval:
        jobs.append((a.symbol.upper(), a.interval))
    else:
        ap.print_help()
        return 2

    rc = 0
    for sym, iv in jobs:
        m = make(sym, iv, a.at)
        if m is None:
            print(f"❌ {sym} {iv}: 没有同时被两档产出的段点")
            rc = 1
            continue
        print(f"{m['kind']}  {sym} {iv}（{m['side']}，{m['n_bi']} 笔，段点价 {m['price']:.2f}）")
        print(f"  ①虚线段诞生 {m['s1']}　②新档 {m['s2']}　"
              f"③旧档 {m['s3']}（晚 {m['t3'] - m['t2']} 根）　④走完 {m['s4']}")
        print(f"  📄 {m['png']}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
