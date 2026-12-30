"""**分型成立 / 笔成立 / 段诞生** 三个时刻的逐根测量（验证"分型确立当根就能报"还差多少）。

用户的判据（2026-09-26 原话）：
> 虚拟段必须有三笔，但第三笔是**虚拟笔**；第三笔出现分型、成为虚拟笔的那一刻，
> 虚拟段就跟着成型了，此时若虚拟段符合买卖点判断，这个分型就是**马上要报的那个买卖点**。

所以要量的就是三件事在同一条段端点上的先后：
    ① `t_fx`  —— 段端点那个**有效分型**第一次出现在 `pipeline.fxs` 里的那根
    ② `t_bi`  —— 以它为终点的**笔**第一次出现在 `pipeline.bis` 里的那根
    ③ `t_seg` —— 该段第一次出现在 `eng.seg_list` 里的那根（＝现在的报点时刻）

`gap = t_seg − t_fx` 就是"分型成立当根就报"这一档还能拿回的根数。

用法：
    .venv/Scripts/python.exe scripts/probe_fx_timing.py BTCUSDT 15m
    .venv/Scripts/python.exe scripts/probe_fx_timing.py BNBUSDT 15m --kind seg_buy2
    .venv/Scripts/python.exe scripts/probe_fx_timing.py BTCUSDT 15m --trace "08-27 18:15"
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from probe_seg_point import _CN  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402


def collect(sym: str, iv: str) -> dict:
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                               # 强制建出 `_bi_pipe`
    fx_first: dict = {}       # 分型 dt → 第一次出现在有效分型序列的那根
    bi_first: dict = {}       # 笔 edt → 第一次出现在笔列表的那根
    seg_born: dict = {}       # 段 start_dt → 第一次出现在 seg_list 的那根
    seg_conf: dict = {}       # 段 start_dt → confirmed 第一次为 True 的那根
    pts: dict = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                             # noqa: BLE001
            continue
        pipe = getattr(eng, "_bi_pipe", None)
        if pipe is not None:
            for f in pipe.fxs:
                fx_first.setdefault(f.dt, i)
            for b in pipe.bis:
                bi_first.setdefault(b.edt, i)
        segs = eng.seg_list
        for s in segs:
            seg_born.setdefault(s.start_dt, i)
            if getattr(s, "confirmed", False):
                seg_conf.setdefault(s.start_dt, i)
        for chk, is_buy in ((eng.check_segment_buy_point, True),
                            (eng.check_segment_sell_point, False)):
            try:
                r = chk()
            except Exception:                                         # noqa: BLE001
                continue
            if not (r is not None and getattr(r, "has_signal", False)):
                continue
            si = getattr(r, "seg_idx", -1)
            if not 0 <= si < len(segs):
                continue
            k = (str(r.point_type), str(getattr(r, "seg_start_dt", None)))
            if k in pts:
                continue
            seg = segs[si]
            i1 = seg.bi_indices[1]
            bis_now = list(eng.bi_list)
            last_edt = bis_now[i1].edt if 0 <= i1 < len(bis_now) else seg.end_dt
            pts[k] = dict(kind=str(r.point_type), is_buy=is_buy, t=i,
                          anchor=seg.start_dt, end_dt=seg.end_dt,
                          last_bi_edt=last_edt, n_bi=i1 - seg.bi_indices[0] + 1,
                          price=float(getattr(r, "signal_price", 0) or 0),
                          seg_conf=bool(getattr(seg, "confirmed", False)),
                          seg_kind=str(getattr(seg, "kind", "")))
    return dict(sym=sym, iv=iv, bars=bars, fx_first=fx_first,
                bi_first=bi_first, seg_born=seg_born, seg_conf=seg_conf, pts=pts)


def _bar(bars, i):
    return f"#{i} {bars[i].dt:%m-%d %H:%M}" if i is not None and 0 <= i < len(bars) else "—"


def _dump_bis(pipe, bis, upto: int, k: int = 8) -> str:
    out = []
    for j in range(max(0, upto - k + 1), min(upto + 1, len(bis))):
        b = bis[j]
        out.append(f"      bi[{j}] {'上' if _dir_up(b) else '下'} "
                   f"{b.sdt:%m-%d %H:%M}→{b.edt:%m-%d %H:%M}"
                   f"{'  (末笔/待确认)' if j == len(bis) - 1 else ''}")
    return "\n".join(out)


def _dir_up(b) -> bool:
    d = getattr(b, "direction", None)
    name = getattr(d, "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower() == "up"
    return str(d).strip().lower() in ("up", "向上", "上涨")


def trace_seg(sym: str, iv: str, r: dict, bars) -> None:
    """逐根打印「笔尾 + 段列表」，看段为什么比第三笔晚了 N 根。"""
    lo = max(_SEG_REPLAY_WARMUP, (r["t_fx"] or r["t_seg"]) - 3)
    hi = min(len(bars) - 1, (r["t_seg"] or r["t_rep"]) + 2)
    print(f"\n===== 逐根追踪 {sym} {iv} {_CN.get(r['kind'], r['kind'])}"
          f"　锚定段起点 {r['anchor']:%m-%d %H:%M}　段端点 {r['end_dt']:%m-%d %H:%M}"
          f" @ {r['price']:.2f} =====")
    print(f"     ①分型/②笔成立 {_bar(bars, r['t_fx'])}　③段诞生 {_bar(bars, r['t_seg'])}")
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 访问即触发笔缓存/管线构建
    for i in range(_SEG_REPLAY_WARMUP, hi + 1):
        try:
            eng.update(bars[i])
        except Exception:                                             # noqa: BLE001
            continue
        if i < lo:
            continue
        pipe = getattr(eng, "_bi_pipe", None)
        bis = list(pipe.bis) if pipe is not None else []
        segs = eng.seg_list
        marks = []
        if i == r["t_fx"]:
            marks.append("★①分型成立（笔同时成立）")
        if i == r["t_seg"]:
            marks.append("★③段诞生")
        print(f"\n  {_bar(bars, i)}　笔 {len(bis)} 根　段 {len(segs)} 条　"
              f"{' '.join(marks)}")
        print(_dump_bis(pipe, bis, len(bis) - 1, 6))
        tail = segs[-4:]
        for s in tail:
            i0, i1 = s.bi_indices
            star = "  ← 锚定段" if s.start_dt == r["anchor"] else ""
            print(f"      seg {s.direction:4} {s.start_dt:%m-%d %H:%M}→"
                  f"{s.end_dt:%m-%d %H:%M} bi({i0},{i1}) n={i1 - i0 + 1} "
                  f"kind={getattr(s, 'kind', '?')} "
                  f"conf={getattr(s, 'confirmed', None)}{star}")
            if i1 < len(bis):
                print(f"          第{i1 - i0 + 1}笔（末笔）{bis[i1].sdt:%m-%d %H:%M}→"
                      f"{bis[i1].edt:%m-%d %H:%M}")


def run(sym: str, iv: str, kind: str, trace: str) -> int:
    D = collect(sym, iv)
    bars, fx_first, bi_first, seg_born = (D["bars"], D["fx_first"],
                                          D["bi_first"], D["seg_born"])
    rows = []
    for p in D["pts"].values():
        if kind and p["kind"] != kind:
            continue
        # ⚠️ 两个"端点"必须分清（第一版混为一谈，结论就错了）：
        #   `end_dt`       —— 段的**结构端点**（锚极值笔，图上三角就画在这）
        #   `last_bi_edt`  —— 段的**第 3 笔／末笔终点**（＝"第三笔的分型"）
        #   race 成段要求"首笔+回调笔+攻击笔"三笔齐 ⇒ 段诞生应当与 **第 3 笔的分型**同根；
        #   而它可能**早于**结构端点（极值笔在中间那根笔上）。
        t_fx = fx_first.get(p["end_dt"])
        t_fx3 = fx_first.get(p["last_bi_edt"])
        t_bi = bi_first.get(p["end_dt"])
        t_seg = seg_born.get(p["anchor"])
        t_rep = p["t"]
        rows.append(dict(**p, t_fx=t_fx, t_fx3=t_fx3, t_bi=t_bi, t_seg=t_seg, t_rep=t_rep,
                         g_fx_seg=(t_seg - t_fx) if (t_fx is not None and t_seg is not None) else None,
                         g_fx3_seg=(t_seg - t_fx3) if (t_fx3 is not None and t_seg is not None) else None,
                         g_fx_rep=(t_rep - t_fx) if t_fx is not None else None,
                         g_seg_rep=(t_rep - t_seg) if (t_seg is not None) else None,
                         is_ext=(p["end_dt"] != p["last_bi_edt"])))
    if not rows:
        print("没有样本")
        return 1
    print(f"{sym} {iv}　BI_ENGINE={config.BI_ENGINE}　段点 {len(rows)} 个\n")
    print(f"{'类型':8} {'锚定段起点':12} {'结构端点':12} {'第3笔终点':12} {'①分型成立':12} "
          f"{'③段诞生':12} {'报点':12} {'端点→报':>6} {'三笔→段':>6} {'端点偏离':>6}")
    rows.sort(key=lambda r: -(r["g_fx_rep"] or -99))
    for r in rows:
        print(f"{_CN.get(r['kind'], r['kind']):8} {r['anchor']:%m-%d %H:%M}   "
              f"{r['end_dt']:%m-%d %H:%M}   {r['last_bi_edt']:%m-%d %H:%M}   "
              f"{_bar(bars, r['t_fx3']):12} {_bar(bars, r['t_seg']):12} "
              f"{_bar(bars, r['t_rep']):12} {str(r['g_fx_rep']):>6} "
              f"{str(r['g_fx3_seg']):>6} {'是' if r['is_ext'] else '.':>6}")

    def _stat(tag, vals):
        vals = [v for v in vals if v is not None]
        if not vals:
            return
        vals.sort()
        print(f"\n{tag}：中位 {statistics.median(vals):.0f} / 平均 {sum(vals) / len(vals):.1f} / "
              f"范围 {vals[0]}~{vals[-1]} / >0 的 {sum(1 for v in vals if v > 0)}/{len(vals)}")

    _stat("①第3笔终点分型成立 → ③段诞生（应当恒为 0）", [r["g_fx3_seg"] for r in rows])
    _stat("③段诞生 → 报点（新档应当恒为 0）", [r["g_seg_rep"] for r in rows])
    _stat("①段**结构端点**分型成立 → 报点（图上三角到报出的真实延迟）",
          [r["g_fx_rep"] for r in rows])
    n_ext = sum(1 for r in rows if r["is_ext"])
    print(f"\n结构端点 ≠ 第 3 笔终点的样本：{n_ext}/{len(rows)}"
          f"（端点锚在中间的极值笔上 ⇒ 图上三角比段末笔更靠左）")

    # ------------------------------------------------ 用户逻辑的核心断言
    # 「虚拟段的诞生」与「上一段落实」是**同一时刻**。逐段配对验证：
    #   段 i 的 start_dt 排序后，born[i+1] 应当 == conf[i]。
    order = sorted(D["seg_born"], key=lambda d: d)
    pair, miss = [], 0
    for a, b in zip(order, order[1:], strict=False):
        tb, tc = D["seg_born"].get(b), D["seg_conf"].get(a)
        if tb is None or tc is None:
            continue
        pair.append((a, b, tb, tc, tb - tc))
        if tb != tc:
            miss += 1
    print(f"\n【核心断言】新虚拟段诞生 == 上一段落实（同根）："
          f"{len(pair) - miss}/{len(pair)} 同根，差 "
          f"{sorted(abs(x[4]) for x in pair)[:6]} …")
    if miss:
        bad = [x for x in pair if x[4] != 0][:4]
        for a, b, tb, tc, d in bad:
            print(f"    ✗ {a:%m-%d %H:%M} 落实于 #{tc}（{bars[tc].dt:%m-%d %H:%M}）"
                  f"，但新段 {b:%m-%d %H:%M} 诞生于 #{tb}"
                  f"（{bars[tb].dt:%m-%d %H:%M}）→ 差 {d} 根")

    if trace:
        want = datetime.strptime(trace, "%m-%d %H:%M")
        hit = [r for r in rows if (r["end_dt"].month, r["end_dt"].day, r["end_dt"].hour,
                                  r["end_dt"].minute) == (want.month, want.day, want.hour, want.minute)]
        if not hit:
            print(f"\n⚠️ 没有端点恰为 {trace} 的段点")
            return 0
        trace_seg(sym, iv, hit[0], bars)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("--kind", default="", help="只看某一类：seg_buy1~3 / seg_sell1~3")
    ap.add_argument("--trace", default="", help='追踪某个段端点 "MM-DD HH:MM"')
    a = ap.parse_args()
    return run(a.symbol.upper(), a.interval, a.kind, a.trace)


if __name__ == "__main__":
    raise SystemExit(main())
