"""S2-B 对拍：自研 `bi_zs.build_zs` vs czsc `get_zs_seq`（**同一份笔序列**）。

判据（必须全绿）：
    1. 中枢条数相等
    2. 每条中枢的 [起笔下标, 止笔下标, 成员数, zg, zd, zz, gg, dd] 逐字段相等
    3. 逐笔归属完全一致（每根笔下标落在哪个中枢里，两侧相同）

用法：
    .venv/Scripts/python.exe scripts/probe_zs_cmp.py [symbol] [interval]
退出码 0 = 对拍通过。
"""
from __future__ import annotations

import os
import sys

# Windows 控制台默认 GBK：打印 ✅/↔ 等字符会 UnicodeEncodeError，使脚本**检查通过却退出码 1**
# （2026-09-28 审查 T-14 —— 项目"退出码 0 = 通过"的契约在默认环境下曾是坏的）。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bi_zs  # noqa: E402
from engine_factory import build_engine_from_bars  # noqa: E402

_SYM = sys.argv[1].upper() if len(sys.argv) > 1 else "BTCUSDT"
_IV = sys.argv[2] if len(sys.argv) > 2 else "15m"

_FIELDS = ("zg", "zd", "zz", "gg", "dd")


def _key(b) -> tuple:
    """笔的稳定身份键。⚠️ 不能用 id()：czsc 的 `zs.bis` getter 每次返回 **clone**，
    `id()` 与 `bi_list` 里的对象不同（踩过）。"""
    return (str(b.sdt), str(b.edt), str(getattr(b, "direction", "")),
            round(float(b.high), 6), round(float(b.low), 6))


def _row(z, idx: dict) -> tuple:
    members = [idx[_key(b)] for b in z.bis]
    return (members[0], members[-1], len(z.bis),
            *[round(float(getattr(z, f)), 6) for f in _FIELDS])


def main() -> int:
    from chartapi import service
    bars = service.get_bars(_SYM, _IV)
    eng = build_engine_from_bars(_SYM, _IV, bars)
    az = eng.analyzer

    bis = list(az.bi_list)
    # 复刻 czsc `get_finished_bis()`：`bars_ubi < 5` 时丢末笔（czsc 的 `bi_list` 含未确认末笔，
    # 但 `zs_list` 不含 —— 不裁切在短序列上必然对不上）
    if bis and len(az.bars_ubi) < 5:
        bis = bis[:-1]
    idx = {_key(b): i for i, b in enumerate(bis)}
    assert len(idx) == len(bis), "笔身份键不唯一，无法对拍"
    print(f"=== S2-B 中枢对拍 === {_SYM} {_IV}  K线 {len(bars)}  笔 {len(bis)}"
          f"（bars_ubi={len(az.bars_ubi)}）")

    ref = list(az.zs_list)
    mine = bi_zs.build_zs(bis)
    print(f"czsc get_zs_seq : {len(ref)} 条")
    print(f"自研 build_zs   : {len(mine)} 条")

    r_rows = [_row(z, idx) for z in ref]
    m_rows = [_row(z, idx) for z in mine]

    if len(ref) != len(mine):
        print(f"\n❌ 条数不一致：{len(ref)} vs {len(mine)}")
    n = min(len(r_rows), len(m_rows))
    diffs = [(i, r_rows[i], m_rows[i]) for i in range(n) if r_rows[i] != m_rows[i]]
    print(f"前 {n} 条逐字段比对：不一致 {len(diffs)} 条")
    for i, a, b in diffs[:8]:
        print(f"  ✗ #{i}\n    czsc {a}\n    自研 {b}")

    # 逐笔归属（用身份键，不用 id）
    def owner(zss):
        o = {}
        for k, z in enumerate(zss):
            for b in z.bis:
                o[idx[_key(b)]] = k
        return o

    ro, mo = owner(ref), owner(mine)
    bo = sorted(set(ro) | set(mo))
    bad = [i for i in bo if ro.get(i) != mo.get(i)]
    print(f"逐笔归属：笔 {len(bo)} 根，归属不同 {len(bad)} 根")
    for i in bad[:8]:
        print(f"  ✗ 第{i}笔 czsc→{ro.get(i)}  自研→{mo.get(i)}")

    if len(ref) == len(mine) and not diffs and not bad:
        print(f"\n✅ 对拍通过：{len(ref)} 条中枢逐字段 + 逐笔归属完全一致")
        return 0
    print("\n❌ 对拍未通过")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
