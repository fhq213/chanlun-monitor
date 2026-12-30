#!/usr/bin/env python3
"""数据库日常维护（2026-11-13 验收整改）。

清理内容：
1. `engine_status` 中已不在 `monitor_intervals` 的旧组合行（如已移除的 NVDA/5m、ZHONGJI 15m）；
2. `audit_log` 超过 N 天（默认 90）的旧审计记录。

只删「无当前引用」的行，不动 signals / monitor_intervals / alert_settings。
用法：.venv/bin/python scripts/db_maintenance.py [--apply] [--days 90]
默认 dry-run，打印将删除的行数；`--apply` 才真正删除。
"""
from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "monitor.db"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正删除（默认只统计）")
    ap.add_argument("--days", type=int, default=90, help="审计记录保留天数")
    args = ap.parse_args()
    if not DB.exists():
        print(f"[db] 数据库不存在：{DB}", file=sys.stderr)
        return 1
    con = sqlite3.connect(str(DB), timeout=10)
    cur = con.cursor()
    counts: dict[str, int] = {}

    counts["engine_status_stale"] = int(cur.execute(
        """
        SELECT COUNT(*) FROM engine_status es
        WHERE NOT EXISTS (
            SELECT 1 FROM monitor_intervals mi
            WHERE mi.symbol = es.symbol AND mi.interval = es.interval
        )
        """
    ).fetchone()[0])

    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, args.days)))
    cutoff_s = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    counts["audit_log_old"] = int(cur.execute(
        "SELECT COUNT(*) FROM audit_log WHERE ts < ?", (cutoff_s,)).fetchone()[0])

    print(f"[db] 维护计划（apply={args.apply}, 保留 {args.days} 天）：{counts}")
    if args.apply:
        cur.execute(
            """
            DELETE FROM engine_status
            WHERE NOT EXISTS (
                SELECT 1 FROM monitor_intervals mi
                WHERE mi.symbol = engine_status.symbol AND mi.interval = engine_status.interval
            )
            """
        )
        cur.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff_s,))
        con.commit()
        print("[db] 已删除：", {k: v for k, v in counts.items() if v})
        with contextlib.suppress(sqlite3.Error):
            cur.execute("PRAGMA wal_checkpoint(PASSIVE)")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
