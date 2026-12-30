"""R86：启动自检「信号推送通道是否全关」+ merge_alert_settings 防默认覆盖。"""
from __future__ import annotations

import pytest

import config
import main
import storage


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "monitor.db"))
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    yield
    storage.reset_connections()


def test_merge_alert_settings_keeps_untouched_fields(db):
    """全量 UPSERT 的坑：只改一个通道，不得把 trigger_mode/其它通道重置。"""
    storage.merge_alert_settings(trigger_mode="both", div_alert=True,
                                 zone_div_alert=True)
    storage.merge_alert_settings(buy1_alert=True)      # 只改这一个
    st = storage.get_alert_settings()
    assert st["buy1_alert"] == 1
    assert st["trigger_mode"] == "both", "未传的字段必须保持原值"
    assert st["div_alert"] == 1 and st["zone_div_alert"] == 1


def test_merge_rejects_unknown_field(db):
    with pytest.raises(ValueError):
        storage.merge_alert_settings(no_such_alert=1)


def test_startup_selfcheck_reports_all_off(db, caplog):
    storage.merge_alert_settings(**dict.fromkeys(main._SIGNAL_ALERT_KEYS, False))
    import logging
    caplog.set_level(logging.INFO)
    on = main._log_alert_channels_state()
    assert on == []
    assert any("所有信号推送通道均已关闭" in r.getMessage() for r in caplog.records)


def test_startup_selfcheck_reports_enabled(db, caplog):
    storage.merge_alert_settings(buy1_alert=True, div_alert=True)
    import logging
    caplog.set_level(logging.INFO)
    on = main._log_alert_channels_state()
    assert "buy1_alert" in on and "div_alert" in on
    assert any("信号推送通道已启用" in r.getMessage() for r in caplog.records)


def test_startup_selfcheck_warns_price_only(db, caplog):
    storage.merge_alert_settings(trigger_mode="price", buy1_alert=True)
    import logging
    caplog.set_level(logging.INFO)
    main._log_alert_channels_state()
    assert any("仅价格" in r.getMessage() for r in caplog.records)


def test_save_warns_when_all_signal_channels_turned_off(db, caplog):
    """R87：任何一次写入把信号通道全关，必须当场 WARNING（不再静默十几天）。"""
    import logging
    caplog.set_level(logging.WARNING)
    storage.merge_alert_settings(**dict.fromkeys(main._SIGNAL_ALERT_KEYS, False))
    assert any("所有信号推送通道都是关闭的" in r.getMessage() for r in caplog.records)


def test_save_warns_on_price_only_trigger(db, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    storage.merge_alert_settings(trigger_mode="price", buy1_alert=True)
    assert any("trigger_mode=price" in r.getMessage() for r in caplog.records)
