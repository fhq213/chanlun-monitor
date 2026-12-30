"""**段买卖点"为什么还没报"逐根取证**：把从「锚定段诞生」到「首次报出」之间的
每一根 K 线，引擎给出的**原文理由**打出来（只在理由变化时打印，输出很短）。

真问题：`SEG_BP_TRIGGER=segment_formed` 只拆掉了**末笔方向**那一道门
（"锚定段之后必须走完一根反向笔"）。判据本身**还有别的门**——
比如二买/二卖要求 `[一买候选][中间反向段][锚定段]` **三段**都在 `usable` 序列里，
少一段就是"可用段不足"。所以"新档"不等于"诞生即可报"。

用法：
    .venv/Scripts/python.exe scripts/probe_bp_reason.py BNBUSDT 15m seg_sell2
    .venv/Scripts/python.exe scripts/probe_bp_reason.py BTCUSDT 15m seg_buy3 --at "08-27 15:00"
    .venv/Scripts/python.exe scripts/probe_bp_reason.py BNBUSDT 15m seg_sell2 --verbose
"""
from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from draw_trigger_sequence import _CN, _events  # noqa: E402

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402
from segment_points import _enter_seg, _usable, _zs_before  # noqa: E402


def _seg_line(i, s, mark=""):
    return (f"    [{i:>4}] {s.direction:4} {s.start_dt:%m-%d %H:%M}→{s.end_dt:%m-%d %H:%M} "
            f"hi={float(s.high):>10.4f} lo={float(s.low):>10.4f} "
            f"bi{s.bi_indices} kind={getattr(s, 'kind', '?'):11} "
            f"conf={str(getattr(s, 'confirmed', None)):5}{mark}")


