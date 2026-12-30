"""K线周期定义的单一数据源。

背景（原 P2-4）：此前周期相关知识散落在多处并列定义——
config.SUPPORTED_INTERVALS / data_feed.INTERVAL_TO_FREQ / data_feed.INTERVAL_SECONDS，
新增一个周期要改多处且没有任何一致性校验。

本模块是纯 Python（不 import czsc），因此可以放心被轻量模块引用。
与 czsc 相关的 Freq 映射留在 data_feed.INTERVAL_TO_FREQ，并在模块导入时断言
其键集合与本模块一致（见 data_feed 底部的 _assert_freq_covers()）。
"""
from __future__ import annotations

import logging
from collections.abc import Iterable

# P2-18：本模块被 config 反向依赖（config 从这里 import SUPPORTED_INTERVALS），
# 因此只能用标准库 logging，不能 import 项目 logger（会形成循环导入）。
_logger = logging.getLogger("intervals")

# 支持的K线周期（同时也是币安 REST/WS 接受的 interval 字符串）
SUPPORTED_INTERVALS: tuple[str, ...] = (
    "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "1d", "1w", "1M",
)

# 各周期的大致秒数：用于闲置重连阈值、断流判定、缺口补齐根数计算
INTERVAL_SECONDS: dict[str, int] = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600,
    # ⚠️ P2-18（2026-09-17）：月线按 **30 天近似**（实际 28~31 天，±3 天误差）。
    # 影响面：只用于「数据新鲜度阈值」与「断流补几根」的粗判，不做精确对齐，
    # 因此可接受；但不要用它去推算精确的月线收盘时刻。
    "1d": 86400, "1w": 604800, "1M": 2592000,
}


def _assert_consistent() -> None:
    """启动即自检：表必须覆盖同一组周期，缺一漏一立刻炸，而不是运行时静默出错。"""
    expected = set(SUPPORTED_INTERVALS)
    for name, table in (
        ("INTERVAL_SECONDS", INTERVAL_SECONDS),
    ):
        missing = expected - set(table)
        extra = set(table) - expected
        if missing or extra:
            raise AssertionError(
                f"intervals.{name} 与 SUPPORTED_INTERVALS 不一致: "
                f"缺失={sorted(missing)} 多余={sorted(extra)}"
            )


_assert_consistent()


def interval_seconds(interval: str, default: int = 60) -> int:
    """周期的秒数；未知周期回退到 default（不要抛异常，调用方多是日志/告警路径）。

    P2-18（2026-09-17）：未知周期原本**静默**按 1m 兜底 —— 一个 2h 周期会被
    当成 60s 判新鲜度，于是每根都像「数据过期」，反复触发断流告警却查不到原因。
    这里留一条 WARNING，至少让"周期没登记"这件事能被看见。
    """
    if interval not in INTERVAL_SECONDS:
        # 不能用项目 logger（config 反向依赖本模块，会循环导入）
        _logger.warning("未知周期 %r：按 %ss 兜底判定新鲜度，请补进 INTERVAL_SECONDS",
                        interval, default)
    return INTERVAL_SECONDS.get(interval, default)


def sort_key(interval: str) -> int:
    """周期排序键：**大周期在前**（面板、通知、共振文案的统一展示约定）。

    不能用字符串排序——`sorted(["15m", "1h"])` 得 `["15m", "1h"]`，小周期反而排前面，
    与「1h、15m、5m」的交易习惯相反。这里按 SUPPORTED_INTERVALS 倒序取索引；
    未知周期给一个极小值，排到最后（不抛异常，展示路径要稳）。
    """
    try:
        return -SUPPORTED_INTERVALS.index(interval)
    except ValueError:
        return -10 ** 6


def ordered(intervals: Iterable[str]) -> list[str]:
    """把一组周期排成「大周期在前」的列表（未知周期排最后，保持相对稳定）。"""
    return sorted(intervals, key=sort_key)
