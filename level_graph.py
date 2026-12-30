"""LevelGraph Phase 1（2026-11-14）：级别图骨架（只读 / log，不改变推送）。

## 做什么

把当前监控组合的周期放进一个显式的**级别阶梯**（`LEVEL_CHAIN_JSON`，高→低），
为组合建立：
  · 操作级别（operation）—— 当前组合的 interval；
  · 父级（parent）—— 阶梯上一档；
  · 子级（child）—— 阶梯下一档；
  · 相邻级别的 **K 线归属 bar_map**（低级别 K 线落在父级别哪根 K 线内）；
  · 每级可用性/最后 K 线/走势类型快照。

**Phase 1 只做只读快照 + payload/log**：
  · 不取网络、不建引擎、不订阅子级别；
  · 不改变买卖点数量、不改变推送；
  · 父/子级别未监控时明确标 `available=false`，留给 Phase 2 按需拉起。

## 理论边界

这里用周期作为**分辨率代理**，不是原文严格意义上的级别递归；
`level_proxy=True` 会写进 payload。真正的「父中枢=3 个连续子走势类型重叠」留给
`recursive_structures`（Phase 4）与 `qjt`（Phase 2）。见 `level-qjt-design.md`。
"""
from __future__ import annotations

from dataclasses import dataclass, field

import config
import level_bars
import trend_type

__all__ = ["LevelNode", "BarLink", "LevelGraph", "enabled", "chain_intervals", "build"]

# 没有引擎/数据时的最小可用 K 线数（仅用于标记，不做阻塞）
_MIN_USABLE_BARS = 20


def enabled() -> bool:
    return bool(getattr(config, "LEVEL_GRAPH_ENABLED", True))


def chain_intervals() -> tuple[str, ...]:
    return tuple(getattr(config, "LEVEL_CHAIN", ()) or ())


@dataclass
class LevelNode:
    level: int
    interval: str
    available: bool = False
    bars: int = 0
    last_dt: str | None = None
    trend_kind: str | None = None
    trend_direction: str | None = None
    trend_state: str | None = None
    trend_zs_count: int = 0
    zs_count: int = 0
    from_cache: bool = False
    _bars: list = field(default_factory=list, repr=False)

    def payload(self) -> dict:
        return {
            "level": self.level,
            "interval": self.interval,
            "available": self.available,
            "bars": self.bars,
            "last_dt": self.last_dt,
            "trend_kind": self.trend_kind,
            "trend_direction": self.trend_direction,
            "trend_state": self.trend_state,
            "trend_zs_count": self.trend_zs_count,
            "zs_count": self.zs_count,
        }


@dataclass
class BarLink:
    lower_interval: str
    parent_interval: str
    stats: dict = field(default_factory=dict)
    available: bool = False

    def payload(self) -> dict:
        return {
            "lower": self.lower_interval,
            "parent": self.parent_interval,
            "available": self.available,
            "bar_map": dict(self.stats),
        }


@dataclass
class LevelGraph:
    symbol: str
    interval: str
    chain: tuple[str, ...]
    operation_level: int | None
    parent_interval: str | None
    child_interval: str | None
    levels: dict[str, LevelNode]
    parent_link: BarLink | None = None
    child_link: BarLink | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def available_parent(self) -> bool:
        p = self.parent_interval
        return bool(p and self.levels.get(p, LevelNode(-1, p)).available)

    @property
    def available_child(self) -> bool:
        c = self.child_interval
        return bool(c and self.levels.get(c, LevelNode(-1, c)).available)

    def payload(self) -> dict:
        return {
            "levelGraph": {
                "enabled": True,
                "level_proxy": True,
                "symbol": self.symbol,
                "interval": self.interval,
                "operation": {
                    "level": self.operation_level,
                    "interval": self.interval,
                },
                "chain": list(self.chain),
                "parent": {
                    "level": None if self.operation_level is None else self.operation_level - 1,
                    "interval": self.parent_interval,
                    "available": self.available_parent,
                },
                "child": {
                    "level": None if self.operation_level is None else self.operation_level + 1,
                    "interval": self.child_interval,
                    "available": self.available_child,
                },
                "levels": {iv: n.payload() for iv, n in self.levels.items()},
                "links": {
                    "parent": self.parent_link.payload() if self.parent_link else None,
                    "child": self.child_link.payload() if self.child_link else None,
                },
                "warnings": list(self.warnings),
            }
        }

    def summary(self) -> str:
        """一行日志摘要（手机端日志友好）。"""
        op = f"L{self.operation_level}" if self.operation_level is not None else "L?"
        p = self.parent_interval or "-"
        c = self.child_interval or "-"
        avail = sum(1 for n in self.levels.values() if n.available)
        parts = [f"{self.symbol} {self.interval} 操作={op}",
                 f"父={p}{'✓' if self.available_parent else '×'}",
                 f"子={c}{'✓' if self.available_child else '×'}",
                 f"可用级别 {avail}/{len(self.chain)}"]
        links = []
        if self.parent_link:
            s = self.parent_link.stats
            links.append(f"父链 {s.get('mapped', 0)}/{s.get('total', 0)}")
        if self.child_link:
            s = self.child_link.stats
            links.append(f"子链 {s.get('mapped', 0)}/{s.get('total', 0)}")
        if links:
            parts.append("，".join(links))
        if self.warnings:
            parts.append("warn=" + ",".join(self.warnings))
        return " | ".join(parts)


