"""UI 推送开关 ↔ 后端通道映射的回归（R38）。"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import settings_cmd
import storage
from chartapi import mobile as mobile_mod

H = {"X-Chanlun-Client": "mobile"}


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "monitor.db"))
    # 端点现在只写 settings_cmd 命令，等待 monitor 应用；单测里用本地 applier
    # 代替（命令协议本身在 tests/test_settings_cmd.py 单独验证）。
    def local_submit(patch, *, source="", timeout=10.0):
        storage.merge_alert_settings(**patch)
        return {"ok": True}
    monkeypatch.setattr(settings_cmd, "submit", local_submit)
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    app = FastAPI()
    app.include_router(mobile_mod.router)
    return TestClient(app)


def test_every_visible_toggle_persists(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    payload = client.get("/api/m/settings").json()
    keys = [x["key"] for x in payload["toggles"]]
    # 片区背离 / 补全买卖点系统已删除（2026-12-15）→ 对应通道开关不再出现在手机设置
    assert "fill_point_alert" not in keys
    assert "zone_div_alert" not in keys and "zone_cnl_alert" not in keys
    for key in keys:
        r = client.post("/api/m/settings", headers=H, json={key: True})
        assert r.status_code == 200, (key, r.text)
        assert {x["key"]: x["value"] for x in r.json()["settings"]["toggles"]}[key] is True
        r = client.post("/api/m/settings", headers=H, json={key: False})
        assert r.status_code == 200, (key, r.text)
        assert {x["key"]: x["value"] for x in r.json()["settings"]["toggles"]}[key] is False


def test_unknown_toggle_rejected(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    r = client.post("/api/m/settings", headers=H, json={"no_such_switch": True})
    assert r.status_code == 422


def test_static_channel_rows_are_not_toggles(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    payload = client.get("/api/m/settings").json()
    keys = {x["key"] for x in payload["toggles"]}
    assert not ({"webhook_url", "tg_token", "tg_chat_id"} & keys)