def run(sym: str, iv: str, kind: str, at: str, verbose: bool, skip: str = "") -> int:
    bars = service.get_bars(sym, iv)
    f_new, born, _conf, sdts = _events(sym, iv, bars, "segment_formed")
    f_old, _b, _c, _d = _events(sym, iv, bars, "reversed_bi")
    if skip:
        import segment_points as _sp
        want_skip = {s.strip() for s in skip.split(",") if s.strip()}
        if "first" in want_skip:
            _sp.first_point = lambda **kw: _sp._no("【诊断】第一类已被屏蔽", kw.get("is_buy", True))
        if "third" in want_skip:
            _sp.third_point = (lambda segments, zss, is_buy, allow_tentative=False:
                               _sp._no("【诊断】第三类已被屏蔽", is_buy))
        print(f"⚠️ 已屏蔽更高优先级类别：{', '.join(sorted(want_skip))}"
              "（用于验证「低优先级是被抢占，还是自己不成立」）")
    cands = [k for k in f_new if str(k[0]) == kind]
    if not cands:
        print(f"❌ 没有 {kind}（本品种产出过的类型：" +
              ", ".join(sorted({str(k[0]) for k in f_new})) + "）")
        return 1
    if at:
        hit = [k for k in cands if str(k[1])[5:16] == at]
        cands = hit or cands
    key = sorted(cands, key=lambda k: -f_new[k])[0]      # 延迟最大的那个
    sd = key[1]
    t1, t2 = born.get(sd), f_new[key]
    if t1 is None or t2 is None:
        print("❌ 拿不到诞生/首次报出时刻")
        return 1
    is_buy = "buy" in kind
    print(f"{sym} {iv} {_CN.get(kind, kind)}　锚定段起点 {sd[5:16]}"
          f"　① 诞生 {bars[t1].dt:%m-%d %H:%M}(#{t1})"
          f" → ★ 首次报出 {bars[t2].dt:%m-%d %H:%M}(#{t2})　差 {t2 - t1} 根")
    print(f"（SEG_BP_TRIGGER={config.SEG_BP_TRIGGER}，"
          f"SEG_TENTATIVE_ENABLED={getattr(config, 'SEG_TENTATIVE_ENABLED', None)}）")

    # ⚠️ `check_segment_*_point()` 每根**只返回一个**结果，优先级
    #    第一类 → 第三类 → 第二类（`scan_points` 顺序 return）。所以"某类型晚了 N 根"
    #    未必是它被卡住，也可能是**同一条锚定段先被更高优先级类型占用**了输出位。
    #    这里把同一条段上的全部类型并排打出来，避免把"没轮到"误读成"被卡住"。
    same = {k: (f_new[k], f_old.get(k)) for k in sorted(set(f_new) | set(f_old))
            if str(k[1]) == sd}
    if same:
        print(f"  同一条锚定段（{sd[5:16]}）上引擎产出过的全部类型：")
        for k, (tn, to) in sorted(same.items(), key=lambda kv: kv[1][0]):
            print(f"    {_CN.get(str(k[0]), str(k[0])):6}  新档 #{tn} "
                  f"（{bars[tn].dt:%m-%d %H:%M}，距①{tn - t1:>3} 根）　"
                  + (f"旧档 #{to}（{bars[to].dt:%m-%d %H:%M}，距①{to - t1:>3} 根）"
                     if to is not None else "旧档 无"))
    print()

    config.SEG_BP_TRIGGER = "segment_formed"
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    chk = eng.check_segment_buy_point if is_buy else eng.check_segment_sell_point
    prev_msg, prev_shape = None, None
    for i in range(_SEG_REPLAY_WARMUP, min(t2 + 2, len(bars))):
        try:
            eng.update(bars[i])
        except Exception:                                             # noqa: BLE001
            continue
        if i < t1 - 2:
            continue
        try:
            r = chk()
        except Exception as e:                                        # noqa: BLE001
            r = None
            msg = f"<异常 {type(e).__name__}: {e}>"
        else:
            msg = str(getattr(r, "message", "") or "")
        # ⚠️ 必须**同时**比 point_type 与锚定段起点：只比段起点会把"三卖先报"误判成
        #    "二卖已报"（本脚本第一版就是这样，差点得出相反结论）。
        same_key = (r is not None and getattr(r, "has_signal", False)
                    and str(getattr(r, "point_type", "")) == kind
                    and str(getattr(r, "seg_start_dt", None)) == sd)
        pt = str(getattr(r, "point_type", "") or "") if r is not None else ""
        segs = list(eng.seg_list)
        usable = [(k, s) for k, s in enumerate(segs) if _usable(s, True)]
        shape = (len(segs), len(usable),
                 tuple((s.direction, str(s.end_dt), round(float(s.high), 1),
                        round(float(s.low), 1), bool(getattr(s, "confirmed", False)))
                       for _, s in usable[-3:]))
        tag = ""
        if i == t1:
            tag = "　★①锚定段诞生"
        if same_key:
            tag = "　★★首次报出"
        if verbose or msg != prev_msg or shape != prev_shape or tag:
            got = f"　[引擎当根返回：{_CN.get(pt, pt) or '—'}]" if pt else "　[引擎当根返回：无]"
            print(f"#{i} {bars[i].dt:%m-%d %H:%M}{tag}{got}")
            print(f"   引擎：{msg if msg else '（空）'}")
            for n, (k, s) in enumerate(usable[-4:]):
                mark = "  ← 锚定段(-1)" if n == len(usable[-4:]) - 1 else ""
                print(_seg_line(k, s, mark))
            # 中间量：中枢沿 / 进入段 / 力度面积
            # ⚠️ 二买/二卖的判据基准取自 **[ -3] 一买候选**（`second_point` 内
            #    `zs = _zs_before(zss, cand_idx)`），不是锚定段 —— 用锚定段下标去取
            #    会拿到下移了一个中枢的错误基准（本脚本第一版就取错了）。
            try:
                base_idx = usable[-3][0] if len(usable) >= 3 else usable[-1][0]
                zs = _zs_before(eng.seg_zs_list, base_idx) if usable else None
                if zs is not None:
                    ent, _e = _enter_seg(segs, zs, "down" if is_buy else "up", True)
                    print(f"    候选基准中枢 seg{zs.seg_indices} "
                          f"zd={float(zs.zd):.4f} zg={float(zs.zg):.4f}"
                          f"　进入段={'—' if ent is None else f'hi={float(ent.high):.4f} lo={float(ent.low):.4f}'}")
                if len(usable) >= 3:
                    c = usable[-3][1]
                    print(f"    一{'买' if is_buy else '卖'}候选 [-3] {c.direction} "
                          f"{c.start_dt:%m-%d %H:%M}→{c.end_dt:%m-%d %H:%M} "
                          f"hi={float(c.high):.4f} lo={float(c.low):.4f} "
                          f"area={eng._seg_macd_area(c)[0]:.4f}")
            except Exception as e:                                     # noqa: BLE001
                print(f"    <中间量取值失败 {type(e).__name__}: {e}>")
            prev_msg, prev_shape = msg, shape
        if same_key:
            break
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("interval")
    ap.add_argument("kind", help="seg_buy1~3 / seg_sell1~3")
    ap.add_argument("--at", default="", help='锚定段起点 "MM-DD HH:MM"；留空取延迟最大的那个')
    ap.add_argument("-v", "--verbose", action="store_true", help="逐根都打（默认只在理由变化时打）")
    ap.add_argument("--skip", default="",
                    help="屏蔽更高优先级类别，验证低优先级是否被抢占：first,third")
    a = ap.parse_args()
    return run(a.symbol.upper(), a.interval, a.kind, a.at, a.verbose, a.skip)


if __name__ == "__main__":
    raise SystemExit(main())
