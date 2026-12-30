"""task-15（P0/P2 契约）：v20 migration + QJT 生命周期落库 单测。

覆盖：
- migration v20 幂等：旧库 v19 → 自动建三张表并推进版本；重复 init / 重复跑
  `_migrate_v20_qjt_levels_feedback` 不报错；
- storage helpers：qjt upsert（pending→confirmed 同四元组一行）、过滤/计数、
  level snapshot 往返、signal feedback 往返、get_signal、cleanup_stale_engine_status；
- qjt.py：submit 同步落 pending、后台结果 upsert confirmed、超时落 failed、
  DB 故障不外抛/不影响 submit 返回值。

⚠️ 全部使用临时 DB（monkeypatch config.DB_PATH），不碰生产 data/monitor.db。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from unittest.mock import patch

import pytest

import config
import qjt
import storage


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "monitor.db"))
    storage.reset_connections()
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    qjt.reset()
    try:
        yield str(tmp_path / "monitor.db")
    finally:
        storage.reset_connections()
        storage._init_done = False
        storage._init_path = None
        qjt.reset()


def _tables(db_path: str) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def _wait_until(pred, timeout: float = 4.0, interval: float = 0.02):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return False


ANCHOR = datetime(2026, 1, 1, 0, 0)
P_END = datetime(2026, 1, 1, 2, 0)
BAR_DT = "2026-01-01 02:00:00"
BARS = lambda iv: []  # noqa: E731


# ===========================================================================
# migration v20
# ===========================================================================
def test_v20_tables_and_version(temp_db):
    tables = _tables(temp_db)
    for name in ("qjt_events", "level_snapshots", "signal_feedback"):
        assert name in tables, name
    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == 21
        assert storage.SCHEMA_VERSION == 21
        idx = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_qjt_recent" in idx


def test_v20_migration_is_idempotent(temp_db):
    storage.init_db()                            # 已是最新版本 → no-op
    with storage._connect() as conn:
        # 直接重复跑两次迁移函数也不报错（CREATE IF NOT EXISTS）
        storage._migrate_v20_qjt_levels_feedback(conn)
        storage._migrate_v20_qjt_levels_feedback(conn)
        assert storage._get_schema_version(conn) == 21


def test_old_v19_database_upgrades_to_v21(temp_db):
    # 回退成 v19 形态：删掉 v20 三张表 + 版本写 19 → 再 init 应自动补齐
    with storage._connect() as conn:
        for name in ("signal_feedback", "level_snapshots", "qjt_events"):
            conn.execute(f"DROP TABLE IF EXISTS {name}")
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version, updated_at) VALUES (19, 'x')")
    storage._init_done = False
    storage._init_path = None
    storage.init_db()
    tables = _tables(temp_db)
    for name in ("qjt_events", "level_snapshots", "signal_feedback"):
        assert name in tables
    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == 21


# ===========================================================================
# storage helpers
# ===========================================================================
def test_upsert_qjt_event_pending_then_confirmed(temp_db):
    storage.upsert_qjt_event("btcusdt", "15m", "seg_buy1", ANCHOR,
                             state="pending", kind="first")
    rows = storage.list_qjt_events()
    assert len(rows) == 1
    first = rows[0]
    assert first["symbol"] == "BTCUSDT" and first["interval"] == "15m"
    assert first["anchor"] == "2026-01-01 00:00:00"
    assert first["state"] == "pending"
    created_at = first["created_at"]

    # 同一四元组 upsert → 仍一行，状态/子级字段更新，created_at 不变
    storage.upsert_qjt_event("BTCUSDT", "15m", "seg_buy1", ANCHOR,
                             bar_dt=BAR_DT, state="confirmed", kind="first",
                             child_interval="5m", child_zs=2,
                             child_point="seg_buy1", lag_seconds=3.25,
                             reason="子级同向一类点已出现")
    rows = storage.list_qjt_events()
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "confirmed"
    assert row["bar_dt"] == BAR_DT
    assert row["child_interval"] == "5m" and row["child_zs"] == 2
    assert row["child_point"] == "seg_buy1"
    assert row["lag_seconds"] == pytest.approx(3.25)
    assert row["created_at"] == created_at
    assert storage.qjt_state_counts() == {"pending": 0, "confirmed": 1, "failed": 0}


def test_upsert_qjt_event_rejects_bad_state_and_anchor(temp_db):
    with pytest.raises(ValueError):
        storage.upsert_qjt_event("BTCUSDT", "15m", "seg_buy1", ANCHOR,
                                 state="timeout")
    with pytest.raises(ValueError):
        storage.upsert_qjt_event("BTCUSDT", "15m", "seg_buy1", None)


def test_list_and_count_qjt_filters(temp_db):
    storage.upsert_qjt_event("BTCUSDT", "15m", "seg_buy1", ANCHOR, state="pending")
    storage.upsert_qjt_event("BTCUSDT", "15m", "seg_sell1", ANCHOR, state="failed")
    storage.upsert_qjt_event("ETHUSDT", "30m", "seg_buy1", P_END, state="confirmed")
    assert storage.count_qjt_events() == 3
    assert storage.count_qjt_events(symbol="btcusdt") == 2
    assert storage.count_qjt_events(state="failed") == 1
    items = storage.list_qjt_events(symbol="ETHUSDT")
    assert len(items) == 1 and items[0]["interval"] == "30m"
    with pytest.raises(ValueError):
        storage.list_qjt_events(state="bogus")


def test_level_snapshot_roundtrip(temp_db):
    payload = {"levelGraph": {"enabled": True, "chain": ["4h", "15m"]},
               "levelGraphSummary": "BTCUSDT 15m 操作=L2"}
    storage.save_level_snapshot("btcusdt", "15m", payload)
    snap = storage.get_level_snapshot("BTCUSDT", "15m")
    assert snap is not None
    assert snap["payload"]["levelGraph"]["chain"] == ["4h", "15m"]
    assert snap["updated_at"]
    storage.save_level_snapshot("BTCUSDT", "15m", {"levelGraph": {"v": 2}})
    assert storage.get_level_snapshot("BTCUSDT", "15m")["payload"]["levelGraph"]["v"] == 2
    assert storage.list_level_snapshots(symbol="BTCUSDT")[0]["interval"] == "15m"
    assert storage.get_level_snapshot("ETHUSDT", "15m") is None
    with pytest.raises(ValueError):
        storage.save_level_snapshot("BTCUSDT", "15m", "not-a-dict")  # type: ignore[arg-type]


def test_signal_feedback_roundtrip(temp_db):
    sid = storage.save_signal(
        "BTCUSDT", "15m", {"div_type": "seg_buy1", "anchor": ANCHOR},
        price=100.0, bar_dt=P_END)
    assert sid is not None
    out = storage.save_signal_feedback(sid, "good", "对")
    assert out["rating"] == "good" and out["note"] == "对"
    fb = storage.feedback_map([sid, 99999])
    assert sid in fb and fb[sid]["rating"] == "good"
    assert 99999 not in fb
    # 覆盖评价
    storage.save_signal_feedback(sid, "bad", "x" * 600)
    fb = storage.get_signal_feedback([sid])
    assert fb[sid]["rating"] == "bad"
    assert len(fb[sid]["note"]) == 500          # note 截断 500（API 另有 422 校验）
    with pytest.raises(ValueError):
        storage.save_signal_feedback(sid, "meh")
    assert storage.get_signal(sid)["div_type"] == "seg_buy1"
    assert storage.get_signal(123456) is None


def test_cleanup_stale_engine_status(temp_db):
    with storage._connect() as conn:
        conn.execute("INSERT INTO monitor_intervals (symbol, interval) VALUES ('BTCUSDT','15m')")
        conn.execute("INSERT INTO monitor_intervals (symbol, interval) VALUES ('ETHUSDT','30m')")
        conn.execute("INSERT INTO engine_status (symbol, interval, updated_at) VALUES ('BTCUSDT','15m','t1')")
        conn.execute("INSERT INTO engine_status (symbol, interval, updated_at) VALUES ('ETHUSDT','30m','t2')")
        conn.execute("INSERT INTO engine_status (symbol, interval, updated_at) VALUES ('SOLUSDT','5m','t3')")
    assert storage.cleanup_stale_engine_status() == 1
    rows = storage.query_status()
    assert {(r["symbol"], r["interval"]) for r in rows} == {
        ("BTCUSDT", "15m"), ("ETHUSDT", "30m")}
    # 幂等：再跑一次没有可删的
    assert storage.cleanup_stale_engine_status() == 0


# ===========================================================================
# qjt.py 生命周期落库
# ===========================================================================
def test_qjt_submit_writes_pending_then_confirmed(temp_db):
    gate = threading.Event()

    def fake_evaluate(*_a, **_k):
        gate.wait(3)
        return qjt.QJTResult(state="confirmed", reason="子级同向一类点已出现",
                             symbol="BTCUSDT", interval="15m",
                             point_type="seg_buy1", direction=1,
                             anchor=str(ANCHOR), p_end=str(P_END),
                             child_iv="5m", seg_zs_n=2, q_kind="seg_buy1",
                             lag_s=1.5)

    with patch.object(qjt, "evaluate", side_effect=fake_evaluate):
        holder = qjt.submit("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1,
                            BARS, bar_dt=BAR_DT, level_payload={"chain": ["4h"]})
        assert holder is not None and holder.state == "pending"
        rows = storage.list_qjt_events()
        assert len(rows) == 1 and rows[0]["state"] == "pending"
        assert rows[0]["kind"] == "first"
        gate.set()
        assert _wait_until(
            lambda: (storage.list_qjt_events() or [{}])[0].get("state") == "confirmed")
    row = storage.list_qjt_events()[0]
    assert row["state"] == "confirmed"
    assert row["child_interval"] == "5m" and row["child_zs"] == 2
    assert row["child_point"] == "seg_buy1"
    assert row["bar_dt"] == BAR_DT


def test_qjt_timeout_updates_same_row_to_failed(temp_db, monkeypatch):
    monkeypatch.setattr(config, "QJT_MAX_WAIT_BARS", 1)
    with patch.object(qjt, "evaluate", return_value=qjt.QJTResult(
            state="pending", reason="子级未见同向一类点", symbol="BTCUSDT",
            interval="15m", point_type="seg_buy1", direction=1,
            anchor=str(ANCHOR), p_end=str(P_END))):
        assert qjt.submit("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1,
                          BARS, bar_dt=BAR_DT) is not None
        # 等首轮评估结束（候选 running=False），再推进两根父级K线触发超时
        assert _wait_until(lambda: not any(
            c.get("running") for c in qjt._candidates.values()))
        engine1 = type("E", (), {"last_dt": "2026-01-01 02:15:00"})()
        qjt.on_bar_close("BTCUSDT", "15m", engine1, bars_of=BARS)
        engine2 = type("E", (), {"last_dt": "2026-01-01 02:30:00"})()
        qjt.on_bar_close("BTCUSDT", "15m", engine2, bars_of=BARS)
        assert _wait_until(
            lambda: (storage.list_qjt_events() or [{}])[0].get("state") == "failed")
    row = storage.list_qjt_events()[0]
    assert row["state"] == "failed" and "超时" in (row["reason"] or "")


def test_qjt_db_failure_never_raises(temp_db, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(storage, "upsert_qjt_event", boom)
    with patch.object(qjt, "evaluate", return_value=qjt.QJTResult(
            state="pending", reason="x", symbol="BTCUSDT", interval="15m",
            point_type="seg_buy1", direction=1, anchor=str(ANCHOR),
            p_end=str(P_END))):
        holder = qjt.submit("BTCUSDT", "15m", "seg_buy1", ANCHOR, P_END, 1,
                            BARS, bar_dt=BAR_DT)
        assert holder is not None          # DB 失败不影响提交返回值
    assert _wait_until(lambda: not any(
        c.get("running") for c in qjt._candidates.values()))


# ===========================================================================
# migration v21：signals 加 voided / traceback
# ===========================================================================
def test_v21_signal_void_trace_columns(temp_db):
    with storage._connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)")}
    assert "voided" in cols and "traceback" in cols
    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == 21


def test_query_active_seg_signals_and_mark_voided(temp_db):
    # 落一条段买卖点信号（voided 默认 0）
    storage.save_signal(
        "BTCUSDT", "4h",
        {"div_type": "seg_buy1", "div_level": "trend", "message": "x",
         "anchor": "2026-01-01 00:00:00"},
        price=100.0, bar_dt="2026-01-01 00:00:00")
    # 落一条非段信号（笔级），不应被 query_active_seg_signals 命中
    storage.save_signal(
        "BTCUSDT", "4h",
        {"div_type": "buy1", "div_level": "trend", "message": "x",
         "anchor": "2026-01-01 00:00:00"},
        price=100.0, bar_dt="2026-01-01 01:00:00")
    active = storage.query_active_seg_signals("BTCUSDT", "4h")
    segs = [a for a in active if a["div_type"] == "seg_buy1"]
    assert len(segs) == 1
    assert segs[0]["anchor"] == "2026-01-01 00:00:00"
    # 标记作废后不再返回
    assert storage.mark_signal_voided(segs[0]["id"]) is True
    active2 = storage.query_active_seg_signals("BTCUSDT", "4h")
    assert all(a["id"] != segs[0]["id"] for a in active2)
