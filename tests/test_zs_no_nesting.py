"""段中枢不得嵌套 —— 20 课·走势中枢中心定理一的直接推论。

原文（第 20 课）：
  「走势中枢的延伸等价于**任意区间 [dn，gn] 与 [ZD，ZG] 有重叠**。」

推论：只要后续段仍与当前中枢的 [ZD,ZG] 有重叠，它就必须作为**延伸段**留在同一中枢里；
      不允许切走另立一个**完全落在原箱体内**的新中枢（图上表现为两个中枢「黏一块」）。

回归背景（2026-12-13 用户实盘截图发现）：
  BTCUSDT 5m ZS5 n=12 箱体[46067,47314]，Q3 的「9 段截断 + 释放段重建」把段 42/43/44
  切出去另建 ZS6 箱体[46407,47067] —— 完全嵌套在 ZS5 内，且这些段全部触及 ZS5 的箱体。
  根因：把第 33 课「延伸不超过 5 段就构成更大级别的中枢」误解成**成员截断**，
        而原文那是**解读层面**（9 段可重读为一个更大级别中枢），成员不切走。
  修复：撤销截断；成员 = 所有连续触及本级别箱体的段；n≥9 只做 upgraded 标记 + 口径 A 箱体。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import segment_zs as sz

T0 = datetime(2026, 1, 1)


class _Seg:
    def __init__(self, direction, low, high, idx):
        self.direction = direction
        self.low = low
        self.high = high
        self.start_px = low if direction == "up" else high
        self.end_px = high if direction == "up" else low
        self.sdt = T0 + timedelta(hours=4 * idx)
        self.edt = self.sdt + timedelta(hours=4)
        # 引擎侧还会读 start_dt / end_dt（segment.struct_end_dt 等）
        self.start_dt = self.sdt
        self.end_dt = self.edt
        self.confirmed = True


def _long_extension(n_seg: int) -> list:
    """构造 n_seg 段，全部与 [100, 110] 有重叠（应全部归入同一中枢）。"""
    out = []
    for i in range(n_seg):
        if i % 2 == 0:
            out.append(_Seg("up", 101.0 + (i % 3), 109.0, i))
        else:
            out.append(_Seg("down", 100.0 + (i % 3), 110.0, i))
    return out


def test_long_extension_stays_one_central() -> None:
    """12 段全部触及同一箱体 → 必须是一个中枢（延伸），不得切成两个。"""
    segs = _long_extension(12)
    zss = sz.derive_segment_zs_v2(segs, allow_tentative=True)
    assert zss, "应至少产出一个中枢"
    assert len(zss) == 1, f"不得产生第二个中枢（会嵌套）：{[int(z.n_seg) for z in zss]}"
    # 末段在 v2 状态机里可能仍是 pending/open（未结算），故允许 n_seg 少 1~2
    assert int(zss[0].n_seg) >= 10, f"延伸段应基本全部留在同一中枢，实际 {int(zss[0].n_seg)}"


def test_no_nested_centrals() -> None:
    """任意相邻两中枢不得出现「后箱体完全落在前箱体内」。"""
    segs = _long_extension(21)
    zss = sz.derive_segment_zs_v2(segs, allow_tentative=True)
    for a, b in zip(zss, zss[1:], strict=False):
        nested = (float(a.zd) <= float(b.zd) + 1e-9
                  and float(b.zg) <= float(a.zg) + 1e-9)
        assert not nested, (
            f"中枢嵌套：后 [{b.zd:.1f},{b.zg:.1f}] 完全落在前 [{a.zd:.1f},{a.zg:.1f}] 内")


def test_upgraded_flag_and_high_box_kept() -> None:
    """撤销截断后仍保留：n≥9 标 upgraded + 口径 A 高级别箱体（供上层解读）。"""
    segs = _long_extension(12)
    zss = sz.derive_segment_zs_v2(segs, allow_tentative=True)
    z = zss[0]
    assert bool(z.upgraded) is True
    if z.hl_zd is not None:
        assert float(z.hl_zd) <= float(z.hl_zg)
