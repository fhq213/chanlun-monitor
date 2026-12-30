"""段级买卖点**溯源**：把一个段点是"怎么算出来的"完整摊开。

用途（对应"为什么这个标记在这儿？"这类问题）：段点只画一个箭头，**不显示依据**——
比的是哪两段、是趋势还是盘整、力度比多少、中枢是哪几个段构成的，图上都看不到。
本脚本把同一套判据重放一遍并打印中间量。

用法：
    .venv/Scripts/python.exe scripts/probe_seg_point.py BTCUSDT 15m "08-15 12:00"
    .venv/Scripts/python.exe scripts/probe_seg_point.py BTCUSDT 15m --list      # 列出全部段点
    .venv/Scripts/python.exe scripts/probe_seg_point.py ETHUSDT 1h --list

`--list` 会给每个段点打一个**自查标签**（离开段是否高于中枢内同向段的最低点），
方便一眼看出"看起来不合理"的那些。

判据出处（读源码，不是猜）：
  · `segment_points.first_point`：一买 ≡ **段底背驰**，`signal_price = 离开段.low`
  · `chanlun_engine.py:1529` **进入段 = 中枢之前紧邻的同向已确认段**
  · `chanlun_engine.py:1538` **"创新低" = `离开段.low < 进入段.low`**（只跟进入段比）
  · `segment_divergence` 形态三关：离开段突破中枢(ZG/ZD) + 创新高/新低 + 进入段与离开段之间 DIF 回抽 0 轴
  · 力度：`ratio = 离开段 MACD 面积 / 进入段 MACD 面积 < DIV_AREA_RATIO(默认 1.0)` → 背驰
"""
from __future__ import annotations

import os
import statistics
import sys
from collections import Counter
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
if os.path.dirname(_HERE) not in sys.path:
    sys.path.insert(0, os.path.dirname(_HERE))

import config
from chanlun_engine import ChanlunEngine
from chartapi import service
from panels.data import _SEG_REPLAY_WARMUP
from segment_points import _usable, _zs_before

_CN = {
    "seg_buy1": "段一买", "seg_buy2": "段二买", "seg_buy3": "段三买",
    "seg_sell1": "段一卖", "seg_sell2": "段二卖", "seg_sell3": "段三卖",
}


def _replay(sym: str, iv: str, bars):
    """逐根回放，收集每个段点**产出时**的引擎快照（与 panels 的段点回放同源）。

    同时记录 **延迟**（= 产出K线下标 − 锚定段终点的K线下标，单位：根）：
    图上标记画在**锚定段拐点**上，而信号是**若干根之后**才判出来的 —— 这个差值是
    "看起来像事后标记"的真正来源。
    """
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    seen: dict[tuple, dict] = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        b = bars[i]
        try:
            if not eng.update(b):
                continue
        except Exception:                                        # noqa: BLE001
            continue
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                    # noqa: BLE001
                continue
            if not (r is not None and getattr(r, "has_signal", False)):
                continue
            segs = eng.seg_list
            si = getattr(r, "seg_idx", -1)
            if not 0 <= si < len(segs):
                continue
            seg = segs[si]
            ai = idx_of.get(seg.end_dt)
            rec = {"kind": r.point_type, "res": r, "segs": list(segs),
                   "zss": list(eng.seg_zs_list), "si": si,
                   "bis": list(eng.bi_list),        # ← 产出**当时**的笔列表（供画图/核对）
                   "at": b.dt, "ratio": getattr(r, "ratio", None),
                   "prod_i": i, "anchor_i": ai,
                   "delay": (i - ai) if ai is not None else None,
                   "anchor_confirmed": bool(getattr(seg, "confirmed", False))}
            # ⚠️ 只记**首次**产出 —— 那才是"标记第一次出现在图上的时刻"。
            #    同一锚定段在端点滚动期间可能反复成立；若覆盖成最后一次，延迟会虚高
            #    （实测 BTCUSDT 15m：首次口径中位 7 根，末次口径 27 根 —— 差 4 倍）。
            seen.setdefault((r.point_type, str(getattr(r, "seg_start_dt", None))), rec)
    return list(seen.values()), eng


