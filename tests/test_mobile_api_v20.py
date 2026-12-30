"""task-15（P0/P2 契约）：chartapi 移动端 v20 API 单测。

覆盖契约 §3：
- GET /api/m/qjt（过滤/总数/非法参数 4xx）
- GET /api/m/levels（payload 往返）
- GET /api/m/signals item 增 anchor / qjt / feedback
- POST /api/m/feedback（写权限头 / rating / note / signal_id 校验）
- GET /api/m/overview 增 qjt 计数 + source_health（解析 monitor.log 近 24h）

全部使用临时 DB 与临时日志目录，不碰生产 data/monitor.db 与 logs/。
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
import storage
from chartapi import mobile as mobile_mod

CLIENT_HEADERS = {"X-Chanlun-Client": "mobile"}
SIGNAL_ANCHOR = datetime(2026, 1, 1, 0, 0)
SIGNAL_BAR = datetime(2026, 1, 1, 0, 15)


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    monkeypatch.setattr(config, "DB_PATH", str(db))
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    try:
        yield db
    finally:
        storage.reset_connections()
        storage._init_done = False
        storage._init_path = None


@pytest.fixture()
def client(temp_db) -> TestClient:
    app = FastAPI()
    app.include_router(mobile_mod.router)
    return TestClient(app)


def _seed_signal_with_qjt() -> int:
    sid = storage.save_signal(
        "BTCUSDT", "15m",
        {"div_type": "seg_buy1", "div_level": "seg_buy", "anchor": SIGNAL_ANCHOR,
         "message": "段一买"},
        price=100.0, bar_dt=SIGNAL_BAR, pushed=True)
    assert sid is not None
    storage.upsert_qjt_event(
        "BTCUSDT", "15m", "seg_buy1", SIGNAL_ANCHOR,
        bar_dt="2026-01-01 00:15:00", state="confirmed", kind="first",
        child_interval="5m", child_zs=2, child_point="seg_buy1",
        lag_seconds=12.5, reason="子级同向一类点已出现")
    storage.save_level_snapshot(
        "BTCUSDT", "15m",
        {"levelGraph": {"enabled": True, "chain": ["4h", "15m"],
                        "operation": {"level": 2}}})
    return sid


# ===========================================================================
# GET /api/m/qjt
# ===========================================================================
def test_qjt_list_and_filters(client):
    _seed_signal_with_qjt()
    r = client.get("/api/m/qjt")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["symbol"] == "BTCUSDT" and item["state"] == "confirmed"
    assert item["kind"] == "first" and item["child_zs"] == 2
    assert item["child_point"] == "seg_buy1"
    assert item["lag_seconds"] == pytest.approx(12.5)

    assert client.get("/api/m/qjt", params={"symbol": "BTCUSDT"}).json()["total"] == 1
    assert client.get("/api/m/qjt", params={"symbol": "ETHUSDT"}).json()["total"] == 0
    assert client.get("/api/m/qjt", params={"state": "pending"}).json()["total"] == 0
    assert client.get("/api/m/qjt", params={"state": "confirmed"}).json()["total"] == 1
    assert client.get("/api/m/qjt", params={
        "anchor": "2026-01-01 00:00:00"}).json()["total"] == 1
    assert client.get("/api/m/qjt", params={
        "point_type": "seg_sell1"}).json()["total"] == 0
    # 非法参数 → 4xx（FastAPI pattern / limit 校验）
    assert client.get("/api/m/qjt", params={"state": "bogus"}).status_code == 422
    assert client.get("/api/m/qjt", params={"limit": 0}).status_code == 422
    assert client.get("/api/m/qjt", params={"limit": 9999}).status_code == 422


def test_qjt_empty_db_returns_empty(client):
    body = client.get("/api/m/qjt").json()
    assert body == {"items": [], "total": 0}


# ===========================================================================
# GET /api/m/levels
# ===========================================================================
def test_levels_roundtrip(client):
    _seed_signal_with_qjt()
    body = client.get("/api/m/levels").json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["symbol"] == "BTCUSDT" and item["interval"] == "15m"
    assert item["payload"]["levelGraph"]["chain"] == ["4h", "15m"]
    assert item["updated_at"]
    one = client.get("/api/m/levels",
                     params={"symbol": "BTCUSDT", "interval": "15m"}).json()
    assert one["total"] == 1
    none = client.get("/api/m/levels",
                      params={"symbol": "ETHUSDT"}).json()
    assert none == {"items": [], "total": 0}


# ===========================================================================
# GET /api/m/signals：anchor / qjt / feedback
# ===========================================================================
def test_signals_item_has_anchor_qjt_feedback(client):
    sid = _seed_signal_with_qjt()
    items = client.get("/api/m/signals", params={
        "symbol": "BTCUSDT", "group": "false"}).json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == sid
    assert item["anchor"] == "2026-01-01 00:00:00"
    assert item["qjt"] is not None and item["qjt"]["state"] == "confirmed"
    assert item["feedback"] is None

    # 写反馈后 /signals 应回显
    r = client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                    json={"signal_id": sid, "rating": "good", "note": "对"})
    assert r.status_code == 200
    item = client.get("/api/m/signals", params={
        "symbol": "BTCUSDT", "group": "false"}).json()["items"][0]
    assert item["feedback"] == {"rating": "good", "note": "对"}


# ===========================================================================
# POST /api/m/feedback
# ===========================================================================
def test_feedback_requires_write_client_header(client):
    sid = _seed_signal_with_qjt()
    r = client.post("/api/m/feedback",
                    json={"signal_id": sid, "rating": "good"})
    assert r.status_code == 403


def test_feedback_validation(client):
    sid = _seed_signal_with_qjt()
    # rating 非法
    assert client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                       json={"signal_id": sid, "rating": "meh"}).status_code == 422
    # note 超 500
    assert client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                       json={"signal_id": sid, "rating": "good",
                             "note": "x" * 501}).status_code == 422
    # signal_id 缺失/非法
    assert client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                       json={"rating": "good"}).status_code == 422
    # 信号不存在 → 404
    assert client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                       json={"signal_id": 999999, "rating": "good"}).status_code == 404


def test_feedback_upsert_and_echo(client):
    sid = _seed_signal_with_qjt()
    r = client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                    json={"signal_id": sid, "rating": "bad", "note": "错判"})
    assert r.status_code == 200
    payload = r.json()
    assert payload["ok"] is True
    assert payload["feedback"]["rating"] == "bad"
    assert payload["feedback"]["note"] == "错判"
    # 覆盖同一条 → 仍一行
    r2 = client.post("/api/m/feedback", headers=CLIENT_HEADERS,
                     json={"signal_id": sid, "rating": "neutral"})
    assert r2.status_code == 200
    fb = storage.get_signal_feedback([sid])
    assert fb[sid]["rating"] == "neutral" and fb[sid]["note"] == ""


# ===========================================================================
# GET /api/m/overview：qjt 计数 + source_health
# ===========================================================================
def _write_monitor_log(log_dir, lines: list[str]) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "monitor.log").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_overview_qjt_counts_and_source_health(client, tmp_path, monkeypatch):
    sid = _seed_signal_with_qjt()
    storage.upsert_qjt_event("ETHUSDT", "30m", "seg_sell1",
                             datetime(2026, 1, 2, 0, 0), state="pending")
    storage.upsert_qjt_event("ETHUSDT", "30m", "seg_sell3",
                             datetime(2026, 1, 3, 0, 0), state="failed")
    now = datetime.now()
    fmt = "%Y-%m-%d %H:%M:%S"
    log_dir = tmp_path / "logs"
    _write_monitor_log(log_dir, [
        f"{now.strftime(fmt)} | INFO    | main | 监控已启动",
        # 近 24h：2 次换源（1 gate / 1 kucoin）
        f"{(now - timedelta(hours=1)).strftime(fmt)} | WARNING | data_feed | "
        "★ 多源换源：KORUUSDT 15m 改由 gate 提供（500 根，主源异常: timeout）",
        # multi_source 的「换源成功」行不得重复计数
        f"{(now - timedelta(hours=1)).strftime(fmt)} | WARNING | multi_source | "
        "多源换源成功：KORUUSDT 15m 由 gate 提供（500 根，备用源取数）",
        f"{(now - timedelta(hours=2)).strftime(fmt)} | WARNING | data_feed | "
        "★ 多源换源：SOXLUSDT 15m 改由 kucoin 提供（200 根，主源异常: timeout）",
        # 24h 之外：不计数
        "2020-01-01 00:00:00 | WARNING | data_feed | "
        "★ 多源换源：OLD 1h 改由 gate 提供（1 根）",
    ])
    monkeypatch.setattr(config, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(mobile_mod, "_SOURCE_HEALTH_CACHE", None)

    body = client.get("/api/m/overview").json()
    assert body["qjt"] == {"pending": 1, "confirmed": 1, "failed": 1}
    sh = body["source_health"]
    assert sh["failovers_24h"] == 2
    assert sh["by_source"] == {"gate": 1, "kucoin": 1}
    assert sh["last_ts"]
    assert sh["window_hours"] == 24
    # 最近信号也带 v20 字段
    recent = body["recent"]
    assert recent and recent[0]["id"] == sid
    assert recent[0]["anchor"] == "2026-01-01 00:00:00"
    assert recent[0]["qjt"]["state"] == "confirmed"


def test_overview_source_health_unreadable_log_is_empty(client, tmp_path,
                                                        monkeypatch):
    monkeypatch.setattr(config, "LOG_DIR", str(tmp_path / "no-such-logs"))
    monkeypatch.setattr(mobile_mod, "_SOURCE_HEALTH_CACHE", None)
    r = client.get("/api/m/overview")
    assert r.status_code == 200
    sh = r.json()["source_health"]
    assert sh["failovers_24h"] == 0 and sh["by_source"] == {}
    assert sh["last_ts"] is None
