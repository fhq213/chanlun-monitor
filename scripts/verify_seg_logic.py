"""用户「落实段 / 虚拟段 / 虚拟笔」逻辑 → 逐条断言的真盘实测。

用户原话（2026-09-26）拆成 5 条可验证断言：

  A0 前提 —— 段由「连续三笔」构成，且第 3 笔是**虚拟笔**（诞生当根尚未确认）。
  A1 新虚拟段的**诞生** == 上一段的**落实**（同一根）。
  A2 让虚拟笔成立的分型 == 让新虚拟段成立的分型 == 让旧虚拟段落实的分型
     ⇒ 段诞生根 == 该段**末笔（第 3 笔）终点分型**成立的根。
  A3 虚拟段诞生那刻 == 该段参与买卖点判断的开始 == **报点**（同一根）。
  A4 段的**端点分型** == 虚拟笔终点分型
     ⇒ `Segment.end_dt` 应 == `bis[bi_indices[1]].edt`。

⚠️ A4 是本次唯一"部分实现"的一条：代码里 `end_dt/end_px` 锚在**区间内同向笔的极值笔**上
   （中枢 / 斜率 / 背驰 / 段线都依赖它），2026-09-26 另加了 `end_fx_dt` 承载"末笔终点"，
   但**只用于显示层**（标记落点），`end_dt` 本身的语义一字未动。

用法：
    .venv/Scripts/python.exe scripts/verify_seg_logic.py BTCUSDT:15m ETHUSDT:15m BNBUSDT:15m
    .venv/Scripts/python.exe scripts/verify_seg_logic.py BTCUSDT:15m --detail
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402


def scan(sym: str, iv: str) -> dict:
    """逐根回放，记录 4 个时刻 + 每段诞生当根的结构快照。

    所有"第一次出现"都用 `setdefault` —— 要的是**首次**（用户关心的是"当刻就报"）。
    """
    bars = service.get_bars(sym, iv)
    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    _ = eng.bi_list                                 # 强制建出自研笔管线

    fx_first: dict = {}      # 分型 dt → 首次出现在有效分型序列的根
    seg_born: dict = {}      # 段 start_dt → 首次进 seg_list 的根
    seg_conf: dict = {}      # 段 start_dt → confirmed 首次为 True 的根
    seg_snap: dict = {}      # 段 start_dt → 诞生当根的结构快照
    rep: dict = {}           # (kind, seg_start_dt) → 首次报点的根

    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                                       # noqa: BLE001
            continue

        pipe = getattr(eng, "_bi_pipe", None)
        if pipe is not None:
            for f in pipe.fxs:
                fx_first.setdefault(f.dt, i)

        bis = list(eng.bi_list)
        for s in eng.seg_list:
            if s.start_dt not in seg_born:
                i0, i1 = s.bi_indices
                seg_born[s.start_dt] = i
                seg_snap[s.start_dt] = dict(
                    n_bi=i1 - i0 + 1,
                    # 诞生当根，「末笔是否就是笔列表最后一根」= 是否仍是**虚拟笔**
                    last_is_provisional=bool(i1 == len(bis) - 1),
                    last_edt=(bis[i1].edt if 0 <= i1 < len(bis) else None),
                    end_dt=s.end_dt,
                    end_fx=getattr(s, "end_fx_dt", None),
                    conf_at_birth=bool(getattr(s, "confirmed", False)),
                    # ⚠️ 回放起点的**存量段**（warmup 时已在 seg_list 里）不算"诞生"，
                    #    它们的 n_bi / 虚拟笔状态都可能是演化后的中间态 → A0 统计要剔掉。
                    preexisting=bool(i == _SEG_REPLAY_WARMUP),
                )
            if getattr(s, "confirmed", False):
                seg_conf.setdefault(s.start_dt, i)

        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                                   # noqa: BLE001
                continue
            if not (r is not None and getattr(r, "has_signal", False)):
                continue
            si = getattr(r, "seg_idx", -1)
            if not 0 <= si < len(eng.seg_list):
                continue
            k = (str(r.point_type), str(getattr(r, "seg_start_dt", None)))
            rep.setdefault(k, i)

    return dict(sym=sym, iv=iv, bars=bars, fx_first=fx_first, seg_born=seg_born,
                seg_conf=seg_conf, seg_snap=seg_snap, rep=rep)


def _stat(tag: str, vals: list[int]) -> tuple[int, int]:
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        print(f"  {tag}: 无样本")
        return 0, 0
    n_ok = sum(1 for v in vals if v == 0)
    bad = sorted(abs(v) for v in vals if v != 0)
    tail = f"　偏离最大 {bad[-3:]}" if bad else ""
    print(f"  {tag}: {n_ok}/{len(vals)} 同根　中位 {vals[len(vals) // 2]}"
          f" / 范围 {vals[0]}~{vals[-1]}{tail}")
    return n_ok, len(vals)


def run_one(sym: str, iv: str, detail: bool) -> dict:
    D = scan(sym, iv)
    bars, born, conf = D["bars"], D["seg_born"], D["seg_conf"]
    fxf, snap, rep = D["fx_first"], D["seg_snap"], D["rep"]
    # 按 start_dt 升序 = 段的先后顺序
    order = sorted(born, key=lambda d: d)

    print(f"\n===== {sym} {iv}　BI_ENGINE={config.BI_ENGINE}"
          f"　SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}"
          f"　段 {len(order)} 条 / 分型 {len(fxf)} 个 / 报点 {len(rep)} 个 =====")

    # ---- A0 前提：段 >= 3 笔，且第 3 笔是虚拟笔
    # 只统计**回放中诞生**的段（warmup 存量段是中间态，不算）
    live = [d for d in order if not snap[d].get("preexisting")]
    n3 = sum(1 for d in live if snap[d]["n_bi"] >= 3)
    nprov = sum(1 for d in live if snap[d]["last_is_provisional"])
    n_pre = len(order) - len(live)
    print("A0 前提「段 = 连续三笔，第 3 笔为虚拟笔」")
    print(f"  ≥3 笔: {n3}/{len(live)}　末笔在诞生当根仍是虚拟笔: {nprov}/{len(live)}"
          f"　（另有回放起点存量段 {n_pre} 条，不计入）")

    # ---- A1 新段诞生 == 上一段落实
    print("A1 新虚拟段诞生 == 上一段落实（同根）")
    g1 = []
    for a, b in zip(order, order[1:], strict=False):
        tb, tc = born.get(b), conf.get(a)
        if tb is not None and tc is not None:
            g1.append(tb - tc)
    _stat("段 i 落实 ↔ 段 i+1 诞生", g1)
    if detail:
        for a, b in zip(order, order[1:], strict=False):
            tb, tc = born.get(b), conf.get(a)
            if tb is not None and tc is not None and tb != tc:
                print(f"    ✗ {a:%m-%d %H:%M} 落实 #{tc}（{bars[tc].dt:%m-%d %H:%M}）"
                      f" vs {b:%m-%d %H:%M} 诞生 #{tb}（{bars[tb].dt:%m-%d %H:%M}）")

    # ---- A2 段诞生 == 末笔（第 3 笔）终点分型成立
    print("A2 段诞生 == 该段末笔（第 3 笔）终点分型成立（同根）")
    g2 = []
    for d in order:
        te = snap[d]["last_edt"]
        tf = fxf.get(te) if te is not None else None
        if tf is not None:
            g2.append(born[d] - tf)
    _stat("末笔终点分型 ↔ 段诞生", g2)

    # ---- A3 段诞生 == 报点
    # ⚠️ 必须**按 (类型, 锚定段) 逐条**比，并把非零样本**归因**：
    #    引擎每根只返回一个结果（一类→三→二，命中即短路），所以"同一条段上已有更高
    #    优先级类型先报"会让后一个类型看起来晚 —— 那是**排队**，不是判据没成立。
    print("A3 虚拟段诞生那刻 == 报点（同根）")
    g3, late = [], []
    anchor_first: dict = {}          # 锚定段 → 该段上最早报点的根（不限类型）
    parsed = []
    for (kind, sd), tr in rep.items():
        try:
            key = datetime.fromisoformat(sd)
        except ValueError:
            continue
        parsed.append((kind, key, tr))
        anchor_first[key] = min(anchor_first.get(key, tr), tr)
    for kind, key, tr in sorted(parsed, key=lambda x: x[2]):
        tb = born.get(key)
        if tb is None:
            continue
        g3.append(tr - tb)
        if tr != tb:
            late.append((kind, key, tb, tr, anchor_first.get(key, tr)))
    _stat("段诞生 ↔ 报点", g3)
    # 报点所在**锚定段**在报出当根的笔数分布 —— 用来回答"买卖点是不是只在三段上判"
    import collections
    nb = collections.Counter(snap[k]["n_bi"] for _, k, _ in parsed if k in snap)
    print(f"  报点的锚定段在报出当根的笔数分布: {dict(sorted(nb.items()))}")
    if late:
        n_q = sum(1 for x in late if x[4] < x[3])
        print(f"  非零 {len(late)} 条归因：**排队** {n_q} 条"
              f"（同段上另一类型更早报了）／**判据当根未成立** {len(late) - n_q} 条")
        for kind, key, tb, tr, first in late:
            tag = "排队" if first < tr else "判据未成立"
            print(f"    [{tag}] 锚定段 {key:%m-%d %H:%M}　{kind}"
                  f"　诞生 #{tb}（{bars[tb].dt:%m-%d %H:%M}）→ 报点 #{tr}"
                  f"（{bars[tr].dt:%m-%d %H:%M}）　+{tr - tb} 根"
                  f"　该段最早报点 #{first}")

    # ---- A4 段端点分型 == 虚拟笔终点分型
    print("A4 段端点 == 虚拟笔终点（`end_dt` 应 == 末笔 edt）")
    same = [d for d in order if snap[d]["end_dt"] == snap[d]["last_edt"]]
    diff = [d for d in order if snap[d]["end_dt"] != snap[d]["last_edt"]]
    print(f"  `end_dt` == 末笔终点: {len(same)}/{len(order)}　"
          f"≠ 的 {len(diff)} 条（`end_dt` 锚在区间内**极值笔**上）")
    if diff and detail:
        for d in diff[:6]:
            s = snap[d]
            print(f"    ✗ 段 {d:%m-%d %H:%M}　end_dt {s['end_dt']:%m-%d %H:%M}"
                  f"　末笔终点 {s['last_edt']:%m-%d %H:%M}"
                  f"　end_fx_dt {s['end_fx']:%m-%d %H:%M}")
    # end_fx_dt 是否等于末笔终点（新字段存在的意义）
    ok_fx = sum(1 for d in order
                if snap[d]["end_fx"] is not None and snap[d]["end_fx"] == snap[d]["last_edt"])
    print(f"  补偿字段 `end_fx_dt` == 末笔终点: {ok_fx}/{len(order)}")
    return dict(a1=g1, a2=g2, a3=g3, a0=(n3, nprov), a4=(len(same), len(order), len(diff)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+", help="SYM:IV，如 BTCUSDT:15m ETHUSDT:1h")
    ap.add_argument("--detail", action="store_true", help="逐条打印不满足的样本")
    a = ap.parse_args()

    agg: dict[str, list] = {"a1": [], "a2": [], "a3": []}
    for t in a.targets:
        sym, _, iv = t.partition(":")
        out = run_one(sym.upper(), iv or "15m", a.detail)
        for k in agg:
            agg[k] += out[k]

    print("\n" + "=" * 66)
    print("汇总（全部品种）")
    for tag, key in (("A1 新段诞生==上一段落实", "a1"),
                     ("A2 段诞生==末笔分型成立", "a2"),
                     ("A3 段诞生==报点", "a3")):
        vals = sorted(v for v in agg[key] if v is not None)
        n_ok = sum(1 for v in vals if v == 0)
        print(f"  {tag}: {n_ok}/{len(vals)} 同根"
              + (f"　非零样本偏离 {sorted(abs(v) for v in vals if v)[:5]}"
                 if n_ok != len(vals) else "　→ 全部同根"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
