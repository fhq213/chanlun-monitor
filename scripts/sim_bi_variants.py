"""离线「笔」变体模拟器 —— 评估放宽规则⑤（终点取极值分型）的效果。

## 为什么需要它
czsc 的笔在**编译模块**里，改它等于自研一套笔，且会连带改变段/中枢/背驰/买卖点的全部口径。
所以在动引擎之前，先用**离线模拟**在真实K线上把不同口径并排跑出来，看效果值不值得改。

## 它是怎么做的（重要：先对拍，再对比）
1. 取与引擎**同一份K线快照**（`chartapi.service.get_bars`），保证数据同源。
2. **自建前端管线**：包含处理 → 分型识别 → 62课筛选。（不能用 `analyzer.fx_list`：
   实测它**不含全部分型**，例如庚0 那组 6 根里，起点那个底分型就不在 `fx_list` 里。）
3. **对拍校验**：把 czsc 实际 `bi_list` 的每个端点，去我方分型序列里找匹配；
   命中率高才有资格谈"对比"——否则模拟器本身就不成立。
4. 在同一分型序列上跑多套配对口径，输出笔数 / 跨度 / 逐段端点。

## 口径定义
- **终点策略 `extreme`（= czsc 现状，规则⑤）**：向上笔的终点取"这一段里最高的那个顶分型"，
  向下笔取最低的底分型。
- **终点策略 `first`（= 放宽⑤）**：向上笔在"**第一个**与起点距离达标的顶分型"处结束，
  不再要求它是极值顶。
- `min_gap`：两分型中间K线的最小间距。czsc = 3（不共用K线 / 整笔≥6根）；严笔 = 4（整笔≥7根）。

用法：
    .venv/Scripts/python.exe scripts/sim_bi_variants.py [symbol] [interval]
"""
from __future__ import annotations

import os
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

STOP_POLICY = os.getenv("SIM_STOP_POLICY", "touch")   # touch(偏细) / exceed(偏粗)

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "OUT")


# ---------------------------------------------------------------- 数据结构
@dataclass
class NB:
    """无包含K线（合并后）。"""
    dt: datetime
    high: float
    low: float
    n: int = 1          # 由多少根原始K线合并而来


@dataclass
class FX:
    i: int              # 在 NB 序列中的下标
    dt: datetime
    price: float
    kind: str           # 'G' 顶 / 'D' 底


@dataclass
class Bi:
    i0: int             # 起点在 NB 中的下标
    i1: int
    kind: str           # 'up' / 'down'


# ---------------------------------------------------------------- 1. 包含处理
def merge_include(bars) -> list[NB]:
    """标准包含处理：向上取「高高低高」，向下取「低低高低」。"""
    out: list[NB] = []
    direction: str | None = None
    for b in bars:
        cur = NB(dt=b.dt, high=float(b.high), low=float(b.low), n=1)
        if len(out) < 1:
            out.append(cur)
            continue
        k = out[-1]
        if len(out) >= 2:
            p = out[-2]
            if k.high > p.high and k.low > p.low:
                direction = "up"
            elif k.high < p.high and k.low < p.low:
                direction = "down"
        contained = ((cur.high >= k.high and cur.low <= k.low)
                     or (cur.high <= k.high and cur.low >= k.low))
        if contained and direction is not None:
            if direction == "up":
                k.high, k.low = max(k.high, cur.high), max(k.low, cur.low)
            else:
                k.high, k.low = min(k.high, cur.high), min(k.low, cur.low)
            k.n += 1
        else:
            out.append(cur)
    return out


# ---------------------------------------------------------------- 2. 分型识别
def detect_fx(nb: list[NB]) -> list[FX]:
    """严格分型：中间K的高最高且低最高 = 顶；低最低且高最低 = 底。"""
    out: list[FX] = []
    for i in range(1, len(nb) - 1):
        a, b, c = nb[i - 1], nb[i], nb[i + 1]
        if b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low:
            out.append(FX(i, b.dt, b.high, "G"))
        elif b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high:
            out.append(FX(i, b.dt, b.low, "D"))
    return out


# ---------------------------------------------------------------- 3. 62课筛选
def filter_fx(fxs: list[FX]) -> list[FX]:
    """62课：相邻同性质分型，只保留更极端的（顶保留更高的，底保留更低的）。"""
    out: list[FX] = []
    for f in fxs:
        if out and out[-1].kind == f.kind:
            keep_new = (f.price > out[-1].price) if f.kind == "G" else (f.price < out[-1].price)
            if keep_new:
                out[-1] = f
            continue
        out.append(f)
    return out


