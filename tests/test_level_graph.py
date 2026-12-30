"""LevelGraph Phase 1：级别图快照测试（离线，不建真引擎）。"""
import json
from datetime import datetime, timedelta

import config
import level_graph


class FakeEngine:
    def __init__(self, bars):
        self.bars = bars
        self.seg_zs_list = []


class FakeCtx:
    def __init__(self, bars):
        self.engine = FakeEngine(bars)


class Bar:
    def __init__(self, dt):
        self.dt = dt


def _bars(start, step_min, n):
    return [Bar(start + timedelta(minutes=step_min * i)) for i in range(n)]


def test_chain_default_includes_current_intervals():
    for iv in ("4h", "30m", "15m"):
        assert config.level_chain_index(iv) is not None
        assert config.level_chain_parent(iv) is not None
    assert config.level_chain_parent("1d") is None
    assert config.level_chain_child("5m") is None


def test_build_with_parent_and_child():
    # 自定义阶梯跳过 30m：15m 的父=1h，子=5m
    chain = ("4h", "1h", "15m", "5m")
    ctx = {
        "15m": FakeCtx(_bars(datetime(2026, 1, 1, 0, 0), 15, 8)),
        "1h": FakeCtx(_bars(datetime(2026, 1, 1, 0, 0), 60, 4)),
        "5m": FakeCtx(_bars(datetime(2026, 1, 1, 0, 0), 5, 24)),
    }
    g = level_graph.build("BTCUSDT", "15m", ctx, chain=chain)
    assert g.operation_level == 2
    assert g.parent_interval == "1h" and g.child_interval == "5m"
    assert g.available_parent and g.available_child
    assert g.parent_link is not None and g.parent_link.available
    assert g.child_link is not None and g.child_link.available
    # 15m→1h：每 4 根 15m 归入 1 根 1h
    assert g.parent_link.stats["mapped"] == 8
    assert g.parent_link.stats["distinct_parents"] == 2
    # 5m→15m：每 3 根 5m 归入 1 根 15m
    assert g.child_link.stats["mapped"] == 24
    p = g.payload()["levelGraph"]
    assert p["level_proxy"] is True
    assert p["parent"]["interval"] == "1h" and p["parent"]["available"] is True
    assert p["levels"]["15m"]["bars"] == 8
    assert "levels" in p and "links" in p
    json.dumps(p, ensure_ascii=False)  # payload 必须可序列化


def test_build_missing_parent_child_marks_warning():
    chain = ("4h", "1h", "15m", "5m")
    ctx = {"15m": FakeCtx(_bars(datetime(2026, 1, 1), 15, 8))}
    g = level_graph.build("BTCUSDT", "15m", ctx, chain=chain)
    assert not g.available_parent and not g.available_child
    assert "parent_not_monitored" in g.warnings
    assert "child_not_monitored" in g.warnings
    assert g.parent_link.available is False
    assert g.child_link.available is False


def test_build_unlisted_interval():
    g = level_graph.build("BTCUSDT", "2h", {}, chain=("4h", "1h", "15m"))
    assert g.operation_level is None
    assert "interval_not_in_chain" in g.warnings
    assert g.payload()["levelGraph"]["operation"]["level"] is None


def test_build_no_engines_does_not_raise():
    g = level_graph.build("BTCUSDT", "15m", {}, chain=("1h", "15m"))
    assert g.levels["15m"].available is False
    assert g.parent_link.available is False
