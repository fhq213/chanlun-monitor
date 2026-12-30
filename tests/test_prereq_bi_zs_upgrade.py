"""task-14 前置修复 ④：笔中枢延伸上限 / 9 段升级。

修复前：`bi_zs.build_zs` 沿用 czsc 口径，只要不整笔脱离箱体就一直吞 —— 实测出现
30 笔巨枢，GG/DD 极宽导致「末尾依次同向不重叠中枢链 >= 2」近乎恒假。
修复后（config.BI_ZS_UPGRADE_AT=9，与 segment_zs.UPGRADE_SEG_COUNT=9 同口径）：
延伸达到阈值后再来一笔不再吞入 —— 原中枢保留（成员/箱体/级别不变）并标
`upgraded=True`，该笔另起新中枢。**BI_ZS_UPGRADE_AT=0 保持修复前逐行等价口径。**
"""
from __future__ import annotations

from types import SimpleNamespace

import bi_zs
import config


def _bi(i: int):
    """构造一根与箱体 [101,109] 始终相交的笔（不会被分裂判据拆出去）。"""
    if i % 2 == 0:
        return SimpleNamespace(direction="up", high=110.0 + (i % 3) * 0.5,
                               low=101.0)
    return SimpleNamespace(direction="down", high=109.0,
                           low=100.0 + (i % 3) * 0.5)


def _bis(n: int) -> list:
    return [_bi(i) for i in range(n)]


def test_legacy_default_is_unchanged() -> None:
    """默认 upgrade_at=0：与修复前完全一致（单一巨枢、不标 upgraded）。"""
    zss = bi_zs.build_zs(_bis(30))
    assert len(zss) == 1
    assert len(zss[0].bis) == 30
    assert zss[0].upgraded is False


def test_small_centers_not_affected() -> None:
    """原有 3/5/9 笔行为不回归：均仍是单一中枢、不标 upgraded。"""
    for n in (3, 5, 9):
        zss = bi_zs.build_zs(_bis(n), upgrade_at=9)
        assert len(zss) == 1, n
        assert len(zss[0].bis) == n
        assert zss[0].upgraded is False


def test_extension_capped_and_marked_upgraded() -> None:
    zss = bi_zs.build_zs(_bis(30), upgrade_at=9)
    assert [len(z.bis) for z in zss] == [9, 9, 9, 3]
    # 被截断的前三个中枢标 upgraded=True（= 已延伸满 9 段，属更高一级别的「下界」）；
    # 最后一个（未达阈值）不标。
    assert [z.upgraded for z in zss] == [True, True, True, False]
    # 关键回归：level0 序列中不再出现 >9 笔的巨枢
    assert max(len(z.bis) for z in zss) <= 9


def test_max_extend_overrides_upgrade_at() -> None:
    zss = bi_zs.build_zs(_bis(15), upgrade_at=9, max_extend=5)
    assert [len(z.bis) for z in zss] == [5, 5, 5]


def test_valid_zs_forwards_kwargs() -> None:
    zss = bi_zs.valid_zs(_bis(30), min_bi_count=3, upgrade_at=9)
    assert len(zss) == 4
    assert all(len(z.bis) >= 3 for z in zss)


def test_engine_zs_list_has_no_giant_center() -> None:
    """引擎层：BI_ZS_UPGRADE_AT=9 时 zs_list 中不存在 >9 笔的中枢（默认可回退）。"""
    from datetime import datetime, timedelta

    from czsc import Freq, RawBar

    from chanlun_engine import ChanlunEngine

    # 窄幅长期震荡（正弦），刻意让笔互相重叠形成一个超长中枢
    t0 = datetime(2026, 1, 1)
    bars = []
    for i in range(600):
        price = 100.0 + 2.0 * (i % 40) / 40.0
        o = price
        c = price + 0.3
        bars.append(RawBar(
            symbol="TESTUSDT", dt=t0 + timedelta(minutes=15 * i), freq=Freq.F15,
            open=o, close=c, high=max(o, c) + 0.2, low=min(o, c) - 0.2,
            vol=1.0, amount=price))

    old = getattr(config, "BI_ZS_UPGRADE_AT", 9)
    try:
        config.BI_ZS_UPGRADE_AT = 0
        legacy = ChanlunEngine("TESTUSDT", "15m", list(bars))
        legacy_max = max((len(z.bis) for z in legacy.zs_list), default=0)
        config.BI_ZS_UPGRADE_AT = 9
        capped = ChanlunEngine("TESTUSDT", "15m", list(bars))
        capped_max = max((len(z.bis) for z in capped.zs_list), default=0)
    finally:
        config.BI_ZS_UPGRADE_AT = old

    # 夹具必须能产生 >9 笔的中枢，否则测试无敏感性
    assert legacy_max > 9, f"合成数据未产生长中枢（max={legacy_max}）"
    assert capped_max <= 9
    assert len(capped.zs_list) >= len(legacy.zs_list)