# ---------------------------------------------------------------- 4. 配对成笔
def build_bi(fxs: list[FX], min_gap: int, policy: str) -> list[Bi]:
    """按给定口径把分型序列连成笔。

    `policy="extreme"`：终点取该方向上的**极值**分型（czsc 现状 / 规则⑤）。
    `policy="first"`  ：终点取**第一个**间距达标的反向分型（放宽⑤）。
    """
    out: list[Bi] = []
    i = 0
    n = len(fxs)
    while i < n - 1:
        start = fxs[i]
        want = "G" if start.kind == "D" else "D"
        best: int | None = None
        j = i + 1
        while j < n:
            f = fxs[j]
            if f.kind == want and (j - i) >= min_gap:
                if policy == "first":
                    best = j
                    break
                # extreme：持续锚定到更极端的反向分型
                if best is None or ((f.price > fxs[best].price) if want == "G" else (f.price < fxs[best].price)):
                    best = j
            j += 1
        if best is None:
            break
        out.append(Bi(i0=i, i1=best, kind="up" if want == "G" else "down"))
        i = best
    return out


# ---------------------------------------------------------------- 5. 对拍校验
def endpoint_hit_rate(czsc_bis, fxs: list[FX]) -> tuple[int, int, list]:
    """czsc 的每个笔端点，应能在我方分型序列里找到同价同类型的那个。"""
    pool = {(round(f.price, 4), f.kind) for f in fxs}
    hit = miss = 0
    misses: list = []
    for b in czsc_bis:
        for fx, want in ((b.fx_a, "D" if str(b.direction).endswith("向上") else "G"),
                         (b.fx_b, "G" if str(b.direction).endswith("向上") else "D")):
            key = (round(float(fx.fx), 4), want)
            if key in pool:
                hit += 1
            else:
                miss += 1
                if len(misses) < 6:
                    misses.append((str(fx.dt), float(fx.fx), want))
    return hit, miss, misses


# ---------------------------------------------------------------- 6. 加法式拆分（最安全的"放宽⑤"）
def _more_extreme(a: FX, b: FX) -> bool:
    """a 是否比 b 更极端（顶：更高；底：更低）。"""
    return a.price > b.price if a.kind == "G" else a.price < b.price


