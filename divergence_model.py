"""背驰多因子评分（Phase 3，2026-11-10）—— **shadow-first**。

当前只给段背驰/段点 payload 附加分数，不改变 has_divergence / 买卖点判定。
分数不是原文的“唯一标准”，而是把已有的面积、高度、量能、级别、区间套等证据
加权，供 shadow 期统计与后续校准。
"""
from __future__ import annotations

from dataclasses import dataclass

DEFAULT_WEIGHTS = {
    "area": 0.55,
    "height": 0.15,
    "volume": 0.10,
    "trend": 0.10,
    "nested": 0.10,
}


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


@dataclass(frozen=True)
class ScoreResult:
    score: float
    passed: bool
    parts: dict[str, float]


def score_divergence(*, area_in: float, area_out: float,
                     height_in: float = 0.0, height_out: float = 0.0,
                     vol_in: float = 0.0, vol_out: float = 0.0,
                     level: str = "", nested: bool | None = None,
                     threshold: float = 0.60,
                     weights: dict[str, float] | None = None,
                     area_thr: float = 1.0) -> ScoreResult:
    """纯评分：0~1；不修改任何判定结果。"""
    w = dict(DEFAULT_WEIGHTS)
    if weights:
        w.update({k: float(v) for k, v in weights.items() if k in w})
    if area_in <= 0 or area_out <= 0:
        return ScoreResult(0.0, False, dict.fromkeys(w, 0.0))
    ratio = float(area_out) / float(area_in)
    # 面积：ratio 从 0→area_thr 线性映射到 1→0；>=阈值记 0。
    area_part = _clamp01((float(area_thr) - ratio) / max(1e-9, float(area_thr)))
    # 高度：离开段高度/进入段高度，>1 表示创新极值，1.0~1.5 映射 0→1。
    if height_in > 0 and height_out > 0:
        height_part = _clamp01((float(height_out) / float(height_in) - 1.0) / 0.5)
    else:
        height_part = 0.5
    # 量能：同衰=1，未配合=0；缺失=0.5。
    if vol_in > 0 and vol_out > 0:
        volume_part = 1.0 if float(vol_out) < float(vol_in) else 0.0
    else:
        volume_part = 0.5
    trend_part = 1.0 if str(level) == "trend" else 0.35
    if nested is True:
        nested_part = 1.0
    elif nested is False:
        nested_part = 0.2
    else:
        nested_part = 0.5
    parts = {
        "area": area_part, "height": height_part, "volume": volume_part,
        "trend": trend_part, "nested": nested_part,
    }
    total_w = sum(w.values()) or 1.0
    score = sum(parts[k] * w[k] for k in w) / total_w
    return ScoreResult(round(score, 4), bool(score >= float(threshold)), parts)