def _snapshot_node(level: int, interval: str, ctx) -> LevelNode:
    node = LevelNode(level=level, interval=interval)
    engine = getattr(ctx, "engine", None) if ctx is not None else None
    if engine is None:
        return node
    try:
        bars = list(getattr(engine, "bars", []) or [])
    except Exception:  # noqa: BLE001
        bars = []
    node._bars = bars
    node.available = True
    node.bars = len(bars)
    node.last_dt = level_bars.bars_last_dt(bars)
    try:
        zss = list(getattr(engine, "seg_zs_list", []) or [])
        node.zs_count = len(zss)
        trends = trend_type.build_trends_by_level(zss).get(0, [])
        if trends:
            last = trends[-1]
            node.trend_kind = str(getattr(last, "kind", "")) or None
            node.trend_direction = str(getattr(last, "direction", "")) or None
            node.trend_state = str(getattr(last, "state", "")) or None
            node.trend_zs_count = len(getattr(last, "zs_indices", []) or [])
    except Exception:  # noqa: BLE001
        # 快照失败不影响主流程；只保留 bars 可用性
        pass
    return node


def _link(lower: LevelNode, upper: LevelNode) -> BarLink:
    link = BarLink(lower_interval=lower.interval, parent_interval=upper.interval)
    if not (lower.available and upper.available and lower._bars and upper._bars):
        return link
    try:
        mapping = level_bars.map_lower_to_parent(
            lower._bars, upper._bars, upper.interval)
        link.stats = level_bars.map_stats(mapping)
        link.available = bool(link.stats.get("mapped"))
    except Exception:  # noqa: BLE001
        link.stats = {}
    return link


def build(symbol: str, interval: str, ctx_map: dict | None = None,
          chain: tuple[str, ...] | None = None) -> LevelGraph:
    """按 level_graph 配置构建某组合的级别图快照。

    `ctx_map`：{interval: MonitorContext/带 .engine 的对象}；只读，不取网络。
    未监控的级别 `available=false`，不会触发任何拉取/订阅。
    """
    chain = tuple(chain or chain_intervals())
    interval = str(interval or "").strip()
    try:
        op_level = chain.index(interval)
    except ValueError:
        op_level = None
    parent_interval = chain[op_level - 1] if op_level is not None and op_level > 0 else None
    child_interval = (chain[op_level + 1]
                      if op_level is not None and op_level + 1 < len(chain) else None)
    ctx_map = ctx_map or {}
    levels = {}
    warnings = []
    for i, iv in enumerate(chain):
        levels[iv] = _snapshot_node(i, iv, ctx_map.get(iv))
    graph = LevelGraph(
        symbol=str(symbol), interval=interval, chain=chain,
        operation_level=op_level, parent_interval=parent_interval,
        child_interval=child_interval, levels=levels, warnings=warnings,
    )
    if op_level is None:
        warnings.append("interval_not_in_chain")
        return graph
    if parent_interval:
        graph.parent_link = _link(levels[interval], levels[parent_interval])
        if not graph.available_parent:
            warnings.append("parent_not_monitored")
    if child_interval:
        graph.child_link = _link(levels[child_interval], levels[interval])
        if not graph.available_child:
            warnings.append("child_not_monitored")
    if levels[interval].bars and levels[interval].bars < _MIN_USABLE_BARS:
        warnings.append("operation_bars_lt_%d" % _MIN_USABLE_BARS)
    for link in (graph.parent_link, graph.child_link):
        if link and link.available and link.stats.get("coverage", 1.0) < 1.0:
            warnings.append("bar_map_partial_%s" % link.parent_interval)
    return graph
