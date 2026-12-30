"""通知桥：DSH 失败时的备用出口（配置读取、失败转移、成功才移队列）。"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

_MOD_PATH = Path(__file__).resolve().parent.parent / "mobile" / "dshgo" / "notify_bridge.py"
_SPEC = importlib.util.spec_from_file_location("notify_bridge_t", _MOD_PATH)
nb = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nb)


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(nb, "ENV_FILE", env_file)
    monkeypatch.setattr(nb, "MONITOR_DB", tmp_path / "no-monitor.db")
    monkeypatch.setattr(nb, "_ENV_CACHE", {"stamp": None, "values": {}})
    for key in nb._OUTLET_KEYS:
        monkeypatch.delenv(key, raising=False)
    return env_file


def test_notify_env_reads_dotenv_and_env_overrides(clean_env, monkeypatch):
    clean_env.write_text(
        "# comment\n"
        'TELEGRAM_BOT_TOKEN="file-token"\n'
        "TELEGRAM_CHAT_ID=chat-from-file\n"
        "WECOM_WEBHOOK_URL=https://example.invalid/wecom\n"
        "UNRELATED_SECRET=should-not-be-read\n",
        encoding="utf-8",
    )
    cfg = nb._notify_env()
    assert cfg["TELEGRAM_BOT_TOKEN"] == "file-token"
    assert cfg["TELEGRAM_CHAT_ID"] == "chat-from-file"
    assert cfg["WECOM_WEBHOOK_URL"] == "https://example.invalid/wecom"
    assert "UNRELATED_SECRET" not in cfg

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    assert nb._notify_env()["TELEGRAM_BOT_TOKEN"] == "env-token"


def test_fallback_tries_telegram_then_webhook(clean_env, monkeypatch):
    clean_env.write_text(
        "TELEGRAM_ENABLED=true\n"
        "TELEGRAM_BOT_TOKEN=t\nTELEGRAM_CHAT_ID=c\n"
        "CHANLUN_NOTIFY_WEBHOOK=https://example.invalid/hook\n"
        "WECOM_WEBHOOK_URL=https://example.invalid/wecom\n",
        encoding="utf-8",
    )
    calls = []

    def fake_post(url, data, headers, timeout=5.0, proxy=""):
        calls.append(url)
        if "api.telegram.org" in url:
            return False, "HTTP 500"
        return True, b'{"ok": true}'

    monkeypatch.setattr(nb, "_outlet_post", fake_post)
    assert nb.try_fallback_outlets("标题", "正文") is True
    assert len(calls) == 2
    assert "api.telegram.org" in calls[0]
    assert calls[1] == "https://example.invalid/hook"


def test_fallback_returns_false_when_all_fail(clean_env, monkeypatch):
    clean_env.write_text(
        "CHANLUN_NOTIFY_WEBHOOK=https://example.invalid/hook\n", encoding="utf-8")
    monkeypatch.setattr(nb, "_outlet_post", lambda *a, **k: (False, "URLError"))
    assert nb.try_fallback_outlets("标题", "正文") is False


def test_deliver_falls_back_and_moves_file(clean_env, monkeypatch, tmp_path):
    clean_env.write_text(
        "CHANLUN_NOTIFY_WEBHOOK=https://example.invalid/hook\n", encoding="utf-8")
    monkeypatch.setattr(nb, "SENT_DIR", tmp_path / "sent")
    monkeypatch.setattr(nb, "send_high_priority", lambda *a, **k: False)
    monkeypatch.setattr(nb, "_lifecycle_throttled", lambda title: False)
    monkeypatch.setattr(nb, "_outlet_post", lambda *a, **k: (True, b"ok"))

    class DeadBridge:
        def notify(self, title, body):
            raise ConnectionError("phone bridge closed")

        def close(self):
            pass

    queue = tmp_path / "queue"
    queue.mkdir()
    p = queue / "cqt-test.json"
    p.write_text(json.dumps({"title": "开仓", "body": "测试"}), encoding="utf-8")
    nb.deliver([p], DeadBridge())
    assert not p.exists()
    assert (tmp_path / "sent" / "cqt-test.json").exists()


def test_deliver_keeps_file_when_dsh_and_fallback_fail(clean_env, monkeypatch, tmp_path):
    clean_env.write_text("", encoding="utf-8")
    monkeypatch.setattr(nb, "SENT_DIR", tmp_path / "sent")
    monkeypatch.setattr(nb, "send_high_priority", lambda *a, **k: False)
    monkeypatch.setattr(nb, "_lifecycle_throttled", lambda title: False)

    class DeadBridge:
        def notify(self, title, body):
            raise ConnectionError("phone bridge closed")

        def close(self):
            pass

    queue = tmp_path / "queue"
    queue.mkdir()
    p = queue / "cqt-test2.json"
    p.write_text(json.dumps({"title": "平仓", "body": "测试"}), encoding="utf-8")
    with pytest.raises(ConnectionError):
        nb.deliver([p], DeadBridge())
    assert p.exists()


def test_fallback_uses_monitor_db_webhook_and_type(clean_env, monkeypatch, tmp_path):
    """面板/手机配置的 webhook（存 monitor.db）也应成为备用出口。"""
    db = tmp_path / "monitor.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE alert_settings (key TEXT PRIMARY KEY, webhook_url TEXT,"
        " webhook_type TEXT, tg_token TEXT, tg_chat_id TEXT)")
    conn.execute("INSERT INTO alert_settings VALUES ('main', ?, 'wecom', '', '')",
                 ("https://example.invalid/wecom-from-db",))
    conn.commit()
    conn.close()
    monkeypatch.setattr(nb, "MONITOR_DB", db)

    calls = []

    def fake_post(url, data, headers, timeout=5.0, proxy=""):
        calls.append((url, json.loads(data.decode("utf-8"))))
        return True, b'{"errcode": 0}'

    monkeypatch.setattr(nb, "_outlet_post", fake_post)
    assert nb.try_fallback_outlets("标题", "正文") is True
    assert calls[0][0] == "https://example.invalid/wecom-from-db"
    payload = calls[0][1]
    assert payload["msgtype"] == "text"
    assert "标题" in payload["text"]["content"]


def test_fallback_uses_monitor_db_telegram(clean_env, monkeypatch, tmp_path):
    db = tmp_path / "monitor.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE alert_settings (key TEXT PRIMARY KEY, webhook_url TEXT,"
        " webhook_type TEXT, tg_token TEXT, tg_chat_id TEXT)")
    conn.execute("INSERT INTO alert_settings VALUES ('main', '', 'generic',"
                 " '123:token-from-db', 'chat-from-db')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(nb, "MONITOR_DB", db)

    calls = []

    def fake_post(url, data, headers, timeout=5.0, proxy=""):
        calls.append((url, data.decode("utf-8")))
        return True, b'{"ok": true}'

    monkeypatch.setattr(nb, "_outlet_post", fake_post)
    assert nb.try_fallback_outlets("标题", "正文") is True
    assert "api.telegram.org/bot123:token-from-db/sendMessage" in calls[0][0]
    assert "chat_id=chat-from-db" in calls[0][1]
