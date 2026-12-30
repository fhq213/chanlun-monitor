"""storage（SQLite）schema 迁移与读写往返（临时库，不碰生产 data/monitor.db）。

验收整改（工程二轮）：storage 此前零测试，而它是 signals/engine_status 的唯一落点。
本文件用 `monkeypatch` 把 `config.DB_PATH` 指到 `tmp_path`，每个用例独立建库：

- `init_db()` 建表并把 schema 版本推进到当前 `SCHEMA_VERSION`；
- 从 v1 旧库升级 → 自动补跑 v2..vN，旧数据不丢；
- `save_signal` 的 UPSERT 幂等（同键只一行、业务字段刷新、pushed 取 MAX）；
- `save_status` 的 COALESCE（缺省键不覆盖既有暂定计数）；
- `_norm_anchor` 的归一化分支。

⚠️ 用例结束后必须 `storage.reset_connections()`，否则线程本地长连接会指向已删除的
临时库，污染后续用例。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

import config
import storage


@pytest.fixture()
def temp_db(tmp_path, monkeypatch):
    db = tmp_path / "monitor.db"
    monkeypatch.setattr(config, "DB_PATH", str(db))
    storage.reset_connections()
    try:
        yield db
    finally:
        storage.reset_connections()


def _tables(db_path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def test_init_db_creates_schema_and_version(temp_db) -> None:
    path = storage.init_db()
    assert path == str(temp_db)
    assert temp_db.exists()

    tables = _tables(temp_db)
    for expected in ("signals", "engine_status", "alert_settings",
                     "push_settings", "monitor_health", "monitor_symbols",
                     "monitor_intervals", "schema_version"):
        assert expected in tables, expected

    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == storage.SCHEMA_VERSION


def test_init_db_is_idempotent(temp_db) -> None:
    first = storage.init_db()
    second = storage.init_db()
    assert first == second
    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == storage.SCHEMA_VERSION


def test_migration_upgrades_old_v1_database(temp_db) -> None:
    # 手工造一个只到 v1 的旧库（模拟历史部署），v1 建表 + 写版本号
    conn = sqlite3.connect(str(temp_db))
    try:
        storage._migrate_v1_baseline(conn)
        storage._set_schema_version(conn, 1)
        conn.commit()
    finally:
        conn.close()
    assert "monitor_intervals" not in _tables(temp_db)

    storage.init_db()
    with storage._connect() as conn:
        assert storage._get_schema_version(conn) == storage.SCHEMA_VERSION
    # v7 迁移补出的多周期表必须存在
    assert "monitor_intervals" in _tables(temp_db)


def test_save_signal_upsert_idempotent(temp_db) -> None:
    storage.init_db()
    bar_dt = datetime(2026, 1, 1, 0, 0)
    sig_id = storage.save_signal(
        "TESTUSDT", "15m",
        {"div_type": "top", "div_level": "trend", "message": "m1",
         "ratio": 0.5, "area_in": 10.0, "area_out": 5.0},
        price=100.0, bar_dt=bar_dt, pushed=False, source="realtime")
    assert isinstance(sig_id, int)

    # 同 (symbol, interval, bar_dt, div_type) 再写一次 → 仍只有一行，业务字段刷新
    storage.save_signal(
        "TESTUSDT", "15m",
        {"div_type": "top", "div_level": "trend", "message": "m2",
         "ratio": 0.9, "area_in": 10.0, "area_out": 9.0},
        price=101.5, bar_dt=bar_dt, pushed=True, source="realtime")

    rows = storage.query_signals("TESTUSDT", "15m", limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["price"] == pytest.approx(101.5)
    assert row["message"] == "m2"
    assert row["ratio"] == pytest.approx(0.9)
    assert row["pushed"] == 1

    # mark_pushed 回写
    storage.mark_pushed(sig_id, ok=False)
    rows = storage.query_signals("TESTUSDT", "15m", limit=10)
    assert rows[0]["pushed"] == 0


def test_save_status_coalesce_keeps_tent_counters(temp_db) -> None:
    storage.init_db()
    status = {"bars": 500, "bi_count": 42, "zs_count": 5, "valid_zs_count": 4,
              "seg_count": 7, "price": 71862.16,
              "last_bar_dt": datetime(2026, 11, 12, 14, 15),
              "tent_raised": 3, "tent_retracted": 1, "tent_confirmed": 2}
    storage.save_status("TESTUSDT", "15m", status)
    status2 = {"bars": 501, "bi_count": 43, "zs_count": 5, "valid_zs_count": 4,
               "seg_count": 8, "price": 71870.0,
               "last_bar_dt": datetime(2026, 11, 12, 14, 30)}
    storage.save_status("TESTUSDT", "15m", status2)

    rows = storage.query_status("TESTUSDT", "15m")
    assert len(rows) == 1
    row = rows[0]
    assert row["bars"] == 501
    assert row["bi_count"] == 43
    # status2 未带 tent_* → COALESCE 保持旧值，不能被写空
    assert row["tent_raised"] == 3
    assert row["tent_retracted"] == 1
    assert row["tent_confirmed"] == 2


def test_monitor_symbol_upsert_and_remove(temp_db) -> None:
    storage.init_db()
    assert storage.upsert_monitor_symbol("testusdt", "15m") is True
    symbols = storage.list_monitor_symbols()
    assert [s["symbol"] for s in symbols] == ["TESTUSDT"]

    storage.remove_monitor_symbol("TESTUSDT")   # 返回 None（无返回值约定）
    assert storage.list_monitor_symbols() == []
    # 非法裸符号必须被拒绝（2026-09-09 排查：裸符号导致币安 400）
    assert storage.upsert_monitor_symbol("BTC", "15m") is False


def test_norm_anchor() -> None:
    assert storage._norm_anchor(None) is None
    assert storage._norm_anchor("") is None
    assert storage._norm_anchor(datetime(2026, 1, 2, 3, 4, 5)) == \
        "2026-01-02 03:04:05"
    assert storage._norm_anchor("2026-01-02T03:04:05") == "2026-01-02 03:04:05"
    assert storage._norm_anchor("bi-anchor-key") == "bi-anchor-key"


def test_utcnow_helpers() -> None:
    dt = storage.utcnow_naive()
    assert dt.tzinfo is None
    text = storage.utcnow_str()
    assert datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