def refine_within(czsc_bis, fxs: list[FX], min_gap: int) -> list[tuple[int, int]]:
    """**只拆 czsc 已有的笔**：外部边界完全不动，只把内部被吞掉的摆动补回来。

    两条硬性口径（2026-09-26 用户指出初版两个 bug 后修正）：
    1. **分型取极值**：候选终点不是"第一个够距离的反向分型"，而是**该方向上的极值分型**
       （顶取最高、底取最低），直到遇到一个"同向分型"（说明这一腿走完了）才收笔。
       —— 修正"连到第一个底，忽略了后面更低的底"。
    2. **起点后移**：若在找到候选终点之前，出现了比起点**更极端**的同向分型，
       就把起点后移到那一个。—— 修正"连到了不是最低的那个底"。
    收尾时若原笔终点与当前腿类型相同，则用**更极端的那个**替换终点（同样是取极值口径）。

    保证：腿与腿**严格反向交替**、**首尾相接**（函数末尾自校验）。
    """
    # 端点匹配：用 (价格, 类型) 但**从上一个端点向后搜索** ——
    # ① 同一价格可能重复出现，只按价格查会取错（实测踩过）；
    # ② czsc 的分型时间戳与我的 NewBar 时间戳口径不完全一致，不能按 dt 查。
    # 按位置向后搜索同时解决两者，并保证笔与笔天然串联。
    def find_from(start: int, price: float, kind: str) -> int | None:
        for k in range(max(0, start), len(fxs)):
            if fxs[k].kind == kind and abs(fxs[k].price - price) < 1e-9:
                return k
        return None

    out: list[tuple[int, int]] = []
    prev_end = 0
    missed = 0
    for b in czsc_bis:
        up = str(b.direction).endswith("向上")
        i0 = find_from(prev_end, float(b.fx_a.fx), "D" if up else "G")
        if i0 is None:
            missed += 1
            continue
        i1 = find_from(i0 + 1, float(b.fx_b.fx), "G" if up else "D")
        if i1 is None or i1 <= i0:
            missed += 1
            continue
        prev_end = i1
        n_before = len(out)
        cur = i0
        while cur < i1:
            want = "G" if fxs[cur].kind == "D" else "D"
            best: int | None = None
            j = cur + 1
            while j <= i1:
                f = fxs[j]
                if f.kind == want:
                    # 候选终点：取该方向上的**极值**（而非第一个）
                    # ⚠️ 间距必须用**无包含K线下标** `f.i` 之差，不能用**分型列表下标**之差！
                    #    两者完全不同：分型列表里"相邻"的两个分型，在无包含K线上可能隔好几根
                    #    （实测踩过：用列表下标判间距 → 大量合法的更极值分型被误判"太近"，
                    #     例如 21:30 顶(84501) 与 22:15 底(83948) 在列表里只隔 1，
                    #     却在K线上相距 3 根 → 本该连上，却被跳过，转而连到了更远但更高的底 84380）。
                    if (fxs[j].i - fxs[cur].i) >= min_gap and (best is None or _more_extreme(f, fxs[best])):
                        best = j
                elif best is None and _more_extreme(f, fxs[cur]):
                    # 起点还没定稳：出现更极端的同向分型 → 起点后移。
                    # ⚠️ 必须**同步把上一条腿的终点也延到这个更极值的分型**，
                    #    否则下一条腿的起点变了而上一条腿没动 → 留下断口（实测踩过）。
                    if out and fxs[out[-1][1]].kind == f.kind:
                        out[-1] = (out[-1][0], j)
                    cur = j
                    want = "G" if fxs[cur].kind == "D" else "D"
                elif best is not None and _more_extreme(f, fxs[cur]) and STOP_POLICY == "exceed":
                    # 【口径B·偏粗】只有同向分型**超过起点**时才收笔。
                    # 实测缺点：单调上涨的长笔里，底永远不创新低 → 一腿到底（重点区段 1 条）。
                    break
                elif best is not None and STOP_POLICY == "touch":
                    # 【口径A·偏细】出现同向分型即收笔（当前默认）。
                    break
                j += 1
            if best is None:
                break
            out.append((cur, best))
            cur = best
        # ---- 收尾：把剩余部分对齐到原笔终点（**无条件闭合**，否则会留下断口）----
        if cur != i1:
            if fxs[cur].kind != fxs[i1].kind:
                out.append((cur, i1))                    # 反向 → 补一条腿
            elif len(out) > n_before:
                out[-1] = (out[-1][0], i1)               # 同向 → 把本笔最后一条腿延到 i1
            else:
                out.append((i0, i1))                     # 本笔一条腿都没产出 → 整段保留

    # ---- 自校验：严格交替 + 首尾相接 ----
    bad_dir = [k for k in range(1, len(out))
               if fxs[out[k][0]].kind == fxs[out[k - 1][0]].kind]
    bad_link = [k for k in range(1, len(out)) if out[k][0] != out[k - 1][1]]
    bad_kind = [k for k in out if fxs[k[0]].kind == fxs[k[1]].kind]
    if missed:
        print(f"  （端点匹配失败跳过 {missed} 条 czsc 笔）")
    if bad_dir or bad_link or bad_kind:
        print(f"  ⚠️ 自校验未通过：不交错 {len(bad_dir)} 处、不接续 {len(bad_link)} 处、"
              f"两端同类型 {len(bad_kind)} 条")
    else:
        print(f"  ✅ 自校验通过：{len(out)} 条腿严格反向交替、首尾相接")
    return out


