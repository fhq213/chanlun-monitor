"""级别 / 区间套（Phase 2，2026-11-10）—— 只做只读快照与 nested 判定。

边界：
  · 纯函数；不建引擎、不抓网络、不推送；
  · 父级别 = config.level_parent(interval)；父级别未监控则 nested=False；
  · 当前只把结果写进段点 payload 与日志，**不改变买卖点数量/推送**。
"""
from __future__ import annotations

from dataclasses import dataclass

import config
import perfection
import trend_type


@dataclass(frozen=True)
class LevelSnapshot:
    interval: str
    level: int
    trend_kind: str | None = None
    trend_direction: str | None = None
    trend_state: str | None = None
    trend_zs_count: int = 0

    @property
    def has_trend(self) -> bool:
        return self.trend_kind is not None


def snapshot_from_engine(engine, interval: str, level: int = 0) -> LevelSnapshot:
    """从引擎的段中枢构建本级别最后一个走势类型快照。"""
    zss = list(getattr(engine, "seg_zs_list", []) or [])
    by_level = trend_type.build_trends_by_level(zss)
    trends = by_level.get(0, [])
    if not trends:
        return LevelSnapshot(interval=interval, level=level)
    t = trends[-1]
    return LevelSnapshot(
        interval=interval, level=level,
        trend_kind=str(t.kind), trend_direction=str(t.direction),
        trend_state=str(t.state), trend_zs_count=len(t.zs_indices),
    )


def parent_interval(interval: str) -> str | None:
    return config.level_parent(interval)


def point_side(point_type: str | None) -> str:
    p = str(point_type or "")
    if "buy" in p:
        return "buy"
    if "sell" in p:
        return "sell"
    return ""


def nested_status(lower: LevelSnapshot | None,
                  higher: LevelSnapshot | None,
                  point_type: str | None) -> dict:
    """判定低级别点是否有高级别区间套背景；只返回字段，不做门控。"""
    side = point_side(point_type)
    out = {
        "nested": False,
        "nestedReason": "",
        "higherInterval": higher.interval if higher else None,
        "higherTrendKind": higher.trend_kind if higher else None,
        "higherTrendDirection": higher.trend_direction if higher else None,
        "higherTrendState": higher.trend_state if higher else None,
    }
    if not side:
        out["nestedReason"] = "非买卖点类型"
        return out
    if higher is None:
        out["nestedReason"] = "父级别未监控"
        return out
    if not higher.has_trend:
        out["nestedReason"] = "高级别无走势类型"
        return out
    want = "down" if side == "buy" else "up"
    out["nestedReason"] = (
        "高级别%s%s / 低级别%s" % (higher.trend_state, higher.trend_direction or "", side))
    if higher.trend_kind != "trend":
        out["nestedReason"] = "高级别为盘整，不构成趋势区间套"
        return out
    if (higher.trend_direction or "") != want:
        out["nestedReason"] = "高级别方向与低级别点不一致"
        return out
    # 高级别趋势已背驰/完成 → 强区间套；forming 只记为“潜在”，不冒充确认。
    if (higher.trend_state or "") in ("diverged", "completed"):
        out["nested"] = True
    return out


def perfection_shadow(engine) -> dict:
    """走势必完美 shadow：只校验本级别走势序列，返回字段；不门控。"""
    try:
        zss = list(getattr(engine, "seg_zs_list", []) or [])
        trends = trend_type.build_trends_by_level(zss).get(0, [])
        rep = perfection.validate(trends)
        return {
            "perfectionOk": bool(rep.ok),
            "perfectionViolations": len(rep.violations),
            "perfectionWarnings": len(rep.warnings),
            "perfectionState": "ok" if rep.ok else "violation",
        }
    except Exception:
        return {"perfectionOk": None, "perfectionState": "error"}


def gate_mode() -> str:
    return str(getattr(config, "NESTED_GATE_MODE", "log")).lower()
