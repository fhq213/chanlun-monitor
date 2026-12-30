"""段买卖点**触发档位对照**：`reversed_bi`（现状） vs `segment_formed`（段成型即触发）。

为什么要有它：换档位是"提前量 ↔ 撤销量"的取舍，**不能凭感觉说"更快了"**。
本脚本把两档跑在同一份数据上，输出四组硬指标：

  ① 段点数（两档各多少）＋ 新增率
  ② **提前量**：同一锚定段上，新档比旧档早多少根 K 线（中位/平均/范围）
  ③ **新增点里"锚定段最终消失"的比例** —— 早触发换来的噪声代理指标
     （锚定段在回放结束时的段列表里已不存在 ⇒ 该提醒大概率会被「已撤销」收回）
  ④ 两档各自的**触发延迟**（首次产出 − 锚定段 end_dt）

用法：
    .venv/Scripts/python.exe scripts/probe_tentative_trigger.py
    .venv/Scripts/python.exe scripts/probe_tentative_trigger.py BTCUSDT 15m ETHUSDT 1h
"""
from __future__ import annotations

import os
import statistics as st
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE = os.path.dirname(_HERE)
for _p in (_BASE, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402
from chartapi import service  # noqa: E402
from panels.data import _SEG_REPLAY_WARMUP  # noqa: E402

DEFAULT_CASES = [("BTCUSDT", "15m"), ("ETHUSDT", "1h"), ("BNBUSDT", "15m")]


def _replay(sym: str, iv: str, bars, trigger: str):
    """按指定档位回放，返回 (首次产出表, 回放结束时的段 start_dt 集合)。

    首次产出表：`(kind, anchor_start_dt) -> {"i": 产出K线下标}`；同时返回"回放结束时仍存在的段 start_dt 集合"与引擎（供统一参照）。
    """
    config.SEG_BP_TRIGGER = trigger
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    eng = ChanlunEngine(sym, iv, list(bars[:_SEG_REPLAY_WARMUP]))
    first: dict[tuple, dict] = {}
    for i in range(_SEG_REPLAY_WARMUP, len(bars)):
        try:
            if not eng.update(bars[i]):
                continue
        except Exception:                            # noqa: BLE001
            continue
        for chk in (eng.check_segment_buy_point, eng.check_segment_sell_point):
            try:
                r = chk()
            except Exception:                        # noqa: BLE001
                continue
            if not (r is not None and getattr(r, "has_signal", False)):
                continue
            segs = eng.seg_list
            si = getattr(r, "seg_idx", -1)
            ai = idx_of.get(segs[si].end_dt) if 0 <= si < len(segs) else None
            first.setdefault(
                (r.point_type, str(getattr(r, "seg_start_dt", None))),
                {"i": i, "anchor_i": ai})
    alive = {str(getattr(s, "start_dt", None)) for s in eng.seg_list}
    return first, alive, eng


def compare(sym: str, iv: str) -> dict:
    bars = service.get_bars(sym, iv)
    idx_of = {b.dt: i for i, b in enumerate(bars)}
    old, alive_old, eng_old = _replay(sym, iv, bars, "reversed_bi")
    new, _, _ = _replay(sym, iv, bars, "segment_formed")
    config.SEG_BP_TRIGGER = "reversed_bi"            # 还原

    # ⚠️ 延迟必须以**回放结束时的段端点**为参照，两档才可比 ——
    #    若各自用"触发当时的 end_dt"，早触发的那档端点还没滚到位，两列不可比
    #    （实测出现过 "提前 10 根" 与 "延迟 7→10" 自相矛盾）。
    #    段划分与档位**无关**（开关只控制信号是否放行），所以参照表取哪一档都一样。
    end_of = {str(getattr(s, "start_dt", None)): idx_of.get(s.end_dt)
              for s in eng_old.seg_list if getattr(s, "end_dt", None) in idx_of}

    def _ext(first):
        """**触发之后，该段的端点还往前延伸了多少根**（= 最终端点 − 触发当时的端点）。

        这是"早触发时结构还没定型"的直接度量：越早触发，这个数越大 ⇒ 标记位置越可能后移。
        （不用"产出 − 端点"当延迟：那个数在两档间**口径不同**，早触发那档端点还没滚到位，
          实测会出现"提前 10 根"与"延迟反而更大"自相矛盾。）
        """
        return [end_of[k[1]] - first[k]["anchor_i"] for k in first
                if k[1] in end_of and first[k]["anchor_i"] is not None]

    both = set(old) & set(new)
    extra = set(new) - set(old)
    adv = [old[k]["i"] - new[k]["i"] for k in both]
    ext_old, ext_new = _ext(old), _ext(new)
    gone = sum(1 for k in extra if k[1] not in alive_old)
    return dict(sym=sym, iv=iv, n_old=len(old), n_new=len(new), n_extra=len(extra),
                adv=adv, ext_old=ext_old, ext_new=ext_new, gone=gone,
                pct_extra=(len(extra) / len(old) * 100 if old else 0.0),
                pct_gone=(gone / len(extra) * 100 if extra else 0.0))


def main() -> int:
    argv = sys.argv[1:]
    cases = DEFAULT_CASES
    if argv:
        if len(argv) % 2:
            print("❌ 参数应为 品种 周期 成对出现")
            return 2
        cases = [(argv[i].upper(), argv[i + 1]) for i in range(0, len(argv), 2)]

    print("段买卖点触发档位对照：reversed_bi（现状） vs segment_formed（段成型即触发）")
    print(f"BI_ENGINE={config.BI_ENGINE}\n")
    hdr = (f"{'品种/周期':16}{'现状':>5}{'新档':>5}{'新增':>7}"
           f"{'提前中位':>9}{'提前平均':>9}{'提前范围':>9}"
           f"{'触发后端点延伸 现状→新档':>24}{'新增中锚定段消失':>18}")
    print(hdr)
    print("-" * len(hdr))
    ag_adv, ag_old, ag_new = [], [], []
    tot = dict(n_old=0, n_new=0, n_extra=0, gone=0)
    for sym, iv in cases:
        r = compare(sym, iv)
        for k in tot:
            tot[k] += r[k]
        ag_adv += r["adv"]
        ag_old += r["ext_old"]
        ag_new += r["ext_new"]
        rng = f"{min(r['adv'])}~{max(r['adv'])}" if r["adv"] else "—"
        gone_s = f"{r['gone']}/{r['n_extra']}"
        med_adv = st.median(r["adv"]) if r["adv"] else 0
        avg_adv = st.mean(r["adv"]) if r["adv"] else 0
        med_old = st.median(r["ext_old"]) if r["ext_old"] else 0
        med_new = st.median(r["ext_new"]) if r["ext_new"] else 0
        print(f"{sym + ' ' + iv:16}{r['n_old']:>5}{r['n_new']:>5}"
              f"{r['n_extra']:>4}({r['pct_extra']:>+3.0f}%)"
              f"{med_adv:>9.0f}{avg_adv:>9.1f}{rng:>9}"
              f"{f'{med_old:.0f}→{med_new:.0f} 根':>24}{gone_s:>18}")
    print("-" * len(hdr))
    t_extra_pct = tot["n_extra"] / tot["n_old"] * 100 if tot["n_old"] else 0.0
    t_gone_s = f"{tot['gone']}/{tot['n_extra']}"
    print(f"{'合计':16}{tot['n_old']:>5}{tot['n_new']:>5}"
          f"{tot['n_extra']:>4}({t_extra_pct:>+3.0f}%)"
          f"{(st.median(ag_adv) if ag_adv else 0):>9.0f}"
          f"{(st.mean(ag_adv) if ag_adv else 0):>9.1f}"
          f"{(f'{min(ag_adv)}~{max(ag_adv)}' if ag_adv else '—'):>9}"
          f"{(f'{st.median(ag_old):.0f}→{st.median(ag_new):.0f} 根' if ag_old and ag_new else '—'):>24}"
          f"{t_gone_s:>18}")
    print()
    print("读法：")
    print("  · 「提前」= 同一锚定段上，新档比现状早多少根 K 线（正数=更早）")
    print("  · 「触发后端点延伸」= 收到提醒之后，该段的端点**又往前滚了多少根**（中位）——")
    print("    早触发那档这个数更大，正是「提醒后标记位置可能后移」的度量")
    print("  · 「新增」= 现状完全没有、只有新档产出的点 —— 这些点的锚定段若在回放结束时")
    print("    已不存在（最后一列），说明该提醒大概率会被「已撤销」收回，属早触发的代价")
    print("  · 结论口径见 docs/03-方案与实施/段买卖点触发时机_提前方案_2026-09-26.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