def render_svg(bars, czsc_bis, pairs: list[tuple[int, int]], fxs: list[FX],
               dt_from: datetime, dt_to: datetime, out_path: str) -> str:
    """把"czsc 现状"与"V5 拆分后"在同一区段**上下两个面板**画出来（手绘 SVG，无第三方依赖）。"""
    sel = [(k, b) for k, b in enumerate(bars) if dt_from <= b.dt <= dt_to]
    if not sel:
        return ""
    ii = {k: n for n, (k, _) in enumerate(sel)}
    hi = max(float(b.high) for _, b in sel)
    lo = min(float(b.low) for _, b in sel)
    pad = (hi - lo) * 0.05 or 1.0
    hi, lo = hi + pad, lo - pad

    PADL, PADR, PH = 58.0, 18.0, 190.0
    cw = (680.0 - PADL - PADR) / max(1, len(sel))
    Y1, Y2 = 34.0, 300.0            # 两个面板的纵向原点
    def px(k):
        return PADL + (ii.get(k, 0) + 0.5) * cw
    def py(p):
        return (hi - p) / (hi - lo) * PH

    def candles(y0: float) -> str:
        o = []
        for k, b in sel:
            x = px(k)
            col = "#D94A4A" if float(b.close) >= float(b.open) else "#2E9E7B"
            o.append(f'<line x1="{x:.1f}" y1="{y0 + py(float(b.high)):.1f}" '
                     f'x2="{x:.1f}" y2="{y0 + py(float(b.low)):.1f}" '
                     f'stroke="{col}" stroke-width="0.7"/>')
            ya, yb = y0 + py(float(b.open)), y0 + py(float(b.close))
            o.append(f'<rect x="{x - cw * 0.32:.1f}" y="{min(ya, yb):.1f}" '
                     f'width="{max(0.8, cw * 0.64):.1f}" height="{max(0.8, abs(ya - yb)):.1f}" '
                     f'fill="{col}"/>')
        return "".join(o)

    def poly(pts, y0, col, w):
        if len(pts) < 2:
            return ""
        d = " ".join(f"{x:.1f},{y0 + y:.1f}" for x, y in pts)
        return f'<polyline points="{d}" fill="none" stroke="{col}" stroke-width="{w}"/>'

    def segs(pairs, y0, col, w):
        """**逐段独立画线**（不连成一条折线）—— 万一序列有断口，也不会画出假线。"""
        o = []
        for a, b in pairs:
            o.append(f'<line x1="{a[0]:.1f}" y1="{y0 + a[1]:.1f}" '
                     f'x2="{b[0]:.1f}" y2="{y0 + b[1]:.1f}" '
                     f'stroke="{col}" stroke-width="{w}" stroke-linecap="round"/>')
        return "".join(o)

    ks = [k for k, _ in sel]
    kby = {bars[k].dt: k for k in ks}

    top_pairs = []
    for b in czsc_bis:
        k0, k1 = kby.get(b.sdt), kby.get(b.edt)
        if k0 is None or k1 is None:
            continue
        up = str(b.direction).endswith("向上")
        top_pairs.append(((px(k0), py(float(b.low) if up else float(b.high))),
                          (px(k1), py(float(b.high) if up else float(b.low)))))

    bot_pairs = []
    for i, j in pairs:
        k0, k1 = kby.get(fxs[i].dt), kby.get(fxs[j].dt)
        if k0 is None or k1 is None:
            continue
        bot_pairs.append(((px(k0), py(fxs[i].price)), (px(k1), py(fxs[j].price))))

    svg = "".join([
        '<svg viewBox="0 0 680 540" width="100%" xmlns="http://www.w3.org/2000/svg">',
        '<rect width="680" height="540" fill="#ffffff"/>',
        f'<text x="16" y="20" font-family="system-ui" font-size="13" fill="#1F2328">'
        f'上 · czsc 现状（蓝线 {len(top_pairs)} 条笔）</text>',
        candles(Y1), segs(top_pairs, Y1, "#185FA5", 2.6),
        '<line x1="16" y1="266" x2="664" y2="266" stroke="#E5E7EB" stroke-width="0.8"/>',
        f'<text x="16" y="286" font-family="system-ui" font-size="13" fill="#1F2328">'
        f'下 · 加法式拆分后（橙线 {len(bot_pairs)} 条笔，取极值 + 严格交替）</text>',
        candles(Y2), segs(bot_pairs, Y2, "#D85A30", 1.9),
        f'<text x="16" y="524" font-family="system-ui" font-size="12" fill="#5F5E5A">'
        f'区段 {dt_from:%m-%d %H:%M} ~ {dt_to:%m-%d %H:%M}　'
        f'同一份K线、同一套分型序列，只改「终点是否必须取极值」</text>',
        "</svg>",
    ])
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(svg)
    return out_path


