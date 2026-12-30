"""通知深链 helper（`notifier.chart_open_url_from_text`）离线单测。

验收整改（工程二轮）：2026-11-13 用户要求“点通知直达手机图表页”，
该解析是纯函数，但此前无测试锁住“品种/周期/回退”三个分支。
"""

from __future__ import annotations

import pytest

import config
import notifier

DEFAULT = "http://127.0.0.1:8765/m/"


@pytest.fixture(autouse=True)
def _default_open_url(monkeypatch):
    monkeypatch.setattr(config, "TERMUX_NOTIFY_OPEN_URL", DEFAULT)


def test_symbol_and_interval_from_explicit_fields() -> None:
    text = "🔴【段系统·段三买】\n📊 交易对: SOXLUSDT\n⏱ 周期: 15m\n价位 46.01"
    assert notifier.chart_open_url_from_text(text) == \
        "http://127.0.0.1:8765/m/#/chart/SOXLUSDT/15m"


def test_symbol_fallback_regex_and_html_stripping() -> None:
    text = "<b>🚨 信号</b> BTCUSDT 出现底背驰段，注意 4h 级别"
    # 无「交易对:」字段 → 退回 XXXUSDT 正则；周期取文本里的第一个 4h
    assert notifier.chart_open_url_from_text(text) == \
        "http://127.0.0.1:8765/m/#/chart/BTCUSDT/4h"


def test_no_symbol_returns_default() -> None:
    assert notifier.chart_open_url_from_text("价格上破 1.0（无品种）") == DEFAULT
    assert notifier.chart_open_url_from_text("") == DEFAULT
    assert notifier.chart_open_url_from_text(None) == DEFAULT


def test_missing_interval_defaults_to_15m() -> None:
    text = "交易对: ETHUSDT 触发价格上破"
    assert notifier.chart_open_url_from_text(text) == \
        "http://127.0.0.1:8765/m/#/chart/ETHUSDT/15m"


def test_custom_base_without_m_suffix(monkeypatch) -> None:
    monkeypatch.setattr(config, "TERMUX_NOTIFY_OPEN_URL", "http://10.0.0.5:9000/")
    text = "交易对: btcusdt 周期: 30m"
    assert notifier.chart_open_url_from_text(text) == \
        "http://10.0.0.5:9000/m/#/chart/BTCUSDT/30m"


def test_custom_base_already_has_m_suffix(monkeypatch) -> None:
    monkeypatch.setattr(config, "TERMUX_NOTIFY_OPEN_URL",
                        "http://10.0.0.5:9000/m")
    text = "交易对: BTCUSDT 周期: 1h"
    assert notifier.chart_open_url_from_text(text) == \
        "http://10.0.0.5:9000/m/#/chart/BTCUSDT/1h"
