"""task-14 前置修复 ⑤：背驰沉默诊断 / 口径显性化 / 宽松档预设（默认不切换）。

引擎新增 `status()["diag"]`（近 `DIAG_WINDOW_BARS` 根聚合）与初始化口径日志；
config 新增 `PREREQ_LOOSE_DIV`（默认 False）与 `loose_div_preset()`（**不自动应用**）。
本文件只测「诊断是只读的」与「预设映射正确」，不改变任何默认推送口径。
"""
from __future__ import annotations

from datetime import datetime, timedelta

from czsc import Freq, RawBar

import chanlun_engine as ce
import config
from chanlun_engine import ChanlunEngine


def _engine(n: int = 400) -> ChanlunEngine:
    t0 = datetime(2026, 1, 1)
    bars = []
    for i in range(n):
        price = 100.0 + 3.0 * ((i % 60) / 60.0) + (0.5 if i % 7 == 0 else 0.0)
        o, c = price, price + 0.4
        bars.append(RawBar(
            symbol="TESTUSDT", dt=t0 + timedelta(minutes=15 * i), freq=Freq.F15,
            open=o, close=c, high=max(o, c) + 0.3, low=min(o, c) - 0.3,
            vol=1.0, amount=price))
    return ChanlunEngine("TESTUSDT", "15m", bars)


def test_reason_category_mapping() -> None:
    assert ce._reason_category("非趋势行情（末尾同向中枢链 1 < 2）") == "trend_gate"
    assert ce._reason_category("暂无已成型中枢") == "no_zs"
    assert ce._reason_category("笔数不足（3 < 5）") == "no_data"
    assert ce._reason_category("最后确认段未离开末段中枢，无离开段可比") == "leave"
    assert ce._reason_category("未突破中枢上沿 ZG=1.0") == "breakout"
    assert ce._reason_category("向上离开但未创新高（...）") == "new_extreme"
    assert ce._reason_category("找不到进入段（中枢前无同向已确认段）") == "enter"
    assert ce._reason_category("MACD面积数据不足（离开段 0 根 / 进入段 5 根）") == "area"
    assert ce._reason_category("进入段与离开段之间 DIF 未回抽 0 轴") == "retrace"
    assert ce._reason_category("某种未归类原因") == "other"


def test_diag_summary_aggregates_reasons_and_points() -> None:
    eng = _engine()
    eng._diag = {
        datetime(2026, 1, 2): {
            "bi_div": "blocked:trend_gate",
            "seg_div": "blocked:breakout",
            "seg_point": ["seg_buy3"],
        },
        datetime(2026, 1, 3): {"bi_div": "active", "seg_div": "blocked:new_extreme"},
        datetime(2026, 1, 4): {"seg_point": ["seg_sell1", "seg_buy3"]},
    }
    summ = eng._diag_summary()
    assert summ["bars"] == 3
    assert summ["bi_div"]["active"] == 1
    assert summ["bi_div"]["reasons"] == {"trend_gate": 1}
    assert summ["seg_div"]["reasons"] == {"breakout": 1, "new_extreme": 1}
    assert summ["seg_points"] == {"seg_buy3": 2, "seg_sell1": 1}


def test_diag_note_is_idempotent_per_bar_and_bounded() -> None:
    eng = _engine()
    eng._diag = {}
    eng._diag_cap = 2
    for day in range(5):
        eng._last_dt = datetime(2026, 2, 1) + timedelta(days=day)
        eng._diag_note("bi_div", "blocked:trend_gate")
        eng._diag_note("seg_point", "seg_buy3")
        eng._diag_note("seg_point", "seg_buy3")      # 同根重复 → 只记一次
    assert len(eng._diag) == 2                        # 窗口有界（FIFO）
    last = list(eng._diag.values())[-1]
    assert last["seg_point"] == ["seg_buy3"]


def test_diag_does_not_change_signal_counts() -> None:
    eng = _engine()
    before = eng.status()
    eng._diag_note("bi_div", "active")
    after = eng.status()
    for key in ("bars", "bi_count", "zs_count", "valid_zs_count", "seg_count"):
        assert before[key] == after[key]
    assert "diag" in after


def test_status_has_diag_and_caliber_snapshot() -> None:
    eng = _engine()
    st = eng.status()
    assert "diag" in st
    diag = st["diag"]
    for key in ("bars", "bi_div", "seg_div", "seg_points", "config"):
        assert key in diag
    cfg = diag["config"]
    assert cfg["BI_ENGINE"] == config.BI_ENGINE
    assert cfg["SEG_MODE"] == config.SEG_MODE
    assert cfg["seg_mode_custom"] == (config.SEG_MODE != "feature_seq")
    assert cfg["TREND_CRITERION"] == config.TREND_CRITERION
    assert cfg["BI_ZS_UPGRADE_AT"] == config.BI_ZS_UPGRADE_AT
    assert cfg["PREREQ_LOOSE_DIV"] == config.PREREQ_LOOSE_DIV


def test_loose_preset_is_off_by_default_and_declared() -> None:
    assert config.PREREQ_LOOSE_DIV is False            # 默认不切换
    preset = config.loose_div_preset()
    assert preset == {
        "TREND_CRITERION": "box",
        "SEG_SEG_BREAK_USE_GGDD": False,
        "SEG_SEG_REF_ALL_DIRS": False,
        "TREND_GATE_ENABLED": False,
    }
    for key in preset:
        assert hasattr(config, key), key
    # 默认配置未被预设污染
    assert config.TREND_CRITERION == "ggdd"
    assert config.SEG_SEG_BREAK_USE_GGDD is True
    assert config.SEG_SEG_REF_ALL_DIRS is True


def test_new_config_keys_exist() -> None:
    assert config.BI_ZS_UPGRADE_AT == 9
    assert config.BI_ZS_MAX_EXTEND == 0
    assert config.DIAG_WINDOW_BARS >= 60