def _detail(rec) -> dict:
    """按引擎同一套规则重算中间量（进入段/中枢/中枢内同向段）。"""
    segs, zss, si = rec["segs"], rec["zss"], rec["si"]
    leave = segs[si]
    zs = _zs_before(zss, si)
    enter, ei = None, -1
    if zs:
        for i in range(zs.seg_indices[0] - 1, -1, -1):
            if _usable(segs[i]) and segs[i].direction == leave.direction:
                enter, ei = segs[i], i
                break
    inner = [(i, float(segs[i].low)) for i in zs.seg_indices
             if segs[i].direction == leave.direction] if zs else []
    inner_min = min((v for _, v in inner), default=None)
    # ⚠️ "上一个同向段"= 离开段**之前紧邻**的同向段（可能在进入段与离开段之间的任何位置，
    #    不限于中枢成员段）。用户说"段一买比上一个下降段还高"指的就是它。
    prev_same, pi = None, -1
    for i in range(si - 1, -1, -1):
        if segs[i].direction == leave.direction:
            prev_same, pi = segs[i], i
            break
    is_buy = "buy" in str(rec["kind"])
    cmp_px = float(leave.low) if is_buy else float(leave.high)
    new_ext = None
    if enter is not None:
        ref = float(enter.low) if is_buy else float(enter.high)
        new_ext = cmp_px < ref if is_buy else cmp_px > ref
    prev_ref = None
    higher_than_prev = None
    if prev_same is not None:
        prev_ref = float(prev_same.low) if is_buy else float(prev_same.high)
        higher_than_prev = (cmp_px > prev_ref) if is_buy else (cmp_px < prev_ref)
    return {"leave": leave, "zs": zs, "enter": enter, "enter_idx": ei,
            "inner": inner, "inner_min": inner_min, "new_extreme": new_ext,
            "prev_same": prev_same, "prev_idx": pi, "prev_ref": prev_ref,
            "higher_than_prev": higher_than_prev,
            "higher_than_inner": (inner_min is not None
                                  and abs(cmp_px - inner_min) > 0.01
                                  and ((cmp_px > inner_min) == is_buy))}


def _show(rec) -> None:
    d = _detail(rec)
    r, leave = rec["res"], d["leave"]
    cn = _CN.get(str(rec["kind"]), rec["kind"])
    tag = "  ⚠️ 该段点价比「中枢内同向最低段」还高（买点）/还低（卖点）" \
        if d["higher_than_inner"] else ""
    print(f"\n{'=' * 88}\n{cn}  产出时间 {rec['at']:%Y-%m-%d %H:%M}"
          f"   级别={getattr(r, 'level', None)}  置信={getattr(r, 'confidence', None)}{tag}")
    print("  ① 锚定段（= **离开段**，段点价格取它的极值）")
    print(f"     [{rec['si']}] {leave.direction}  {leave.start_dt:%m-%d %H:%M} → "
          f"{leave.end_dt:%m-%d %H:%M}  low={float(leave.low):.2f} high={float(leave.high):.2f}"
          f"  kind={getattr(leave, 'kind', '?')}")
    print(f"     段点价 signal_price = {getattr(r, 'signal_price', None)}")
    if d["zs"] is not None:
        z = d["zs"]
        print(f"  ② 参照中枢（段下标 {z.seg_indices}）箱体 zd={float(z.zd):.2f} "
              f"zg={float(z.zg):.2f}  n_seg={getattr(z, 'n_seg', '?')}")
        print("     离开段是否突破中枢: " +
              (f"low {float(leave.low):.2f} < zd {float(z.zd):.2f} ✔"
               if "buy" in str(rec["kind"]) else
               f"high {float(leave.high):.2f} > zg {float(z.zg):.2f} ✔"))
    if d["enter"] is not None:
        e = d["enter"]
        print("  ③ 进入段（**中枢之前紧邻的同向段**，创新高/低的比较基准）")
        print(f"     [{d['enter_idx']}] {e.direction}  {e.start_dt:%m-%d %H:%M} → "
              f"{e.end_dt:%m-%d %H:%M}  low={float(e.low):.2f} high={float(e.high):.2f}")
        print(f"     判据「创新低/高」: leave vs enter → "
              f"{'✔ 通过' if d['new_extreme'] else '✘ 不通过'}"
              f"   （'创新低'只跟**这一根**比，不比中枢内部段）")
    else:
        print("  ③ 进入段: 未找到（应不会出现在已成立的点上，请核查）")
    if d["prev_same"] is not None:
        p = d["prev_same"]
        ref_cn = "低" if "buy" in str(rec["kind"]) else "高"
        print("  ④ 离开段之前紧邻的**同向段**（图上的「上一个下降/上升段」）")
        print(f"     [{d['prev_idx']}] {p.direction}  {p.start_dt:%m-%d %H:%M} → "
              f"{p.end_dt:%m-%d %H:%M}  {ref_cn}={d['prev_ref']:.2f}")
        if d["higher_than_prev"]:
            print(f"     ⇒ 段点价 {getattr(r, 'signal_price', None)} **高于**它的{ref_cn}点 —— "
                  f"这正是你看到的现象。**判据并不要求低于它**：\n"
                  f"        \"创新{'低' if 'buy' in str(rec['kind']) else '高'}\" 只跟**进入段**比"
                  f"（a 段 vs c 段，24/25 课口径），不比中间的同向段。")
        else:
            print(f"     ⇒ 段点价比它的{ref_cn}点更低/高（符合直觉）")
    if d["inner"]:
        print("  ⑤ 中枢**内部**的同向段（仅作对照，不参与判据）：")
        print(f"     {[(i, round(v, 2)) for i, v in d['inner']]}  → 最低 {d['inner_min']}")
    if rec["ratio"] is not None:
        print(f"  ⑥ 力度: ratio = 离开段/进入段 MACD 面积 = {float(rec['ratio']):.4f}"
              f"  （阈值 DIV_AREA_RATIO={config.DIV_AREA_RATIO}，< 即背驰）")
    print(f"  ⑦ 延迟：锚定段终点 {rec['segs'][rec['si']].end_dt:%m-%d %H:%M} → "
          f"产出 {rec['at']:%m-%d %H:%M}，相差 {rec.get('delay')} 根 K 线"
          f"（锚定段当时 {'未确认（虚线段）' if not rec.get('anchor_confirmed') else '已确认'}）")
    print(f"  ⑧ 引擎给出的说明: {getattr(r, 'message', '')}")


