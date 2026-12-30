"""两张机制示意图（用户 2026-09-26 要）：

  · 触发示意图 `OUT/trig_how_<SYM>_<IV>.png`
      上半幅 = 段成型当根就报（真实K线，标出 3 根成员笔 / 段端点 / 判据 / 触发根）；
      下半幅 = 同一结构与「旧档」的对照（橙色反向笔 + 白等区间 + 提前量）。
  · 取消示意图 `OUT/trig_cancel_<SYM>_<IV>.png`
      上半幅 = 报出当根（暂定）；
      中半幅 = 点作废当根（价格越过锚定价位 —— 这是唯一以"破极值"为失效依据的判定）；
      下半幅 = 该段后来的结构（锚点滚动后），标出 × 已作废；价格若回到锚定侧，
               × 会被撤销并恢复为正常标记（口径 B：**买卖点允许反复取消又建立**）。

取消的三条出口（`main.py` 暂定槽位生命周期，本图只画第 ③ 条，因为它最直观）：
    ① `_tent_promote`     —— 同族信号转 confirmed → 标「已确认」升级、落库；
    ② `_tent_retract_stale` —— 端点重锚 / 信号消失 → 撤回并按新锚点重报（reason=structure）；
    ③ `_tent_break_check` —— 价格越过锚定价位 且该段尚未坐实 → 标「已撤销」，
       并把锚点记入 `seg_point_dead`（**越界期间**封锁重建，价格回到锚定侧即解封
       —— 口径 B：买卖点允许反复取消又建立，见 `_tent_dead_refresh`）。

⚠️ 作废判据不重新实现：直接复用 `panels/data._replay_seg_point_history(keep_broken=True)`
   —— 它与实时推送共用 `segment_points.point_broken`（单一来源），否则"图上历史"与"实时推送"
   会各说各话。

用法：
    .venv/Scripts/python.exe scripts/draw_trigger_diagrams.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/draw_trigger_diagrams.py --batch BTCUSDT:15m ETHUSDT:1h
"""
from __future__ import annotations

import argparse
import contextlib
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from draw_trigger_sequence import (  # noqa: E402
    PAL,
    PANEL_H,
    PL,
    PR,
    TOPBAND,
    Canvas,
    _panel,
    _pick_anchor,
    _snap,
    _tw,
    _wrap,
    seg_mark,
    to_png,
    to_svg,
)
from probe_seg_point import _CN  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP, _replay_seg_point_history  # noqa: E402


# ================================================================ 通用
def _member_bis(snap, anchor) -> list:
    i0, i1 = anchor.bi_indices
    return list(snap["bis"][i0:i1 + 1])


def _box(C: Canvas, y: float, title: str, lines: list[str], *, col=None,
         width: float = 900, size: float = 10.5) -> float:
    """说明框：标题 + 若干行（自动折行）。返回框底 y。"""
    col = col or PAL["ink"]
    out: list[str] = []
    for s in lines:
        out += _wrap(s, size, width - 24, 3) or [""]
    h = 24 + 16 * len(out)
    C.rect(PL - 30, y, PL - 30 + width + 12, y + h, fill="#FBFBF8",
           outline=PAL["line"], w=0.9)
    C.text(PL - 20, y + 16, title, col, 11.5)
    for k, s in enumerate(out):
        C.text(PL - 20, y + 33 + k * 16, s, PAL["ink"], size)
    return y + h


def _vline(C: Canvas, xs, i, PT, PB, col, label, *, side="left", dy=11):
    C.line(xs(i), PT - 4, xs(i), PB, col, 1.7, (4, 3))
    if side == "left":
        C.text(xs(i) - 6, PT + dy, label, col, 10, "end")
    else:
        C.text(xs(i) + 6, PT + dy, label, col, 10, "start")


