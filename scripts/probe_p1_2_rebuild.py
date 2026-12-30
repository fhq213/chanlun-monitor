"""P1-2 重建路径验证：全量重建 engine、保留 ctx 记账，是否挡下「新」信号。

流程：
  1. eng1 全量构造；ctx 对 eng1 上所有段买卖点（确认 + 暂定）记账，记录段指纹；
  2. eng2 用相同数据全量重建（模拟 reconcile 的 resync），ctx.engine=eng2；
  3. eng2 上每个信号应用 L1（alerted_bi==anchor）：
       · 挡下且该 (类型,start) 在 eng1 已存在、指纹一致 ⇒ 合理去重；
       · 挡下但 eng1 不存在该点，或同点指纹不符 ⇒ 永久漏报。
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "scripts"))

import config  # noqa: E402

config.DB_PATH = os.path.join(tempfile.mkdtemp(prefix="p12rb_"), "t.db")
import storage  # noqa: E402

storage._init_done = False
storage._init_path = None
storage.init_db()
from backtest_signals import convert_to_raw_bars, load_history  # noqa: E402

import main  # noqa: E402
from chanlun_engine import ChanlunEngine  # noqa: E402


def all_sigs(eng):
    """{(ptype,start): (provisional, end, 笔数)}，含暂定。"""
    out = {}
    for r in (eng.check_segment_buy_point(), eng.check_segment_sell_point()):
        if r is None or not getattr(r, "has_signal", False):
            continue
        seg = next((s for s in eng.seg_list
                    if s.start_dt == r.seg_start_dt), None)
        out[(r.point_type, str(r.seg_start_dt))] = (
            bool(getattr(r, "provisional", False)),
            str(getattr(seg, "end_dt", None)),
            len(seg.bi_indices) if seg is not None else -1,
        )
    return out


def run(sym, iv, n):
    bars = convert_to_raw_bars(load_history(sym, iv, n), sym, iv)
    eng1 = ChanlunEngine(sym, iv, bars)
    ctx = main.MonitorContext(sym, iv, engine=eng1)
    s1 = all_sigs(eng1)
    for ptype, a in s1:
        anchor = _dt.datetime.strptime(a, "%Y-%m-%d %H:%M:%S")
        ctx.note_alerted_bi(ptype, anchor)
    eng2 = ChanlunEngine(sym, iv, bars)
    ctx.engine = eng2
    s2 = all_sigs(eng2)
    reasonable = leak_new = leak_fp = 0
    for key, (_prov2, end2, nb2) in s2.items():
        ptype, a = key
        anchor = _dt.datetime.strptime(a, "%Y-%m-%d %H:%M:%S")
        if ctx.alerted_bi(ptype) != anchor:
            continue
        if key not in s1:
            leak_new += 1
        else:
            _, end1, nb1 = s1[key]
            if (end1, nb1) != (end2, nb2):
                leak_fp += 1
            else:
                reasonable += 1
    print(f"{sym} {iv}: eng1信号 {len(s1)} eng2信号 {len(s2)} | 重建挡下："
          f"合理去重 {reasonable}，**漏报(新点) {leak_new}**，"
          f"**漏报(同点指纹不符) {leak_fp}**")


def main_fn() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", default="BTCUSDT:1h:17520,ETHUSDT:15m:17520")
    args = ap.parse_args()
    print("# P1-2 engine 全量重建路径验证\n")
    for c in args.cases.split(","):
        sym, iv, n = c.strip().split(":")
        run(sym.strip(), iv.strip(), int(n))
    return 0


if __name__ == "__main__":
    raise SystemExit(main_fn())