# ---------------------------------------------------------------- 主流程
def main() -> int:
    symbol = (sys.argv[1] if len(sys.argv) > 1 else "BTCUSDT").upper()
    interval = sys.argv[2] if len(sys.argv) > 2 else "15m"

    from chartapi import service
    bars = service.get_bars(symbol, interval)
    engine = service.get_engine(symbol, interval)
    czsc_bis = list(engine.bi_list)
    print(f"=== {symbol} {interval} ===  原始K线 {len(bars)} 根，czsc 笔 {len(czsc_bis)} 条")

    nb = merge_include(bars)
    fxs_raw = detect_fx(nb)
    fxs = filter_fx(fxs_raw)
    print(f"包含处理: {len(bars)} 根 → {len(nb)} 根无包含K线（合并比 {len(bars)/len(nb):.2f}）")
    print(f"分型识别: 原始 {len(fxs_raw)} 个 → 62课筛选后 {len(fxs)} 个")

    hit, miss, misses = endpoint_hit_rate(czsc_bis, fxs)
    total = hit + miss
    print(f"\n【对拍校验】czsc 笔端点 {total} 个中，能在我的分型序列里找到的: "
          f"{hit} 个（命中率 {hit/total*100:.1f}%）")
    if misses:
        print("   未命中的前几个（说明我的分型口径与 czsc 有差）:")
        for m in misses:
            print(f"     {m[0]}  价 {m[1]}  类型 {m[2]}")

    print("\n【变体对比】")
    print(f"{'变体':<40}{'笔数':>6}{'跨度中位':>10}{'跨度最大':>10}")
    variants = [
        ("V0 czsc 实际（基线）", None),
        ("V1 extreme + gap3（自建，复刻失败）", ("extreme", 3)),
        ("V2 first + gap3（全图改用放宽⑤）", ("first", 3)),
        ("V5 加法式拆分 gap3 ← 推荐", "refine3"),
        ("V6 加法式拆分 gap4（严笔口径下拆）", "refine4"),
    ]
    results = {}
    for name, cfg in variants:
        if cfg is None:
            bis = czsc_bis
            spans = [getattr(b, "length", 0) for b in bis]
        elif isinstance(cfg, str):
            gap = 3 if cfg == "refine3" else 4
            pairs = refine_within(czsc_bis, fxs, gap)
            spans = [fxs[j].i - fxs[i].i for i, j in pairs]
            bis = pairs
        else:
            bis = build_bi(fxs, cfg[1], cfg[0])
            spans = [fxs[b.i1].i - fxs[b.i0].i for b in bis]
            # 自建 V1/V2 是"从零重建"，不保证接续（本就不用于落地），故不跑自校验
            print("  （自建变体：仅作参考，不参与自校验）")
        results[name] = (bis, spans)
        med = int(statistics.median(spans)) if spans else 0
        mx = max(spans) if spans else 0
        print(f"{name:<40}{len(spans):>6}{med:>10}{mx:>10}")

    # ---- 重点区段：那条长笔在原笔内的拆分结果 ----
    print("\n【重点区段】czsc 那条长笔（82875 → 85255）在 V5 下被拆成几条")
    pairs = results["V5 加法式拆分 gap3 ← 推荐"][0]
    sel = [(i, j) for i, j in pairs
           if 82000 < fxs[i].price < 86000 and 82000 < fxs[j].price < 86000
           and fxs[i].dt >= datetime(2026, 9, 24, 9, 0)]
    for i, j in sel[:14]:
        print(f"  {fxs[i].dt} → {fxs[j].dt}  {fxs[i].kind}→{fxs[j].kind}  "
              f"{fxs[i].price:.0f}→{fxs[j].price:.0f}  （跨 {fxs[j].i - fxs[i].i} 根无包含K线）")
    print(f"  （该区段共 {len(sel)} 条）")

    # ---- 出图：按「本次确定的规则」出 3 个区段 ----
    # 本次确定口径 = touch 收笔 + 取极值 + 起点后移 + 62课筛选 + **要求两分型间有独立K线(gap>=4)**
    from datetime import datetime as _dt
    pairs_new = refine_within(czsc_bis, fxs, 4)
    print(f"\n【本次确定口径】gap4（要求独立K线）+ touch 收笔 → 共 {len(pairs_new)} 条腿")
    regions = [
        ("sim_bi_r1", _dt(2026, 9, 24, 6, 0), _dt(2026, 9, 25, 16, 0), "那条长笔所在区段"),
        ("sim_bi_r2", _dt(2026, 9, 21, 0, 0), _dt(2026, 9, 22, 12, 0), "另一段震荡"),
        ("sim_bi_r3", _dt(2026, 9, 17, 0, 0), _dt(2026, 9, 18, 12, 0), "再往前的区段"),
    ]
    for name, a, b, desc in regions:
        p = render_svg(bars, czsc_bis, pairs_new, fxs, a, b,
                       os.path.join(OUT_DIR, name + ".svg"))
        if p:
            print(f"出图: {p}   （{desc}）")

    sel2 = [(i, j) for i, j in pairs_new
            if 82000 < fxs[i].price < 86000 and 82000 < fxs[j].price < 86000
            and fxs[i].dt >= _dt(2026, 9, 24, 9, 0)]
    print(f"\n【重点区段·新口径】共 {len(sel2)} 条腿：")
    for i, j in sel2[:16]:
        print(f"  {fxs[i].dt} → {fxs[j].dt}  {fxs[i].kind}→{fxs[j].kind}  "
              f"{fxs[i].price:.0f}→{fxs[j].price:.0f}  （跨 {fxs[j].i - fxs[i].i} 根）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