# ================================================================ 图 A：触发
def build_how(D: dict) -> tuple[list, int, dict]:
    # 复用四联图的取数（同一套「锚定段首次报出」样本口径），但只画两幅
    bars = D["bars"]
    t1, t2, t3 = D["t1"], D["t2"], D["t3"]
    sd = D.get("seg_start_dt")
    S1 = D["snaps"][t1]["s_buy" if D["side"] == "buy" else "s_sell"]
    S3 = D["snaps"][t3]["s_buy" if D["side"] == "buy" else "s_sell"]
    res = S1["res"]
    anchor = _pick_anchor(S1, sd)
    price = float(getattr(res, "signal_price", 0) or 0)
    idx_of = D["idx_of"]
    kind_cn = _CN.get(str(D["key"][0]), str(D["key"][0]))
    last_bi = S3["bis"][-1] if S3["bis"] else None
    rev = (idx_of.get(last_bi.sdt), idx_of.get(last_bi.edt)) if last_bi is not None else None

    C = Canvas()
    y = 0.0
    C.text(PL - 34, y + 24, f"{config.BI_ENGINE} · {D['sym']} {D['iv']} · {kind_cn}"
                            "　触发示意图（当根报点）", PAL["ink"], 15)
    y += TOPBAND - 6
    y = _box(C, y, "触发链（一句话）", [
        "第 3 笔（虚拟笔）的终点分型一成立 → 三笔齐 → 段当根登记 → 判据同刻成立 → 当根报点。",
        "段成型不需要额外等待：实测 37/37 个段点「段诞生」与「第 3 笔终点分型成立」同根（差 0 根）。",
        f"旧档（reversed_bi）在其后还要再等「走完一根反向笔」——本样本晚了 {t3 - t2} 根，所以下半幅即这段差。",
    ], col=PAL["new"]) + 10

    win = (max(0, idx_of.get(anchor.start_dt, t1) - 18),
           min(len(bars) - 1, (rev[1] if rev else t3) + 14))

    def fA(C, xs, ys, mi, snap, PT, PB, lo_p, hi_p):
        # 成员笔编号
        for n, b in enumerate(_member_bis(S1, anchor), start=1):
            i0, i1 = idx_of.get(b.sdt), idx_of.get(b.edt)
            if i0 is None or i1 is None:
                continue
            px = (float(b.low) + float(b.high)) / 2
            C.text(xs((i0 + i1) // 2), ys(px) + (16 if n % 2 else -8),
                   f"第{n}笔", PAL["bi_hi"], 10, "middle")
            C.dot(xs(i1), ys(float(b.high) if b.up else float(b.low)), PAL["bi_hi"], 3.2)
        rng = (lo_p, hi_p)
        # 新口径（2026-09-26）：x = 段的结束时刻（= 报出那根），y = 极值价；
        # 价位实际出现处用点线 + 空心点指出（见 `seg_mark`）。
        if rng[0] <= price <= rng[1]:
            seg_mark(C, xs, ys, idx_of, anchor, price,
                     label=f"买卖点标记 {price:.2f}")
        _vline(C, xs, mi, PT, PB, PAL["new"], "★ 当根报出", dy=12)

    # 判据原文放进说明行 —— 它很长（40~60 字），压在图面上会把 K 线糊掉
    _panel(C, D, y, f"① 触发当根（segment_formed）　{bars[t2].dt:%m-%d %H:%M}"
                    + ("　＝虚线段诞生同一根" if t2 == t1 else f"　比诞生晚 {t2 - t1} 根"),
           ["段一成型，判据就在这一根成立 —— 立刻报点，不再等反向笔",
            f"锚定段 {anchor.direction} {anchor.start_dt:%m-%d %H:%M}"
            f"→{anchor.end_dt:%m-%d %H:%M}（{anchor.bi_indices[1] - anchor.bi_indices[0] + 1} 笔）"
            f"　引擎判据原文：{str(getattr(res, 'message', ''))}"],
           t2, S1, win, extra={"anchor": anchor, "hi_bis": anchor.bi_indices, "fn": fA})
    y += PANEL_H

    def fB(C, xs, ys, mi, snap, PT, PB, lo_p, hi_p):
        if rev is None:
            return
        i0, i1 = rev
        # ⚠️ 行分工：`_panel` 的"此刻 HH:MM"已占 PT+11 且贴右边界时会左锚，
        #    所以这里的"③ 旧档在此报出"必须换到下一行，否则两条文字会叠在一起（实测踩过）。
        C.line(xs(i0), PT + 40, xs(i1), PT + 40, PAL["old"], 2.0)
        for v in (i0, i1):
            C.line(xs(v), PT + 35, xs(v), PT + 45, PAL["old"], 2.0)
        C.text(xs(i0) - 7, PT + 38, "反向笔走完 → 旧档才放行", PAL["old"], 10, "end")
        C.line(xs(i1), PT - 4, xs(i1), PB, PAL["old"], 1.7, (4, 3))
        _lbl = "③ 旧档在此报出"
        _lx, _anc = xs(i1) + 6, "start"
        if _lx + _tw(_lbl, 10) > PR:
            _lx, _anc = xs(i1) - 6, "end"
        C.text(_lx, PT + 26, _lbl, PAL["old"], 10, _anc)
        if idx_of.get(getattr(anchor, "end_fx_dt", None) or anchor.end_dt) is not None \
                and (lo_p <= price <= hi_p):
            seg_mark(C, xs, ys, idx_of, anchor, price, guide=False)

    _panel(C, D, y, f"② 旧档为什么更晚　{bars[t3].dt:%m-%d %H:%M}（晚 {t3 - t2} 根）",
           ["橙色带＝「新档已经报了、旧档还在干等」的区间；期间段点价与结构都没变，只是不让报",
            "旧档卡的条件是「末笔方向必须与锚定段相反」—— 要等那根反向笔真正走完"],
           t3, S3, win,
           extra={"anchor": _pick_anchor(S3, sd) or anchor,
                  "hi_bis": (len(S3["bis"]) - 1, len(S3["bis"]) - 1),
                  "hot_col": PAL["old"],
                  "fn": fB},
           shade_from=t2, include_px=[price])
    y += PANEL_H + 8

    C.text(PL - 34, y,
           "深紫＝构成锚定段的 3 根成员笔（圆点＝笔端点）　粗黑虚线＝段　黑三角＝买卖点标记　"
           "绿竖线＝新档报点根　橙竖线＝旧档报点根　橙色带＝旧档白等区间",
           PAL["mut"], 10.5)
    C.text(PL - 34, y + 16,
           f"结论：新档 = 「分型确立当根就报」；相对旧档提前 {t3 - t2} 根"
           f"（BTC/ETH 15m 实测中位 10 根、最长 35 根）", PAL["new"], 10.5)
    H = y + 28
    meta = dict(sym=D["sym"], iv=D["iv"], kind=kind_cn, t1=t1, t2=t2, t3=t3,
                wait=t3 - t2, price=price,
                t2_s=f"{bars[t2].dt:%m-%d %H:%M}", t3_s=f"{bars[t3].dt:%m-%d %H:%M}")
    return C.P, H, meta


# ================================================================ 图 B：取消
def _find_break(sym: str, iv: str, bars, f_new: dict, born: dict,
                idx_of: dict) -> dict | None:
    """挑一个「点作废（price_break）」的样本：越直观越好（不会太快也不会太久）。"""
    recs = _replay_seg_point_history(sym, iv, bars, keep_broken=True)
    cands = []
    for r in recs:
        if not r.get("broken"):
            continue
        if r.get("broken_reason") != "price_break":       # 只画"点位被打穿"这一种
            continue
        if r.get("locked"):                               # 产出在已坐实段上 ⇒ 永不作废
            continue
        k = (str(r.get("div_type")), str(r.get("anchor")))
        t_raise = f_new.get(k)
        t_born = born.get(str(r.get("anchor")))
        t_break = idx_of.get(datetime.fromisoformat(r["broken_dt"])
                             if isinstance(r.get("broken_dt"), str) else r.get("broken_dt"))
        t_end = idx_of.get(datetime.fromisoformat(r["bar_dt"]))
        if None in (t_raise, t_break) or t_end is None:
            continue
        gap = t_break - t_raise
        if not (2 <= gap <= 40):                          # 太近看不清、太远一屏放不下
            continue
        cands.append(dict(rec=r, k=k, t_raise=t_raise, t_break=t_break,
                          t_born=t_born, anchor_sd=str(r.get("anchor")),
                          gap=gap))
    if not cands:
        return None
    # 偏好：作废发生在"报出后 2~40 根"且锚定段当时确实是虚线段
    cands.sort(key=lambda c: (abs(c["gap"] - 12), c["t_raise"]))
    return cands[0]


def build_cancel(sym: str, iv: str, bars, f_new, born, snaps_at) -> tuple:
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    pick = _find_break(sym, iv, bars, f_new, born, idx_of)
    if pick is None:
        return None
    r = pick["rec"]
    t_raise, t_break = pick["t_raise"], pick["t_break"]
    anchor_sd = pick["anchor_sd"]
    a_dt = datetime.fromisoformat(anchor_sd) if isinstance(anchor_sd, str) else anchor_sd
    S_raise, S_break, S_fin = snaps_at(t_raise), snaps_at(t_break), snaps_at(len(bars) - 1)
    is_buy = "buy" in str(r.get("div_type"))
    side = "s_buy" if is_buy else "s_sell"
    s_raise, s_break, s_fin = S_raise[side], S_break[side], S_fin[side]
    a_raise = _pick_anchor(s_raise, a_dt)
    a_fin = _pick_anchor(s_fin, a_dt) or a_raise
    price = float(r.get("price") or 0)
    kind_cn = _CN.get(str(r.get("div_type")), str(r.get("div_type")))
    # 落点横坐标 = **段的结束时刻**（末笔终点分型 = 报出那根），与图 A 同口径。
    t_end = idx_of.get(getattr(a_raise, "end_fx_dt", None) or a_raise.end_dt, t_raise)

    C = Canvas()
    y = 0.0
    C.text(PL - 34, y + 24, f"{config.BI_ENGINE} · {sym} {iv} · {kind_cn}"
                            "　取消（撤销）示意图", PAL["ink"], 15)
    y += TOPBAND - 6
    y = _box(C, y, "报出之后会发生三种结局（本图画第 ③ 种：点作废）", [
        "① 确认：同族信号转 confirmed → 推送标「已确认」升级、信号落库（end 状态）。",
        "② 结构重锚：虚线段端点滚动 / 信号消失 → 撤回旧条、按新锚点重报（reason=structure）。",
        "③ 点作废：价格越过该点锚定价位（买点看新低 / 卖点看新高），且该段尚未坐实 → "
        "标「已撤销」，并把锚点记入黑名单（同一锚点不再复活，防止价位附近来回穿越时抖动推送）。",
        "注意：作废只适用于「同一段内被打穿」；段一旦坐实，之后被新段打穿不算作废"
        "（那是新段的行情，新段自会产生自己的买卖点）。",
    ], col=PAL["old"]) + 10

    win = (max(0, idx_of.get(a_raise.start_dt, t_raise) - 16),
           min(len(bars) - 1, max(t_break, t_fin_end(a_fin, idx_of, t_break)) + 18))

    # ---------- 幅① 报出当根
    def f1(C, xs, ys, mi, snap, PT, PB, lo_p, hi_p):
        if lo_p <= price <= hi_p:
            seg_mark(C, xs, ys, idx_of, a_raise, price,
                     label=f"买卖点标记 {price:.2f}")
        _vline(C, xs, mi, PT, PB, PAL["new"], "★ 报出（暂定）", dy=12)

    _panel(C, D_of(bars, idx_of), y, f"① 报出当根　{bars[t_raise].dt:%m-%d %H:%M}"
           , ["锚定段一成型、判据同刻成立 → 当根推送；该点进「暂定」槽位：不落库、不记账、会重绘",
              f"锚定段当时 kind={a_raise.kind}，confirmed={a_raise.confirmed}（虚线段）",
              f"引擎判据原文：{str(getattr(s_raise['res'], 'message', ''))}"],
           t_raise, s_raise, win,
           extra={"anchor": a_raise, "hi_bis": a_raise.bi_indices, "fn": f1},
           include_px=[price])                       # 段点价是主角，必须落在视野内
    y += PANEL_H

    # ---------- 幅② 作废当根
    def f2(C, xs, ys, mi, snap, PT, PB, lo_p, hi_p):
        _b = bars[t_break]
        ext = float(_b.low) if is_buy else float(_b.high)
        if lo_p <= price <= hi_p:
            C.line(PL, ys(price), PR, ys(price), PAL["old"], 1.3, (5, 3))
            C.text(PL + 4, ys(price) - 6, f"锚定价位 {price:.2f}", PAL["old"], 10, "start")
        # 箭头指向"作废那根的极值"，并把不等式写出来 —— 图自证，不靠读者眼估
        if lo_p <= ext <= hi_p:
            ax_ = xs(mi) - 26
            C.line(ax_ + 22, ys(ext) - 26, ax_, ys(ext) - 6, PAL["old"], 1.4)
        # 被否证的标记：画在**段结束时刻**（与①一致），灰色叉 + 价位出现处小点
        if lo_p <= price <= hi_p:
            seg_mark(C, xs, ys, idx_of, a_raise, price, col=PAL["mut"])
            i = t_end
            if i is not None:
                C.line(xs(i) - 7, ys(price) - 7, xs(i) + 7, ys(price) + 7, PAL["mut"], 2.0)
                C.line(xs(i) - 7, ys(price) + 7, xs(i) + 7, ys(price) - 7, PAL["mut"], 2.0)
        _vline(C, xs, mi, PT, PB, PAL["old"], "★ 打穿：撤销", dy=12)
        # 自证不等式：这一根的极值确实越过了锚定价位（否则是本图画错了根）。
        # ⚠️ 必须**拆成右对齐的多行**：整段拼成一行时会从右边界一路压到竖线标签上
        #    （实测 872px 绘图区里那行约 640px，左端必然越过竖线 x）。
        _ineq = (f"当根最低 {ext:.2f} < 锚定价位 {price:.2f}" if is_buy
                 else f"当根最高 {ext:.2f} > 锚定价位 {price:.2f}")
        # ⚠️ 别用 ✔ ✓ ✗ ✕ 这类符号：msyh.ttc 无字形，会渲染成方框（实测过）
        # ⚠️ 起始行必须是 PT+28（不是 +12）：`_panel` 的「此刻 HH:MM」就画在 PT+11，
        #    同一行放两段文字必然互压（实测第一版把「此刻 09-09 17:30」压掉了一半）。
        for _k, _s in enumerate((f"{_ineq}　（越过，判据自证）",
                                 "→ 「此处是转折点」被直接否证",
                                 "→ 推送「已撤销（price_break）」")):
            C.text(PR - 4, PT + 28 + 16 * _k, _s, PAL["old"], 10, "end")

    _panel(C, D_of(bars, idx_of), y, f"② 点作废当根　{bars[t_break].dt:%m-%d %H:%M}"
                                    f"（报出后 {t_break - t_raise} 根）",
           ["判据：价格越过锚定价位（买点看新低、卖点看新高）——只对「尚未坐实」的段适用",
            "这一条是唯一以「破极值」为失效依据的判定（段背驰窗口反而以破极值为成立条件）"],
           t_break, s_break, win,
           extra={"anchor": _pick_anchor(s_break, a_dt) or a_raise, "hi_bis": None, "fn": f2},
           include_px=[price])
    y += PANEL_H

    # ---------- 幅③ 结局
    # “段是否滚动过”按**结束时刻**比较（`end_dt` 是极值口径，两者都要看才严谨）
    rolled = ((getattr(a_fin, "end_fx_dt", None) or a_fin.end_dt)
              != (getattr(a_raise, "end_fx_dt", None) or a_raise.end_dt))

    def f3(C, xs, ys, mi, snap, PT, PB, lo_p, hi_p):
        if not (lo_p <= price <= hi_p):
            return                                    # 见 `_tri` 的告警：视野外会画到说明行里
        C.line(PL, ys(price), PR, ys(price), PAL["mut"], 1.0, (3, 4))
        i = idx_of.get(getattr(a_fin, "end_fx_dt", None) or a_fin.end_dt)
        j = idx_of.get(getattr(a_raise, "end_fx_dt", None) or a_raise.end_dt)
        for k, col in ((j, PAL["mut"]), (i, PAL["seg"])):
            if k is None:
                continue
            C.line(xs(k) - 7, ys(price) - 7, xs(k) + 7, ys(price) + 7, col, 1.8)
            C.line(xs(k) - 7, ys(price) + 7, xs(k) + 7, ys(price) - 7, col, 1.8)
            C.dot(xs(k), ys(price), col, 2.6)
        if j is not None:
            C.text(xs(j) + 10, ys(price) + 20, "【已作废·不复活】", PAL["mut"], 10.5)
        if i is not None and i != j:
            C.text(xs(i) + 10, ys(price) - 12, "【该段最终端点·已滚动】", PAL["seg"], 10.5)

    _panel(C, D_of(bars, idx_of), y,
           f"③ 该段后来怎么了　（截至 {bars[len(bars) - 1].dt:%m-%d %H:%M} 的最终结构，窗口仍聚焦该段）",
           [(f"锚定段端点从 {a_raise.end_dt:%m-%d %H:%M} 滚到了 {a_fin.end_dt:%m-%d %H:%M}"
             f"（{a_fin.bi_indices[1] - a_fin.bi_indices[0] + 1} 笔）—— 这正是「暂定会重绘」的由来"
             if rolled else "该段端点此后未再滚动"),
            "灰色交叉＝原始标记位（已作废、且同一锚点不再复活）；黑色交叉＝该段最终端点"],
           len(bars) - 1, s_fin, win,
           extra={"anchor": a_fin, "hi_bis": a_fin.bi_indices, "fn": f3},
           include_px=[price])
    y += PANEL_H + 8

    C.text(PL - 34, y,
           "黑三角＝买卖点标记（灰色＝已作废）　交叉＝作废位　粗黑虚线＝锚定段　"
           "深紫＝成员笔　绿竖线＝报出根　橙竖线＝作废根",
           PAL["mut"], 10.5)
    C.text(PL - 34, y + 16,
           "结论：早触发的点走「暂定」通道 —— 不落库、不记账，撤销时补发一条「已撤销」，"
           "确认时升级为「已确认」；用户不会收到「永不回收」的假信号。",
           PAL["old"], 10.5)
    H = y + 28
    meta = dict(sym=sym, iv=iv, kind=kind_cn, t_raise=t_raise, t_break=t_break,
                gap=t_break - t_raise, price=price, rolled=rolled,
                # 自证：作废那根**确实**越过了锚定价位（否则是画错了根）
                brk_ok=(float(bars[t_break].low) < price if is_buy
                        else float(bars[t_break].high) > price),
                brk_bar=(f"low={float(bars[t_break].low):.2f} high={float(bars[t_break].high):.2f}"
                         if is_buy else
                         f"high={float(bars[t_break].high):.2f} low={float(bars[t_break].low):.2f}"),
                t_raise_s=f"{bars[t_raise].dt:%m-%d %H:%M}",
                t_break_s=f"{bars[t_break].dt:%m-%d %H:%M}")
    return C.P, H, meta


def t_fin_end(a_fin, idx_of, default):
    return idx_of.get(a_fin.end_dt, default)


def D_of(bars, idx_of):
    return dict(bars=bars, idx_of=idx_of)


# ================================================================ 入口
def _events_once(sym, iv, bars):
    """一次回放：首次报点 + 段诞生（与四联图同一口径，显式钉 segment_formed）。"""
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    first, born = {}, {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        for s in eng.seg_list:
            born.setdefault(str(s.start_dt), i)
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if r is not None and getattr(r, "has_signal", False):
                first.setdefault((str(r.point_type), str(getattr(r, "seg_start_dt", None))), i)
    return first, born


def make_how(sym: str, iv: str) -> dict | None:
    from draw_trigger_sequence import collect
    D = collect(sym, iv)
    if D is None:
        return None
    P, H, meta = build_how(D)
    return _emit(P, H, f"trigger_how_{sym}_{iv}", f"{meta['kind']} 触发示意图 {sym} {iv}", meta)


def make_cancel(sym: str, iv: str) -> dict | None:
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    first, born = _events_once(sym, iv, bars)
    {b.dt: i for i, b in enumerate(bars)}
    snaps_cache: dict[int, dict] = {}

    def snaps_at(i):
        if i not in snaps_cache:
            eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
            for k in range(_SEG_REPLAY_WARMUP, min(i, len(bars) - 1) + 1):
                with contextlib.suppress(Exception):
                    eng.update(bars[k])
            snaps_cache[i] = dict(s_buy=_snap(eng, "buy"), s_sell=_snap(eng, "sell"))
        return snaps_cache[i]

    built = build_cancel(sym, iv, bars, first, born, snaps_at)
    if built is None:
        return None
    P, H, meta = built
    return _emit(P, H, f"trigger_cancel_{sym}_{iv}",
                 f"{meta['kind']} 取消示意图 {sym} {iv}", meta)


def _emit(P, H, stem: str, title: str, meta: dict) -> dict:
    import math

    H = int(math.ceil(float(H)))          # 说明框按文字长度算出的高度是浮点，画布必须整数
    out = os.path.join(_BASE, "OUT")
    os.makedirs(out, exist_ok=True)
    svg, png = os.path.join(out, stem + ".svg"), os.path.join(out, stem + ".png")
    with open(svg, "w", encoding="utf-8") as f:
        f.write(to_svg(P, H, title))
    to_png(P, H, png)
    meta.update(svg=svg, png=png, H=H)
    return meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol", nargs="?")
    ap.add_argument("interval", nargs="?")
    ap.add_argument("--batch", nargs="*", default=None, help="SYM:IV [SYM:IV ...]")
    ap.add_argument("--only", choices=("how", "cancel", "both"), default="both")
    a = ap.parse_args()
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
        if a.only in ("how", "both"):
            m = make_how(sym, iv)
            print(f"[触发] {sym} {iv}：" + (f"{m['kind']}　报出 {m['t2_s']} vs 旧档 {m['t3_s']}"
                                          f"（提前 {m['wait']} 根）" if m else "无样本"))
            if m:
                print(f"        📄 {m['png']}")
            else:
                rc = 1
        if a.only in ("cancel", "both"):
            m = make_cancel(sym, iv)
            print(f"[取消] {sym} {iv}：" + (f"{m['kind']}　报出 {m['t_raise_s']} → "
                                          f"作废 {m['t_break_s']}（{m['gap']} 根）"
                                          + ("，段端点此后滚动过" if m["rolled"] else "")
                                          + f"　[自证 作废根 {m['brk_bar']} vs 锚定价位 "
                                            f"{m['price']:.2f} → "
                                            + ("越过 OK" if m["brk_ok"] else "未越过(NG) 画错了根")
                                            + "]"
                                          if m else "没有「点作废」样本"))
            if m:
                print(f"        📄 {m['png']}")
            else:
                rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
