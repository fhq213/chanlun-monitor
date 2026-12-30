"""预警设置命令文件协议：chartapi/面板只写命令，monitor 唯一写入 DB。"""
from __future__ import annotations

import json
import threading

import pytest

import config
import settings_cmd
import storage


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "monitor.db"))
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    yield tmp_path
    storage.reset_connections()


def test_command_applied_by_monitor_writer(isolated_db):
    storage.merge_alert_settings(trigger_mode="divergence",
                                 webhook_url="http://example.invalid/hook")
    stop = threading.Event()
    t = threading.Thread(target=settings_cmd.applier_loop,
                         kwargs={"stop_event": stop, "interval": 0.02},
                         daemon=True)
    t.start()
    try:
        res = settings_cmd.submit({"buy1_alert": True, "seg_bp_alert": False},
                                  source="test", timeout=5.0)
    finally:
        stop.set()
        t.join(timeout=2.0)
    assert res["ok"] is True
    st = storage.get_alert_settings()
    assert bool(st["buy1_alert"]) is True
    assert bool(st["seg_bp_alert"]) is False
    # patch 后其他列保持原值，不被全量 UPSERT 重置
    assert st["trigger_mode"] == "divergence"
    assert st["webhook_url"] == "http://example.invalid/hook"
    # 请求与结果文件已清理
    d = settings_cmd.command_dir()
    assert not list(d.glob("*.req.json"))
    assert not list(d.glob("*.res.json"))


def test_unknown_field_returns_error_to_caller(isolated_db):
    stop = threading.Event()
    t = threading.Thread(target=settings_cmd.applier_loop,
                         kwargs={"stop_event": stop, "interval": 0.02},
                         daemon=True)
    t.start()
    try:
        with pytest.raises(settings_cmd.SettingsCommandError, match="未知"):
            settings_cmd.submit({"not_a_field": 1}, source="test", timeout=5.0)
    finally:
        stop.set()
        t.join(timeout=2.0)


def test_timeout_cleans_request_and_fails_loudly(isolated_db):
    with pytest.raises(settings_cmd.SettingsCommandError, match="未在"):
        settings_cmd.submit({"buy1_alert": True}, source="test", timeout=0.25)
    d = settings_cmd.command_dir()
    assert not list(d.glob("*.req.json"))


def test_manual_request_processed_once(isolated_db):
    d = settings_cmd.command_dir()
    d.mkdir(parents=True, exist_ok=True)
    req = d / "manual.req.json"
    req.write_text(json.dumps({"id": "manual", "patch": {"buy2_alert": True}}),
                   encoding="utf-8")
    assert settings_cmd.process_pending() == 1
    res = d / "manual.res.json"
    assert res.exists()
    assert json.loads(res.read_text(encoding="utf-8"))["ok"] is True
    assert not req.exists()
    assert bool(storage.get_alert_settings()["buy2_alert"]) is True
    # 残留请求且结果已存在：不重复应用
    req.write_text(json.dumps({"id": "manual", "patch": {"buy2_alert": False}}),
                   encoding="utf-8")
    assert settings_cmd.process_pending() == 0
    assert bool(storage.get_alert_settings()["buy2_alert"]) is True