def main() -> int:
    argv = sys.argv[1:]
    if len(argv) < 2:
        print(__doc__)
        return 2
    sym, iv = argv[0].upper(), argv[1]
    bars = service.get_bars(sym, iv)
    print(f"{sym} {iv}  K线 {len(bars)}  BI_ENGINE={config.BI_ENGINE}")
    pts, _eng = _replay(sym, iv, bars)
    if not pts:
        print("没有产出任何段点")
        return 1

    if "--list" in argv:
        print(f"\n共 {len(pts)} 个段点：" + str(dict(Counter(p['kind'] for p in pts))))
        print(f"\n{'类型':8} {'产出时间':16} {'段点价':>12}  {'锚定段':>26}  "
              f"{'进入段':>11}  {'中枢内同向最低':>14}  {'延迟(根)':>8} {'虚线段':>6}")
        for rec in sorted(pts, key=lambda r: r["at"]):
            d = _detail(rec)
            cn = _CN.get(str(rec["kind"]), rec["kind"])
            seg = d["leave"]
            ent = (f"{float(d['enter'].low):.2f}" if d["enter"] is not None and "buy" in str(rec["kind"])
                   else (f"{float(d['enter'].high):.2f}" if d["enter"] is not None else "—"))
            inner = "—" if d["inner_min"] is None else f"{d['inner_min']:.2f}"
            mark = (" ⚠️未相对上一同向段创新极值" if d.get("higher_than_prev") else "")
            print(f"{cn:8} {rec['at']:%m-%d %H:%M}      {getattr(rec['res'], 'signal_price', 0):>12.2f}  "
                  f"{seg.start_dt:%m-%d %H:%M}→{seg.end_dt:%m-%d %H:%M}  {ent:>11}  {inner:>14}  "
                  f"{str(rec.get('delay')):>8} {'是' if not rec.get('anchor_confirmed') else '否':>6}{mark}")
        dd = [r["delay"] for r in pts if r.get("delay") is not None]
        if dd:
            dd.sort()
            prov = sum(1 for r in pts if not r.get("anchor_confirmed"))
            print(f"\n延迟（产出 − 锚定段终点，单位 K 线根数）："
                  f"中位 {statistics.median(dd):.0f} / 平均 {sum(dd) / len(dd):.1f} / 范围 {dd[0]}~{dd[-1]}")
            print(f"锚定段当时未确认（即**虚线段产出**）的：{prov}/{len(pts)}"
                  f"   ← 100% 说明是「虚线段出现反向分型即标记」，不是等段确认")
        return 0

    target = " ".join(argv[2:]).strip()
    try:
        want = datetime.strptime(target, "%m-%d %H:%M")
    except ValueError:
        print(f"❌ 时间格式应为 'MM-DD HH:MM'，收到 {target!r}")
        return 2
    hit = [r for r in pts if (r["at"].month, r["at"].day, r["at"].hour, r["at"].minute)
           == (want.month, want.day, want.hour, want.minute)]
    if not hit:
        near = min(pts, key=lambda r: abs((r["at"] - want.replace(year=r["at"].year)).total_seconds()))
        print(f"⚠️ 没有恰好 {target} 的段点；最近的产出时间是 {near['at']:%m-%d %H:%M}"
              f"（{_CN.get(str(near['kind']), near['kind'])}）。用 --list 看全部。")
        return 1
    for rec in hit:
        _show(rec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
